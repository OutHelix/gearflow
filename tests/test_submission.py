import json
import os
import pty
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from gearflow.submission import summary
from tests.test_short import ShortFixture

PACKAGES = [
    ("microprofile-parent", "2.13-alt1"),
    ("microprofile-openapi-api", "4.2-alt1"),
]

# A local restricted dispatcher: store server effects BEFORE losing a reply.
DISPATCH = r"""
import json,sys,os
from pathlib import Path
base=Path(os.environ["SERVER"])
file=base/"task"
state=json.loads(file.read_text()) if file.exists() else {"entries":[],"state":"NEW"}
args=sys.argv[sys.argv.index("task")+1:]
action=args[0]
if action=="show":
    if os.getenv("CHANGE_LOCAL") and len(state["entries"])==2:
        p = Path(os.getenv("CHANGE_LOCAL"))
        if p.exists():
            p.unlink()
    print("id=432 repo=sisyphus locked=%s test_only=%s state=%s"%(
        "no" if state["state"]=="NEW" else "yes",state.get("test","yes"),state["state"]))
    for i,(name,tag,oid) in enumerate(state["entries"],1):
        print(f" {i}00:dir=/people/test/{name}.git")
        print(f" {i}00:tag_name={tag}")
        print(f" {i}00:tag_id={oid}")
    sys.exit(0)
with (base/"writes").open("a") as out:
    print(" ".join(args),file=out)
if os.getenv("UNCONFIRMED")==action:
    sys.exit(255)
if os.getenv("DENY")==action:
    print("Permission denied (publickey).",file=sys.stderr)
    sys.exit(255)
if action=="new":
    assert not file.exists()
elif action=="add":
    assert args[1:3]==["432","repo"]
    oid=(base/args[3]/"refs/tags"/args[4]).read_text().strip()
    state["entries"].append([args[3],args[4],oid])
    action+=str(len(state["entries"]))
    if os.getenv("CHANGE")==action:
        (base/args[3]/"refs/tags"/args[4]).write_text((base/args[3]/"refs/heads/sisyphus").read_text())
elif action=="run":
    assert args[1] in ("--test-only","--commit") and args[-1]=="432"
    state["test"]="yes" if args[1]=="--test-only" else "no"
    if os.getenv("REASON") and "-m" not in args:
        print("task run: a reason must be specified for 'sisyphus' repository",file=sys.stderr)
        sys.exit(1)
    if "-m" in args:
        (base/"message").write_text(sys.stdin.read())
    state["state"]="AWAITING"
else:
    raise ValueError(action)
file.write_text(json.dumps(state))
if os.getenv("DROP")==action:
    sys.exit(255)
if action=="new":
    print("432")
"""


