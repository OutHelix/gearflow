"""Explicit preparation and snapshot-bound Gitery publication."""

import os
import re
import shlex
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .attempts import record, stale
from .diagnostics import tail
from .girar import package_name
from .operations import (
    Problem,
    clean,
    digest,
    execute,
    external,
    git,
    lock,
    logs,
    page,
    read,
    repository,
    save,
    state_dir,
)
from .snapshot import SHELL, changes, checkpoint, inspect


def update(args, ui):
    if args.tag == "" or args.to_version == "":
        raise Problem("arguments", "needs_input", next="--tag")
    root = repository(args.directory)
    saved = checkpoint(root)
    change = changes(root)
    target = saved.get("branch", os.getenv("TARGET_BRANCH", "sisyphus"))
    if git(root, "branch", "--show-current") != target:
        raise Problem("wrong_branch", target=target)
    version = args.to_version or ""
    tag = args.tag or ""
    upstream = {}
    prefix = "gearflow " + ("" if ui else "ml ") + "update " + shlex.quote(str(root))
    if not saved:
        if args.resume:
            raise Problem("no_checkpoint")
        if change["staged"] or change["tracked"] or change["merge"]:
            raise Problem("dirty_tree")
        if args.upstream:
            prefix += " --upstream"
            if not git(root, "config", "--get", "remote.upstream.url", optional=True):
                raise Problem("missing_upstream", "needs_input", next="git remote -v")
            remote = execute(root, "git", "ls-remote", "--tags", "--refs", "upstream")
            if remote.returncode:
                raise Problem("upstream_unavailable", "error", rc=remote.returncode)
            for line in remote.stdout.splitlines():
                match = re.fullmatch(
                    r"([0-9a-f]{40}|[0-9a-f]{64})\trefs/tags/(.+)", line
                )
                if match:
                    upstream[match[2]] = match[1]
        if not tag:
            tags = (
                list(upstream)
                if args.upstream
                else git(root, "tag", "--list", "--sort=-version:refname").splitlines()
            )
            if version:
                tags = [
                    t
                    for t in tags
                    if re.search(r"(?<![0-9.])" + re.escape(version) + r"(?:-\d+)?$", t)
                ]
            if len(tags) != 1 or not version:
                command = (
                    prefix
                    + " --plan"
                    + (" --to-version " + shlex.quote(version) if version else "")
                )
                raise Problem(
                    "select_tag",
                    "needs_input",
                    parameter="--tag",
                    **page(tags, args.limit, args.offset, "tags", command),
                )
            tag = tags[0]
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./+~-]*", tag):
            raise Problem("invalid_tag")
    head = git(root, "rev-parse", "HEAD")
    ref = git(
        root,
        "rev-parse",
        "--verify",
        "refs/tags/" + (tag or saved["tag"]) + "^{commit}",
        optional=True,
    )
    if not saved and args.upstream:
        if tag not in upstream:
            raise Problem("missing_tag", next="--tag")
        if ref and git(root, "rev-parse", "refs/tags/" + tag) != upstream[tag]:
            raise Problem("tag_mismatch", tag=tag)
    elif not ref:
        raise Problem("missing_tag", next="--tag")
    if saved and ref != saved["upstream"]:
        raise Problem("checkpoint_changed")
    if saved and saved["head"] != head:
        if saved["stage"] != "merge" or any(
            execute(
                root,
                "git",
                "merge-base",
                "--is-ancestor",
                parent,
                head,
                env={"GIT_ALLOW_PROTOCOL": ""},
            ).returncode
            for parent in (saved["head"], saved["upstream"])
        ):
            raise Problem("checkpoint_changed", stage=saved["stage"])
    if saved and saved["stage"] not in ("merge", "rules", "spec", "tags", "build"):
        raise Problem("checkpoint_pending", stage=saved["stage"])
    command = ["bash", str(SHELL.with_name("selected.sh"))]
    plan = execute(root, *command, "plan", version, tag)
    if plan.returncode:
        if plan.returncode == 45:
            raise Problem("select_version", "needs_input", next="--to-version")
        raise Problem(
            "checkpoint_changed" if plan.returncode == 44 else "check_rules",
            rc=plan.returncode,
        )
    package, version, release, tag, stage, template = plan.stdout.split("\0")[:6]
    result = dict(
        package=package,
        tag=tag,
        evr=version + "-" + release,
        stage=stage,
        rules=template,
    )
    if ui:
        from .snapshot import metadata

        try:
            current = metadata(root, check_rules=False)["evr"]
        except Problem:
            current = "?"
        print(
            clean(
                f"{package}: {current} → {version}-{release} ({tag}) · {stage} → spec, changelog, stored tags"
            )
        )
        if template:
            print("Rules:", clean(template))
    if args.plan:
        return result
    directory = external(logs() / package_name(package))
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=directory, prefix="update-", suffix=".log", delete=False
    ) as log:
        if not ref:
            tag_ref = "refs/tags/" + tag
            fetched = execute(
                root,
                "git",
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "upstream",
                tag_ref + ":" + tag_ref,
                timeout=600,
                output=log,
            )
            if fetched.returncode:
                raise Problem(
                    "fetch_failed", "error", rc=fetched.returncode, log=log.name
                )
            if git(root, "rev-parse", tag_ref) != upstream[tag]:
                raise Problem("tag_mismatch", tag=tag)
            ref = git(root, "rev-parse", tag_ref + "^{commit}")
        proc = execute(
            root, *command, "apply", version, tag, head, ref, timeout=600, output=log
        )
    if proc.returncode:
        change = changes(root)
        state = checkpoint(root)
        conflicts = change["conflicts"]
        resume = prefix + " --resume" + (" --tag " + shlex.quote(tag) if ui else "")
        # stamp_spec (rpm-utils) can reject the configuration even when
        # add_changelog exits zero. The Bash stage verifies the new entry.
        if state.get("stage") in ("spec", "build") and not change["merge"]:
            diagnostic = "Configuration error: undefined packager"
            if diagnostic in tail(Path(log.name)):
                raise Problem(
                    "packager_required",
                    "needs_input",
                    stage=state["stage"],
                    parameter="%packager",
                    evidence=diagnostic,
                    rc=proc.returncode,
                    log=log.name,
                    next=resume,
                )
        raise Problem(
            "merge_conflict"
            if conflicts
            else "merge_pending"
            if change["merge"]
            else "prepare_failed",
            rc=proc.returncode,
            stage=state.get("stage"),
            log=log.name,
            **page(conflicts, args.limit, args.offset),
            next=resume,
        )
    return dict(result, stage="build")


