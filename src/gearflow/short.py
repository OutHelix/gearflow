"""Argparse and rendering for the two front ends of the short workflow."""

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__, attempts
from .diagnostics import MAX_BYTES, analyze, brief, diagnose, focus, follow, phase, tail
from .operations import EXITS, Problem, clean, git, page, repository
from .snapshot import changes, private_index

CODES = {
    "task list": "arguments task_api_unavailable",
    "task errors": "arguments task_api_unavailable diagnostics_unavailable task_active",
    "spec": "section_not_found field_not_found missing_file ambiguous_spec unsafe_snapshot not_repository",
    "runs": "invalid_record not_repository invalid_package",
    "diff": "run_not_found wrong_repository snapshot_unavailable invalid_path not_repository",
    "explain": "run_not_found invalid_record log_not_found",
    "build": "invalid_target missing_profile invalid_profile missing_sources merge_conflict merge_pending profile_mismatch checkpoint_pending checkpoint_changed invalid_checkpoint unstaged_changes unchanged_index incompatible_chroot unknown_workdir missing_tool busy unsafe_path unsafe_snapshot missing_stored_tags unsupported_spec missing_file ambiguous_spec stale_snapshot missing_head not_repository git_failed",
    "diagnose": "run_not_found invalid_record log_not_found unpackaged plugin_resolution maven_dependency java_compile baseline_missing javadoc build_requires file_not_found file_conflict environment check_failed sisyphus_check build_failed interrupted unknown",
}


class MachineParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs, add_help=False, allow_abbrev=False)

    def error(self, message):
        # argparse interpolates the rejected argument, which may be sensitive.
        if message.startswith("unrecognized arguments:"):
            message = "unrecognized arguments"
        elif ": invalid " in message:
            message = message.split(": invalid ", 1)[0] + ": invalid value"
        raise Problem(
            "arguments",
            "needs_input",
            evidence=clean(message.split(" (choose from")[0])[:160],
        )


def paging(parser):
    parser.add_argument("--limit", type=int, default=8, help="page size (1–100)")
    parser.add_argument("--offset", type=int, default=0, help="skip N entries")


def task_commands(actions, machine=False):
    if machine:
        from .monitor.common import list_filters, positive

        listing = actions.add_parser("list", help="list a maintainer's tasks")
        list_filters(listing, machine=True)
        listing.add_argument("--failed", action="store_true")
        listing.set_defaults(since="", sort="time", reverse=False)
        errors = actions.add_parser("errors", help="read failures in one attempt")
        errors.add_argument("task_id", type=positive, metavar="ID")
        errors.set_defaults(task_action="show", maintainer=None, failed=True)
        for action in (listing, errors):
            action.add_argument("--timeout", type=positive, default=15)
            paging(action)
    status = actions.add_parser("status", help="read live Girar state")
    status.add_argument("task", metavar="ID")
    paging(status)
    for action in ("plan", "submit"):
        p = actions.add_parser(
            action,
            help="review ordered sources"
            if action == "plan"
            else "submit one ordered Girar task",
        )
        if machine:
            p.add_argument("--file", required=True)
        else:
            p.add_argument("directories", nargs="+", metavar="DIR")
            p.set_defaults(file=None)
            if action == "submit":
                p.add_argument(
                    "--yes",
                    action="store_true",
                    help="confirm the displayed plan in scripts",
                )
        p.add_argument("--branch")
        p.add_argument("--task-id")
        p.add_argument("--message", help="pass this reason through stdin verbatim")
        modes = p.add_mutually_exclusive_group(required=action == "submit")
        modes.add_argument("--test-only", action="store_true")
        modes.add_argument("--commit", action="store_true")
        paging(p)


