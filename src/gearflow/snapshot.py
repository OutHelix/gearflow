"""Inspect tracked objects without refreshing or writing the real index."""

import os
import re
import shlex
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .girar import package_name
from .operations import Problem, digest, execute, external, git

SHELL = Path(__file__).with_name("shell") / "main.sh"


def checkpoint(root):
    # Reuse the validated v1/legacy reader. Only these fields cross the boundary.
    data = execute(
        root,
        "bash",
        "-c",
        """
source "$1"
resume_state_exists || exit 42
load_resume_state
printf '%s\\0' "$RESUME_STAGE" "$RESUME_HEAD" "$RESUME_BRANCH" "$RESUME_UPSTREAM_TAG" "$RESUME_VERSION" "$RESUME_PACKAGE" "$RESUME_RELEASE" "$RESUME_UPSTREAM_COMMIT"
""",
        "gearflow",
        str(SHELL),
    )
    if data.returncode == 42:
        return {}
    if data.returncode:
        raise Problem("invalid_checkpoint")
    return dict(
        zip(
            (
                "stage",
                "head",
                "branch",
                "tag",
                "version",
                "package",
                "release",
                "upstream",
            ),
            data.stdout.split("\0"),
        )
    )


@contextmanager
def private_index(root):
    # git diff can refresh cached stat data even with GIT_OPTIONAL_LOCKS=0.
    # Disabling diff.autoRefreshIndex alone would report touch as a content edit.
    with tempfile.TemporaryDirectory(dir=external(Path(tempfile.gettempdir()))) as tmp:
        source = root / git(root, "rev-parse", "--git-path", "index")
        path = Path(tmp) / "index"
        if source.exists():
            # Git compares the timestamp of the index with cached mtimes
            # to detect same-size edits in the same filesystem clock tick.
            shutil.copy2(source, path)
        yield {"GIT_INDEX_FILE": str(path)}


def changes(root):
    def names(*args):
        return list(filter(None, git(root, *args, "-z", env=env).split("\0")))

    with private_index(root) as env:
        index = names(
            "diff", "--no-ext-diff", "--cached", "--name-only", "--no-renames"
        )
        tracked = names("diff", "--no-ext-diff", "--name-only", "--no-renames")
        unknown = names("ls-files", "--others", "--exclude-standard")
        conflicts = names("diff", "--name-only", "--diff-filter=U")
    return dict(
        staged=index,
        tracked=tracked,
        untracked=unknown,
        conflicts=conflicts,
        merge=bool(
            git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD", optional=True)
        ),
    )


def indexed_spec(root, env=None):
    entries = {}
    for line in git(root, "ls-files", "-v", "--stage", "-z", env=env).split("\0"):
        if line:
            meta, name = line.split("\t", 1)
            flag, mode, oid, stage = meta.split()
            if flag.islower() or flag == "S":
                raise Problem("unsafe_snapshot", evidence=name)
            if stage == "0":
                entries[name] = (mode, oid)

    def blob(path):
        if path not in entries or not entries[path][0].startswith("100"):
            raise Problem("missing_file", evidence=path)
        return git(root, "cat-file", "blob", entries[path][1])

    rules = blob(".gear/rules")
    specs = re.findall(r"(?m)^[ \t]*spec[ \t]*:[ \t]*(.*)$", rules)
    if not specs:
        specs = [n for n in entries if n.endswith(".spec") and n.count("/") <= 1]
    if len(specs) != 1 or not shlex.split(specs[0]):
        raise Problem("ambiguous_spec", "needs_input", next=".gear/rules")
    spec = shlex.split(specs[0])[0]
    if spec.startswith("./"):
        spec = spec[2:]
    return spec, blob(spec), rules, entries


def source_name(content):
    match = re.search(r"(?im)^[ \t]*Name[ \t]*:[ \t]*(.*)$", content)
    try:
        return package_name(match[1].strip() if match else "")
    except ValueError:
        raise Problem("unsupported_spec", evidence="Name") from None


