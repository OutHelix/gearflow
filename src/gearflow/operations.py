"""Shared operation results, subprocess boundaries and durable local records."""

import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

EXITS = {
    "ok": 0,
    "error": 1,
    "needs_input": 2,
    "blocked": 3,
    "unknown": 4,
    "interrupted": 130,
}


class Problem(Exception):
    def __init__(self, code, status="blocked", **facts):
        super().__init__(code)
        self.result = dict(status=status, code=code, **facts)


def clean(text):
    text = re.sub(
        r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)", "", text
    )
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]", "", text)
    text = re.sub(r"(?i)(://)[^/\s@]+@", r"\1***@", text)
    # Keep quoted language keywords in parser diagnostics, never arbitrary token values.
    return re.sub(
        r"(?i)(?<![a-z0-9])(?!(?<=unexpected )token\s+['\"](?:with|import|export|class|const|let|await|function|return|var)['\"])"
        r"(password|passwd|passphrase|secret|token|authorization|bearer|api[-_]?key)(\s*[:=]\s*|\s+).*",
        r"\1=***",
        text,
    )


def page(values, limit=8, offset=0, key="files", command=None):
    result = {key: values[offset : offset + limit], "count": len(values)}
    end = offset + limit
    if len(values) > end:
        result.update(remaining=len(values) - end)
        if command:
            result["next"] = f"{command} --offset {end} --limit {limit}"
    return result


def environment(**extra):
    return {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_EDITOR": "false",
        "EDITOR": "false",
        "VISUAL": "false",
        "PAGER": "cat",
        "GIT_PAGER": "cat",
        "NO_COLOR": "1",
        "GIT_ASKPASS": "false",
        "SSH_ASKPASS_REQUIRE": "never",
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=15",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "color.ui",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "credential.interactive",
        "GIT_CONFIG_VALUE_1": "false",
        **extra,
    }


def execute(root, *argv, data=None, env=None, timeout=60, output=None, **options):
    """No shell interpolation, prompts or inherited terminal. Reap the whole group."""
    with subprocess.Popen(
        argv,
        cwd=root,
        env=environment(**(env or {})),
        stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
        stdout=output or subprocess.PIPE,
        stderr=subprocess.STDOUT if output else subprocess.PIPE,
        start_new_session=True,
        **options,
    ) as process:
        try:
            stdout, stderr = process.communicate(data, timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
        return subprocess.CompletedProcess(
            argv,
            process.returncode,
            (stdout or b"").decode("utf-8", "replace"),
            (stderr or b"").decode("utf-8", "replace"),
        )


def git(root, *args, optional=False, env=None):
    # Local plumbing must not start a lazy clone fetch even on older Git.
    result = execute(root, "git", *args, env={"GIT_ALLOW_PROTOCOL": "", **(env or {})})
    if result.returncode:
        if optional and result.returncode in (1, 128):
            return ""
        raise Problem("git_failed", "error", evidence=args[0], rc=result.returncode)
    return result.stdout.rstrip("\n")


def repository(directory):
    path = Path(directory).expanduser().resolve()
    if not path.is_dir() or not (
        root := git(path, "rev-parse", "--show-toplevel", optional=True)
    ):
        raise Problem("not_repository", next="DIR")
    return Path(root).resolve()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def external(path):
    path = path.expanduser().resolve()
    project = Path(__file__).resolve().parents[2]
    for parent in (path, *path.parents):
        marker = parent / ".git"
        # Empty placeholders are not repositories. Keep gitfiles (linked
        # worktrees), symlinks and incomplete nonempty repositories protected.
        protected = marker.is_symlink() or (
            marker.exists() and (not marker.is_dir() or any(marker.iterdir()))
        )
        if protected or (parent == project and (parent / "pyproject.toml").exists()):
            raise Problem("unsafe_path", evidence=str(path))
    return path


def logs():
    return external(Path(os.getenv("GEARFLOW_LOG_ROOT", "~/alt_work/logs")))


def state_dir():
    return external(Path(os.getenv("XDG_STATE_HOME", "~/.local/state")) / "gearflow")


def read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        raise Problem("invalid_record") from None
    if not isinstance(value, dict):
        raise Problem("invalid_record")
    return value


def save(path, value):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(json.dumps(value, ensure_ascii=False).encode())
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def lock(path):
    import fcntl

    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with path.with_suffix(".lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Problem("busy") from None
        yield


def workdir_lock(work):
    """Keep the directory inode free for hasher's own lock_workdir."""
    work.mkdir(parents=True, exist_ok=True)
    return lock(work.parent / (".gearflow-" + digest(str(work)) + ".lock"))