def remote_refs(root, package, branch, tag):
    endpoint = "gitery:packages/" + package
    refs = ["refs/heads/" + branch, "refs/tags/" + tag, "refs/tags/" + tag + "^{}"]
    reply = execute(root, "git", "ls-remote", "--", endpoint, *refs)
    if reply.returncode:
        if "Permission denied (publickey" in reply.stderr:
            raise Problem(
                "ssh_access",
                "needs_input",
                rc=reply.returncode,
                next="check SSH key for gitery",
            )
        raise Problem(
            "gitery_unavailable",
            "unknown",
            rc=reply.returncode,
            evidence=endpoint,
            next="check SSH access and repository",
        )
    values = {}
    for line in reply.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 2 or not re.fullmatch(
            r"[a-f0-9]{40}|[a-f0-9]{64}", fields[0]
        ):
            raise Problem("invalid_remote", "unknown")
        if fields[1] not in refs or fields[1] in values:
            raise Problem("invalid_remote", "unknown")
        values[fields[1]] = fields[0]
    return tuple(values.get(key) for key in refs)


def release_tag(root, tag, commit):
    ref = "refs/tags/" + tag
    oid = git(root, "rev-parse", "--verify", ref, optional=True)
    if not oid:
        return ""
    if (
        git(root, "cat-file", "-t", oid) != "tag"
        or git(root, "rev-parse", "--verify", oid + "^{commit}", optional=True)
        != commit
        or not re.search(
            r"(?m)^-----BEGIN (?:PGP SIGNATURE|SSH SIGNATURE|SIGNED MESSAGE)-----$",
            git(root, "cat-file", "tag", oid),
        )
    ):
        raise Problem("tag_mismatch", tag=tag)
    return oid


