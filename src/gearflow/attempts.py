"""Build snapshots and workdir ownership. A package history is not a cache key."""

import re
import shlex
import shutil
import time
from contextlib import nullcontext
from pathlib import Path

from .build import HSH_OPTIONS, BuildInterrupted, open_build_log, run_build_command
from .diagnostics import analyze, same_failure
from .operations import (
    EXITS,
    Problem,
    digest,
    environment,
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
    workdir_lock,
)
from .snapshot import indexed_spec, inspect, private_index, source_name, valid_layout


def allocate(package):
    base = logs()
    folder = external(base / package)
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    ids = external(base / ".runs")
    ids.mkdir(exist_ok=True, mode=0o700)
    counter = ids / "counter.json"
    n = read(counter).get("n", 0)
    while True:
        n += 1
        run = f"b{n}"
        try:
            path = folder / f"{run}.log"
            if path.with_suffix(".json").exists() or path.exists():
                continue
            with (ids / run).open("x") as pointer:
                pointer.write(package)
            output = open_build_log(path)
        except FileExistsError:
            continue
        save(counter, dict(n=n))
        return run, path, output


def validate(item):
    result = item.get("result")
    if not (
        isinstance(result, dict)
        and isinstance(result.get("status"), str)
        and result["status"] in EXITS
        and not {"v", "op", "run", "log"}.intersection(result)
        and isinstance(item.get("snapshot"), dict)
        and item.get("builder") in ("hsh", "hsh-rebuild")
        and ("rc" not in result or type(result["rc"]) is int)
        and isinstance(item.get("run"), str)
        and re.fullmatch(r"b[1-9][0-9]*", item["run"])
        and isinstance(item.get("log"), str)
        and isinstance(item.get("skipped"), list)
        and (
            result["status"] != "ok"
            or (
                result.get("rc") == 0
                and not result.get("code")
                and not result.get("files")
            )
        )
    ):
        raise Problem("invalid_record")
    return item


def record(run):
    if run.isdecimal():
        run = f"b{int(run)}"
    if re.fullmatch("b[1-9][0-9]*", run):
        pointer = logs() / ".runs" / run
        if pointer.is_file():
            from .girar import package_name

            package = package_name(pointer.read_text())
            value = validate(read(external(logs() / package / f"{run}.json")))
            if (
                value.get("run") == run
                and value.get("log") == str(external(logs() / package / f"{run}.log"))
                and value.get("snapshot", {}).get("package") == package
            ):
                return value
    raise Problem("run_not_found", next="run")


def history(data, target=None):
    for path in sorted(
        external(logs() / data["package"]).glob("b[0-9]*.json"),
        key=lambda p: int(p.stem[1:]) if p.stem[1:].isdigit() else 0,
        reverse=True,
    ):
        if not path.stem[1:].isdigit():
            continue
        item = validate(read(path))
        if (
            item["run"] != path.stem
            or item["snapshot"].get("package") != data["package"]
            or item["log"] != str(path.with_suffix(".log"))
        ):
            raise Problem("invalid_record")
        if target is not None and item["snapshot"].get("target") != target:
            continue
        if "root" not in data or item["snapshot"].get("root") == data["root"]:
            yield item


def package_history(root, target=None):
    # Log inspection still works while the packager is editing the EVR.
    _, text, _, _ = indexed_spec(root)
    return history(dict(root=str(root), package=source_name(text)), target)


def last_attempt(data):
    return next(history(data), {})


def prior_result(data):
    try:
        previous = last_attempt(data)
    except (OSError, ValueError, Problem):
        return None
    if previous and all(
        previous["snapshot"].get(k) == data.get(k)
        for k in ("evr", "profile", "target", "branch", "workdir")
    ):
        return previous
    return None


def stale(item, data):
    return any(
        item["snapshot"].get(k) != data.get(k)
        for k in (
            "root",
            "head",
            "branch",
            "target",
            "index_id",
            "package",
            "evr",
            "profile",
            "workdir",
            "config",
        )
    )


