"""Small read-only views of package sources and build snapshots."""

import re
import shlex
from pathlib import Path

from . import attempts
from .operations import Problem, git, page, repository
from .snapshot import indexed_spec, private_index

# Recognize section headers without expanding macros or evaluating %if.
SECTIONS = set(
    """
package description prep build install check clean files changelog
pre post preun postun pretrans posttrans verifyscript
trigger triggerin triggerun triggerpostun triggerprein
filetriggerin filetriggerun filetriggerpostun
transfiletriggerin transfiletriggerun transfiletriggerpostun
generate_buildrequires conf
""".split()
)


def spec_section(args):
    root = repository(args.directory)
    section = args.section.removeprefix("%").lower()
    if section not in SECTIONS:
        raise Problem("section_not_found", "needs_input", next="--section")
    spec, text, _, _ = indexed_spec(root)
    cmd = ["gearflow", "ml", "spec", str(root), "--section", section]
    if args.worktree:
        path = root / spec
        if path.resolve() != path or not path.is_file():
            raise Problem("missing_file", evidence=spec)
        text = path.read_text(encoding="utf-8", errors="replace")
        cmd.append("--worktree")
    active = False
    lines = []
    for number, line in enumerate(text.splitlines(), 1):
        header = re.match(r"^\s*%([A-Za-z_]+)(?:\s|$)", line)
        if header and header[1].lower() in SECTIONS:
            active = header[1].lower() == section
        if active and line.strip():
            lines.append([number, line])
    if not lines:
        raise Problem("section_not_found", section=section, spec=spec)
    return dict(
        section=section,
        spec=spec,
        source="worktree" if args.worktree else "index",
        **page(lines, args.limit, args.offset, "lines", shlex.join(cmd)),
    )


def build_diff(args):
    root = repository(args.directory)
    if args.run == "last":
        item = next(attempts.package_history(root), None)
        if not item:
            raise Problem("run_not_found")
    else:
        item = attempts.record(args.run)
    snapshot = item["snapshot"]
    if snapshot.get("root") != str(root):
        raise Problem("wrong_repository", run=item["run"])
    tree = snapshot.get("tree", "")
    if (
        not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", tree)
        or git(root, "cat-file", "-t", tree, optional=True) != "tree"
    ):
        raise Problem("snapshot_unavailable", run=item["run"])
    cmd = ["gearflow", "ml", "diff", str(root), "--run", item["run"]]
    flags = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames"]
    result = dict(run=item["run"], source="index" if args.staged else "worktree")
    if args.staged:
        flags.append("--cached")
        cmd.append("--staged")
    with private_index(root) as env:
        if args.path is None:
            output = git(root, *flags, "--name-only", "-z", tree, "--", env=env)
            key = "files"
            values = list(filter(None, output.split("\0")))
        else:
            path = Path(args.path)
            if path.is_absolute() or ".." in path.parts or not path.parts:
                raise Problem("invalid_path", "needs_input", next="--path")
            result["path"] = str(path)
            cmd.append("--path=" + str(path))
            output = git(
                root,
                *flags,
                "--unified=2",
                tree,
                "--",
                ":(literal)" + str(path),
                env=env,
            )
            key = "lines"
            values = output.splitlines()
    result.update(page(values, args.limit, args.offset, key, shlex.join(cmd)))
    return result