def register(commands, machine=False):
    parsers = {}

    def add(name, help_text):
        parsers[name] = commands.add_parser(name, help=help_text, description=help_text)
        return parsers[name]

    if machine:
        about = add("info", "protocol and operations")
        about.add_argument("operation", nargs="?")
        about.add_argument("topic", nargs="?")
        for op, description in (
            ("spec", "read one spec section"),
            ("diff", "compare with a build snapshot"),
        ):
            p = add(op, description)
            p.add_argument("directory", nargs="?", default=".", metavar="DIR")
            paging(p)
        view = parsers["spec"].add_mutually_exclusive_group(required=True)
        view.add_argument("--section")
        view.add_argument("--list-sections", action="store_true")
        view.add_argument("--field")
        parsers["spec"].add_argument("--subpackage")
        parsers["spec"].add_argument("--worktree", action="store_true")
        parsers["diff"].add_argument("--run", default="last")
        parsers["diff"].add_argument("--path")
        parsers["diff"].add_argument("--staged", action="store_true")
        task_commands(
            add("task", "plan, submit or inspect a task").add_subparsers(
                dest="action", required=True
            ),
            True,
        )
        command = add("update", "prepare an explicit local tag, stopping before build")
        command.add_argument("directory", nargs="?", default=".")
        command.add_argument("--version", "--to-version", dest="to_version")
        command.add_argument("--tag")
        command.add_argument("--upstream", action="store_true")
        command.add_argument("--plan", action="store_true")
        command.add_argument("--resume", action="store_true")
        paging(command)
    else:
        add("ml", "one JSON response per operation (try ml info)")
        add("completion", "print offline completion").add_argument(
            "shell", choices=["fish", "bash"]
        )
    for name, label in (
        ("status", "inspect staged package, profile and latest attempt"),
        ("build", "build the index or HEAD in hasher with a new external log"),
        ("publish", "commit, sign and push a reviewed package to Gitery"),
    ):
        p = add(name, label)
        p.add_argument("directory", nargs="?", default=".", metavar="DIR")
        if not machine:
            p.add_argument(
                "--version", action="version", version=f"%(prog)s {__version__}"
            )
    if machine:
        check = add("preflight", "check the staged build without starting hasher")
        check.add_argument("directory", nargs="?", default=".", metavar="DIR")
        check.add_argument("--target", metavar="BRANCH")
        check.add_argument(
            "--mode", choices=["auto", "hsh", "hsh-rebuild"], default="auto"
        )
        check.set_defaults(guard_unstaged=True)
    paging(parsers["status"])
    p = parsers["build"]
    p.add_argument(
        "--target",
        metavar="BRANCH",
        help="build with ~/.hasher/apt.conf.BRANCH, e.g. --target p11 (keeps the Git branch and spec)",
    )
    p.add_argument("--mode", choices=["auto", "hsh", "hsh-rebuild"], default="auto")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--staged", action="store_true", help="build only the index")
    if machine:
        p.add_argument("--log-path", action="store_true")
        p.add_argument(
            "--delta",
            action="store_true",
            help="compare with the last compatible failure",
        )
        p.add_argument(
            "--guard-unstaged",
            action="store_true",
            help="stop before repeating the same index with tracked edits",
        )
    else:
        group.add_argument(
            "--tracked",
            action="store_true",
            help="include tracked changes in a temporary index",
        )
        p.add_argument("--rebuild", action="store_true", help="request hsh-rebuild")
        p.add_argument("--tee", action="store_true", help="also show builder output")
        p.add_argument(
            "--log",
            metavar="FILE",
            help="legacy build: stage changes and overwrite FILE",
        )
    p = parsers["publish"]
    p.add_argument("--gitery-only", required=True, action="store_true")
    p.add_argument(
        "--run", required=machine, help="publish this exact successful build"
    )
    if not machine:
        p.add_argument("--replace", nargs=2, metavar=("BRANCH_OID", "TAG_OID"))
        p.add_argument("--yes", action="store_true")
    p = add("diagnose", "inspect an existing log without starting a build")
    p.add_argument("--log", metavar="FILE")
    p.add_argument("run", nargs="?", metavar="RUN|last")
    runs = add("runs", "list attempts for this package")
    runs.add_argument("--package", help="source package across repositories")
    paging(runs)
    if not machine:
        log = add("log", "show a log tail (default: latest)")
        log.add_argument("run", nargs="?")
        log.add_argument(
            "-f",
            "--follow",
            action="store_true",
            help="follow this build until it ends, Ctrl+C detaches",
        )
    paging(p)
    p = add("explain", "show evidence and the full log path")
    p.add_argument("run", metavar="RUN|last")
    p.add_argument("--source", choices=["lines", "files", "skipped"])
    paging(p)
    for name in ("runs", "diagnose", "explain"):
        parsers[name].add_argument(
            "--target", metavar="BRANCH", help="filter saved attempts by ALT branch"
        )
    if machine:
        for name in ("status", "build", "diagnose"):
            parsers[name].add_argument("--brief", action="store_true")
    return parsers


