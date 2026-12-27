"""Ordered, journaled Girar submission. Only live SSH authorizes writes."""

import json
import os
import re
import shlex
import subprocess
from pathlib import Path

from .girar import package_name, require_editable, task_fields
from .monitor.task_status import TASKS
from .operations import (
    Problem,
    digest,
    execute,
    git,
    lock,
    page,
    read,
    repository,
    save,
    state_dir,
)
from .release import release_tag, remote_refs, verify_signature
from .snapshot import metadata


def task_number(value):
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise Problem("invalid_task", "needs_input", next="--task-id")
    return str(value)


def ssh(*words, message=None):
    host = os.environ.get("GYLE_HOST", "gyle")
    if not all(
        re.fullmatch(r"[\w.@/+:~-]+", word, re.ASCII) for word in (host, *words)
    ) or host.startswith("-"):
        raise Problem("invalid_argument")
    try:
        return execute(
            None,
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            host,
            "task",
            *words,
            data=None
            if message is None
            else (message if message.endswith("\n") else message + "\n").encode(),
        )
    except subprocess.TimeoutExpired:
        if words[0] in ("add", "run"):
            return None  # The journal requires reconciliation via task show.
        if words[0] == "new":
            raise Problem("new_unknown", "unknown", next="--task-id") from None
        raise


def show(task):
    reply = ssh("show", task)
    if reply.returncode:
        if "Permission denied" in reply.stderr:
            raise Problem(
                "ssh_access",
                "needs_input",
                task=task,
                rc=reply.returncode,
                next="check SSH key for GYLE_HOST",
            )
        raise Problem(
            "ssh_failed",
            "unknown",
            task=task,
            rc=reply.returncode,
            next="check SSH access",
        )
    try:
        return task_fields(reply.stdout, task)
    except ValueError:
        raise Problem("invalid_response", "unknown", task=task) from None


def summary(header, entries, args):
    task = header["id"]
    result = dict(
        task=task,
        state=header["state"],
        branch=header["repo"],
        url=TASKS + task + "/",
    )
    if args.action == "submit":
        result["next"] = status_command(args, task)
    if header["state"] == "FAILED" and args.action == "status":
        from .monitor.common import CheckError
        from .monitor.task_status import load_status
        from .monitor.upstream import Client

        details = {}
        try:
            task_data = dict(
                header, id=int(task), iter=int(header["iter"]), subtasks=entries
            )
            task_data["try"] = int(header["try"])
            details, _ = load_status(Client(8), task_data)
        except (CheckError, KeyError, ValueError, OSError):
            pass
        failures = []
        for number, entry in details.get("subtasks", {}).items():
            if not isinstance(entry.get("build"), dict):
                continue
            archs = [k for k, v in entry["build"].items() if v == "failed"]
            if archs:
                failures.append(dict(subtask=number, architectures=archs))
        result.update(
            page(
                failures,
                args.limit,
                args.offset,
                "failed",
                status_command(args, task),
            )
        )
        if details.get("failed_check"):
            result["check"] = details["failed_check"]
        if not failures and not details.get("failed_check"):
            result["details"] = "unavailable"
    return result


def status_command(args, task):
    return (
        "gearflow ml task status "
        if getattr(args, "machine", False)
        else "gearflow task status "
    ) + task


def sources(args):
    if args.file is not None:
        path = Path(args.file).expanduser().resolve()
        try:
            if not args.file or not path.is_file():
                raise ValueError
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError, RecursionError):
            raise Problem("invalid_manifest", "needs_input", next="--file") from None
        if not isinstance(manifest, dict) or set(manifest) - {
            "branch",
            "packages",
            "task",
        }:
            raise Problem("invalid_manifest", "needs_input", next="--file")
        base = path.parent
        paths = manifest.get("packages")
    else:
        manifest = {}
        base = Path.cwd()
        paths = args.directories
    branch = args.branch or manifest.get(
        "branch", os.environ.get("TARGET_BRANCH", "sisyphus")
    )
    if not isinstance(branch, str) or not re.fullmatch(
        "[a-zA-Z0-9][a-zA-Z0-9_.-]*", branch
    ):
        raise Problem("invalid_branch")
    if args.branch and branch != manifest.get("branch", branch):
        raise Problem("branch_mismatch")
    existing = manifest.get("task")
    if args.task_id and existing and str(existing) != args.task_id:
        raise Problem("task_mismatch")
    existing = (
        task_number(args.task_id if args.task_id is not None else existing)
        if args.task_id is not None or existing is not None
        else None
    )
    if not paths or not isinstance(paths, list):
        raise Problem("invalid_manifest", "needs_input", next="packages")
    packages = []
    for entry in paths:
        if isinstance(entry, dict):
            if set(entry) != {"dir"}:
                raise Problem("invalid_manifest", "needs_input", next="dir")
            entry = entry["dir"]
        if not isinstance(entry, str) or not entry:
            raise Problem("invalid_manifest", "needs_input", next="dir")
        root = repository(base / entry)
        data = metadata(root, check_rules=False)
        name = package_name(data["package"])
        head = git(root, "rev-parse", "HEAD")
        tag = data["tag"]
        oid = release_tag(root, tag, head)
        if not oid or git(root, "diff", "--cached", "--name-only", "--no-ext-diff"):
            raise Problem("unpublished", package=name)
        packages.append(
            dict(package=name, tag=tag, tag_id=oid, commit=head, root=str(root))
        )
    if len(set(p["package"] for p in packages)) != len(packages):
        raise Problem("duplicate_package")
    return branch, packages, existing