@contextmanager
def signing_environment():
    with tempfile.TemporaryDirectory(dir=external(Path(tempfile.gettempdir()))) as tmp:
        wrapper = Path(tmp) / "gpg"
        wrapper.write_text(
            '#!/bin/sh\nexec gpg --batch --pinentry-mode error --no-auto-key-retrieve "$@"\n'
        )
        wrapper.chmod(0o700)
        yield {
            "GIT_CONFIG_COUNT": "4",
            "GIT_CONFIG_KEY_2": "gpg.program",
            "GIT_CONFIG_VALUE_2": str(wrapper),
            "GIT_CONFIG_KEY_3": "gpg.openpgp.program",
            "GIT_CONFIG_VALUE_3": str(wrapper),
        }


def verify_signature(root, oid):
    with signing_environment() as env:
        result = execute(root, "git", "verify-tag", oid, env=env)
    if result.returncode:
        raise Problem(
            "unverified_tag", rc=result.returncode, next="git verify-tag " + oid
        )


def publish(args, ui):
    item = record(args.run)
    snapshot = item["snapshot"]
    if item["result"]["status"] != "ok":
        raise Problem(
            item["result"]["code"],
            run=item["run"],
            next=f"gearflow {'' if ui else 'ml '}explain {item['run']}",
        )
    root = repository(args.directory)
    if snapshot["root"] != str(root):
        raise Problem("stale_build")
    if getattr(args, "replace", None):
        raise Problem("arguments", "needs_input", evidence="--run excludes --replace")
    journal = external(Path(item["log"]).with_suffix(".publish.json"))
    with lock(state_dir() / ("publish-" + digest(str(root)) + ".json")):
        progress = read(journal)
        try:
            return push_snapshot(root, item, progress, journal, args, ui)
        except Problem as exc:
            exc.result.update(
                done=[
                    key
                    for key in ("commit", "tag", "branch", "pushed")
                    if progress.get(key)
                ]
            )
            raise


