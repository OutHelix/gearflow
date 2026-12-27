"""Read-only Girar failure reports and compact task queries."""

import re
import shlex
from collections import defaultdict, deque

from ..diagnostics import analyze_lines, brief
from ..operations import Problem, clean, page
from . import task_status, tasks
from .common import CheckError


class EventReport:
    """Collect short excerpts alongside the normal attempt-aware event parser."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.builds = {}
        self.checks = defaultdict(dict)
        self.output = defaultdict(lambda: deque(maxlen=32))
        self.noarch = {}
        self.pair = []
        self.dependencies = {}
        self.unmet = None
        self.install = {}
        self.install_arch = None

    def line(self, line):
        text = clean(line[:4096]).strip()
        match = re.match(r"\[([\w.-]{1,32})\]\s+(.+)", text)
        if match:
            arch = match[1]
            if arch in self.output or len(self.output) < 32:
                self.output[arch].append(match[2])
            return
        if match := re.match(r"([\w.-]+): \S+ (?:pre)?install failed:", text):
            self.install_arch = match[1]
            self.install[self.install_arch] = []
        elif self.install_arch and re.search(
            r"^error:|verification failed|scriptlet failed", text, re.I
        ):
            detail = self.install[self.install_arch]
            if len(detail) < 2:
                detail.append(brief(text))
        elif match := re.match(
            r"(---|\+\+\+) .+\.noarch\.rpm\.([\w.-]+)(?:\s|$)", text
        ):
            if match[1] == "---":
                self.pair = []
            self.pair.append(match[2])
        elif match := re.match(
            r"error \(#(\d+)\): non-identical noarch packages", text
        ):
            item = self.noarch.setdefault(
                match[1],
                dict(subtask=match[1], architectures=[], evidence=[brief(text)]),
            )
            item["architectures"] = sorted(set(item["architectures"] + self.pair))
            self.pair = []
        elif match := re.match(r"([\w.-]+): NEW unmet dependencies detected:", text):
            self.unmet = match[1]
            self.dependencies[self.unmet] = [brief(text)]
        elif self.unmet and text and "#" in text:
            self.dependencies[self.unmet].append(brief(text))
            self.unmet = None

    def build(self, number, arch, outcome, text):
        lines = list(self.output.pop(arch, ()))
        self.builds.pop((number, arch), None)
        if outcome != "FAILED":
            return
        reason = analyze_lines(lines)
        if reason.get("status") in ("error", "blocked") and reason.get("evidence"):
            code = reason["code"]
            evidence = reason["evidence"]
        else:
            code = "build_failed"
            evidence = [
                brief(line)
                for line in lines
                if not re.match(
                    r"^\[ERROR\]\s*(?:$|Re-run Maven|For more information|"
                    r"\[Help \d+\]|After correcting|mvn )",
                    line,
                )
                and re.search(
                    r"\[ERROR\]|^E: |^error:|fatal error:|undefined reference|^FAILED ",
                    line,
                )
            ][:2] or [brief(text)]
        self.builds[number, arch] = dict(
            subtask=number, arch=arch, code=code, evidence=evidence
        )

    def check(self, label, number, arch, text):
        if label == "Noarch check" and self.noarch:
            for n, data in self.noarch.items():
                self.checks[label][n] = dict(check=label, **data)
        elif label == "Dependencies check" and self.dependencies:
            for name, evidence in self.dependencies.items():
                self.checks[label][name] = dict(
                    check=label, arch=name, evidence=evidence
                )
        elif number or not self.checks[label]:
            evidence = (
                self.install.pop(arch, []) if label.endswith("install check") else []
            )
            if arch == self.install_arch:
                self.install_arch = None
            self.checks[label][number] = dict(
                subtask=number,
                arch=arch,
                check=label,
                evidence=evidence or [brief(text)],
            )

    def passed(self, label):
        self.checks.pop(label, None)
        if label == "Noarch check":
            self.noarch.clear()
            self.pair = []
        if label == "Dependencies check":
            self.dependencies.clear()
            self.unmet = None

    def items(self, failures):
        items = list(self.builds.values())
        for label in failures:
            items.extend(self.checks[label].values())
        return items


def failure_items(task):
    """Distinguish failed builds from checks on successfully built packages."""
    if task["state"] != "FAILED":
        return []
    items = list(task.get("_issues", []))
    seen = {(i["subtask"], i["arch"]) for i in items if i.get("code")}
    checks = task.get("failed_checks") or [task.get("failed_check")]
    for check in checks:
        if check and not any(i.get("check") == check for i in items):
            items.append(dict(check=check))
    entries = tasks.package_rows(task)
    names = {n: name for n, name, _ in entries}
    # Without a verified stage the summary can contain older build failures.
    if task.get("stage") == task_status.STAGES["task-build"]:
        for n, _, entry in entries:
            build = entry.get("build")
            if not isinstance(build, dict):
                continue
            for arch, status in sorted(build.items()):
                if (
                    status == "failed"
                    and task_status.valid_arch(arch)
                    and (n, arch) not in seen
                ):
                    items.append(dict(subtask=n, arch=arch, code="build_failed"))
    grouped = {}
    for item in items:
        item = item.copy()
        number = item.get("subtask")
        if number in names:
            item["package"] = brief(names[number])
        arch = item.pop("arch", None)
        if item.get("check"):
            item["check"] = task_status.ARCH_PREFIX.sub("", item["check"])
        key = (
            number,
            item.get("check"),
            item.get("code"),
            tuple(item.get("evidence", ())),
        )
        result = grouped.setdefault(key, item)
        if arch:
            result.setdefault("architectures", []).extend(arch.split())
    return list(grouped.values())


def task_list(args, parser):
    tasks.validate_filters(args, parser)
    rows = tasks.matching_tasks(args)
    command = ["gearflow", "ml", "task", "list", "-m", args.maintainer]
    if args.branch != "ALL":
        command.extend(["-b", args.branch])
    if args.state:
        command.extend(["-s", ",".join(args.state)])
    for pattern in args.package:
        command.append("--package=" + pattern)
    if args.timeout != 15:
        command.extend(["--timeout", str(args.timeout)])
    result = page(rows, args.limit, args.offset, "tasks", shlex.join(command))
    output = []
    for row in result["tasks"]:
        entry = dict(task=str(row["id"]), branch=row["repo"], state=row["state"])
        packages = tasks.package_rows(row)
        if packages:
            entry["package"] = brief(packages[0][1])
            if len(packages) > 1:
                entry["more"] = len(packages) - 1
        if row.get("test_only") is True:
            entry["test_only"] = True
        output.append(entry)
    result["tasks"] = output
    return result


def task_errors(args):
    rows, _, warnings = tasks.snapshot(args)
    row = rows[0]
    task = str(row["id"])
    facts = dict(task=task, state=row["state"], branch=row["repo"])
    if row["state"] not in tasks.FINISHED:
        raise Problem(
            "task_active", "blocked", **facts, next="gearflow ml task status " + task
        )
    issues = failure_items(row)
    if not issues and row["state"] not in ("TESTED", "DONE"):
        raise Problem(
            "diagnostics_unavailable",
            "unknown",
            **facts,
            stage=row.get("stage"),
            evidence=brief(warnings[0])
            if warnings
            else "No confirmed failure in this attempt",
        )
    if warnings:
        facts["warning"] = brief(warnings[0])
    if row.get("_issues"):
        facts["source"] = f"events.{row['try']}.{row['iter']}.log"
    cmd = "gearflow ml task errors " + task
    if args.timeout != 15:
        cmd += f" --timeout {args.timeout}"
    return dict(**facts, **page(issues, args.limit, args.offset, "errors", cmd))


def read_report(args, parser):
    try:
        if args.action == "list":
            return task_list(args, parser)
        return task_errors(args)
    except CheckError as exc:
        raise Problem(
            "task_api_unavailable", "unknown", evidence=brief(clean(str(exc)))
        ) from None