def verify_refs(branch, packages):
    for p in packages:
        root = Path(p["root"])
        refs = remote_refs(root, p["package"], branch, p["tag"])
        if (
            git(root, "rev-parse", "HEAD") != p["commit"]
            or release_tag(root, p["tag"], p["commit"]) != p["tag_id"]
        ):
            raise Problem("tag_mismatch", package=p["package"])
        if refs != (p["commit"], p["tag_id"], p["commit"]):
            raise Problem("remote_mismatch", package=p["package"])
        verify_signature(root, p["tag_id"])


def ordered(entries, packages):
    actual = []
    for number, entry in entries.items():
        if not any(k in entry for k in ("dir", "package", "srpm")):
            if set(entry).intersection(
                ("tag_name", "tag_id", "rebuild_from", "copy_repo", "delete")
            ):
                raise Problem("task_changed", subtask=number)
            continue
        name = entry.get("dir", "").rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        if (
            not name
            or any(k in entry for k in ("rebuild_from", "copy_repo", "delete"))
            or entry.get("pkgname", name) != name
        ):
            raise Problem("task_changed", subtask=number)
        actual.append((name, entry.get("tag_name"), entry.get("tag_id")))
    expected = [(p["package"], p["tag"], p["tag_id"]) for p in packages]
    if actual != expected[: len(actual)]:
        raise Problem("task_changed")
    return len(actual)


def task_operation(args, ui):
    if args.action == "status":
        return summary(*show(task_number(args.task)), args)
    branch, packages, existing = sources(args)
    mode = "test-only" if args.test_only else "commit" if args.commit else None
    if args.message is not None and (not args.message.strip() or "\0" in args.message):
        raise Problem("reason_required", "needs_input", next="--message")
    public = [dict(package=p["package"], tag=p["tag"]) for p in packages]
    if ui:
        print(
            f"ALT {branch} · {mode or 'plan'}" + (f" · #{existing}" if existing else "")
        )
        for index, p in enumerate(public, 1):
            print(f"{index}. {p['package']} {p['tag']}")
    if args.action == "plan":
        command = None
        if args.file:
            command = "gearflow ml task plan --file " + shlex.quote(args.file)
            if mode:
                command += " --" + mode
            if existing:
                command += " --task-id " + existing
            if args.branch:
                command += " --branch " + branch
        return dict(
            branch=branch,
            mode=mode,
            task=existing,
            **page(
                public,
                args.limit,
                args.offset,
                "packages",
                command,
            ),
        )
    if not mode:
        raise Problem("select_mode", "needs_input", next="--test-only or --commit")
    if ui and not args.yes:
        ui.confirm()
    # Ignore comment, path spelling and CLI surface for duplicate prevention.
    host = os.getenv("GYLE_HOST", "gyle")
    tags = [p["tag_id"] for p in packages]
    identity = [host, branch, None, tags]
    journal = state_dir() / ("task-" + digest(identity) + ".json")
    with lock(journal):
        state = read(journal)
        if (
            state
            and state.get("mode") != mode
            and (
                not existing
                or existing == state.get("task")
                or state.get("pending") == "new"
            )
        ):
            raise Problem("mode_changed", task=state.get("task"))
        state.update(mode=mode)
        task = existing or state.get("task")
        if not task and state.get("pending") == "new":
            raise Problem("new_unknown", "unknown", next="--task-id")
        if not task:
            verify_refs(branch, packages)
            state.update(pending="new")
            save(journal, state)
            reply = ssh("new", branch)
            check_access(reply, state, journal)
            task = reply.stdout.strip()
            if reply.returncode or not re.fullmatch("[1-9][0-9]*", task):
                raise Problem(
                    "new_unknown", "unknown", rc=reply.returncode, next="--task-id"
                )
            state.update(task=task, pending="")
            save(journal, state)
        elif state.get("pending") == "new":
            # The operator supplied the ID after a lost 'new' reply.
            header, entries = show(task)
            if header["repo"] != branch:
                raise Problem("branch_mismatch")
            ordered(entries, packages)
            state.update(task=task, pending="")
            save(journal, state)
        # A retry may spell the same task as an explicit ID, or use a
        # different manifest. All writes for that ID share a single lock.
        actions = state_dir() / ("girar-" + digest([host, task]) + ".json")
        try:
            with lock(actions):
                current = read(actions)
                if not current:
                    old = state_dir() / (
                        "task-" + digest([host, branch, task, tags]) + ".json"
                    )
                    current = (state if state.get("task") == task else {}) or read(old)
                if current.get("mode", mode) != mode:
                    raise Problem("mode_changed")
                if (
                    current.get("tags", tags) != tags
                    or current.get("branch", branch) != branch
                ):
                    raise Problem("task_changed")
                current.update(task=task, mode=mode, branch=branch, tags=tags)
                return submit(args, task, current, actions, branch, packages, mode)
        except Problem as exc:
            exc.result.update(task=task)
            raise