def metadata(root, env=None, check_rules=True):
    spec, content, rules, entries = indexed_spec(root, env)

    def field(name, pattern, default=""):
        match = re.search(r"(?im)^[ \t]*" + name + r"[ \t]*:[ \t]*(.*)$", content)
        value = match[1].strip() if match else default
        if not re.fullmatch(pattern, value):
            raise Problem("unsupported_spec", evidence=name)
        return value

    name = source_name(content)
    version = field("Version", r"[a-zA-Z0-9][a-zA-Z0-9._+~^]*")
    release = field("Release", r"[a-zA-Z0-9][a-zA-Z0-9._+~]*")
    epoch = field("Epoch", r"[0-9]*")
    tag = f"{version}-{release}"
    unsafe = re.search(
        r"(?im)^\s*specsubst\s*:|@(?:git[\w-]*|commit[\w-]*|date|tag|tree|hash)@|%\([^)]*\bgit\b|%\{lua:[^}]*\bgit\b",
        rules + "\n" + content,
    )
    if (
        unsafe
        or ".gear-rules" in entries
        or any(
            p.startswith(".gear/") and not m.startswith("100")
            for p, (m, _) in entries.items()
        )
    ):
        raise Problem(
            "unsafe_snapshot", evidence=unsafe[0].strip()[:80] if unsafe else ".gear"
        )
    # Gear resolves named bases and checks the stored tag objects against this
    # commit's ancestry. Never substitute a live local tag for a missing store.
    missing_tags = False
    if check_rules:
        stores = re.findall(r"(?m)^\s*tags\s*:\s*(\S+)", rules) or [
            ".gear/tags",
            ".gear-tags",
        ]
        for directive, args in re.findall(
            r"(?m)^\s*((?:tar|diff|zip)[.\w?]*)\s*:\s*(.*)$", rules
        ):
            for value in shlex.split(args)[: 2 if directive.startswith("diff") else 1]:
                base, sep, _ = value.partition(":")
                if sep and base != "." and not re.fullmatch("[a-fA-F0-9]{40}", base):
                    missing_tags = not any(
                        store.rstrip("/") + "/list" in entries for store in stores
                    )
    return dict(
        package=name,
        evr=(epoch + ":" if epoch else "") + tag,
        tag=tag,
        spec=spec,
        layout="altlinux" if spec.startswith("altlinux/") else "legacy",
        index_id=digest(entries),
        missing_tags=missing_tags,
        requires=digest(
            re.findall(
                r"(?im)^[ \t]*(?:Build(?:PreReq|Requires|Conflicts)|%(?:define|global|if|else|endif|def_with|def_without)).*",
                content.replace("\\\n", " "),
            )
        ),
    )


def build_profile(target):
    """Resolve an explicitly selected hasher profile."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", target):
        raise Problem("invalid_target", "needs_input", next="--target p11")
    path = Path.home() / ".hasher" / ("apt.conf." + target)
    if not path.is_file():
        raise Problem("missing_profile", target=target, evidence=str(path))
    return path


def profile_digest(path, hasher_config, target=None):
    """Fingerprint the same inputs whether hsh or Gearflow selects the profile."""
    contents = path.read_text()
    if target and not re.search(
        r'(?im)(?:^|[;{])\s*(?:(?:Dir|Etc)::)*Source(?:List|Parts)\s+"', contents
    ):
        raise Problem("invalid_profile", target=target, evidence=str(path))

    def settings(text):
        return {
            k.lower(): v for k, v in re.findall(r'(?m)^([\w:.-]+)\s+"([^"]*)";', text)
        }

    # Simple absolute overrides need no subprocess for the default profile.
    # Let APT resolve nested settings, defaults and includes. Explicit targets
    # always go through APT for validation before overriding hasher.
    values = settings(contents)
    if target or not (
        all(
            values.get("dir::etc::source" + key, "").startswith("/")
            for key in ("list", "parts")
        )
        and all(
            re.fullmatch(r'[\w:.-]+\s+"[^"\\]*";', line)
            for line in contents.splitlines()
            if line.strip()
        )
    ):
        try:
            dump = execute("/", "apt-config", "-c", str(path), "dump")
        except FileNotFoundError:
            raise Problem("missing_tool", evidence="apt-config") from None
        if dump.returncode:
            raise Problem("invalid_profile", target=target, evidence=str(path))
        values = settings(dump.stdout)
    base = Path(values.get("dir", "/")) / values.get("dir::etc", "/etc/apt")
    main = values.get("dir::etc::sourcelist")
    parts = values.get("dir::etc::sourceparts", "sources.list.d")
    files = [base / main] if main and main not in ("-", "/dev/null") else []
    if parts and parts not in ("-", "/dev/null"):
        files.extend(sorted((base / parts).glob("*.list")))
    sources = []
    has_rpm = False
    for source in files:
        if not source.is_file():
            raise Problem("missing_sources", target=target, evidence=str(source))
        body = source.read_text()
        sources.append((str(source), body))
        if not target:
            continue
        for line in body.splitlines():
            line = line.partition("#")[0].strip()
            if not line.startswith(("rpm ", "rpm\t")):
                continue
            fields = re.sub(r"\[[^]]*\]", "", line).split()
            suites = "/".join(fields[1:3]).lower().split("/")
            if target.lower() not in suites:
                raise Problem("profile_mismatch", target=target, evidence=str(source))
            has_rpm = True
    if target and not has_rpm:
        raise Problem("missing_sources", target=target, evidence=str(path))
    return digest([hasher_config, str(path.resolve()), contents, sources])


def hasher(target=None, *, validate_profile=False):
    """Only read literal assignments. Never source the user's shell config."""
    config = Path.home() / ".hasher/config"
    text = config.read_text(errors="replace") if config.is_file() else ""

    def literal(name):
        values = re.findall(r"(?m)^\s*" + name + r"=(.*)$", text)
        if values:
            try:
                tokens = shlex.split(values[-1], comments=True)
            except ValueError:
                return ""
            if len(tokens) == 1:
                return (
                    tokens[0]
                    .replace("$HOME", str(Path.home()))
                    .replace("${HOME}", str(Path.home()))
                )
        return ""

    work = os.environ.get("GEARFLOW_WORKDIR") or literal("workdir") or "~/hasher"
    path = Path(work).expanduser()
    if not path.is_absolute() or "$" in work or chr(96) in work:
        raise Problem("unknown_workdir", "needs_input", next="GEARFLOW_WORKDIR")
    # hasher's separate output settings take precedence over --repo.
    overrides = {}
    if re.search(r"(?m)^\s*(?:export\s+)?repo_(?:bin|src)=", text):
        arch = literal("target") or literal("def_target") or os.uname().machine
        overrides["repo_arch"] = (
            arch
            if re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", arch)
            else os.uname().machine
        )
    if target is not None:
        apt = build_profile(target)
        return dict(
            profile=target,
            apt_config=str(apt),
            workdir=str(path.resolve()),
            config=profile_digest(apt, text, target),
            **overrides,
        )
    apt = literal("apt_config")
    profile = os.environ.get("GEARFLOW_PROFILE", "")
    found = set(
        re.findall(
            r"(?i)(?<![a-z0-9])(sisyphus|p\d+|c\d+f?\d*)(?![a-z0-9])", Path(apt).name
        )
    )
    if len(found) == 1 and not any(symbol in apt for symbol in ("$", chr(96))):
        observed = found.pop().lower()
        if profile and profile.lower() != observed:
            raise Problem("profile_mismatch", profile=observed, configured=profile)
        profile = observed
    apt_path = Path(apt).expanduser() if apt else None
    if apt_path and apt_path.is_absolute() and apt_path.is_file():
        fingerprint = profile_digest(
            apt_path, text, profile if validate_profile and profile else None
        )
    elif validate_profile and apt:
        raise Problem("missing_profile", evidence=apt)
    else:
        fingerprint = digest([text, None, profile])
    return dict(
        profile=profile or "unknown",
        workdir=str(path.resolve()),
        config=fingerprint,
        **overrides,
    )


