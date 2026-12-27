import json
import os
import pty
import signal
import subprocess
import sys
import time

from tests.test_split_workflow import SplitWorkflowTest


class ShortFixture(SplitWorkflowTest):
    def setUp(self):
        super().setUp()
        self.logs = self.tool_dir / "logs"
        self.work = self.tool_dir / "work"
        self.env.update(
            GEARFLOW_LOG_ROOT=str(self.logs),
            GEARFLOW_WORKDIR=str(self.work),
            GEARFLOW_PROFILE="sisyphus",
            XDG_STATE_HOME=str(self.tool_dir / "state"),
            NO_COLOR="1",
            COLUMNS="19",
        )
        self.tool(
            "gear",
            """
case "$1" in --tree-ish=*) ;; *) exit 71;; esac
oid=${1#*=}
git show "$oid:altlinux/demo.spec" > "$GEARFLOW_TEST_TRACE.spec"
printf '%s\\n' "$oid ${4##*/}" >> "$GEARFLOW_TEST_TRACE"
shift 3
exec "$@"
""",
        )
        for command in ("hsh", "hsh-rebuild"):
            self.tool(
                command,
                """
mkdir -p "$GEARFLOW_WORKDIR/chroot/usr"
if [ -n "${LOG_FIXTURE:-}" ]; then cat "$LOG_FIXTURE"
else echo 'Wrote: /demo.rpm'; echo 'sisyphus_check: passed' >&2; fi
exit "$GEARFLOW_TEST_BUILD_RC"
""",
            )

    def ml(self, *args, exit_code=0):
        proc = self.command("ml", *args)
        self.assertEqual(proc.returncode, exit_code, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        self.assertNotIn("\x1b", proc.stdout)
        data = json.loads(proc.stdout)
        self.assertEqual(data["v"], 1)
        return data

    def staged(self):
        self.initial_package()
        self.git("add", "source.txt")


class SnapshotTests(ShortFixture):
    def test_narrow_terminal_progress_no_ansi(self):
        self.staged()
        self.tool(
            "hsh", "echo 'Executing: %build'; sleep 0.6; echo 'sisyphus_check: passed'"
        )
        master, slave = pty.openpty()
        env = self.env.copy()
        env.pop("CI", None)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "gearflow", "build"],
                cwd=self.repo,
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                timeout=10,
            )
            output = os.read(master, 65536).decode()
        finally:
            os.close(slave)
            os.close(master)
        self.assertEqual(proc.returncode, 0, output)
        self.assertRegex(output, r"\r\d+s ")
        self.assertNotIn("\x1b", output)
        self.assertIn("b1 OK", output)

    def test_unknown_profile_and_lost_chroot_force_full_build(self):
        self.staged()
        self.env.pop("GEARFLOW_PROFILE")
        self.env["HOME"] = str(self.tool_dir)
        self.assertEqual(self.ml("status")["profile"], "unknown")
        for _ in range(2):
            self.assertEqual(self.ml("build")["builder"], "hsh")
        config = self.tool_dir / ".hasher/config"
        config.parent.mkdir()
        config.write_text('apt_config="$HOME/.hasher/p11-config"\n')
        status = self.ml("status", exit_code=3)
        self.assertEqual((status["branch"], status["profile"]), ("sisyphus", "p11"))
        self.assertTrue(status["last"]["stale"])
        self.env["TARGET_BRANCH"] = "p11"
        self.ml("build")
        (self.work / "chroot/usr").rmdir()
        (self.work / "chroot").rmdir()
        self.assertEqual(
            self.ml("build", "--mode", "hsh-rebuild", exit_code=3)["code"],
            "incompatible_chroot",
        )
        self.assertEqual(self.ml("build")["builder"], "hsh")

    def test_missing_stored_tags_and_unsafe_log_root(self):
        self.update_package()
        self.assertEqual(self.ml("build", exit_code=3)["code"], "missing_stored_tags")
        self.write(".gear/tags/list", "fixture\n")
        self.git("add", ".gear/tags")
        self.env["GEARFLOW_LOG_ROOT"] = str(self.repo / "logs")
        self.assertEqual(self.ml("build", exit_code=3)["code"], "unsafe_path")
        self.assertFalse((self.repo / "logs").exists())
        self.assertFalse(self.calls())

    def test_redirected_choice_does_not_consume_stdin(self):
        self.staged()
        self.write("source.txt", "unstaged")
        result = self.command("build", input="t\n")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertNotIn("\r", result.stdout)
        self.assertFalse(self.calls())
        self.assertSuccess(self.command("build", "--staged", input=""))
        self.assertEqual(self.git("show", ":source.txt"), "prepared source")

    def test_exact_index_and_read_only_status(self):
        self.staged()
        spec = "altlinux/demo.spec"
        original = (self.repo / spec).read_text()
        self.write(spec, original.replace("1.0", "1.1"))
        self.git("add", spec)
        self.write(spec, original.replace("1.0", "2.0"))
        self.write(".gear/rules", "bad rules\n")
        self.write("demo.pid", "1")
        self.write(spec + "~", "backup")
        before = (self.repo / ".git/index").read_bytes()
        head = self.git("rev-parse", "HEAD")
        status = self.ml("status")
        self.assertEqual(status["evr"], "1.1-alt1")
        self.assertFalse(self.logs.exists())
        self.assertSuccess(self.command("status"))
        result = self.ml("build", "--staged", "--log-path")
        self.assertEqual(result["builder"], "hsh")
        self.assertEqual(len(result["skipped"]), 4)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)
        self.assertEqual(
            (self.tool_dir / "calls.spec").read_text(), original.replace("1.0", "1.1")
        )
        self.assertFalse(self.ml("status")["last"]["stale"])
        self.assertEqual(self.ml("explain", result["run"])["log"], result["log"])
        self.git("add", spec)
        self.assertTrue(self.ml("status")["last"]["stale"])

    def test_workdir_switch_and_external_change(self):
        self.staged()
        self.assertEqual(self.ml("build")["builder"], "hsh")
        self.assertEqual(self.ml("build")["builder"], "hsh-rebuild")
        (self.work / "chroot/external").touch()
        self.assertEqual(self.ml("build")["builder"], "hsh")
        for package in ("other", "demo"):
            self.write(
                "altlinux/demo.spec", f"Name: {package}\nVersion: 1.0\nRelease: alt1\n"
            )
            self.git("add", "altlinux/demo.spec")
            self.assertEqual(self.ml("build")["builder"], "hsh")
        self.env["GEARFLOW_PROFILE"] = "p11"
        self.assertEqual(self.ml("build", exit_code=3)["code"], "profile_mismatch")
        self.assertEqual(len(self.calls()), 5)

    def test_clean_head_unstaged_only_and_templates(self):
        self.staged()
        self.commit()
        self.ml("build")
        self.assertEqual(self.calls()[0].split()[0], self.git("rev-parse", "HEAD"))
        self.write(".gear/rules", "specsubst: hash\n")
        self.assertEqual(self.ml("build", exit_code=3)["code"], "unstaged_changes")
        self.git("add", ".gear/rules")
        self.assertEqual(self.ml("build", exit_code=3)["code"], "unsafe_snapshot")
        self.assertEqual(len(self.calls()), 1)

    def test_interruption_and_competing_build(self):
        self.staged()
        self.tool("hsh", "echo started; exec sleep 40")
        with subprocess.Popen(
            [sys.executable, "-m", "gearflow", "ml", "build"],
            cwd=self.repo,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                for _ in range(300):
                    if self.calls() or proc.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertEqual(self.ml("build", exit_code=3)["code"], "busy")
                self.env["XDG_STATE_HOME"] = str(self.tool_dir / "different-state")
                self.assertEqual(self.ml("build", exit_code=3)["code"], "busy")
            finally:
                proc.send_signal(signal.SIGINT)
                out, err = proc.communicate(timeout=6)
        self.assertEqual(proc.returncode, 130, out + err)
        self.assertEqual(json.loads(out)["code"], "interrupted")
        self.assertEqual(self.ml("status")["last"]["status"], "interrupted")

    def test_argument_errors(self):
        for args in (
            ("build", "--mode", "oops"),
            ("info", "bad"),
            ("explain",),
            ("status", "--help"),
        ):
            self.assertEqual(self.ml(*args, exit_code=2)["code"], "arguments")
        self.assertIn("build", self.ml("info")["operations"])
        self.assertIn("unpackaged", self.ml("info", "build")["codes"])
