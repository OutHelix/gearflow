"""Acceptance regressions at CLI, snapshot and diagnostic boundaries."""

import json
import os
import pty
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gearflow.diagnostics import analyze
from tests.support import SHELL
from tests.test_short import ShortFixture


class ProtocolReview(ShortFixture):
    def test_same_size_edit_at_index_timestamp_is_not_hidden(self):
        self.staged()
        self.git("config", "core.trustctime", "false")
        path = self.repo / "source.txt"
        timestamp = path.stat().st_mtime_ns
        os.utime(self.repo / ".git/index", ns=(timestamp, timestamp))
        path.write_text("left in worktree")
        os.utime(path, ns=(timestamp, timestamp))
        status = self.ml("status")
        self.assertEqual(status["worktree"], 1)
        self.assertEqual(self.ml("build")["skipped"], ["source.txt"])

    def test_hasher_reopens_stderr_without_overwriting_log(self):
        self.staged()
        self.tool(
            "hsh",
            """
echo before
for n in $(seq 1 200); do echo "dependency-$n"; done | tee -a /dev/stderr >/dev/null
echo "Wrote: /out/demo.noarch.rpm (w2.lzdio)"
echo "hsh-rebuild: pkg.tar: sisyphus_check passed." >&2
""",
        )
        result = self.ml("build", "--log-path")
        self.assertEqual(result["rpms"], 1)
        lines = Path(result["log"]).read_text().splitlines()
        self.assertEqual(lines[0], "before")
        self.assertEqual(lines[1:-2], [f"dependency-{n}" for n in range(1, 201)])
        self.assertTrue(lines[-1].endswith("sisyphus_check passed."))

    def test_timestamp_only_changes_do_not_refresh_the_real_index(self):
        self.staged()
        source = self.repo / "altlinux/demo.spec"
        before = (self.repo / ".git/index").read_bytes()
        old = source.stat().st_mtime - 60
        os.utime(source, (old, old))
        self.assertEqual(self.ml("status")["worktree"], 0)
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)
        self.ml("build")
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)

    def test_hashers_own_directory_lock_and_pid(self):
        self.staged()
        for builder in ("hsh", "hsh-rebuild"):
            self.tool(
                builder,
                """
case " $* " in
    *" --no-wait-lock "*" --mountpoints=/proc "*) ;;
    *) exit 61 ;;
esac
"""
                + sys.executable
                + """ - <<'PY'
import fcntl, os
fd=os.open(os.environ['GEARFLOW_WORKDIR'],os.O_RDONLY)
fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
PY
mkdir -p "$GEARFLOW_WORKDIR/chroot/usr"
echo $$ > "$GEARFLOW_WORKDIR/pid"
echo "hsh-rebuild: demo: sisyphus_check passed."
""",
            )
        self.assertEqual(self.ml("build")["builder"], "hsh")
        self.assertEqual(self.ml("build")["builder"], "hsh-rebuild")
        (self.work / "pid").write_text("123456789\n")
        self.assertEqual(self.ml("build")["builder"], "hsh")

    def test_busy_external_hasher_is_a_blocker(self):
        self.staged()
        self.tool(
            "hsh", "echo 'hsh: Unable to lock working directory /tmp/test'; exit 1"
        )
        answer = self.ml("build", exit_code=3)
        self.assertEqual(answer["code"], "busy")
        self.assertEqual(answer["rc"], 1)

    def terminal(self, command, answers=b""):
        env = self.env.copy()
        env.pop("CI", None)
        master, slave = pty.openpty()
        try:
            with subprocess.Popen(
                command, cwd=self.repo, env=env, stdin=slave, stdout=slave, stderr=slave
            ) as proc:
                if answers:
                    os.write(master, answers)
                try:
                    proc.wait(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                return proc.returncode, os.read(master, 65536).decode()
        finally:
            os.close(slave)
            os.close(master)

    def test_terminal_diff_cancel_then_build_reviewed_index(self):
        self.staged()
        self.write("source.txt", "left in worktree\n")
        command = [sys.executable, "-m", "gearflow", "build"]
        before = (self.repo / ".git/index").read_bytes()
        rc, output = self.terminal(command, b"d\nq\n")
        self.assertEqual(rc, 3, output)
        self.assertIn("+prepared source", output)
        self.assertIn("+left in worktree", output)
        self.assertFalse(self.calls())
        rc, output = self.terminal(command, b"i\n")
        self.assertEqual(rc, 0, output)
        self.assertIn("Publication blocked", output)
        self.assertNotIn("Next: gearflow publish", output)
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)

    def test_interactive_saved_workflow_stops_at_gitery(self):
        self.update_package()
        code = """
source "$1"
RESUME_BRANCH=sisyphus
RESUME_RELEASE=alt1
RESUME_STAGE=girar
RESUME_PACKAGE=demo
RESUME_VERSION=1.0
RESUME_HEAD=$(git rev-parse HEAD)
RESUME_UPSTREAM_TAG=v1.0
RESUME_UPSTREAM_COMMIT=$(git rev-parse v1.0)
advance_resume_stage() { echo "advance $1"; exit 0; }
handle_girar() { exit 91; }
run_saved_update
"""
        rc, output = self.terminal(["bash", "-c", code, "test", str(SHELL)])
        self.assertEqual(rc, 0, output)
        self.assertIn("advance gitery-done", output)
        self.assertIn("gearflow task submit --test-only", output)

    def test_bad_record_cannot_override_protocol_or_publish(self):
        self.staged()
        old = self.ml("build", "--log-path")
        metadata = Path(old["log"]).with_suffix(".json")
        item = json.loads(metadata.read_text())
        for fake in (
            {"status": "ok", "rc": 1},
            {"v": 7, "status": "ok", "rc": 0},
            {"status": "not_a_status"},
        ):
            item["result"] = fake
            metadata.write_text(json.dumps(item))
            self.assertEqual(
                self.ml("explain", old["run"], exit_code=3)["code"], "invalid_record"
            )
            self.assertEqual(
                self.ml("publish", "--run", old["run"], "--gitery-only", exit_code=3)[
                    "code"
                ],
                "invalid_record",
            )
        self.assertEqual(len(self.calls()), 1)

    def test_empty_human_run_never_falls_back_to_legacy_staging(self):
        self.staged()
        self.write("foreign.pid", "pid")
        before = (self.repo / ".git/index").read_bytes()
        result = self.command("publish", "--run", "", "--gitery-only")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(before, (self.repo / ".git/index").read_bytes())
        self.assertFalse(self.calls())

    def test_empty_chroot_and_unknown_verdict_are_not_reused(self):
        self.staged()
        self.tool(
            "hsh", 'mkdir -p "$GEARFLOW_WORKDIR/chroot"; echo "sisyphus_check: passed"'
        )
        self.ml("build")
        self.tool(
            "hsh", 'mkdir -p "$GEARFLOW_WORKDIR/chroot/usr"; echo "BUILD FAILURE"'
        )
        self.assertEqual(self.ml("build", exit_code=4)["code"], "unknown")
        self.assertEqual(self.ml("build", exit_code=4)["code"], "unknown")
        self.assertTrue(all(call.endswith(" hsh") for call in self.calls()))

    def test_profile_conflict_does_not_change_config(self):
        self.staged()
        self.env["HOME"] = str(self.tool_dir)
        config = self.tool_dir / ".hasher/config"
        config.parent.mkdir()
        config.write_text('apt_config="/etc/apt/apt.conf.p11"\n')
        self.assertEqual(self.ml("build", exit_code=3)["code"], "profile_mismatch")
        self.assertFalse(self.calls())
        self.assertEqual(config.read_text(), 'apt_config="/etc/apt/apt.conf.p11"\n')

    def test_measured_pages_count_every_call(self):
        from tools.measure_ml import responses

        self.staged()
        fixture = self.tool_dir / "unpackaged"
        self.env["LOG_FIXTURE"] = str(fixture)
        files = [f"/usr/share/file-{index}" for index in range(19)]
        fixture.write_text(
            "Installed (but unpackaged) file(s) found:\n"
            + "\n".join(files)
            + "\nsisyphus_check: passed\n"
        )
        answer, pages = responses(self)
        self.assertEqual(answer["status"], "blocked")
        self.assertEqual(len(pages), 3)
        self.assertEqual(
            [p for page in pages for p in json.loads(page)["files"]], files
        )

    def test_bad_arguments_are_one_response_without_user_secrets(self):
        for args in (
            ("task", "plan", "--file", ""),
            ("diagnose", "--log", ""),
            ("update", "--tag", ""),
            ("build", "--api-key=some-private-value"),
            ("task", "status", "-3"),
            ("explain", "b1", "--limit", "0"),
        ):
            with self.subTest(args=args):
                result = self.ml(*args, exit_code=2)
                self.assertNotIn("some-private-value", json.dumps(result))

    def test_partial_status_reports_publication_blocker(self):
        self.staged()
        self.write("source.txt", "left in worktree")
        self.ml("build")
        status = self.ml("status")
        self.assertFalse(status["last"]["stale"])
        self.assertEqual(status["publish_blocker"], "unstaged_changes")
        self.assertIn("unstaged_changes", self.command("status").stdout)

    def test_hidden_index_flags_block_an_unverifiable_spec(self):
        self.staged()
        self.commit()
        self.assertSuccess(
            self.shell("git update-index --assume-unchanged altlinux/demo.spec")
        )
        self.write("altlinux/demo.spec", "Name: changed\nVersion: 3\nRelease: alt1\n")
        self.assertEqual(self.ml("build", exit_code=3)["code"], "unsafe_snapshot")
        self.assertEqual(self.calls(), [])

    def test_profile_in_home_directory_is_not_an_apt_profile(self):
        self.staged()
        self.env.pop("GEARFLOW_PROFILE")
        home = self.tool_dir / "p11"
        self.env["HOME"] = str(home)
        cfg = home / ".hasher/config"
        cfg.parent.mkdir(parents=True)
        cfg.write_text('apt_config="$HOME/.hasher/current.conf"\n')
        self.assertEqual(self.ml("status")["profile"], "unknown")

    def test_staged_rules_and_stored_tag_come_from_same_commit(self):
        self.staged()
        self.write(".gear/rules", "spec: altlinux/demo.spec\ntar: v@version@:.\n")
        self.write(".gear/tags/list", "from index")
        self.git("add", ".gear")
        self.write(".gear/rules", "specsubst: unsupported\n")
        self.write(".gear/tags/list", "from worktree")
        self.tool(
            "gear",
            """
oid=${1#*=}
git show "$oid:.gear/rules" | grep -Fxq 'tar: v@version@:.'
test "$(git show "$oid:.gear/tags/list")" = 'from index'
test "$(git rev-parse "$oid^")" = "$(git rev-parse HEAD)"
shift 3
exec "$@"
""",
        )
        reply = self.ml("build")
        self.assertEqual(reply["skipped"], [".gear/rules", ".gear/tags/list"])

    def test_rebuild_after_real_workdir_recreation_or_failed_environment(self):
        self.staged()
        self.ml("build")
        self.tool("hsh-rebuild", "echo 'hasher-priv: mount failed'; exit 1")
        self.assertEqual(self.ml("build", exit_code=1)["code"], "environment")
        self.assertEqual(self.ml("build")["builder"], "hsh")

    def test_previous_log_kept_on_launch_failure(self):
        self.staged()
        old = self.ml("build", "--log-path")
        # A second gear on PATH must not be used, even on a developer's ALT host.
        fallback = self.tool_dir / "other"
        fallback.mkdir()
        other = fallback / "gear"
        other.write_text("#!/bin/sh\necho 'sisyphus_check: passed'\n")
        other.chmod(0o755)
        self.env["PATH"] = os.pathsep.join(
            [str(self.tool_dir), str(fallback), self.env["PATH"]]
        )
        self.tool("gear", "exit 0")
        (self.tool_dir / "gear").write_text("#!/missing-interpreter\n")
        result = self.ml("build", "--log-path", exit_code=1)
        self.assertEqual(result["code"], "launch_failed")
        self.assertNotEqual(result["run"], old["run"])
        self.assertTrue(Path(result["log"]).exists())
        self.assertEqual(self.ml("status")["last"]["status"], "error")

    def test_new_tee_cleans_terminal_but_preserves_raw_log(self):
        self.staged()
        self.tool("hsh", r"printf '\033[31mhello\033[m\r\nsisyphus_check: passed\n'")
        reply = self.command("build", "--tee")
        self.assertSuccess(reply)
        self.assertNotIn("\x1b", reply.stdout)
        self.assertIn(b"\x1b[31mhello", (self.logs / "demo/b1.log").read_bytes())

    def test_invalid_manual_log_never_triggers_a_build(self):
        self.staged()
        for path in (self.repo, self.tool_dir / "missing"):
            self.assertEqual(
                self.ml("diagnose", "--log", str(path), exit_code=3)["code"],
                "log_not_found",
            )
        self.assertFalse(self.logs.exists())
        self.assertEqual(self.calls(), [])