def inspect(root, tracked=False, write=False, target=None, *, validate_profile=False):
    change = changes(root)
    saved = checkpoint(root)
    branch = git(root, "branch", "--show-current") or "detached"
    profile = hasher(target, validate_profile=validate_profile)
    target = target or os.getenv("TARGET_BRANCH") or saved.get("branch", "sisyphus")
    head = git(root, "rev-parse", "--verify", "HEAD", optional=True)
    data = dict(
        root=str(root),
        head=head,
        branch=branch,
        target=target,
        checkpoint=saved.get("stage"),
        saved=saved,
        **profile,
    )
    if change["conflicts"] or change["merge"]:
        try:
            data.update(metadata(root, check_rules=False))
        except Problem:
            if saved:
                data.update(
                    package=package_name(saved["package"]),
                    evr=saved["version"] + "-" + saved["release"],
                )
        return (
            data,
            change,
            "merge_conflict" if change["conflicts"] else "merge_pending",
        )
    if not head:
        return data, change, "missing_head"
    if write:
        with private_index(root) as env:
            if tracked:
                git(root, "add", "-u", "--", ".", env=env)
            data.update(metadata(root, env))
            data["tree"] = git(root, "write-tree", env=env)
    else:
        data.update(metadata(root))
    reason = None
    if data["profile"].lower() not in ("unknown", target.lower()):
        reason = "profile_mismatch"
    elif data["missing_tags"]:
        reason = "missing_stored_tags"
    elif saved and saved["stage"] != "build":
        reason = "checkpoint_pending"
    elif saved and (
        saved["branch"] != branch
        or saved["head"] != head
        or saved["package"] != data["package"]
        or git(
            root,
            "rev-parse",
            "--verify",
            f"refs/tags/{saved['tag']}^{{commit}}",
            optional=True,
        )
        != saved["upstream"]
    ):
        reason = "checkpoint_changed"
    elif saved and saved["version"] + "-" + saved["release"] != data["tag"]:
        # gear-store-tags stages its own files. The updated spec may
        # still be entirely in the working tree after preparation.
        if not tracked and data["spec"] in change["tracked"]:
            data["expected_tag"] = saved["version"] + "-" + saved["release"]
            reason = "unstaged_changes"
        else:
            reason = "checkpoint_changed"
    elif not tracked and change["tracked"] and not change["staged"]:
        reason = "unstaged_changes"
    return data, change, reason


def existing_legacy(root, expected):
    """Allow a rebuild in place, never a new or relocated legacy package."""
    if expected.get("layout") != "legacy" or expected.get("saved"):
        return False
    head = expected["head"]
    if git(root, "diff", "--cached", "--name-only", head, "--", ".gear/rules"):
        return False
    try:
        with private_index(root) as env:
            git(root, "read-tree", head, env=env)
            old = metadata(root, env)
    except Problem:
        return False
    return all(old[k] == expected[k] for k in ("layout", "package", "spec"))


def valid_layout(root, expected):
    if existing_legacy(root, expected):
        return True
    return (
        execute(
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
        ).returncode
        == 0
    )
