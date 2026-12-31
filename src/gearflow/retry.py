"""Short ML replies. Never used for build decisions or saved records."""

import re
from pathlib import Path

from .diagnostics import tail
from .operations import Problem


def surefire(path):
    """Read a bounded suffix of a closed log. Distinguish the final test summary."""
    try:
        lines = tail(Path(path), lines=600)
    except (OSError, Problem):
        return {}
    goal = next(
        (
            i
            for i in reversed(range(len(lines)))
            if lines[i].startswith("[ERROR] Failed to execute goal ")
        ),
        None,
    )
    if (
        goal is None
        or ":maven-surefire-plugin:" not in lines[goal]
        or "There are test failures" not in lines[goal]
    ):
        return {}
    sites = {}
    total = None
    for line in lines[:goal]:
        if line in ("[ERROR] Failures:", "[ERROR] Errors:"):
            if total:
                sites.clear()
            total = None
        if match := re.fullmatch(
            r"\[ERROR\] Tests run: (\d{1,9}), Failures: (\d{1,9}), Errors: (\d{1,9}), Skipped: (\d{1,9})",
            line,
        ):
            total = list(map(int, match.groups()))
        elif match := re.match(r"\[ERROR\]\s{2,}([\w.$]+:[0-9]{1,9})(?:\s|$)", line):
            site = match[1]
            sites[site] = sites.get(site, 0) + 1
    if not total or not (total[1] or total[2]):
        return {}
    result = dict(zip(("run", "failures", "errors", "skipped"), total))
    grouped = {}
    shown = 0
    for site, count in sites.items():
        klass, _, method = site.rpartition(".")
        if not klass or len(site) > 120 or shown >= 12:
            continue
        grouped.setdefault(klass, {})[method] = count
        shown += 1
    result["sites"] = grouped
    if len(sites) > shown:
        result["remaining_sites"] = len(sites) - shown
    return result


def brief_reply(op, answer, log=None):
    """Only collapse known, exact formats. Leave unknown evidence untouched."""
    data = dict(answer)
    if op == "status":
        if (
            data.get("status", "ok") == "ok"
            and data.get("changes")
            and not any(
                data.get(key)
                for key in (
                    "worktree",
                    "untracked",
                    "merge",
                    "warning",
                    "publish_blocker",
                )
            )
            and data.get("count") == data.get("index")
            and all(item.get("source") == "staged" for item in data["changes"])
        ):
            for key in ("changes", "count", "remaining", "next"):
                data.pop(key, None)
        return data
    if data.get("status") != "error":
        return data
    code = data.get("code")
    evidence = data.get("evidence")
    if (
        code == "build_failed"
        and log
        and data.get("phase") == "build"
        and not data.get("maven_errors")
    ):
        if report := surefire(log):
            data["surefire"] = report
    if (
        not isinstance(evidence, list)
        or not evidence
        or not all(isinstance(s, str) for s in evidence)
    ):
        return data
    line = evidence[0]
    if code == "maven_dependency" and len(evidence) == 2:
        prefix = f"[ERROR] Failed to execute goal on project {data.get('module')}: Could not resolve dependencies for project "
        dep = f"[ERROR] dependency: {data.get('dependency')} ({data.get('scope')})"
        if (
            line.startswith(prefix)
            and re.fullmatch(r"[\w.+:-]+", line[len(prefix) :])
            and evidence[1] == dep
        ):
            data["project"] = line[len(prefix) :]
            del data["evidence"]
    elif code == "java_compile" and data.get("path"):
        prefix = f"{data['path']}:[{data.get('line')},{data.get('column')}] "
        if line.startswith(prefix) and len(line) > len(prefix):
            data["evidence"] = [line[len(prefix) :], *evidence[1:]]
    elif code == "build_failed" and len(evidence) == 1 and data.get("maven_errors"):
        match = re.fullmatch(r"\[ERROR\]\s+mvn <args> -rf :([\w.+-]+)", line)
        if match and not data.get("module"):
            data["module"] = match[1]
            del data["evidence"]
    elif code == "plugin_resolution" and len(evidence) == 1:
        match = re.fullmatch(
            r"\[ERROR\] (?:UndeclaredThrowableException: InvocationTargetException: )?Plugin ([\w.+:-]+) or one of its dependencies could not be resolved:?",
            line,
        )
        if match:
            data["plugin_or_dependency"] = match[1]
            del data["evidence"]
    return data


def delta_reply(current, previous):
    """Project complete comparable failures without mutating either build record."""
    old = previous["result"]
    if any(
        r.get("status") not in ("error", "blocked")
        or r.get("remaining")
        or not r.get("evidence")
        or r.get("maven_remaining")
        or r.get("cause_unknown")
        for r in (old, current)
    ):
        return current
    base = previous["run"]
    # A generic wrapper can hide distinct test failures. Keep its evidence.
    if current.get("code") == "build_failed":
        return current
    if current.get("same_as") == base and all(
        current.get(k) == old.get(k)
        for k in current.keys() | old.keys()
        if k not in ("same_as", "evidence", "files")
    ):
        return {
            k: current[k]
            for k in ("status", "code", "phase", "rc", "same_as")
            if k in current
        }

    if current.get("code") != old.get("code") or current.get("phase") != old.get(
        "phase"
    ):
        return dict(current, previous=base)
    if current.get("code") == "unpackaged":
        before, after = old.get("files", []), current.get("files", [])
        omit = {"files", "count", "evidence"}
    elif (
        current.get("code") == "maven_dependency"
        and all(
            isinstance(r.get("dependency"), str)
            and isinstance(r.get("scope"), str)
            and isinstance(r["evidence"], list)
            and len(r["evidence"]) == 2
            and isinstance(r.get("maven_errors", []), list)
            for r in (old, current)
        )
        and old["evidence"][0] == current["evidence"][0]
    ):

        def artifacts(r):
            return [r["dependency"] + " (" + r["scope"] + ")"] + r.get(
                "maven_errors", []
            )

        before, after = artifacts(old), artifacts(current)
        omit = {"dependency", "scope", "maven_errors", "evidence"}
    else:
        return dict(current, previous=base)
    if (
        all(
            isinstance(items, list) and all(isinstance(v, str) for v in items)
            for items in (before, after)
        )
        and set(before) & set(after)
        and set(before) != set(after)
    ):
        reply = {k: v for k, v in current.items() if k not in omit}
        reply.update(
            previous=base,
            added=[x for x in after if x not in before],
            removed=[x for x in before if x not in after],
        )
        return reply
    return dict(current, previous=base)
