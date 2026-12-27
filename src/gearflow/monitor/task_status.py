import json
import re
import time

from .common import CheckError

API = "https://rdb.altlinux.org/api/task/progress/task_info/"
TASKS = "https://git.altlinux.org/tasks/"
STATES = ("BUILDING", "FAILED")
STAGES = {
    "task-build": "Task build",
    "task-check-acl": "ACL check",
    "task-check-build": "Build check",
    "task-check-girar": "Gears inheritance check",
    "task-check-noarch": "Noarch check",
    "task-check-lastchange": "SRPM inheritance check",
    "task-check-neighbour-version": "Neighbour version check",
    "task-check-install": "Install check",
    "task-repo-plan": "Duplicate provides check",
    "task-repo-elfsym": "ELF symbols check",
    "task-gen-next-repo": "Created next repo",
    "task-gen-hash": "Created hash files",
    "task-repo-unmets": "Dependencies check",
    "task-save-repo": "Preparing the repository",
}


def stage_label(stage):
    return STAGES.get(stage, stage)


EVENT = re.compile(r"^\d{4}-[A-Za-z]{3}-\d{2} \d{2}:\d{2}:\d{2} :: (.+)$")
TASK = re.compile(r"(?:test-only )?task #(\d+) for (\S+) (.+)")
ARCH_PREFIX = re.compile(r"^\[[\w.-]+(?: +[\w.-]+)*\] ")
CHECK = re.compile(
    rf"(?P<arch>{ARCH_PREFIX.pattern})?"
    r"(?:#?(?P<number>\d+)[^:]*: )?(?P<name>[\w+.-]+(?: [\w+.-]+)* check) "
    r"(?P<status>FAILED|OK|IGNORED|COND-OK)\b.*"
)
BUILD = re.compile(r"\[([\w.-]+)\] #(\d+) .+?: build (FAILED|OK|SKIPPED|start)\b.*")


def events(log, task=None, report=None):
    """Only timestamped Girar records from the last run count as evidence."""
    failures, builds, completed = {}, {}, set()
    for line in log.splitlines():
        event = EVENT.fullmatch(line)
        if not event:
            if report is not None:
                report.line(line)
            continue
        text = event[1]
        run = TASK.fullmatch(text)
        if run:
            if task and (run[1] != str(task["id"]) or run[2] != task["repo"]):
                raise CheckError("event log does not match task")
            if run[3].startswith(("started by ", "resumed by ")) or run[3] in (
                "TESTED",
                "EPERM",
                "DONE",
            ):
                failures.clear()
                builds.clear()
                completed.clear()
                if report is not None:
                    report.reset()
            continue
        build = BUILD.fullmatch(text)
        if build:
            arch, number, outcome = build.groups()
            builds[number, arch] = outcome
            if report is not None:
                report.build(number, arch, outcome, text)
            continue
        check = CHECK.fullmatch(text)
        if not check:
            continue
        arch = (check["arch"] or "").strip()
        name = check["name"]
        label = "ACL check" if name == "acl check" else name[0].upper() + name[1:]
        if not arch and ":" not in text:
            completed.add(label)
        key = (arch, label)
        # A package-level success cannot clear a different package's failure.
        if check["status"] == "FAILED":
            failures.pop(key, None)
            failures[key] = (arch + " " + name) if arch else label
            if report is not None:
                report.check(failures[key], check["number"], arch.strip("[]"), text)
        elif ":" not in text:
            failures.pop(key, None)
            if report is not None:
                report.passed((arch + " " + name) if arch else label)
    return list(failures.values()), builds, completed


def failed_check(log):
    failures, _, _ = events(log)
    return failures[-1] if failures else None


def valid_arch(name):
    return isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)


def build_architectures(subtasks):
    return {
        name
        for subtask in subtasks
        if isinstance(subtask, dict) and isinstance(subtask.get("build"), dict)
        for name in subtask["build"]
        if valid_arch(name)
    }


