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
    def test_build_target_is_local_to_one_invocation(self):
        self.staged()
        self.env["HOME"] = str(self.tool_dir)
        profiles = self.tool_dir / ".hasher"
        profiles.mkdir()
        config = profiles / "config"
        config.write_text('apt_config="$HOME/.hasher/apt.conf.sisyphus"\n')
        before = (
            config.read_bytes(),
            self.git("rev-parse", "HEAD"),
            (self.repo / ".git/index").read_bytes(),
        )
        self.tool("apt-config", 'cat "$2"')
        for branch in ("p11", "c10f2", "sisyphus"):
            (profiles / ("apt.conf." + branch)).write_text(
                f'Dir::Etc::SourceList "{profiles}/sources.list.{branch}";\nDir::Etc::SourceParts "{profiles}/parts";\n'
            )
            (profiles / ("sources.list." + branch)).write_text(
                f"rpm [alt] https://example.invalid {branch}/branch/x86_64 classic\n"
            )
        for builder in ("hsh", "hsh-rebuild"):
            self.tool(
                builder,
                '''echo "$*" >> "$HOME/flags"
mkdir -p "$GEARFLOW_WORKDIR/chroot/usr"
touch "$GEARFLOW_WORKDIR/chroot/usr"
echo "Wrote: /demo.rpm"
echo "sisyphus_check: passed"''',
            )
        args = ("build", "--target", "p11")
        human = self.command(*args)
        self.assertSuccess(human)
        self.assertIn("ALT p11", human.stdout)
        self.assertNotIn("gearflow publish", human.stdout)
        self.assertEqual(self.ml(*args)["builder"], "hsh-rebuild")
        source = profiles / "sources.list.p11"
        source.write_text(source.read_text().replace("classic", "updates"))
        self.assertEqual(self.ml(*args)["builder"], "hsh")
        switched = self.ml("build", "--target", "c10f2")
        self.assertEqual((switched["target"], switched["builder"]), ("c10f2", "hsh"))
        self.assertEqual(self.ml("build")["builder"], "hsh")
        self.ml("build", "--target", "sisyphus")
        flags = (self.tool_dir / "flags").read_text().splitlines()
        for row in flags[:3]:
            self.assertIn("--repo=" + str(self.work / "repo.p11"), row)
        self.assertIn("--repo=" + str(self.work / "repo.c10f2"), flags[3])
        for row in flags[4:]:
            self.assertNotIn("--repo=", row)
        page = self.ml("runs", "--target", "p11", "--limit", "1")
        self.assertEqual(page["count"], 3)
        self.assertEqual(page["runs"][0]["target"], "p11")
        self.assertIn("--target p11", page["next"])
        for op in ("diagnose", "explain"):
            result = self.ml(op, "last", "--target", "p11")
            self.assertEqual((result["run"], result["target"]), ("b3", "p11"))
            self.assertEqual(self.ml(op, "b4")["target"], "c10f2")
            self.assertIn("c10f2", self.command(op, "b4").stdout)
            self.ml(op, "b4", "--target", "p11", exit_code=3)
        self.assertIn("p11", self.command("runs", "--target", "p11").stdout)
        self.assertIn("--apt-config=" + str(profiles / "apt.conf.p11"), flags[0])
        self.assertNotIn("--apt-config", flags[1])
        self.assertIn("--apt-config=" + str(profiles / "apt.conf.c10f2"), flags[3])
        self.assertNotIn("--apt-config", flags[4])
        self.assertNotIn("--target=", str(flags))
        self.assertEqual(
            (
                config.read_bytes(),
                self.git("rev-parse", "HEAD"),
                (self.repo / ".git/index").read_bytes(),
            ),
            before,
        )
        self.assertEqual(self.git("branch", "--show-current"), "sisyphus")
        self.assertIn("Release: alt1", (self.tool_dir / "calls.spec").read_text())
        self.assertIn("--target", self.ml("info", "build")["params"])
        for op in ("runs", "diagnose", "explain"):
            self.assertIn("--target", self.ml("info", op)["params"])
        for shell in ("fish", "bash"):
            self.assertIn("--target", self.command("completion", shell).stdout)

    def test_configured_output_paths_cannot_redirect_a_branch_build(self):
        self.staged()
        self.env.update(
            HOME=str(self.tool_dir), TARGET_BRANCH="p11", GEARFLOW_PROFILE="p11"
        )
        config = self.tool_dir / ".hasher/config"
        config.parent.mkdir()
        config.write_text("repo_bin=/other/bin\nrepo_src=/other/src\ntarget=aarch64\n")
        self.tool("hsh", 'echo "$*" > "$HOME/flags"; echo "sisyphus_check: passed"')
        self.ml("build")
        flags = (self.tool_dir / "flags").read_text()
        self.assertIn(
            "--repo-bin=" + str(self.work / "repo.p11/aarch64/RPMS.hasher"), flags
        )
        self.assertIn("--repo-src=" + str(self.work / "repo.p11/SRPMS.hasher"), flags)

    def test_local_dependency_is_scoped_to_branch(self):
        self.staged()
        self.tool(
            "hsh",
            r"""repo="$GEARFLOW_WORKDIR/repo"
for arg; do case "$arg" in --repo=*) repo=$(echo "$arg" | cut -d= -f2-);; esac; done
mkdir -p "$repo/SRPMS.hasher" "$repo/x86_64/RPMS.hasher"
rpm="$repo/x86_64/RPMS.hasher/demo-1.0-alt1.rpm"
if grep -q 'Name: consumer' "$GEARFLOW_TEST_TRACE.spec"; then
    [ "$(cat "$rpm")" = "$TARGET_BRANCH" ] || exit 9
else
    echo "$TARGET_BRANCH" > "$rpm"
    echo "$TARGET_BRANCH" > "$repo/SRPMS.hasher/demo-1.0-alt1.src.rpm"
fi
echo 'Wrote: /demo.rpm'
echo 'sisyphus_check: passed'
""",
        )
        for target in ("sisyphus", "p11", "c10f2"):
            self.env.update(TARGET_BRANCH=target, GEARFLOW_PROFILE=target)
            self.ml("build")
        spec = "altlinux/demo.spec"
        self.write(
            spec, (self.repo / spec).read_text().replace("Name: demo", "Name: consumer")
        )
        self.git("add", spec)
        for target in ("p11", "sisyphus", "c10f2"):
            self.env.update(TARGET_BRANCH=target, GEARFLOW_PROFILE=target)
            self.assertEqual(self.ml("build")["package"], "consumer")
            folder = self.work / ("repo" if target == "sisyphus" else "repo." + target)
            self.assertEqual(
                (folder / "SRPMS.hasher/demo-1.0-alt1.src.rpm").read_text().strip(),
                target,
            )

    def test_explicit_and_default_share_environment(self):
        self.staged()
        self.env["HOME"] = str(self.tool_dir)
        self.env.pop("GEARFLOW_PROFILE")
        profiles = self.tool_dir / ".hasher"
        parts = profiles / "parts"
        parts.mkdir(parents=True)
        config = profiles / "config"
        main = profiles / "sources.list"
        extra = parts / "extra.list"
        self.tool("apt-config", 'cat "$2"')
        self.tool(
            "hsh",
            'mkdir -p "$GEARFLOW_WORKDIR/chroot/usr"\n'
            'touch "$GEARFLOW_WORKDIR/chroot/usr"\n'
            'echo "sisyphus_check: passed"',
        )
        for branch in ("sisyphus", "p11", "c10f2"):
            with self.subTest(branch=branch):
                self.env["TARGET_BRANCH"] = branch
                apt = profiles / ("apt.conf." + branch)
                config.write_text(f'apt_config="$HOME/.hasher/{apt.name}"\n')
                apt.write_text(
                    f'Dir::Etc::SourceList "{main}";\nDir::Etc::SourceParts "{parts}";\n'
                )
                main.write_text(
                    f"rpm https://example.invalid {branch}/x86_64 classic\n"
                )
                extra.write_text(
                    f"rpm https://example.invalid {branch}/noarch classic\n"
                )
                args = ("build", "--target", branch)
                self.assertEqual(self.ml(*args)["builder"], "hsh")
                for path in (config, apt, main, extra):
                    os.utime(path, (100, 100))
                self.assertEqual(self.ml("build")["builder"], "hsh-rebuild")
                self.assertEqual(self.ml(*args)["builder"], "hsh-rebuild")

        for file, suffix in (
            (main, " updates"),
            (extra, " updates"),
            (apt, '\nAPT::Get::Assume-Yes "true";'),
            (config, "\ndef_target=i586"),
        ):
            with self.subTest(file=file):
                file.write_text(file.read_text().rstrip() + suffix + "\n")
                os.utime(file, (100, 100))
                self.assertEqual(self.ml("build")["builder"], "hsh")
                self.assertEqual(self.ml(*args)["builder"], "hsh-rebuild")
        extra.unlink()
        self.assertEqual(self.ml(*args)["builder"], "hsh")
        self.assertEqual(self.ml("build")["builder"], "hsh-rebuild")
        # A nested APT configuration must use the resolved paths from apt-config.
        (profiles / "dump").write_text(apt.read_text())
        self.tool("apt-config", 'cat "$HOME/.hasher/dump"')
        apt.write_text(f'Dir::Etc {{ SourceList "{main}"; SourceParts "{parts}"; }};\n')
        self.assertEqual(self.ml("build")["builder"], "hsh")
        self.assertEqual(self.ml(*args)["builder"], "hsh-rebuild")
        extra.write_text(main.read_text())
        self.assertEqual(self.ml(*args)["builder"], "hsh")
        self.assertEqual(self.ml("build")["builder"], "hsh-rebuild")

    def test_build_target_retry_preserves_profile(self):
        self.staged()
        self.env["HOME"] = str(self.tool_dir)
        profiles = self.tool_dir / ".hasher"
        profiles.mkdir()
        (profiles / "apt.conf.p11").write_text(
            f'Dir::Etc::SourceList "{profiles}/p11.list";\nDir::Etc::SourceParts "/dev/null";\n'
        )
        (profiles / "p11.list").write_text(
            "rpm https://example.invalid p11/branch/x86_64 classic\n"
        )
        self.tool("apt-config", 'cat "$2"')
        self.tool("hsh", "echo 'error: File not found: /usr/bin/test'; exit 1")
        proc = self.command("build", "--target", "p11")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Retry: gearflow build --target p11", proc.stdout)
        self.assertEqual(
            self.ml("build", "--target", "p11", exit_code=1)["target"], "p11"
        )

    def test_explicit_target_never_falls_back_to_default_sources(self):
        self.staged()
        self.env["HOME"] = str(self.tool_dir)
        self.tool("apt-config", 'cat "$2"')
        args = ("build", "--target", "p11")
        self.assertEqual(self.ml(*args, exit_code=3)["code"], "missing_profile")
        self.assertEqual(
            self.ml("build", "--target", "../p11", exit_code=2)["code"],
            "invalid_target",
        )
        profiles = self.tool_dir / ".hasher"
        parts = profiles / "parts"
        parts.mkdir(parents=True)
        apt = profiles / "apt.conf.p11"
        apt.write_text("# empty\n")
        self.assertEqual(self.ml(*args, exit_code=3)["code"], "invalid_profile")
        apt.write_text(
            f'Dir::Etc::SourceList "/dev/null";\nDir::Etc::SourceParts "{parts}";\n'
        )
        self.assertEqual(self.ml(*args, exit_code=3)["code"], "missing_sources")
        (parts / "wrong.list").write_text(
            "rpm https://example.invalid p10/branch/noarch classic\n"
        )
        self.assertEqual(self.ml(*args, exit_code=3)["code"], "profile_mismatch")
        self.assertFalse(self.work.exists())
        self.assertFalse(self.logs.exists())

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
