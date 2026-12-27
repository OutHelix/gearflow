"""Manual integration check for a disposable ALT container with a configured builder.

Uses real local RPM builds. No signing, publication or Girar commands.
The scratch directory and chroot are left in the container for inspection.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SPEC = """Name: gf-demo
Version: 1.0
Release: alt1
Summary: From index
License: MIT
Group: Development/Other
Source: %name-%version.tar
BuildArch: noarch

%description
Gearflow local fixture.

%prep
%setup

%build
cat payload

%install
install -Dpm644 payload %buildroot%_datadir/%name/payload

%files
%_datadir/%name

%changelog
* Thu Jan 01 2026 Gearflow Test <builder@altlinux.org> 1.0-alt1
- Initial local test.
"""


def main():
    if os.geteuid() == 0 or not Path("/.dockerenv").exists():
        sys.exit("Run as an ordinary hasher user in a disposable ALT Docker container.")
    base = Path(tempfile.mkdtemp(prefix="gf-alt-", dir=Path.home()))
    print("Scratch directory", base, flush=True)
    root = base / "package"
    root.mkdir()
    env = dict(
        os.environ,
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GEARFLOW_WORKDIR=str(base / "work"),
        GEARFLOW_LOG_ROOT=str(base / "logs"),
        XDG_STATE_HOME=str(base / "state"),
    )
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(name, None)

    def call(*args, expected=0):
        proc = subprocess.run(
            args,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=600,
        )
        if proc.returncode != expected:
            raise RuntimeError((args, proc.returncode, proc.stdout, proc.stderr))
        return proc.stdout.strip()

    def git(*args):
        return call("git", *args)

    def ml(*args, expected=0):
        raw = call(sys.executable, "-m", "gearflow", "ml", *args, expected=expected)
        print(raw, flush=True)
        return json.loads(raw)

    git("init", "-b", "sisyphus")
    git("config", "user.name", "Gearflow Test")
    git("config", "user.email", "builder@altlinux.org")
    (root / "payload").write_text("upstream-v1\n")
    git("add", "payload")
    git("commit", "-m", "upstream")
    git("tag", "-a", "--no-sign", "v1.0", "-m", "unsigned local source")
    (root / ".gear").mkdir()
    (root / "altlinux").mkdir()
    rules = root / ".gear/rules"
    rules.write_text("spec: altlinux/demo.spec\ntar: v@version@:.\n")
    spec = root / "altlinux/demo.spec"
    spec.write_text(SPEC.replace("From index", "From HEAD"))
    git("add", ".gear", "altlinux")
    call("gear-store-tags", "-acv")
    git("commit", "-m", "package")
    git("tag", "-d", "v1.0")
    head = git("rev-parse", "HEAD")
    rules.write_text("spec: invalid.spec\n")
    (root / ".gear/tags/list").write_text("invalid\n")
    (root / "extra.pid").touch()
    spec.with_suffix(".spec~").touch()
    index = root / ".git/index"

    def build(content, expected=0):
        spec.write_text(content)
        git("add", "altlinux/demo.spec")
        spec.write_text("invalid\n")
        (root / "payload").touch()
        before = index.read_bytes()
        reply = ml("build", "--log-path", expected=expected)
        assert before == index.read_bytes() and git("rev-parse", "HEAD") == head
        assert reply["skipped_count"] == 5
        return reply

    first = build(SPEC)
    assert first["builder"] == "hsh" and first["rpms"] == 1
    assert "upstream-v1" in Path(first["log"]).read_text()
    (rpm,) = (base / "work/repo").glob("*/RPMS.hasher/gf-demo-*.noarch.rpm")
    assert call("rpm", "-qp", "--qf", "%{SUMMARY}", str(rpm)) == "From index"
    assert ml("status")["publish_blocker"] == "unstaged_changes"
    assert build(SPEC)["builder"] == "hsh-rebuild"
    failed = build(SPEC.replace("%files", "%check\nfalse\n\n%files"), 1)
    assert failed["code"] == "check_failed" and "check" not in failed
    extra = "install -Dpm644 payload %buildroot%_datadir/unowned.txt"
    blocked = build(SPEC.replace("%files", extra + "\n\n%files"), 3)
    assert blocked["code"] == "unpackaged" and blocked["files"] == [
        "/usr/share/unowned.txt"
    ]
    assert blocked["rc"] == 0 and blocked["check"] == "passed"
    missing = build(SPEC.replace("%files", "%files\n%_datadir/absent.txt"), 1)
    assert missing["code"] == "file_not_found"
    assert build(SPEC)["rpms"] == 1
    print("Real Gear and hasher checks passed.")


if __name__ == "__main__":
    main()