def current_subtasks(task, progress):
    entries = progress.get("subtasks")
    if not isinstance(entries, list):
        raise CheckError("invalid ALTRepo progress subtasks")
    builds = {}
    original = task.get("subtasks") or {}
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or type(entry.get("subtask_id")) is not int
            or entry["subtask_id"] < 1
        ):
            raise CheckError("invalid ALTRepo progress subtask")
        number = str(entry["subtask_id"])
        if number in builds or not isinstance(entry.get("archs"), list):
            raise CheckError("invalid ALTRepo progress architectures")
        build = {}
        previous = original.get(number) or {}
        previous = previous.get("build") if isinstance(previous, dict) else None
        previous = previous if isinstance(previous, dict) else {}
        for item in entry["archs"]:
            if (
                not isinstance(item, dict)
                or not valid_arch(item.get("arch"))
                or item["arch"] in build
                or not isinstance(item.get("stage_status"), str)
            ):
                raise CheckError("invalid ALTRepo progress architecture")
            status = item["stage_status"]
            if status == "processed":
                status = previous.get(item["arch"])
                if status not in ("built", "cached"):
                    status = "built"
            elif status == "started":
                status = "building"
            build[item["arch"]] = status
        builds[number] = build
    return {
        number: dict(subtask, build=builds.get(str(number), {}))
        if isinstance(subtask, dict)
        and any(subtask.get(key) for key in ("type", "pkgname", "dir", "srpm"))
        else subtask
        for number, subtask in original.items()
    }


def read_progress(client, task, url):
    try:
        progress = json.loads(client.request(url))
    except ValueError:
        raise CheckError("invalid JSON from ALTRepo task progress") from None
    if not isinstance(progress, dict):
        raise CheckError("invalid ALTRepo task progress object")
    if (
        type(progress.get("task_id")) is not int
        or progress["task_id"] != task["id"]
        or progress.get("task_owner") != task["owner"]
        or progress.get("task_repo") != task["repo"]
    ):
        raise CheckError("task progress does not match Taskoteka data")
    if not isinstance(progress.get("task_stage"), str) or not isinstance(
        progress.get("task_state"), str
    ):
        raise CheckError("invalid task progress stage/state")
    if progress["task_state"] != task["state"] or any(
        type(task.get(key)) is not int
        or type(progress.get("task_" + key)) is not int
        or task[key] != progress["task_" + key]
        for key in ("try", "iter")
    ):
        return None
    return progress


def apply_events(result, log, report=None):
    if log.lstrip().startswith("<"):
        raise CheckError("expected Girar events, received HTML")
    failures, builds, completed = events(log, result, report)
    if report is not None:
        result["_issues"] = report.items(failures)
    if failures:
        result["failed_check"] = failures[-1]
        # A more recent, specific log verdict supersedes stale progress.
        check = ARCH_PREFIX.sub("", failures[-1])
        result["stage"] = check[0].upper() + check[1:]
        if len(failures) > 1:
            result["failed_checks"] = failures
    elif "FAILED" in builds.values():
        result["stage"] = STAGES["task-build"]
    elif result["stage"] in completed:
        result["stage"] = None

    # Recover missing build results, without counting cancelled or unstarted
    # subtasks as failures. Taskoteka may repeat an earlier attempt's failures.
    subtasks = result.get("subtasks") or {}
    for (number, arch), outcome in builds.items():
        subtask = subtasks.get(number)
        if (
            not isinstance(subtask, dict)
            or "build" not in subtask
            or outcome not in ("FAILED", "OK")
        ):
            continue
        build = subtask.get("build") or {}
        if outcome == "OK" and build.get(arch) == "cached":
            continue
        subtask["build"] = {**build, arch: "failed" if outcome == "FAILED" else "built"}