def check_access(reply, state, journal):
    # Only an explicit pre-session SSH rejection is safe to retry.
    if (
        reply
        and reply.returncode == 255
        and re.search(
            r"(?m)^(?:[\w.@-]+: )?Permission denied \(publickey(?:,[\w-]+)*\)\.\s*$",
            reply.stderr,
        )
    ):
        state.update(pending="")
        save(journal, state)
        raise Problem(
            "ssh_access", "needs_input", rc=255, next="check SSH key for GYLE_HOST"
        )


def submit(args, task, state, journal, branch, packages, mode):
    while True:
        header, entries = show(task)
        if header["repo"] != branch:
            raise Problem("branch_mismatch")
        count = ordered(entries, packages)
        pending = state.get("pending")
        if pending == "add":
            if count != state["count"] + 1:
                raise Problem("add_unknown", "unknown", next=status_command(args, task))
            state.update(pending="", count=count)
            save(journal, state)
        if count < state.get("count", 0):
            raise Problem("task_changed")
        if pending == "run" or state.get("started"):
            if count != len(packages):
                raise Problem("task_changed")
            if pending == "run":
                if header.get("test_only") != ("yes" if mode == "test-only" else "no"):
                    raise Problem(
                        "run_unknown", "unknown", next=status_command(args, task)
                    )
                if header["state"] not in (
                    "AWAITING",
                    "PENDING",
                    "BUILDING",
                    "COMMITTING",
                    "DONE",
                    "TESTED",
                    "FAILED",
                    "EPERM",
                ) or (
                    [header.get(k) for k in ("state", "try", "iter")] == state["before"]
                ):
                    raise Problem(
                        "run_unknown", "unknown", next=status_command(args, task)
                    )
                state.update(pending="", started=True)
                save(journal, state)
            return summary(header, entries, args)
        try:
            require_editable(header)
        except ValueError:
            raise Problem("task_locked", state=header["state"]) from None
        if count < len(packages):
            p = packages[count]
            verify_refs(branch, [p])
            state.update(pending="add", count=count)
            save(journal, state)
            # Even on transport failure, check live state before doing anything else.
            reply = ssh("add", task, "repo", "packages/" + p["package"], p["tag"])
            check_access(reply, state, journal)
            continue
        fresh, subtasks = show(task)
        if (
            header["state"] != fresh["state"]
            or fresh["repo"] != branch
            or fresh.get("locked") != "no"
            or subtasks != entries
        ):
            raise Problem("task_changed")
        verify_refs(branch, packages)
        state.update(
            pending="run",
            count=count,
            before=[header.get(k) for k in ("state", "try", "iter")],
        )
        save(journal, state)
        message = args.message
        flags = ["-m", "-"] if message is not None else []
        reply = ssh("run", "--" + mode, *flags, task, message=message)
        check_access(reply, state, journal)
        if (
            reply
            and reply.returncode not in (0, 255)
            and re.search(
                r"reason must be specified|reason is required",
                reply.stderr + reply.stdout,
                re.I,
            )
        ):
            state.update(pending="")
            save(journal, state)
            raise Problem("reason_required", "needs_input", next="--message")