def status(args, ui=None):
    root = repository(args.directory)
    command = ("gearflow status " if ui else "gearflow ml status ") + shlex.quote(
        str(root)
    )
    data, changes, reason = inspect(root)
    result = {
        k: data[k]
        for k in (
            "package",
            "evr",
            "spec",
            "branch",
            "target",
            "profile",
            "layout",
            "checkpoint",
            "expected_tag",
        )
        if k in data
    }
    result.update(
        index=len(changes["staged"]),
        worktree=len(changes["tracked"]),
        untracked=len(changes["untracked"]),
        merge=changes["merge"],
    )
    if changes["conflicts"]:
        result.update(
            page(
                changes["conflicts"],
                args.limit,
                args.offset,
                command=command,
            )
        )
    elif changes["staged"] or changes["tracked"]:
        paths = [
            {"path": p, "source": scope}
            for scope in ("staged", "tracked")
            for p in changes[scope]
        ]
        result.update(
            page(
                paths,
                args.limit,
                args.offset,
                "changes",
                command,
            )
        )
    if "package" in data and (item := last_attempt(data)):
        snapshot = item["snapshot"]
        matches = (
            bool(data.get("index_id")) and snapshot.get("index_id") == data["index_id"]
        )
        worktree_matches = matches
        if changes["tracked"]:
            worktree_matches = False
            tree = snapshot.get("tree", "")
            if not matches and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", tree):
                with private_index(root) as env:
                    diff = execute(
                        root,
                        "git",
                        "diff",
                        "--quiet",
                        "--no-ext-diff",
                        "--no-textconv",
                        tree,
                        "--",
                        env={**env, "GIT_ALLOW_PROTOCOL": ""},
                    )
                    worktree_matches = (
                        diff.returncode == 0 if diff.returncode in (0, 1) else None
                    )
            if matches:
                result["warning"] = "unchanged_index"
        result["last"] = dict(
            run=item["run"],
            status=item["result"]["status"],
            code=item["result"].get("code"),
            stale=stale(item, data) or bool(reason == "unstaged_changes"),
            index_matches=matches,
            worktree_matches=worktree_matches,
        )
        if result["last"]["status"] == "ok" and changes["tracked"]:
            result["publish_blocker"] = "unstaged_changes"
    if reason:
        result.update(status="blocked", code=reason)
        if data.get("expected_tag"):
            result["next"] = shlex.join(
                ["git", "-C", str(root), "diff", "--", data["spec"]]
            )
    return result


def stamp(work, repo):
    # External hsh invocations recreate the root or touch the build inputs,
    # package database and output directories. Fail closed on missing chroot.
    if not (work / "chroot/usr").is_dir() or (work / "chroot").is_symlink():
        return None
    stamps = []
    for name in (
        ".",
        "pid",
        "chroot",
        "chroot/usr",
        "chroot/.host/sh",
        "chroot/usr/src/RPM",
        "chroot/usr/src/RPM/SPECS",
        "chroot/usr/src/RPM/BUILD",
        "chroot/var/lib/rpm",
        repo,
        "aptbox",
        "aptbox/apt-get",
        "aptbox/etc/apt/sources.list",
    ):
        path = work / name
        try:
            s = path.stat()
        except FileNotFoundError:
            continue
        except PermissionError:
            return None
        stamps.append([name, s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns])
        if name.endswith(("/SPECS", "/rpm")):
            try:
                for child in sorted(path.iterdir()):
                    entry = child.lstat()
                    stamps.append(
                        [child.name, entry.st_ino, entry.st_size, entry.st_ctime_ns]
                    )
            except OSError:
                return None
    return stamps


def full_build_reason(saved, key, before):
    """Return None only when the shared workdir can be reused."""
    old = saved.get("key")
    if key["profile"] == "unknown":
        return "unknown_profile"
    if not isinstance(old, dict):
        return "no_saved_environment"
    if old.get("package") != key["package"]:
        return "package_changed"
    if old.get("requires") != key["requires"]:
        return "build_requires_changed"
    if old != key:
        return "configuration_changed"
    if saved.get("invalid"):
        return saved["invalid"]
    if not before:
        return "missing_chroot"
    if saved.get("stamp") != before:
        return "workdir_changed"
    if not shutil.which("hsh-rebuild"):
        return "missing_rebuild_tool"
    return None


