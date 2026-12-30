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
        or current.get("maven_remaining")
        or previous.get("maven_remaining")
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
            result.get("symbol"),
            evidence,
            result.get("maven_errors"),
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


# Only inspect earlier output for failures without a precise diagnosis.
# Skip whole blocks of routine output before decoding or running regexes.
MARKERS = (
    b"error",
    b"fail",
    b"not ok",
    b"executing",
    b"bad exit",
    b"exception",
    b"assert",
)
CONCRETE = re.compile(
    r"\b\w+(?:Error|Exception):\s*\S|(?:^|:\s)(?:fatal )?error(?:\[\w+\])?:\s*\S|^E\s+(?:assert|[\w.]+Error)\b"
)
NOISE = re.compile(
    r"^(?:#\s*(?:tests|suites|pass|fail|cancelled|skipped|todo|duration_ms)\b|TAP version|(?:npm\s+)?warn(?:ing)?\b|\[warn(?:ing)?\]|hsh-rebuild:|at\s+)|\bwarning:|ERR_TEST_FAILURE|test failed['\"]?$",
    re.I,
)


def candidates(stream):
    while True:
        base = stream.tell()
        block = stream.read(MAX_BYTES)
        if not block:
            return
        if not block.endswith(b"\n"):
            rest = stream.readline(MAX_BYTES)
            if len(rest) == MAX_BYTES and not rest.endswith(b"\n"):
                block = block[: block.rfind(b"\n") + 1]
                while rest and not rest.endswith(b"\n"):
                    rest = stream.readline(MAX_BYTES)
            else:
                block += rest
        lower = block.lower()
        if not any(marker in lower for marker in MARKERS):
            continue
        for raw in block.splitlines(keepends=True):
            lower = raw.lower()
            if len(raw) <= 8192 and any(marker in lower for marker in MARKERS):
                yield base, clean(raw.decode("utf8", "replace")).strip()
            base += len(raw)


def seek_phase(stream, stage):
    """Skip unrelated RPM phases, including compiler probes before %check."""
    marker = f"Executing(%{stage})".encode()
    end = stream.seek(0, 2)
    while end:
        start = max(0, end - MAX_BYTES)
        stream.seek(start)
        pos = stream.read(end - start + len(marker)).rfind(marker)
        if pos >= 0:
            stream.seek(start + pos)
            return
        end = start
    stream.seek(0)


def analyze(path, rc=None, limit=8, offset=0, metadata=None):
    lines = tail(path)
    result = analyze_lines(lines, rc, limit, offset)
    if result.get("code") not in ("check_failed", "unknown", "build_failed") or (
        rc is None and result.get("check") == "passed"
    ):
        return result
    cause = test = summary = None
    check = result.get("code") == "check_failed"
    stage = None
    failed_phase = phase(lines)
    failed_count = next(
        (s for s in reversed(lines) if re.fullmatch(r"#\s*fail\s+[1-9]\d*", s)), None
    )
    with path.open("rb") as stream:
        if failed_phase in ("check", "build"):
            seek_phase(stream, failed_phase)
        for pos, line in candidates(stream):
            if m := re.match(r"Executing[:(]\s*%(\w+)", line):
                stage = m[1]
                cause = test = summary = None
            elif "Bad exit status" in line:
                check = check or "%check" in line
                break
            elif re.match(r"^#\s*fail\s+[1-9]\d*$", line):
                summary = (pos, line)
            elif NOISE.search(line) or line.startswith(("+ ", "RPM build errors:")):
                continue
            elif CONCRETE.search(line):
                # Prefer a language exception or compiler location to a generic wrapper.
                if not cause or (
                    not line.lower().startswith("error:")
                    and cause[1].lower().startswith("error:")
                ):
                    cause = (pos, line)
            elif re.match(r"^(?:not ok |FAIL[: ]|FAILED |Assertion failed)", line):
                test = test or (pos, line)
            if cause and stage == failed_phase:
                if check and test and failed_count:
                    summary = (None, failed_count)
                    break
                if stage == "build" and re.search(
                    r":\d+(?::\d+)?: (fatal )?error:", cause[1]
                ):
                    break
    details = [pair for pair in (cause, test, summary) if pair]
    if metadata is not None:
        metadata["diagnostic_offset"] = details[0][0] if details else None
    if stage == "check" and (summary or test):
        check = True
    if details and (check or rc or cause):
        result.pop("cause_unknown", None)
        result.update(
            status="error",
            code="check_failed" if check else "build_failed",
            phase="check" if check else stage or result.get("phase"),
            evidence=[brief(s) for _, s in details],
        )
    return result


def useful_context(lines):
    """Prefer actionable output over RPM wrappers and resource statistics."""
    filtered = [
        s
        for s in lines
        if s
        and not NOISE.search(s)
        and not re.search(
            r"Bad exit status|pagefaults|^\d+\.\d+user |^RPM build errors:|"
            r"^hsh-rebuild: rebuild of |^\[ERROR\]\s*(?:$|->|Re-run|To see|For more|\[Help)|"
            r"^(\[ERROR\] )?BUILD FAILURE|^Executing\(",
            s,
        )
    ]
    for line in filtered:
        if CONCRETE.search(line):
            return [line]
    for line in reversed(filtered):
        if re.search(
            r"^\[ERROR\] |^FAIL[: ]|^FAILED |assertion.*failed|^fatal:|^E: ", line, re.I
        ):
            return [line]
    return filtered[-2:]


