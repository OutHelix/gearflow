"""Deterministic, bounded analysis of a closed gear/hasher log."""

import re
import shlex
from pathlib import Path

from .operations import Problem, clean, page

MAX_BYTES = 128 * 1024


def tail_bytes(stream, size):
    end = stream.seek(0, 2)
    start = max(0, end - size)
    stream.seek(max(0, start - 1))
    partial = start and stream.read(1) not in (b"\n", b"\r")
    raw = stream.read(end - start)
    if partial:
        boundary = re.search(rb"[\r\n]", raw)
        raw = raw[boundary.end() :] if boundary else b""
    return raw


def tail(path, lines=120, size=MAX_BYTES):
    if not path.is_file():
        raise Problem("log_not_found", next="--log")
    with path.open("rb") as stream:
        raw = tail_bytes(stream, size)
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    return [clean(line).strip() for line in text.splitlines()[-lines:]]


def follow(path):
    """Follow one attempt. A crashed writer releases its lock automatically."""
    import fcntl
    import time

    if not path.is_file():
        raise Problem("log_not_found")
    with path.open("rb") as stream:
        chunk = b"".join(tail_bytes(stream, MAX_BYTES).splitlines(keepends=True)[-120:])
        pending = b""
        finished = False
        while True:
            if chunk:
                parts = (pending + chunk).splitlines(keepends=True)
                pending = b""
                # Keep UTF-8 bytes and a possible CRLF pair together across reads.
                if not parts[-1].endswith(b"\n") and len(parts[-1]) < MAX_BYTES:
                    pending = parts.pop()
                for line in parts:
                    yield clean(line.rstrip(b"\r\n").decode("utf-8", "replace"))
            elif finished:
                if pending:
                    yield clean(pending.rstrip(b"\r").decode("utf-8", "replace"))
                return
            else:
                try:
                    fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    finished = True  # drain bytes written between EOF and unlock
                except BlockingIOError:
                    time.sleep(0.15)
            chunk = stream.read(65536)


def same_failure(current, previous):
    """Match concrete evidence, preserving coordinates, paths and task versions."""
    if (
        current.get("status") not in ("blocked", "error")
        or current.get("status") != previous.get("status")
        or not current.get("evidence")
        or not isinstance(previous.get("evidence"), list)
    ):
        return False

    def key(result):
        evidence = [
            re.sub(
                r"(/(?:usr/src/)?tmp/rpmb-(?:tmp|autodep)\.)[A-Za-z0-9]+", r"\1*", line
            )
            for line in result["evidence"]
        ]
        return (
            result.get("code"),
            result.get("phase"),
            result.get("module"),
            evidence,
            sorted(result.get("files", [])),
        )

    return key(current) == key(previous)


def phase(lines):
    current = None
    for line in lines:
        match = re.search(
            r"(?:Executing[:(]|Bad exit status.*\()\s*%(prep|build|install|check|clean)",
            line,
        )
        if match:
            current = match[1]
        elif line.startswith(
            ("Processing files:", "Checking for unpackaged files", "Wrote:")
        ):
            current = "files"
        elif "sisyphus_check" in line:
            current = "sisyphus_check"
    return current


def brief(line):
    return line if len(line) <= 260 else line[:169] + " … " + line[-86:]


def analyze(path, rc=None, limit=8, offset=0):
    return analyze_lines(tail(path), rc, limit, offset)