def compact(data):
    if isinstance(data, dict):
        return {
            k: item
            for k, v in data.items()
            if (item := compact(v)) not in (None, [], {}, "")
        }
    if isinstance(data, list):
        return [item for v in data if (item := compact(v)) not in (None, [], {}, "")]
    if isinstance(data, str):
        return clean(data)
    return data


def info(parsers, op, topic=None):
    if not op:
        return dict(version=__version__, operations=list(parsers), exits=EXITS)
    if op not in parsers:
        raise Problem("arguments", "needs_input", next="gearflow ml info")
    parser = parsers[op]
    if topic:
        options = next(
            (
                a.choices
                for a in parser._actions
                if isinstance(a, argparse._SubParsersAction)
            ),
            {},
        )
        if topic not in options:
            raise Problem("arguments", "needs_input", next="gearflow ml info " + op)
        parser = options[topic]
        op += " " + topic
    params = []
    for action in parser._actions:
        value = (
            action.option_strings[0]
            if action.option_strings
            else action.metavar or action.dest
        )
        if action.choices:
            value += " " + "|".join(action.choices)
        params.append(value)
    codes = CODES.get("build" if op == "preflight" else op, "")
    if op == "build":
        codes += " launch_failed invalid_record io_error timeout " + CODES["diagnose"]
    return dict(operation=op, params=params, codes=codes.split())


def run_list(args, ui):
    command = "gearflow runs" if ui else "gearflow ml runs"
    if args.package is None:
        items = attempts.package_history(repository("."), args.target)
    else:
        from .girar import package_name

        try:
            name = package_name(args.package)
        except ValueError:
            raise Problem("invalid_package", "needs_input", next="--package") from None
        items = attempts.history(dict(package=name), args.target)
        command += " --package " + name
    if args.target:
        command += " --target " + shlex.quote(args.target)
    entries = []
    for item in items:
        result = item["result"]
        row = dict(
            target=item["snapshot"].get("target"),
            run=item["run"],
            builder=item["builder"],
            duration=item.get("duration"),
            status=result["status"],
            code=result.get("code"),
        )
        if ui:
            row.update(evr=item["snapshot"]["evr"], rc=result.get("rc"))
        entries.append(row)
    return page(entries, args.limit, args.offset, "runs", command)


def details(args, ui):
    if args.command == "runs":
        return run_list(args, ui)
    target = getattr(args, "target", None)
    run = getattr(args, "run", None)
    if run == "":
        raise Problem("arguments", "needs_input", next="RUN|last")
    if not run or run == "last":
        root = repository(".")
        items = attempts.package_history(root, target)
        item = next(items, None)
        if not item:
            raise Problem("run_not_found")
    else:
        item = attempts.record(run)
        if target is not None and item["snapshot"].get("target") != target:
            raise Problem("run_not_found", target=target)
    log = Path(item["log"])
    if args.command == "log":
        if args.follow:
            for line in follow(log):
                print(line, flush=True)
            return dict(log=str(log))
        return dict(log=str(log), lines=tail(log))
    saved = item["result"]
    result = dict(saved)
    # Upgrade archived diagnostics without changing the publication record.
    if (
        "diagnostic_offset" not in item
        and saved.get("rc") is not None
        and saved.get("status") in ("error", "unknown")
        and log.is_file()
    ):
        updated = analyze(log, saved["rc"], limit=120, metadata=item)
        if updated["status"] in ("error", "blocked"):
            result = updated
    # Version 0.1.4 saved a null offset even for unresolved Maven failures.
    # Enrich those records from the bounded tail, without rescanning the file.
    elif (
        item.get("diagnostic_offset") is None
        and saved.get("cause_unknown")
        and saved.get("phase") == "build"
        and not saved.get("maven_errors")
        and log.is_file()
    ):
        from .diagnostics import maven_details

        result.update(maven_details(tail(log), saved.get("evidence") or []))
    if "same_as" in saved:
        from .diagnostics import same_failure

        if same_failure(result, saved):
            result["same_as"] = saved["same_as"]
        else:
            result.pop("same_as", None)
    result.update(
        run=item["run"],
        package=item["snapshot"]["package"],
        target=item["snapshot"].get("target"),
        builder=item["builder"],
        builder_reason=item.get("builder_reason"),
    )
    if args.command == "explain" or ui or getattr(args, "brief", False):
        result["log"] = str(log)
    if args.command == "explain" or result.get("files"):
        source = getattr(args, "source", None) or (
            "files" if result.get("files") else "lines"
        )
        files = result.pop("files", [])
        offset = args.offset
        if source == "files":
            values = files
        elif source == "skipped":
            values = item["skipped"]
        else:
            lines = tail(log)
            if not args.source and not offset:
                if (
                    item.get("diagnostic_offset") is not None
                    and result.get("evidence")
                    and not any(result["evidence"][0] in s for s in lines)
                ):
                    with log.open("rb") as stream:
                        stream.seek(item["diagnostic_offset"])
                        lines = (
                            stream.read(MAX_BYTES)
                            .decode("utf8", "replace")
                            .splitlines()[: args.limit]
                        )
                    return dict(
                        result, source="lines", lines=[brief(clean(s)) for s in lines]
                    )
                offset = focus(lines, result, args.limit)
            result["offset"] = offset
            values = [brief(line) for line in lines]
        command = (
            ("gearflow explain " if ui else "gearflow ml explain ")
            + item["run"]
            + " --source "
            + source
        )
        result.update(page(values, args.limit, offset, source, command), source=source)
    return result