def build(args, ui=None, *, preflight=False):
    import fcntl

    root = repository(args.directory)
    tracked = False
    if ui:
        tracked = ui.select(root, args)
    data, change, reason = inspect(
        root,
        tracked,
        write=not preflight,
        target=args.target,
        validate_profile=preflight,
    )
    skipped = ([] if tracked else change["tracked"]) + change["untracked"]
    if reason:
        paths = change["conflicts"] or change["tracked"]
        command = ("gearflow status " if ui else "gearflow ml status ") + shlex.quote(
            str(root)
        )
        details = page(paths, command=command)
        if "next" not in details:
            details["next"] = {
                "unstaged_changes": "git diff",
                "missing_stored_tags": "git status --short .gear/tags",
            }.get(reason)
        raise Problem(
            reason,
            **details,
            expected_tag=data.get("expected_tag"),
            profile=data["profile"],
            target=data["target"],
            checkpoint=data["checkpoint"],
        )
    if git(root, "rev-parse", "HEAD") != data["head"]:
        raise Problem("stale_snapshot")
    if getattr(args, "guard_unstaged", False) and change["tracked"]:
        latest = last_attempt(data)
        if (
            latest
            and latest["snapshot"].get("target") == data["target"]
            and latest["snapshot"].get("index_id") == data["index_id"]
        ):
            raise Problem(
                "unchanged_index",
                previous=latest["run"],
                next=shlex.join(["git", "-C", str(root), "diff"]),
                **page(change["tracked"]),
            )
    work = external(Path(data["workdir"]))
    if work == root or work in root.parents:
        raise Problem("unsafe_path", evidence=str(work))
    marker = state_dir() / ("hasher-" + digest(str(work)) + ".json")
    # Preview the same plan without reserving or creating a workdir.
    marker_guard = nullcontext() if preflight else lock(marker)
    with marker_guard, nullcontext() if preflight else workdir_lock(work):
        key = {
            k: data[k]
            for k in (
                "package",
                "evr",
                "target",
                "profile",
                "config",
                "requires",
                "workdir",
            )
        }
        # Both mkaptbox and the RPM/SRPM output paths follow --repo.
        # Include it in the key to invalidate pre-isolation aptboxes.
        target = data["target"].lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", target):
            raise Problem("invalid_target", "needs_input", next="--target p11")
        if target != "sisyphus":
            repo = work / ("repo." + target)
            if repo.is_symlink():
                raise Problem("unsafe_path", evidence=str(repo))
            key["repo"] = str(repo)
        repo_name = key.get("repo", "repo")
        before = stamp(work, repo_name)
        why = full_build_reason(read(marker), key, before)
        reuse = why is None
        if args.mode == "hsh-rebuild" and not reuse:
            raise Problem("incompatible_chroot", builder_reason=why, next="--mode hsh")
        builder = "hsh-rebuild" if reuse and args.mode != "hsh" else "hsh"
        if args.mode == "hsh":
            why = "requested"
        executables = {}
        for name in ("gear", builder):
            executable = shutil.which(name)
            if not executable:
                raise Problem("missing_tool", evidence=name)
            # execvp may silently fall through to a different PATH entry
            # when the selected program has a missing shebang interpreter.
            executables[name] = str(Path(executable).absolute())
        if preflight:
            plan = {
                k: data[k]
                for k in (
                    "package",
                    "evr",
                    "spec",
                    "layout",
                    "head",
                    "branch",
                    "profile",
                    "target",
                    "checkpoint",
                )
            }
            plan.update(
                builder=builder,
                builder_reason=why,
                index=len(change["staged"]),
                worktree=len(change["tracked"]),
                untracked=len(change["untracked"]),
            )
            if not valid_layout(root, data):
                plan["publish_blocker"] = "invalid_layout"
            if data["profile"] == "unknown":
                plan["warning"] = "unknown_profile"
            if skipped:
                plan.update(skipped=skipped[:5], skipped_count=len(skipped))
            return plan
        oid = data["head"]
        if data["tree"] != git(root, "rev-parse", oid + "^{tree}"):
            oid = git(
                root,
                "commit-tree",
                data["tree"],
                "-p",
                oid,
                "-m",
                "gearflow build snapshot",
            )
        data["oid"] = oid
        cmd = [
            executables["gear"],
            "--tree-ish=" + oid,
            "--hasher",
            "--",
            executables[builder],
            "--workdir=" + str(work),
            "--no-wait-lock",
        ]
        cmd.extend(HSH_OPTIONS)
        if "repo" in key:
            cmd.append("--repo=" + key["repo"])
            if data.get("repo_arch"):
                cmd.extend(
                    [
                        "--repo-bin=" + str(repo / data["repo_arch"] / "RPMS.hasher"),
                        "--repo-src=" + str(repo / "SRPMS.hasher"),
                    ]
                )
        if builder == "hsh":
            cmd.append("--lazy-cleanup")
            if args.target:
                cmd.append("--apt-config=" + data["apt_config"])
        previous = prior_result(data)
        run, path, output = allocate(data["package"])
        item = dict(
            run=run,
            log=str(path),
            snapshot=data,
            builder=builder,
            builder_reason=why,
            skipped=skipped,
            result=dict(status="unknown", code="unfinished"),
        )
        with output:
            fcntl.flock(output, fcntl.LOCK_EX | fcntl.LOCK_NB)
            save(marker, dict(key=key, invalid="previous_unfinished"))
            save(path.with_suffix(".json"), item)
            progress = ui.start(data, builder, path, args.tee, why) if ui else None
            start = time.monotonic()
            try:
                rc = run_build_command(
                    cmd,
                    root,
                    output,
                    env=environment(),
                    stop_on_signal=True,
                    tee=bool(ui and args.tee),
                    clean_tee=True,
                    progress=progress,
                )
            except BuildInterrupted as exc:
                rc = exc.status
            except KeyboardInterrupt:
                rc = 130
            except OSError as exc:
                rc = None
                result = dict(
                    status="error", code="launch_failed", evidence=exc.strerror
                )
                output.write((str(exc) + "\n").encode("utf-8", "replace"))
        item["duration"] = round(time.monotonic() - start, 2)
        if rc is not None:
            result = analyze(path, rc, limit=120, metadata=item)
            if previous and same_failure(result, previous["result"]):
                result["same_as"] = previous["run"]
        item["result"] = result
        save(path.with_suffix(".json"), item)
        after = stamp(work, repo_name)
        if (
            after
            and (reuse or before != after)
            and result["status"] not in ("interrupted", "unknown")
            and not result.get("cause_unknown")
            and result.get("phase") not in ("dependencies", "environment")
            and (
                rc == 0 or result.get("phase") in ("build", "check", "install", "files")
            )
        ):
            save(marker, dict(key=key, stamp=after))
        else:
            invalid = "previous_" + result.get("code", "unknown")
            if result.get("cause_unknown") or result["status"] == "unknown":
                invalid = "previous_unknown"
            elif result["status"] == "interrupted":
                invalid = "previous_interrupted"
            elif not after:
                invalid = "missing_chroot"
            elif not reuse and before == after:
                invalid = "unverified_chroot"
            save(marker, dict(key=key, invalid=invalid))
        reply = result
        if (
            getattr(args, "delta", False)
            and previous
            and previous["snapshot"].get("config") == data["config"]
        ):
            from .retry import delta_reply

            reply = delta_reply(result, previous)
        answer = dict(run=run, builder=builder, **reply)
        if args.target:
            answer["target"] = args.target
            if ui and data["branch"] != args.target:
                answer["local_only"] = True
        if why and (previous or why != "no_saved_environment"):
            answer["builder_reason"] = why
        if result["status"] == "ok" or ui:
            answer.update(package=data["package"], evr=data["evr"])
        if ui or args.log_path:
            answer["log"] = str(path)
        if ui and tracked:
            answer["temporary"] = change["tracked"]
        elif ui and change["tracked"]:
            answer["publish_blocker"] = "unstaged_changes"
        if skipped:
            answer.update(skipped=skipped[:5], skipped_count=len(skipped))
        if reply.get("files"):
            command = ("gearflow explain " if ui else "gearflow ml explain ") + run
            answer.update(page(result["files"], command=command))
        if len(skipped) > 5:
            answer["skipped_remaining"] = len(skipped) - 5
            prefix = "gearflow explain" if ui else "gearflow ml explain"
            answer["skipped_next" if "next" in answer else "next"] = (
                f"{prefix} {run} --source skipped --offset 5"
            )
        return answer