def analyze_lines(lines, rc=None, limit=8, offset=0):
    """Classify a bounded, cleaned fragment from a local or Girar build."""
    # Bound regexp work even for a single unterminated progress record.
    lines = [
        line if len(line) <= 8192 else line[:4096] + " … " + line[-4096:]
        for line in lines
    ]
    context = [s for s in lines if s]
    checks = [
        (i, m[1].lower())
        for i, s in enumerate(lines)
        if (m := re.search(r"\bsisyphus_check\b.*?\b(passed|failed)\b", s, re.I))
    ]
    check_index, check = checks[-1] if checks else (-1, None)
    facts = dict(rc=rc, check=check)
    # hsh-rebuild reports the same message for input SRPM and output RPMs.
    # A subsequent build step means the last pass cannot be the output check.
    if check == "passed" and any(
        re.search(
            r"^Executing[:(]|^Processing files:|^Wrote:|^Checking for unpackaged files|^hsh-rebuild: rebuild of ",
            s,
        )
        for s in lines[check_index + 1 :]
    ):
        check = None
        facts.pop("check")

    def failure(code, where, *evidence, status="error", **extra):
        for line in evidence:
            match = re.search(r"\bon project ([A-Za-z0-9._+-]+)(?:[:\s]|$)", line)
            if match:
                extra["module"] = match[1]
                break
        evidence = list(dict.fromkeys(brief(s) for s in evidence if s))[:3]
        return dict(
            status=status, code=code, phase=where, **facts, evidence=evidence, **extra
        )

    if rc in (130, 143, 129) or (
        rc is None
        and any(
            re.search(r"^(?:KeyboardInterrupt|Build interrupted|Terminated\b|\^C)", s)
            for s in context
        )
    ):
        return failure("interrupted", phase(lines), status="interrupted")
    for line in context:
        if re.search(
            r"^hsh(?:-rebuild)?: (?:Unable to lock working directory\b|Failed to lock hasher-priv\b)",
            line,
        ):
            return failure("busy", "environment", line, status="blocked")
    unpacked = None
    in_files = False
    files = []
    for s in lines:
        if re.search(
            r"Installed \(but unpackaged\) file\(s\) found|^.*\bunowned files?:",
            s,
            re.I,
        ):
            unpacked = s
            in_files = True
        elif in_files and s.startswith("/"):
            files.append(s)
        elif s:
            in_files = False
    if unpacked:
        return failure(
            "unpackaged",
            "files",
            unpacked,
            status="blocked",
            **page(list(dict.fromkeys(files)), limit, offset),
        )

    def find(pattern):
        return next(
            (
                s
                for s in context
                if not re.match(r"^(?:\[WARN(?:ING)?\]|warning:|W: )", s, re.I)
                and re.search(pattern, s, re.I)
            ),
            "",
        )

    goal = find(
        r"failed to execute goal .*?xmvn-mojo:[^ ]*javadoc\b|xmvn-mojo:.*javadoc.*(?:fail|error)"
    )
    reason = find(r"cannot specify both --source-path and --module-source-path")
    if goal or reason:
        return failure(
            "javadoc",
            "build",
            goal,
            reason,
            find(r"(?:exit (?:status|code)|javadoc returned)\s*[:=]?\s*2\b"),
        )
    baseline = find(r"(?:failed to execute goal|execution).*bnd-baseline-maven-plugin")
    previous = find(
        r"(?:no|cannot|could not|unable|missing|not find).*?(?:previous|baseline|earlier|base version)|(?:previous|baseline).*?(?:not found|not locate|not find|missing)"
    )
    if baseline and previous:
        return failure("baseline_missing", "build", baseline, previous)
    plugin = find(
        r"\bplugin\s+\S+.*(?:could not be resolved|cannot be resolved|was not found|could not find)|(?:could not find|unresolved|could not resolve).*?[\w.-]+-plugin[:\s]"
    )
    if plugin:
        return failure("plugin_resolution", "build", plugin)
    for code, where, pattern in (
        (
            "build_requires",
            "dependencies",
            r"failed build dependencies|unmet (?:build )?dependencies|unmet buildrequires|^E: (?:couldn.t find package|unable to locate|broken packages|package .* has no installation candidate)",
        ),
        (
            "file_not_found",
            "files",
            r"\bfile not found:|^error: No such file or directory: /.*-buildroot/",
        ),
        (
            "file_conflict",
            "files",
            r"file .*conflicts with file|conflicting files|file .* conflicts between",
        ),
        (
            "environment",
            "environment",
            r"no space left on device|read-only file system|^hasher-priv.*(?:failed|denied|error)|^hsh(?:-initroot)?: .*failed to (?:mount|create)|cannot create.*permission denied",
        ),
        (
            "check_failed",
            "check",
            r"bad exit status.*%check|%check.*failed|^tests failed:",
        ),
    ):
        line = find(pattern)
        if line:
            i = context.index(line)
            details = context[i + 1 : i + 3] if code == "build_requires" else []
            if code == "check_failed":
                details = [find(r"^FAIL[: ]|^FAILED |assertion.*failed")]
            return failure(code, where, *details, line)
    binaries = {
        match[1]
        for s in context
        if (
            match := re.search(
                r"\bWrote:\s+(.+(?<!\.src)(?<!\.nosrc)\.rpm)(?:\s+\([^()]*\))?$", s
            )
        )
    }
    detail = find(
        r"^.{0,130}(?:fatal error:|: error:|^error: (?!Bad exit status)|No such file or directory|^gear: .*fail)"
    )
    if detail and (rc != 0 or check != "passed" or detail in lines[check_index + 1 :]):
        index = lines.index(detail)
        return failure("build_failed", phase(lines[: index + 1]), detail)
    if check == "failed":
        return failure("sisyphus_check", "sisyphus_check", lines[check_index])
    if (
        rc == 0
        and check == "passed"
        and not any(
            re.search(
                r"Bad exit status|BUILD FAIL(?:URE|ED)|^error:|^(?:gear|hsh[\w-]*): .*(?:fail|error)",
                s,
                re.I,
            )
            for s in lines[check_index + 1 :]
        )
    ):
        return dict(status="ok", rc=rc, rpms=len(binaries) or None)
    return failure("unknown", phase(lines), *(context[-2:]), status="unknown")


def diagnose(args, ui=None):
    path = Path(args.log).expanduser().resolve()
    answer = analyze(path, limit=args.limit, offset=args.offset)
    if answer.get("remaining"):
        answer["next"] = (
            f"gearflow {'' if ui else 'ml '}diagnose --log {shlex.quote(str(path))} --offset {args.offset + args.limit} --limit {args.limit}"
        )
    return answer