class Terminal:
    def __init__(self):
        self.interactive = bool(
            sys.stdin
            and sys.stdin.isatty()
            and sys.stdout.isatty()
            and not os.getenv("CI")
        )

    def confirm(self, root=None):
        if not self.interactive:
            raise Problem("confirmation_required", "needs_input", next="--yes")
        while True:
            answer = (
                input("Proceed? [y/N/diff] " if root else "Proceed? [y/N] ")
                .strip()
                .lower()
            )
            if root and answer in ("diff", "d"):
                print(
                    clean(git(root, "diff", "--cached", "--no-color", "--no-ext-diff"))
                )
            elif answer in ("y", "yes", "да"):
                return
            else:
                raise Problem("cancelled")

    def select(self, root, args):
        change = changes(root)
        for label, key in (
            ("Index", "staged"),
            ("Worktree", "tracked"),
            ("Excluded", "untracked"),
        ):
            if change[key]:
                print(clean(label + ": " + ", ".join(change[key])))
        tracked = args.tracked
        if (
            not args.staged
            and not tracked
            and change["tracked"]
            and not change["merge"]
        ):
            if (
                not change["staged"]
                and len(change["tracked"]) == 1
                and change["tracked"][0].endswith(".spec")
            ):
                tracked = True
            elif not self.interactive:
                raise Problem(
                    "select_changes", "needs_input", next="--staged or --tracked"
                )
            else:
                while True:
                    choice = input(
                        "Build [i]ndex, [t]racked files, [d]iff, [q]uit? "
                    ).lower()
                    if choice == "d":
                        with private_index(root) as env:
                            for flags in (["--cached"], []):
                                print(
                                    clean(
                                        git(
                                            root,
                                            "diff",
                                            "--no-color",
                                            "--no-ext-diff",
                                            *flags,
                                            env=env,
                                        )
                                    )
                                )
                    elif choice in ("i", "t"):
                        tracked = choice == "t"
                        break
                    else:
                        raise Problem("cancelled")
        print(
            "Source:",
            "tracked files (temporary index)"
            if tracked
            else "index"
            if change["staged"]
            else "HEAD",
        )
        return tracked

    def start(self, data, builder, path, tee, why):
        label = f"{data['package']} {data['evr']} · {builder}"
        if "apt_config" in data:
            label += " · ALT " + data["target"]
        if why:
            label += " (" + why.replace("_", " ") + ")"
        print(label, flush=True)
        if not self.interactive or tee:
            return None
        start = time.monotonic()

        def progress(done=False):
            width = max(1, shutil.get_terminal_size().columns - 1)
            where = phase(tail(path, 20, 4096)) or ""
            line = f"{int(time.monotonic() - start)}s {where} {label}"
            print(
                "\r" + line[:width].ljust(width), end="\n" if done else "", flush=True
            )

        return progress

    def render(self, op, result):
        if op == "task" and result.get("task"):
            print("#" + result["task"], result.get("state", ""), result.get("url", ""))
            for entry in result.get("failed", []):
                print(entry["subtask"], ", ".join(entry["architectures"]))
            if result.get("check"):
                print("Failed check:", result["check"])
            if result.get("details"):
                print("Failure details:", result["details"])
        if op == "publish" and result.get("gitery"):
            print("Published:", result["gitery"], result["branch"], result["tag"])
        if result.get("done"):
            print("Done:", ", ".join(result["done"]))
        if op == "update":
            if result.get("code") in ("merge_conflict", "merge_pending"):
                print(
                    "Resolve conflicts, stage the resolutions and run git commit --no-edit"
                )
            if result.get("tags"):
                print("Choose --tag:", ", ".join(result["tags"]))
            if result.get("stage") == "build" and result.get("status") == "ok":
                print(
                    "Review changes with git diff and git status before gearflow build"
                )
        if op == "status" and "branch" in result:
            print(
                result.get("package", ""),
                result.get("evr", ""),
                result.get("spec", ""),
                result.get("layout", ""),
            )
            print(
                f"Git {result['branch']} · ALT {result['target']} · hasher {result['profile']}"
            )
            print(
                f"Index {result['index']} · unstaged {result['worktree']} · untracked {result['untracked']}"
            )
            for entry in result.get("changes", []):
                print("  " + entry["source"] + " " + entry["path"])
            if last := result.get("last"):
                print(
                    "Last:",
                    last["run"],
                    last.get("code", last["status"]),
                    "stale" if last["stale"] else "current",
                )
            if result.get("checkpoint"):
                print("Checkpoint:", result["checkpoint"])
            if result.get("expected_tag"):
                print("Review and stage the updated spec for", result["expected_tag"])
            if result.get("publish_blocker"):
                print("Publication blocked:", result["publish_blocker"])
            if result.get("warning") == "unchanged_index":
                print(
                    "Index matches the last build. Review unstaged edits with git diff."
                )
        if op in ("diagnose", "explain") and result.get("target"):
            print("ALT", result["target"])
        if result.get("code") == "unknown" and result["status"] == "unknown":
            print("Insufficient evidence to confirm the build result.")
        elif result.get("code"):
            print(
                result["status"] + ":",
                result["code"],
                *([result["module"]] if result.get("module") else []),
                "rc=" + str(result["rc"]) if "rc" in result else "",
            )
            hints = {
                "unpackaged": "Installed files are missing from the package. Publication is blocked.",
                "stale_build": "The current tree differs from the verified build. Review git status.",
                "profile_mismatch": "Check the ALT target and hasher profile before building.",
                "missing_profile": "Select an existing ~/.hasher/apt.conf.BRANCH with --target BRANCH.",
                "invalid_profile": "Check the APT profile and its SourceList or SourceParts settings.",
                "missing_sources": "Check the enabled RPM sources in the APT profile.",
                "packager_required": "Set the RPM %packager macro in ~/.rpmmacros, then resume.",
                "incompatible_chroot": "No compatible saved environment. Use gearflow build --mode hsh.",
                "busy": "Another operation holds the lock. Retry after it finishes.",
            }
            if result["code"] in hints:
                print(hints[result["code"]])
            if result.get("cause_unknown"):
                print("The builder failed. The log does not identify the cause.")
            if result.get("same_as"):
                print("Same error as", result["same_as"])
        elif result.get("run"):
            print(result["run"], "OK", f"rc={result.get('rc')}")
        for key in ("evidence", "files", "lines", "skipped"):
            values = result.get(key, [])
            if key == "skipped" and values:
                print("Excluded from this build:")
            for value in values if isinstance(values, list) else [values]:
                print("  " + value)
        for entry in result.get("runs", []):
            print(
                entry["run"],
                entry.get("target", "-"),
                entry["evr"],
                entry["builder"],
                entry.get("code", entry["status"]),
                str(entry["duration"]) + "s" if "duration" in entry else "",
            )
        if "log" in result:
            print("Log:", result["log"])
        if op == "build" and result.get("run") and result.get("next"):
            print("More:", result["next"])
        if result.get("skipped_next"):
            print("More excluded files:", result["skipped_next"])
        if op == "build" and "run" in result:
            directory = shlex.quote(str(self.directory))
            suffix = "" if directory == "." else " " + directory
            if result["status"] == "ok":
                if result.get("local_only"):
                    return
                if result.get("publish_blocker"):
                    print("Publication blocked by unstaged changes. Review: git diff")
                    return
                if result.get("temporary"):
                    print(
                        "Review and stage before publication: git add -- "
                        + shlex.join(result["temporary"])
                    )
                if result.get("skipped") and not result.get("temporary"):
                    print("Check excluded changes before publication.")
                print(
                    f"Next: gearflow publish{suffix} --gitery-only --run {result['run']}"
                )
            else:
                print(
                    f"Review: gearflow diagnose {result['run']} · Retry: gearflow build{suffix}"
                    + (" --target " + result["target"] if result.get("target") else "")
                )
        elif "next" in result:
            print("Next:", result["next"])


