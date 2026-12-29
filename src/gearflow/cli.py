"""Command-line interface for monitoring and interactive package updates."""

import argparse
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import __version__

WORKFLOW_MODES = {
    "prepare": ("--prepare-package", "prepare packaging files under altlinux/"),
    "check-layout": ("--check-layout", "check package layout without changes"),
    "migrate-layout": ("--migrate-layout", "migrate packaging layout interactively"),
    "resume": ("--resume", "continue a saved package update"),
    "progress": ("--progress", "show saved update progress"),
}
LEGACY_MODES = {mode for mode, _ in WORKFLOW_MODES.values()} | {
    "--resume-after-merge",
    "--resume-status",
    "--clear-resume",
    "--continue",
    "--continue-update",
    "--continue-fix",
    "--scan-task",
}


def launch_update(argv: Sequence[str]) -> int:
    """Replace this process with the workflow, preserving its terminal and signals."""
    bash = shutil.which("bash")
    if bash is None:
        print("ERROR: gearflow requires Bash 4.4 or newer.", file=sys.stderr)
        return 1

    env = os.environ.copy()
    env["GEARFLOW_PYTHON"] = sys.executable
    env["GEARFLOW_PROGRAM"] = "gearflow"
    if Path(sys.argv[0]).name == "__main__.py":
        env["GEARFLOW_COMMAND"] = shlex.join([sys.executable, "-m", "gearflow"])
    else:
        env["GEARFLOW_COMMAND"] = shlex.quote(os.path.abspath(sys.argv[0]))

    script = Path(__file__).resolve().parent / "shell" / "main.sh"
    try:
        os.execve(bash, [bash, str(script), *argv], env)
    except OSError as error:
        print(f"ERROR: Could not start the gearflow workflow: {error}", file=sys.stderr)
        return 1


def _add_version(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )


def _is_repository_url(value: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", value)) or bool(
        re.match(r"^(?:[^/@:]+@)?[^/:]+:.+", value)
    )


class HumanParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if hasattr(self, "color"):
            self.color = False

    def error(self, message):
        examples = {
            "build": "build --staged",
            "publish": "publish --gitery-only --run b1",
            "update": "update --tag v2.0 --plan",
            "diagnose": "diagnose --log build.log",
            "log": "log -f",
            "explain": "explain b1",
            "task": "task submit --test-only ./package",
            "task submit": "task submit --test-only ./parent ./api",
            "task plan": "task plan ./parent ./api",
            "task status": "task status 123",
            "task show": "task show 123",
            "task rebuild": "task rebuild 123 --dry-run",
            "task run": "task run 123 --message 'reason'",
            "check": "check -m LOGIN",
            "rebuild": "rebuild --resume",
        }
        command = self.prog.removeprefix("gearflow ")
        super().error(
            message + "\nExample: gearflow " + examples.get(command, "status")
        )