def push_snapshot(root, item, progress, journal, args, ui):
    expected = item["snapshot"]
    package = expected["package"]
    branch = expected["branch"]
    tag = expected["tag"]
    endpoint = "gitery:packages/" + package
    remote = (root, package, branch, tag)
    if branch != expected["target"] or branch == "detached":
        raise Problem("wrong_branch", target=expected["target"])

    def mark(**facts):
        progress.update(facts)
        save(journal, progress)

    def verify():
        try:
            data, change, reason = inspect(
                root,
                write=True,
                target=expected["target"] if expected.get("apt_config") else None,
            )
        except Problem as exc:
            raise Problem("stale_build") from exc
        head = data["head"]
        if expected.get("saved") and not progress.get("pushed"):
            saved = checkpoint(root)
            if (
                saved != expected["saved"]
                or git(
                    root,
                    "rev-parse",
                    "--verify",
                    "refs/tags/" + saved["tag"] + "^{commit}",
                    optional=True,
                )
                != saved["upstream"]
            ):
                raise Problem("checkpoint_changed")
        if (
            change["tracked"]
            or change["conflicts"]
            or change["merge"]
            or data.get("tree") != expected["tree"]
            or stale(item, dict(data, head=expected["head"]))
            or head != progress.get("commit", expected["head"])
            or (
                reason
                and not (reason == "checkpoint_changed" and progress.get("commit"))
            )
        ):
            raise Problem("stale_build", **page(change["tracked"] or change["staged"]))
        if (
            progress.get("commit")
            and git(root, "rev-parse", head + "^{tree}") != expected["tree"]
        ):
            raise Problem("stale_build")
        if progress.get("tag") and release_tag(root, tag, head) != progress["tag"]:
            raise Problem("tag_mismatch")
        return change

    def perform(step, *cmd, env=None):
        mark(pending=step)
        with journal.with_suffix(".log").open("ab") as log:
            proc = execute(root, *cmd, output=log, env=env, timeout=180)
        if proc.returncode:
            if step == "tag":
                raise Problem(
                    "signing_failed",
                    "needs_input",
                    next="unlock signing key and repeat publish",
                    rc=proc.returncode,
                    log=log.name,
                )
            raise Problem(
                step + "_failed",
                "unknown" if step.startswith("push") else "error",
                rc=proc.returncode,
                log=log.name,
            )

    head = git(root, "rev-parse", "HEAD")
    if progress.get("pending") == "commit" and head != expected["head"]:
        if (
            git(root, "rev-parse", "HEAD^", optional=True) != expected["head"]
            or git(root, "rev-parse", "HEAD^{tree}") != expected["tree"]
        ):
            raise Problem("stale_build")
        mark(commit=head, pending="")
    change = verify()
    if ui:
        print(clean(f"{endpoint} · {branch} · {tag}"))
        print("Index:", clean(", ".join(change["staged"])) or "HEAD")
        print(
            "Done:",
            ", ".join(
                k for k in ("commit", "tag", "branch", "pushed") if progress.get(k)
            )
            or "—",
        )
        if not args.yes and not progress.get("pushed"):
            ui.confirm(root)
    if not progress.get("commit"):
        if execute(
            root,
            "bash",
            "-c",
            """
source "$1"
if resume_state_exists; then
    load_resume_state
    RELEASE="$RESUME_RELEASE"
    check_resume_metadata
else
    validate_altlinux_layout .gear/rules "$2"
fi
""",
            "gearflow",
            str(SHELL),
            expected["spec"],
        ).returncode:
            raise Problem("invalid_layout")
        if change["staged"]:
            if git(root, "rev-parse", "--verify", "refs/tags/" + tag, optional=True):
                raise Problem("tag_mismatch")
            verify()
            # A concurrent git add must never become part of this commit.
            with tempfile.TemporaryDirectory(
                dir=external(Path(tempfile.gettempdir()))
            ) as tmp:
                env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
                git(root, "read-tree", expected["tree"], env=env)
                verify()
                perform("commit", "gear-commit", "--no-edit", env=env)
            head = git(root, "rev-parse", "HEAD")
            if (
                git(root, "rev-parse", "HEAD^", optional=True) != expected["head"]
                or git(root, "rev-parse", "HEAD^{tree}") != expected["tree"]
            ):
                raise Problem("stale_build")
        mark(commit=head, pending="")
    verify()
    oid = release_tag(root, tag, head)
    if not oid:
        with signing_environment() as env:
            perform("tag", "gear-create-tag", env=env)
        oid = release_tag(root, tag, head)
        if not oid:
            raise Problem("missing_tag")
    mark(tag=oid, pending="")
    verify()
    verify_signature(root, oid)
    branch_id, tag_id, peeled = remote_refs(*remote)
    if tag_id and (tag_id, peeled) != (oid, head):
        raise Problem("remote_tag_changed")
    if branch_id != head:
        if progress.get("branch"):
            raise Problem("remote_branch_changed")
        verify()
        perform(
            "push_branch",
            "git",
            "push",
            "--no-follow-tags",
            endpoint,
            head + ":refs/heads/" + branch,
        )
        branch_id, tag_id, peeled = remote_refs(*remote)
        if branch_id != head:
            raise Problem("remote_branch_changed")
    mark(branch=True, pending="")
    if not tag_id:
        if progress.get("pushed"):
            raise Problem("remote_tag_changed")
        verify()
        perform(
            "push_tag",
            "git",
            "push",
            "--no-follow-tags",
            endpoint,
            oid + ":refs/tags/" + tag,
        )
    if remote_refs(*remote) != (head, oid, head):
        raise Problem("remote_mismatch")
    verify()
    mark(pushed=True, pending="")
    if expected.get("saved") and checkpoint(root) == expected["saved"]:
        # Archive a completed preparation using the same Gitery-only state as
        # the Bash workflow. Never clear a changed or unfinished checkpoint.
        completed = execute(
            root,
            "bash",
            "-c",
            """
source "$1"
load_resume_state
[[ "$RESUME_HEAD" == "$2" && "$RESUME_STAGE" == build && "$(git rev-parse HEAD)" == "$3" ]]
RESUME_GEAR_TAG="$4"
advance_resume_stage gitery-done
git config --local --replace-all gear-update-upstream.last-update "$(git config --local --get gear-update-upstream.resume)"
remove_resume_state
""",
            "gearflow",
            str(SHELL),
            expected["head"],
            head,
            tag,
        )
        if completed.returncode:
            raise Problem("checkpoint_changed")
    return dict(package=package, tag=tag, branch=branch, gitery=endpoint)