def dispatch(args, ui, parsers):
    op = args.command
    if not (1 <= getattr(args, "limit", 8) <= 100 and getattr(args, "offset", 0) >= 0):
        raise Problem("arguments", "needs_input", evidence="limit 1–100, offset >= 0")
    if op == "info":
        return info(parsers, args.operation, args.topic)
    if op in ("spec", "diff"):
        from .inspection import build_diff, spec_section

        return (spec_section if op == "spec" else build_diff)(args)
    if op == "task":
        if args.action in ("list", "errors"):
            from .monitor.task_reports import read_report

            return read_report(args, parsers["task"])
        from .submission import task_operation

        args.machine = ui is None
        return task_operation(args, ui)
    if op == "preflight":
        return attempts.build(args, preflight=True)
    if op == "status":
        return attempts.status(args, ui)
    if op in ("publish", "update"):
        from .release import publish, update

        return (publish if op == "publish" else update)(args, ui)
    if op == "build":
        if ui:
            ui.directory = args.directory
            if args.rebuild:
                args.mode = "hsh-rebuild"
        return attempts.build(args, ui)
    if op == "diagnose" and args.log is not None:
        if (
            not args.log
            or args.target is not None
            or getattr(args, "run", None) is not None
        ):
            raise Problem("arguments", "needs_input", next="--log FILE")
        return diagnose(args, ui)
    return details(args, ui)