def parser() -> argparse.ArgumentParser:
    root = HumanParser(
        prog="gearflow",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        usage="gearflow COMMAND [OPTIONS]",
        description="""Local builds
  gearflow status
  gearflow build                       gearflow log -f
  gearflow build --target p11
  gearflow runs                        gearflow diagnose b1

Updates and publication
  gearflow update --tag v2.0 --plan    gearflow update --tag v2.0
  gearflow publish --gitery-only --run b1

Girar and monitoring
  gearflow task submit --test-only ./parent ./api
  gearflow task status 123             gearflow check -m LOGIN
  gearflow task -m LOGIN --compact --failed
  gearflow task show 123 -w 5 --until-finished

Automation
  gearflow ml info                     gearflow completion bash
  gearflow ml task list -m LOGIN       gearflow ml task errors 123
  gearflow ml explain last             gearflow ml diff
  gearflow ml spec --section build""",
        epilog="Legacy workflow flags remain available: gearflow --resume DIR, --progress DIR, --scan-task TASK.",
    )
    _add_version(root)
    commands = root.add_subparsers(dest="command", metavar="COMMAND", prog="gearflow")
    for name, help_text in (
        ("check", "check upstream releases and OSV advisories"),
        ("task", "list, inspect or add rebuilds to Girar tasks"),
    ):
        # These commands use the monitor's complete parsers, loaded on demand.
        commands.add_parser(name, help=help_text, add_help=False)

    update = commands.add_parser(
        "update",
        help="update and build a local gear package or clone a repository URL",
        description="Use --tag or --to-version to stop before building. After a conflict, resolve files, stage them, finish git commit --no-edit and repeat the same command. Use resume for a saved interactive update, --continue for a manually prepared change without a checkpoint, and build to retry just the local build.",
    )
    _add_version(update)
    update.add_argument(
        "--tag", help="prepare this local upstream tag and stop before build"
    )
    update.add_argument(
        "--to-version", help="prepare this version and stop before build"
    )
    update.add_argument(
        "--upstream",
        action="store_true",
        help="read tags from the upstream remote and fetch only the selected tag",
    )
    from .short import paging

    paging(update)
    update.add_argument("target", nargs="?", metavar="DIR|URL")
    update.add_argument(
        "--prepare-only",
        action="store_true",
        help="stop after merge, rules, spec/changelog and stored tags; do not build or publish",
    )
    modes = update.add_mutually_exclusive_group()
    modes.add_argument("--plan", action="store_true", help="preview an upstream update")
    for option in (
        "--resume",
        "--resume-after-merge",
        "--accept-head",
        "--continue",
        "--continue-update",
        "--continue-fix",
    ):
        modes.add_argument(
            option, dest="workflow_mode", action="store_const", const=option
        )

    for name, (_, help_text) in WORKFLOW_MODES.items():
        command = commands.add_parser(
            name, help=help_text, description=help_text.capitalize() + "."
        )
        _add_version(command)
        command.add_argument(
            "target",
            nargs="?",
            metavar="DIR|URL" if name == "prepare" else "DIR",
        )

    rebuild = commands.add_parser(
        "rebuild",
        help="rebuild reverse dependencies locally with hasher",
        description="Select a local gear package and build its RDB reverse dependencies.",
    )
    _add_version(rebuild)
    rebuild_mode = rebuild.add_mutually_exclusive_group()
    rebuild_mode.add_argument(
        "--resume",
        action="store_true",
        help="continue the saved local rebuild, retrying an interrupted package",
    )
    rebuild_mode.add_argument(
        "--clear",
        action="store_true",
        help="ask before deleting each local rebuild directory",
    )
    rebuild_mode.add_argument(
        "--with-ftbfs",
        dest="ftbfs",
        action="store_true",
        default=None,
        help="include reverse dependencies already failing in Beehive",
    )
    rebuild_mode.add_argument(
        "--without-ftbfs",
        dest="ftbfs",
        action="store_false",
        help="skip reverse dependencies already failing in Beehive",
    )

    workflow = commands.add_parser(
        "workflow-help",
        help="show advanced workflow modes and environment settings",
    )
    _add_version(workflow)

    from .short import register

    register(commands)
    return root


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    from .short import run

    if args[:1] == ["ml"]:
        return run(argv=args[1:])
    if args and args[0] in ("check", "task"):
        from .monitor.cli import main as monitor_main

        return monitor_main(args, prog="gearflow", check_command="check")
    if args and args[0] in LEGACY_MODES:
        return launch_update(args)
    if args and _is_repository_url(args[0]):
        args.insert(0, "update")

    root = parser()
    if not args:
        root.print_help()
        return 0
    options = root.parse_args(args)
    if options.command is None:
        root.print_help()
        return 0
    if options.command == "workflow-help":
        return launch_update(["--help"])
    if options.command == "completion":
        from .completion import generate

        generate(root, options.shell)
        return 0
    if (
        options.command in ("status", "diagnose", "explain", "runs", "log")
        or (options.command == "build" and options.log is None)
        or (options.command == "publish" and options.run is not None)
    ):
        return run(args=options)
    if options.command == "build":
        if not options.log:
            root.error("empty log path, e.g. gearflow build --log ../build.log")
        if options.target is not None:
            root.error(
                "use --target without legacy --log, e.g. gearflow build --target p11"
            )
        if options.tracked or options.staged or options.mode != "auto":
            root.error(
                "choose legacy --log or snapshot build, e.g. gearflow build --staged"
            )
        from .build import build_package

        return build_package(
            options.directory, options.log, rebuild=options.rebuild, tee=options.tee
        )
    if options.command == "publish":
        if options.yes:
            root.error("--yes requires --run")
        replace = options.replace or []
        if any(
            not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid) for oid in replace
        ):
            root.error("--replace requires two full Git object IDs")
        return launch_update(["--publish-gitery-only", options.directory, *replace])
    if options.command == "update":
        target = options.target
        if options.tag == "" or options.to_version == "":
            root.error("empty tag or version, e.g. gearflow update --tag v2.0")
        if options.tag or options.to_version or options.upstream:
            if options.workflow_mode not in (None, "--resume"):
                root.error("use gearflow update --tag v2.0 --resume")
            options.directory = target or "."
            options.resume = bool(options.workflow_mode)
            return run(args=options)
        prefix = ["--prepare-only"] if options.prepare_only else []
        if options.plan:
            if prefix or (target and not Path(target).expanduser().is_dir()):
                root.error(
                    "--plan requires a local repository and cannot use --prepare-only"
                )
            return launch_update(
                ["--plan", "--local-repository", str(Path(target or ".").expanduser())]
            )
        if options.workflow_mode:
            if options.prepare_only and not options.workflow_mode.startswith(
                "--resume"
            ):
                root.error("--prepare-only can only be combined with resume modes")
            if target and _is_repository_url(target):
                root.error("resume/continue modes require a local repository directory")
            return launch_update(
                [*prefix, options.workflow_mode, *([target] if target else [])]
            )
        if target is None:
            return launch_update(prefix)
        path = Path(target).expanduser()
        if path.is_dir():
            return launch_update([*prefix, "--local-repository", os.fspath(path)])
        if _is_repository_url(target):
            return launch_update([*prefix, target])
        root.error(f"repository directory not found: {target}")
    if options.command == "rebuild":
        from .rebuild import clear_rebuilds, rebuild_packages

        if options.clear:
            return clear_rebuilds(Path.cwd())
        return rebuild_packages(Path.cwd(), resume=options.resume, ftbfs=options.ftbfs)
    mode = WORKFLOW_MODES[options.command][0]
    return launch_update(
        [mode, *([options.target] if options.target is not None else [])]
    )