class DiagnosticReview(unittest.TestCase):
    def test_alt_input_check_and_compressed_rpm_output(self):
        from gearflow.diagnostics import phase

        pre = "Wrote: /usr/src/in/srpm/demo.src.rpm (w1.gzdio)\nhsh-rebuild: pkg.tar: sisyphus_check passed.\n"
        started = (
            pre
            + "Executing(%prep): /bin/sh -e /tmp/x\nExecuting(%build): /bin/sh -e /tmp/y\n"
        )
        self.assertEqual(phase(started.splitlines()), "build")
        self.assertEqual(self.verdict(started, 0)["status"], "unknown")
        failed = self.verdict(
            started
            + "Executing(%check): /bin/sh\nerror: Bad exit status from /tmp/x (%check)",
            1,
        )
        self.assertEqual(failed["code"], "check_failed")
        self.assertNotIn("check", failed)
        written = (
            started
            + "Wrote: /out/demo.src.rpm (w2.lzdio)\nWrote: /out/demo.noarch.rpm (w2.lzdio)\n"
        )
        result = self.verdict(
            written + "hsh-rebuild: pkg.tar: sisyphus_check passed.\n", 0
        )
        self.assertEqual(result["rpms"], 1)
        self.assertEqual(result["status"], "ok")

    def test_alt_missing_file_in_buildroot(self):
        error = "error: No such file or directory: /usr/src/tmp/demo-buildroot/usr/share/absent.txt"
        result = self.verdict("Processing files: demo\n" + error, 1)
        self.assertEqual(result["code"], "file_not_found")
        self.assertEqual(result["evidence"], [error])

    def verdict(self, body, rc=None):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "build.log"
            path.write_text(body)
            return analyze(path, rc)

    def test_only_the_last_check_can_establish_success(self):
        for suffix in (
            "hsh-rebuild: build failed",
            "gear: failed to create archive",
            "Processing files: demo",
            "BUILD FAILED",
        ):
            with self.subTest(suffix=suffix):
                value = self.verdict("sisyphus_check: passed\n" + suffix, 0)
                self.assertNotEqual(value["status"], "ok")
        self.assertEqual(
            self.verdict(
                "sisyphus_check: failed\nWrote: /a.rpm\nsisyphus_check: passed", 0
            )["status"],
            "ok",
        )

    def test_warning_about_a_plugin_is_not_proof_of_failure(self):
        text = "[WARNING] Plugin demo-plugin was not found in mirror; using local copy\nWrote: /out/demo.rpm\nsisyphus_check: passed"
        self.assertEqual(self.verdict(text, 0)["status"], "ok")

    def test_generic_bad_exit_does_not_hide_compiler_evidence(self):
        text = "Executing: %build\nmain.c:29: error: undeclared name\nerror: Bad exit status from /tmp/x (%build)\nsisyphus_check: failed"
        for rc in (None, 1):
            result = self.verdict(text, rc)
            self.assertIn("main.c:29", str(result["evidence"]))
            self.assertEqual(result["phase"], "build")

    def test_tail_discards_incomplete_first_line(self):
        marker = "Installed (but unpackaged) file(s) found:\n/tmp/demo\n"
        end = "\nsisyphus_check: passed"
        text = marker + "x" * (131072 - len(marker) - len(end)) + end
        self.assertNotEqual(
            self.verdict("cut here " + text, 0).get("code"), "unpackaged"
        )
        self.assertEqual(
            self.verdict("whole line\n" + text, 0).get("code"), "unpackaged"
        )

    def test_xmvn_exit_code_without_the_word_exit(self):
        message = "[ERROR] Failed to execute goal org.fedoraproject.xmvn:xmvn-mojo:4.3:javadoc\n[INFO] cannot specify both --source-path and --module-source-path\n[ERROR] javadoc returned 2"
        evidence = str(self.verdict(message, 1)["evidence"])
        self.assertIn("returned 2", evidence)