def run(args=None, argv=None):
    machine = argv is not None
    ui = None if machine else Terminal()
    op = (argv[0] if argv else "info") if machine else args.command
    previous = {}

    def stop(*_):
        raise KeyboardInterrupt

    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
                if sig:
                    previous[sig] = signal.signal(sig, stop)
        parsers = {}
        if machine:
            parser = MachineParser(prog="gearflow ml")
            parsers = register(parser.add_subparsers(dest="command"), True)
            if op not in parsers:
                op = "ml"
                raise Problem("arguments", "needs_input", next="gearflow ml info")
            if op == "task" and len(argv) > 1 and argv[1] in ("list", "errors"):
                op += " " + argv[1]
            args = parser.parse_args(argv or ["info"])
            if args.command == "task":
                op = "task " + args.action
        brief_mode = machine and getattr(args, "brief", False)
        include_log = getattr(args, "log_path", False)
        if brief_mode and op == "build":
            args.log_path = True
        answer = dispatch(args, ui, parsers)
        if brief_mode and (op != "status" or not args.offset):
            from .retry import brief_reply

            log = answer.get("log") or getattr(args, "log", None)
            answer = brief_reply(op, answer, log)
            if not include_log:
                answer.pop("log", None)
    except Problem as exc:
        answer = exc.result
    except (KeyboardInterrupt, EOFError):
        answer = dict(status="interrupted", code="interrupted")
    except subprocess.TimeoutExpired:
        answer = dict(status="unknown", code="timeout")
    except (KeyError, IndexError, TypeError, AttributeError):
        answer = dict(status="error", code="invalid_record")
    except (OSError, ValueError, RuntimeError) as exc:
        answer = dict(
            status="error",
            code="invalid_data" if isinstance(exc, ValueError) else "io_error",
            evidence=getattr(exc, "strerror", None) or type(exc).__name__,
        )
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    result = compact({"v": 1, "op": op, "status": "ok", **answer})
    if machine:
        raw = json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n"
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(raw.encode("utf-8", "replace"))
        else:
            sys.stdout.write(raw)
    else:
        ui.render(op, result)
    return EXITS[result["status"]]