def focus(lines, result, limit):
    """Locate evidence in the original bounded tail, even for shortened paths."""
    for excerpt in result.get("evidence", []):
        for i, line in enumerate(lines):
            if excerpt == brief(line) or excerpt in line:
                return max(0, min(i - min(2, (limit - 1) // 2), len(lines) - limit))
    return max(0, len(lines) - limit)


def maven_details(lines, evidence):
    """Report exact unresolved coordinates from the tail, without inferring an RPM."""
    items = {}
    coordinate = r"(?:[\w.+-]+:){3,4}[\w.+-]+"
    project = False
    for line in lines:
        if not line.startswith(("[ERROR]", "[FATAL]")):
            continue
        if "Could not resolve dependencies for project " in line:
            project = True
        if project and (
            dep := re.fullmatch(
                rf"\[ERROR\]\s+dependency:\s+({coordinate})\s+\(([\w.-]+\??)\)", line
            )
        ):
            item = f"{dep[1]} ({dep[2]})"
            if not any(item in excerpt for excerpt in evidence):
                items[item] = None
            continue
        if match := re.match(
            r"\[(?:ERROR|FATAL)\]\s+Non-resolvable (parent|import) POM\b", line
        ):
            kind = match[1]
        elif line.startswith("[ERROR] Failed to execute goal ") and (
            "Resolution of annotationProcessorPath dependencies failed:" in line
        ):
            kind = "annotationProcessorPath"
        else:
            continue
        if artifact := re.search(
            rf"The following artifacts could not be resolved: ({coordinate}) \(absent\)",
            line,
        ):
            if not any(
                kind in excerpt and artifact[1] + " (absent)" in excerpt
                for excerpt in evidence
            ):
                items[f"{kind} {artifact[1]}"] = None
    if not items:
        return {}
    shown = []
    for item in items:
        if len(shown) == 10 or len(item) > 240:
            break
        shown.append(item)
    result = {"maven_errors": shown}
    if len(shown) < len(items):
        result["maven_remaining"] = len(items) - len(shown)
    return result


def maven_error(context, failure):
    project = None
    compiler = None
    locations = []
    for i, line in enumerate(context):
        if not line.startswith("[ERROR]"):
            continue
        if "Could not resolve dependencies for project " in line:
            project = line
        elif project and (
            dep := re.match(
                r"\[ERROR\]\s+dependency:\s+((?:[^:\s]+:){3,4}[^:\s]+)\s+\(([\w.-]+)\)",
                line,
            )
        ):
            return failure(
                "maven_dependency",
                "build",
                project,
                line,
                dependency=dep[1],
                scope=dep[2],
            )
        elif "Compilation failure" in line and " on project " in line:
            compiler = line
        elif match := re.match(
            r"\[ERROR\]\s+(?:/usr/src/RPM/BUILD/[^/]+/)?(.+?\.java):\[(\d{1,9}),(\d{1,9})\]\s+(.+)",
            line,
        ):
            locations.append((i, match))
    if not locations:
        return None
    _, first = locations[0]
    path, row, column, message = first.groups()
    symbol = None
    for i, match in locations:
        if match.groups() == first.groups() and i + 1 < len(context):
            detail = re.match(r"^(?:\[ERROR\]\s*)?symbol:\s*(.+)", context[i + 1])
            if detail:
                symbol = detail[1]
                break
    module = re.search(r" on project ([\w.+-]+):", compiler or "")
    return failure(
        "java_compile",
        "build",
        f"{path}:[{row},{column}] {message}",
        "symbol: " + symbol if symbol else "",
        path=path,
        line=int(row),
        column=int(column),
        symbol=symbol,
        module=module[1] if module else None,
    )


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
        if code == "maven_dependency" or (
            where == "build" and extra.get("cause_unknown")
        ):
            extra.update(maven_details(context, evidence))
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
    if rc != 0 or check != "passed":
        if error := maven_error(context, failure):
            return error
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
                before = context[:i]
                start = next(
                    (
                        j + 1
                        for j in reversed(range(i))
                        if re.match(r"Executing[:(]\s*%check", before[j])
                    ),
                    0,
                )
                output = before[start:]
                details = (
                    [output[-1]]
                    if output and output[-1].startswith("+ ")
                    else useful_context(output)
                )
                if "bad exit status" in line.lower():
                    line = "Bad exit status (%check)"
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
    if rc:
        return failure(
            "build_failed",
            phase(lines),
            *useful_context(context),
            cause_unknown=True,
        )
    return failure("unknown", phase(lines), *useful_context(context), status="unknown")


def diagnose(args, ui=None):
    path = Path(args.log).expanduser().resolve()
    answer = analyze(path, limit=args.limit, offset=args.offset)
    if answer.get("remaining"):
        answer["next"] = (
            f"gearflow {'' if ui else 'ml '}diagnose --log {shlex.quote(str(path))} --offset {args.offset + args.limit} --limit {args.limit}"
        )
    return answer
