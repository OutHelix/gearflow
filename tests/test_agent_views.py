import json
import select
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

from tests.test_short import ShortFixture


class AgentViews(ShortFixture):
    def test_explain_last_is_local_and_no_writes_without_history(self):
        self.staged()
        for args in (("explain", "last"), ("diff",)):
            self.assertEqual(self.ml(*args, exit_code=3)["code"], "run_not_found")
        self.assertFalse(self.logs.exists())
        self.ml("build")
        self.ml("build")
        self.assertEqual(self.ml("explain", "last")["run"], "b2")
        self.assertEqual(self.ml("explain", "b1")["run"], "b1")
        self.assertIn("spec", self.ml("info")["operations"])
        self.assertIn("--path", self.ml("info", "diff")["params"])

    def test_sections_are_literal_numbered_and_paged(self):
        self.staged()
        path = "altlinux/demo.spec"
        text = """Name: demo
Version: 1
Release: alt1
%build
%if 1
echo $(touch unwanted)
%endif
%install
make install
%files
/a
%files -n extra
/b
%changelog
"""
        self.write(path, text)
        self.git("add", path)
        self.write(path, text.replace("echo $(touch unwanted)", "make all"))
        before = (self.repo / ".git/index").read_bytes()
        first = self.ml("spec", "--section", "%build", "--limit", "2")
        self.assertEqual(first["lines"], [[4, "%build"], [5, "%if 1"]])
        last = self.ml(*shlex.split(first["next"])[2:])
        self.assertEqual(last["lines"], [[6, "echo $(touch unwanted)"], [7, "%endif"]])
        self.assertEqual(
            self.ml("spec", "--worktree", "--section", "build")["lines"][2],
            [6, "make all"],
        )
        self.assertEqual(self.ml("spec", "--section", "files")["count"], 4)
        self.assertEqual(
            self.ml("spec", "--section", "check", exit_code=3)["code"],
            "section_not_found",
        )
        self.ml("spec", exit_code=2)
        self.assertEqual(before, (self.repo / ".git/index").read_bytes())
        self.assertFalse((self.repo / "unwanted").exists())
        self.assertFalse(self.logs.exists())
        (self.repo / path).unlink()
        (self.repo / path).symlink_to("/etc/passwd")
        self.ml("spec", "--section", "build", "--worktree", exit_code=3)

    def test_last_while_editing_and_unavailable_snapshot(self):
        self.staged()
        self.ml("build")
        self.write("altlinux/demo.spec", "Name: demo\nVersion: %{new_version}\n")
        self.git("add", "altlinux/demo.spec")
        self.assertEqual(self.ml("explain", "last")["run"], "b1")
        self.assertEqual(self.ml("diff")["files"], ["altlinux/demo.spec"])
        self.assertSuccess(self.command("log", "-f"))
        path = self.logs / "demo/b1.json"
        data = json.loads(path.read_text())
        data["snapshot"]["tree"] = "a" * 40
        path.write_text(json.dumps(data))
        self.assertEqual(self.ml("diff", exit_code=3)["code"], "snapshot_unavailable")
        data["snapshot"]["root"] = "/another/checkout"
        path.write_text(json.dumps(data))
        self.assertEqual(
            self.ml("explain", "last", exit_code=3)["code"], "run_not_found"
        )
        self.assertEqual(
            self.ml("diff", "--run", "b1", exit_code=3)["code"], "wrong_repository"
        )

    def test_diff_against_built_tree_not_head_and_literal_path(self):
        self.staged()
        self.write("star*file", "original\n")
        self.git("add", "star*file")
        self.write("source.txt", "unstaged\n")
        self.ml("build")
        self.assertEqual(self.ml("diff", "--staged")["count"], 0)
        self.assertEqual(self.ml("diff")["files"], ["source.txt"])
        self.write("star*file", "updated\n")
        self.write("star-other-file", "unrelated\n")
        self.git("add", "star-other-file")
        before = (self.repo / ".git/index").read_bytes()
        result = self.ml("diff", "--limit", "1")
        self.assertEqual(result["count"], 3)
        self.assertEqual(result["remaining"], 2)
        self.assertIn("--run b1", result["next"])
        patch = self.ml("diff", "--path", "star*file", "--limit", "20")
        self.assertIn("+updated", patch["lines"])
        self.assertNotIn("+unrelated", patch["lines"])
        self.ml("diff", "--path", "../secret", exit_code=2)
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)
        self.ml("build")
        self.assertEqual(self.ml("diff", "--staged")["count"], 0)
        self.assertEqual(
            self.ml("diff", "--run", "1", "--staged")["files"], ["star-other-file"]
        )

    def test_same_as_matches_only_consecutive_evidence(self):
        self.staged()
        log = self.tool_dir / "fixture"
        self.env.update(LOG_FIXTURE=str(log), GEARFLOW_TEST_BUILD_RC="1")

        def attempt(tmp, reason):
            log.write_text(
                f"FAIL: {reason}\nerror: Bad exit status from /usr/src/tmp/rpmb-tmp.{tmp} (%check)\n"
            )
            return self.ml("build", exit_code=1)

        self.assertNotIn("same_as", attempt("abc", "case_one"))
        self.assertEqual(attempt("def", "case_one")["same_as"], "b1")
        self.assertEqual(self.ml("explain", "last", exit_code=1)["same_as"], "b1")
        self.assertNotIn("same_as", attempt("abc", "case_two"))
        self.env.pop("LOG_FIXTURE")
        self.env["GEARFLOW_TEST_BUILD_RC"] = "0"
        self.assertNotIn("same_as", self.ml("build"))

    def test_same_as_preserves_unpacked_paths(self):
        self.staged()
        for i, path in enumerate(("/a", "/a", "/b")):
            self.tool(
                "hsh" if not i else "hsh-rebuild",
                f"mkdir -p $GEARFLOW_WORKDIR/chroot/usr\necho 'Installed (but unpackaged) file(s) found:'; echo {path}; echo 'sisyphus_check: passed'",
            )
            reply = self.ml("build", exit_code=3)
            self.assertEqual(reply.get("same_as"), "b1" if i == 1 else None)

    def test_log_follow_during_and_after_build(self):
        self.staged()
        self.tool(
            "hsh",
            r"""
printf '\033[31mfirst\033[0m\n\320'
while [ ! -e "$GEARFLOW_TEST_TRACE.finish" ]; do sleep 0.05; done
printf '\257\r\n'
echo last
printf 'sisyphus_check: passed' >&2
""",
        )

        def start(*args):
            return subprocess.Popen(
                [sys.executable, "-m", "gearflow", *args],
                env=self.env,
                cwd=self.repo,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

        with start("ml", "build") as build:
            try:
                for _ in range(250):
                    if (self.logs / "demo/b1.json").exists():
                        break
                    time.sleep(0.02)
                for interrupt in (True, False):
                    with start("log", "-f") as viewer:
                        try:
                            self.assertTrue(
                                select.select([viewer.stdout], [], [], 5)[0]
                            )
                            self.assertEqual(viewer.stdout.readline(), "first\n")
                            if interrupt:
                                viewer.send_signal(signal.SIGINT)
                            else:
                                Path(str(self.trace) + ".finish").touch()
                            output, error = viewer.communicate(timeout=6)
                            self.assertEqual(
                                viewer.returncode, 130 if interrupt else 0, error
                            )
                            if interrupt:
                                self.assertIsNone(build.poll())
                            else:
                                self.assertTrue(
                                    output.startswith(
                                        "Я\nlast\nsisyphus_check: passed\n"
                                    ),
                                    output,
                                )
                        finally:
                            if viewer.poll() is None:
                                viewer.kill()
            finally:
                Path(str(self.trace) + ".finish").touch()
                build.communicate(timeout=6)
        self.assertEqual(build.returncode, 0)
        closed = self.command("log", "b1", "--follow")
        self.assertSuccess(closed)
        self.assertNotIn("\x1b", closed.stdout)
        self.assertIn("last", closed.stdout)