def apply_progress(task, progress):
    result = dict(task, stage=None, failed_check=None)
    result["subtasks"] = current_subtasks(task, progress)
    if task["state"] in STATES:
        result["stage"] = stage_label(progress["task_stage"]) or None
    names = build_architectures((task.get("subtasks") or {}).values())
    names.update(
        item["arch"] for entry in progress["subtasks"] for item in entry["archs"]
    )
    if names - build_architectures(result["subtasks"].values()):
        # Preserve architecture names, never the previous attempt's outcomes.
        result["architectures"] = sorted(names)
    if task["state"] in STATES and any(
        isinstance(subtask.get("build"), dict)
        and task["state"].lower() in subtask["build"].values()
        for subtask in result["subtasks"].values()
        if isinstance(subtask, dict)
    ):
        result["stage"] = STAGES["task-build"]
    return result


def from_progress(progress, identifier):
    """Provide only fields available from the single-task ALTRepo endpoint."""
    if (
        not isinstance(progress, dict)
        or type(progress.get("task_id")) is not int
        or progress["task_id"] != identifier
        or not isinstance(progress.get("subtasks"), list)
        or not isinstance(progress.get("task_stage"), str)
        or any(
            not isinstance(progress.get("task_" + key), str)
            for key in ("owner", "repo", "state")
        )
    ):
        raise CheckError("invalid or mismatched ALTRepo task progress")
    task = {
        key: progress["task_" + key]
        for key in ("id", "owner", "repo", "state", "try", "iter")
        if "task_" + key in progress
    }
    task["test_only"] = progress.get("task_testonly") == 1
    task["subtasks"] = {}
    for entry in progress["subtasks"]:
        if not isinstance(entry, dict):
            raise CheckError("invalid ALTRepo progress subtask")
        kind = entry.get("subtask_type")
        if not kind or entry.get("type") == "delete":
            continue
        if entry.get("subtask_dir"):
            kind = "repo"
        elif entry.get("subtask_srpm"):
            kind = "srpm"
        subtask = {"type": kind}
        for key in ("dir", "tag_name", "srpm"):
            if value := entry.get("subtask_" + key):
                subtask[key] = value
        name = (
            entry.get("subtask_package")
            or entry.get("subtask_srpm_name")
            or entry.get("src_pkg_name")
        )
        if name:
            subtask["pkgname"] = name
        task["subtasks"][str(entry.get("subtask_id"))] = subtask
    return apply_progress(task, progress)


def load_status(client, task, progress_url=None, logs_base=TASKS, include_errors=False):
    result = dict(task, stage=None, failed_check=None)
    if task["state"] not in STATES:
        return result, None
    client.deadline = time.monotonic() + client.timeout
    warning = None
    try:
        progress = read_progress(client, task, progress_url or API + str(task["id"]))
    except CheckError as exc:
        if not include_errors or task["state"] != "FAILED":
            raise
        progress = None
        warning = str(exc)
    if progress is None:
        if not include_errors or task["state"] != "FAILED":
            return result, None
        # Try only the exact attempt named by Taskoteka. Never combine a
        # different progress record or historical build flags with its log.
        warning = warning or "no matching ALTRepo attempt"
        progress = dict(subtasks=[], task_stage="")
    try:
        result = apply_progress(task, progress)
    except CheckError as exc:
        # A partial architecture record must not hide an independently
        # verified stage or cause old subtask failures to appear current.
        warning = str(exc)
        result = apply_progress(task, dict(progress, subtasks=[]))
    if task["state"] == "BUILDING":
        return result, warning
    attempt, iteration = task.get("try"), task.get("iter")
    if any(type(n) is not int or n < 1 for n in (attempt, iteration)):
        return result, warning
    url = logs_base + f"{task['id']}/logs/events.{attempt}.{iteration}.log"
    report = None
    if include_errors:
        from .task_reports import EventReport

        report = EventReport()
    try:
        apply_events(result, client.request(url), report)
    except CheckError as exc:
        error = "check log unavailable: " + str(exc)
        warning = f"{warning}. {error}" if warning else error
    return result, warning
