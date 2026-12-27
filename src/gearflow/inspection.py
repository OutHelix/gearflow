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


def subpackage(header):
    # Keep macro names literal. Options such as %files -f consume a filename.
    args = iter(header.split())
    for word in args:
        if word == "-n":
            return next(args, None)
        if word in ("-f", "-p", "-l", "-P"):
            next(args, None)
        elif word == "--":
            break
        elif not word.startswith("-"):
            return word
    return None


def spec_section(args):
    root = repository(args.directory)
    section = (args.section or "").removeprefix("%").lower()
    spec, text, _, _ = indexed_spec(root)
    cmd = ["gearflow", "ml", "spec", str(root)]
    if args.worktree:
        path = root / spec
        if path.resolve() != path or not path.is_file():
            raise Problem("missing_file", evidence=spec)
        text = path.read_text(encoding="utf-8", errors="replace")
        cmd.append("--worktree")
    active = package = None
    lines = []
    sections = []
    fields = {}
    continued = False
    for number, line in enumerate(text.splitlines(), 1):
        if continued:
            lines.append([number, line])
            continued = line.endswith("\\")
            continue
        header = re.match(r"^\s*%([A-Za-z_]+)(?:\s|$)", line)
        if header and header[1].lower() in SECTIONS:
            active = header[1].lower()
            package = subpackage(line[header.end() :])
            if not args.subpackage or args.subpackage == package:
                sections.append(dict(section=active, line=number, subpackage=package))
        if args.subpackage and args.subpackage != package:
            continue
        if active in (None, "package") and (
            match := re.match(r"^\s*([\w.-]+)(?:\([^)]*\))?\s*:", line)
        ):
            fields[match[1].lower()] = match[1]
            if args.field and args.field.lower() in (
                match[1].lower(),
                match[0].strip().rstrip(":").strip().lower(),
            ):
                lines.append([number, line])
                continued = line.endswith("\\")
        if section == active and line.strip():
            lines.append([number, line])
    result = dict(spec=spec, source="worktree" if args.worktree else "index")
    if args.subpackage:
        cmd.extend(["--subpackage", args.subpackage])
        result["subpackage"] = args.subpackage
    if args.list_sections:
        return dict(
            **result,
            **page(
                sections,
                args.limit,
                args.offset,
                "sections",
                shlex.join(cmd + ["--list-sections"]),
            ),
        )
    if not lines:
        if args.field is not None:
            raise Problem(
                "field_not_found", **result, fields=list(fields.values())[: args.limit]
            )
        hint = (
            ["--field", fields[section]] if section in fields else ["--list-sections"]
        )
        raise Problem(
            "section_not_found",
            "blocked" if section in SECTIONS else "needs_input",
            section=section,
            **result,
            sections=list(dict.fromkeys(s["section"] for s in sections))[: args.limit],
            next=shlex.join(cmd + hint),
        )
    if args.field:
        cmd.extend(["--field", args.field])
        result["field"] = args.field
    else:
        cmd.extend(["--section", section])
        result["section"] = section
    return dict(
        **result,
        **page(lines, args.limit, args.offset, "lines", shlex.join(cmd)),
    )


def patch_page(values, limit, offset, command):
    # A single text patch already carries its path in the response. Keep
    # mode/binary headers and multi-file patches intact.
    if (
        len(values) > 4
        and values[1].startswith("index ")
        and values[4].startswith("@@ ")
        and not any(s.startswith("diff --git ") for s in values[1:])
    ):
        values = values[4:]
    end = offset + limit
    if end < len(values) and values[end].startswith(("+", "-")):
        start = end
        while start > offset and values[start - 1].startswith(("+", "-")):
            start -= 1
        if start > offset and start < end:
            result = page(values, start - offset, offset, "lines")
            result["next"] = f"{command} --offset {start} --limit {limit}"
            return result
    return page(values, limit, offset, "lines", command)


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
            result.update(
                patch_page(
                    output.splitlines(), args.limit, args.offset, shlex.join(cmd)
                )
            )
            return result
    result.update(page(values, args.limit, args.offset, key, shlex.join(cmd)))
    return result
