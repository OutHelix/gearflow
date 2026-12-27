import argparse
import os
import re

from . import __version__


class CheckError(Exception):
    pass


def maintainer_login(value):
    value = value.strip().lower()
    if value == "all" or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", value):
        raise argparse.ArgumentTypeError("expected a specific ALT maintainer login")
    return value


def list_filters(parser, machine=False):
    parser.add_argument(
        "-m",
        "--maintainer",
        required=machine,
        type=maintainer_login,
        help="task owner, not subtask author or package ACL member; required for lists",
    )
    parser.add_argument(
        "-b",
        "-r",
        "--branch",
        "--repo",
        default="ALL",
        help="branch, comma-separated branches or ALL (default: ALL)",
    )
    parser.add_argument(
        "-s",
        "--state",
        action="append",
        default=[],
        help="comma-separated states; repeatable; explicitly select DONE here",
    )
    parser.add_argument(
        "-p",
        "--package",
        action="append",
        default=[],
        metavar="PATTERN",
        help="case-insensitive substring or quoted '*'/'?' glob; repeatable (OR)",
    )


def output_arguments(parser, json_help, *, defaults=True):
    group = parser.add_argument_group("Output options")
    group.add_argument(
        "--json",
        action="store_true",
        default=False if defaults else argparse.SUPPRESS,
        help=json_help,
    )
    group.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto" if defaults else argparse.SUPPRESS,
        help="execution colors (default: auto; respects NO_COLOR; help is always plain)",
    )
    group.add_argument(
        "--no-color",
        dest="color",
        action="store_const",
        const="never",
        default=argparse.SUPPRESS,
        help="disable execution colors",
    )
    group.add_argument("--version", action="version", version="%(prog)s " + __version__)


def clean(text):
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(text)).split())


def positive(value):
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a positive integer")


def terminal_controls_enabled(stream):
    return stream.isatty() and os.environ.get("TERM") != "dumb"


def color_enabled(mode, stream):
    if mode != "auto":
        return mode == "always"
    return terminal_controls_enabled(stream) and "NO_COLOR" not in os.environ


def paint(text, code, enabled):
    return "\033[" + code + "m" + text + "\033[0m" if enabled else text


def link(text, url, enabled):
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\" if enabled and url else text