class SubmissionTests(ShortFixture):
    def test_explicit_id_does_not_bypass_pending_action(self):
        self.env["UNCONFIRMED"] = "add"
        self.ml(*self.submit, exit_code=4)
        retry = self.ml(*self.submit, "--task-id", "432", exit_code=4)
        self.assertEqual(retry["code"], "add_unknown")
        self.assertEqual(self.writes.read_text().count("add 432 "), 1)

    def test_stale_local_tag_never_runs(self):
        name, tag = PACKAGES[0]
        self.env["CHANGE_LOCAL"] = str(self.repo / name / ".git/refs/tags" / tag)
        self.assertEqual(self.ml(*self.submit, exit_code=3)["code"], "tag_mismatch")
        self.assertNotIn("run", self.writes.read_text())

    def test_new_denied_before_authentication_can_retry(self):
        self.env["DENY"] = "new"
        self.assertEqual(self.ml(*self.submit, exit_code=2)["code"], "ssh_access")
        self.assertFalse((self.tool_dir / "task").exists())
        self.env.pop("DENY")
        self.assertEqual(self.ml(*self.submit)["state"], "AWAITING")

    def test_next_plan_page_keeps_mode_and_task(self):
        first = self.ml(
            "task",
            "plan",
            "--file",
            "plan.json",
            "--task-id",
            "432",
            "--test-only",
            "--limit",
            "1",
        )
        import shlex

        last = self.ml(*shlex.split(first["next"])[2:])
        self.assertEqual(last["mode"], "test-only")
        self.assertEqual(last["task"], "432")
        self.assertEqual(last["packages"][0]["package"], PACKAGES[1][0])
        self.assertFalse(self.writes.exists())

    def unconfirmed(self, step):
        self.env["UNCONFIRMED"] = step
        for _ in range(2):
            reply = self.ml(*self.submit, exit_code=4)
            self.assertEqual(reply["task"], "432")
            self.assertEqual(reply["code"], step + "_unknown")
        writes = self.writes.read_text().splitlines()
        self.assertEqual(sum(line.startswith(step) for line in writes), 1)

    def test_unconfirmed_add_is_never_replayed(self):
        self.unconfirmed("add")

    def test_unconfirmed_run_is_never_replayed(self):
        self.unconfirmed("run")

    def test_explicit_commit_mode_is_preserved(self):
        self.ml(*self.submit[:-1], "--commit")
        self.assertIn("run --commit 432", self.writes.read_text())
        self.assertEqual(self.ml(*self.submit, exit_code=3)["code"], "mode_changed")

    def test_terminal_eof_cancels_without_ssh(self):
        code, result = self.terminal(b"\x04")
        self.assertEqual(code, 130, result)
        self.assertFalse(self.writes.exists())

    def test_failed_task_uses_matching_monitor_attempt(self):
        header = dict(id="432", state="FAILED", repo="sisyphus", owner="test", iter="1")
        header["try"] = "2"
        data = dict(
            task_id=432,
            task_stage="task-build",
            task_repo="sisyphus",
            task_state="FAILED",
            task_owner="test",
            task_try=2,
            task_iter=1,
            subtasks=[
                dict(subtask_id=100, archs=[dict(arch="x86_64", stage_status="failed")])
            ],
        )
        args = SimpleNamespace(action="status", limit=8, offset=0)
        with patch(
            "gearflow.monitor.upstream.Client.request",
            side_effect=[json.dumps(data), ""],
        ):
            result = summary(header, {100: dict(dir="packages/demo")}, args)
        self.assertEqual(
            result["failed"], [dict(subtask=100, architectures=["x86_64"])]
        )

    def setUp(self):
        super().setUp()
        self.env["SERVER"] = str(self.tool_dir)
        self.tool(
            "git",
            'if [ "$1" = verify-tag ]; then exit "$VERIFY_RC"; fi\n'
            + f'exec {shutil.which("git")} "$@"',
        )
        self.env["VERIFY_RC"] = "0"
        self.env["REPOKEEP_TEST_GIT"] = str(self.tool_dir / "git")
        dispatch = self.tool_dir / "ssh"
        dispatch.write_text("#!" + sys.executable + "\n" + DISPATCH)
        dispatch.chmod(0o755)
        self.paths = []
        for name, tag in PACKAGES:
            self.git("init", "-b", "sisyphus", name)
            self.write(name + "/.gear/rules", "spec: altlinux/demo.spec\ntar: .\n")
            self.write(
                name + "/altlinux/demo.spec",
                f"Name: {name}\nVersion: {tag.split('-')[0]}\nRelease: alt1\n",
            )
            repo = self.repo / name
            for key, value in (
                ("user.name", "Test"),
                ("user.email", "test@example.invalid"),
                (
                    "url." + self.tool_dir.as_uri() + "/packages/.insteadOf",
                    "gitery:packages/",
                ),
            ):
                self.git("-C", str(repo), "config", key, value)
            self.git("-C", str(repo), "add", "-A")
            self.git("-C", str(repo), "commit", "-m", tag)
            self.git(
                "-C",
                str(repo),
                "tag",
                "-a",
                tag,
                "-m",
                "fixture\n-----BEGIN PGP SIGNATURE-----\nfixture",
            )
            self.git(
                "clone", "--bare", str(repo), str(self.tool_dir / "packages" / name)
            )
            for ref in ("tags/" + tag, "heads/sisyphus"):
                loose = self.tool_dir / "packages" / name / "refs" / ref
                loose.write_text(
                    self.git("-C", str(repo), "rev-parse", "refs/" + ref) + "\n"
                )
            self.paths.append("./" + name)
        self.write(
            "plan.json", json.dumps(dict(branch="sisyphus", packages=self.paths))
        )
        self.writes = self.tool_dir / "writes"
        self.submit = ("task", "submit", "--file", "plan.json", "--test-only")

    def test_unverified_tag_aborts_before_first_write(self):
        self.env["VERIFY_RC"] = "1"
        self.assertEqual(self.ml(*self.submit, exit_code=3)["code"], "unverified_tag")
        self.assertFalse(self.writes.exists())

    def test_denied_run_retries_only_run(self):
        self.env["DENY"] = "run"
        self.assertEqual(self.ml(*self.submit, exit_code=2)["code"], "ssh_access")
        self.env.pop("DENY")
        self.assertEqual(self.ml(*self.submit)["next"], "gearflow ml task status 432")
        writes = self.writes.read_text().splitlines()
        self.assertEqual(sum(x.startswith("new ") for x in writes), 1)
        self.assertEqual(sum(x.startswith("add ") for x in writes), 2)

    def test_existing_task_requires_matching_live_prefix(self):
        name, tag = PACKAGES[0]
        oid = self.git("-C", str(self.repo / name), "rev-parse", "refs/tags/" + tag)
        server = self.tool_dir / "task"
        server.write_text(
            json.dumps(dict(entries=[["packages/" + name, tag, "0" * 40]], state="NEW"))
        )
        args = (*self.submit, "--task-id", "432")
        self.assertEqual(self.ml(*args, exit_code=3)["code"], "task_changed")
        self.assertFalse(self.writes.exists())
        server.write_text(
            json.dumps(dict(entries=[["packages/" + name, tag, oid]], state="NEW"))
        )
        self.ml(*args)
        self.assertEqual(
            self.writes.read_text().splitlines(),
            [
                "add 432 repo packages/microprofile-openapi-api 4.2-alt1",
                "run --test-only 432",
            ],
        )

    def test_retry_implicit_after_adoption(self):
        self.env["DROP"] = "new"
        self.ml(*self.submit, exit_code=4)
        self.ml(*self.submit, "--task-id", "432")
        self.ml(*self.submit)
        self.assert_once()

    def assert_once(self):
        self.assertEqual(
            self.writes.read_text().splitlines(),
            [
                "new sisyphus",
                *[f"add 432 repo packages/{p} {t}" for p, t in PACKAGES],
                "run --test-only 432",
            ],
        )
        self.assertFalse((self.tool_dir / "message").exists())

    def terminal(self, answer):
        master, slave = pty.openpty()
        try:
            env = self.env.copy()
            env.pop("CI", None)
            with subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "gearflow",
                    "task",
                    "submit",
                    "--test-only",
                    *self.paths,
                ],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=self.repo,
                env=env,
            ) as proc:
                os.write(master, answer + b"\n")
                proc.wait(timeout=15)
                return proc.returncode, os.read(master, 65536).decode()
        finally:
            os.close(master)
            os.close(slave)

    def test_preview_cancel_confirm_and_repeat(self):
        self.assertSuccess(self.command("task", "plan", "--test-only", *self.paths))
        self.ml("task", "plan", "--file", "plan.json")
        self.ml("task", "submit", "--file", "plan.json", exit_code=2)
        code, output = self.terminal(b"n")
        self.assertEqual(code, 3, output)
        self.assertFalse(self.writes.exists())
        code, output = self.terminal(b"y")
        self.assertEqual(code, 0, output)
        self.assertIn("AWAITING", output)
        self.assertIn("gearflow task status 432", output)
        self.assertEqual(self.ml(*self.submit)["state"], "AWAITING")
        self.assertEqual(self.ml("task", "status", "432")["state"], "AWAITING")
        self.assert_once()

    def test_new_unknown_then_adopt_id(self):
        self.env["DROP"] = "new"
        for _ in range(2):
            self.assertEqual(self.ml(*self.submit, exit_code=4)["code"], "new_unknown")
        self.ml(*self.submit, "--task-id", "432")
        self.assert_once()

    def lost_reply(self, step):
        self.env["DROP"] = step
        self.ml(*self.submit)
        self.ml(*self.submit)
        self.assert_once()

    def test_disconnect_first_add(self):
        self.lost_reply("add1")

    def test_disconnect_second_add(self):
        self.lost_reply("add2")

    def test_disconnect_run(self):
        self.lost_reply("run")

    def test_tag_changes_before_run(self):
        self.env["CHANGE"] = "add2"
        self.assertEqual(self.ml(*self.submit, exit_code=3)["code"], "remote_mismatch")
        self.assertNotIn("run", self.writes.read_text())

    def test_explicit_reason_only(self):
        self.env["REASON"] = "1"
        self.assertEqual(self.ml(*self.submit, exit_code=2)["code"], "reason_required")
        message = "  literal $(do not run) 'reason'  "
        self.ml(*self.submit, "--message", message)
        self.assertEqual((self.tool_dir / "message").read_text(), message + "\n")
