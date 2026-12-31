import shutil

from tests.test_short import ShortFixture


class ReleaseTests(ShortFixture):
    def legacy_package(self, path, existing):
        remote = self.local_remote()
        self.git("mv", "altlinux/demo.spec", path)
        self.write(".gear/rules", f"spec: {path}\ntar: .\n")
        self.git("add", ".gear/rules")
        if existing:
            self.commit()
            self.write("source.txt", "patched\n")
            self.git("add", "source.txt")
        self.tool("gear", 'shift 3; exec "$@"')
        return remote

    def test_existing_legacy_publish(self):
        remote = self.legacy_package(".gear/demo.spec", True)
        self.assertNotIn("publish_blocker", self.ml("preflight"))
        run = self.ml("build")["run"]
        self.ml("publish", "--gitery-only", "--run", run)
        self.assertTrue((remote / "refs/tags/1.0-alt1").exists())

    def test_legacy_with_changed_rules_is_not_grandfathered(self):
        self.legacy_package("demo.spec", True)
        self.write(".gear/rules", "spec: demo.spec\ntar: . name=demo\n")
        self.git("add", ".gear/rules")
        self.assertEqual(self.ml("preflight")["publish_blocker"], "invalid_layout")
        run = self.ml("build")["run"]
        result = self.ml("publish", "--gitery-only", "--run", run, exit_code=3)
        self.assertEqual(result["code"], "invalid_layout")

    def test_new_legacy_blocked(self):
        remote = self.legacy_package("demo.spec", False)
        run = self.ml("build")["run"]
        result = self.ml("publish", "--gitery-only", "--run", run, exit_code=3)
        self.assertEqual(result["code"], "invalid_layout")
        self.assertFalse((remote / "refs/heads/sisyphus").exists())

    def test_real_store_tags_stages_tags_but_leaves_the_spec_unstaged(self):
        self.update_package()
        self.tool(
            "gear-store-tags",
            "mkdir -p .gear/tags; echo stored > .gear/tags/list; git add .gear/tags",
        )
        self.ml("update", "--tag", "v2.0")
        status = self.ml("status", exit_code=3)
        self.assertEqual(status["code"], "unstaged_changes")
        self.assertEqual(status["expected_tag"], "2.0-alt1")
        self.assertIn("altlinux/demo.spec", status["next"])
        self.assertEqual(self.ml("build", exit_code=3)["code"], "unstaged_changes")
        self.git("add", "altlinux/demo.spec")
        self.assertEqual(self.ml("status")["evr"], "2.0-alt1")

    def test_undefined_rpm_packager_keeps_checkpoint_and_spec(self):
        self.update_package()
        spec = self.repo / "altlinux/demo.spec"
        before = spec.read_bytes()
        self.tool("add_changelog", "echo 'Configuration error: undefined packager' >&2")
        result = self.ml("update", "--tag", "v2.0", exit_code=2)
        self.assertEqual(result["code"], "packager_required")
        self.assertEqual(result["stage"], "spec")
        self.assertEqual(result["parameter"], "%packager")
        self.assertIn("--resume", result["next"])
        self.assertEqual(before, spec.read_bytes())

    def stub_git(self):
        self.tool(
            "git",
            'if [ "$1" = verify-tag ]; then exit "$VERIFY_RC"; fi\n'
            + f'exec {shutil.which("git")} "$@"',
        )
        self.env["VERIFY_RC"] = "0"
        self.env["REPOKEEP_TEST_GIT"] = str(self.tool_dir / "git")

    def test_bad_signature_is_never_pushed(self):
        remote = self.local_remote()
        run = self.ml("build")["run"]
        self.env["VERIFY_RC"] = "1"
        args = ("publish", "--gitery-only", "--run", run)
        self.assertEqual(self.ml(*args, exit_code=3)["code"], "unverified_tag")
        self.assertFalse((remote / "refs/heads/sisyphus").exists())
        self.env["VERIFY_RC"] = "0"
        self.ml(*args)
        self.assertEqual(self.calls().count("tag"), 1)

    def test_lost_branch_push_reply_reconciled_without_repeat(self):
        self.local_remote()
        git = shutil.which("git")
        self.tool(
            "git",
            f"""
if [ "$1" = verify-tag ]; then exit 0; fi
if [ "$1" = push ]; then
    echo "$4" >> "$GEARFLOW_TEST_TRACE.push"
    {git} "$@"
    case "$4" in *refs/heads/*) exit 255;; esac
    exit 0
fi
exec {git} "$@"
""",
        )
        run = self.ml("build")["run"]
        args = ("publish", "--gitery-only", "--run", run)
        self.assertEqual(self.ml(*args, exit_code=4)["code"], "push_branch_failed")
        self.ml(*args)
        pushes = (self.tool_dir / "calls.push").read_text()
        self.assertEqual(pushes.count("refs/heads/"), 1)
        self.assertEqual(pushes.count("refs/tags/"), 1)

    def test_lost_commit_and_tag_replies_reuse_local_objects(self):
        self.local_remote()
        for tool in ("gear-commit", "gear-create-tag"):
            path = self.tool_dir / tool
            path.write_text(path.read_text() + "\nexit 1\n")
        run = self.ml("build")["run"]
        args = ("publish", "--gitery-only", "--run", run)
        self.assertEqual(self.ml(*args, exit_code=1)["code"], "commit_failed")
        self.assertEqual(self.ml(*args, exit_code=2)["code"], "signing_failed")
        self.ml(*args)
        self.assertEqual(self.calls().count("commit"), 1)
        self.assertEqual(self.calls().count("tag"), 1)

    def test_concurrent_staging_uses_private_publication_index(self):
        remote = self.local_remote()
        run = self.ml("build")["run"]
        self.tool(
            "gear-commit",
            """
test -n "$GIT_INDEX_FILE"
echo foreign > extra.pid
(unset GIT_INDEX_FILE; git add extra.pid)
git commit -m prepared
""",
        )
        answer = self.ml("publish", "--gitery-only", "--run", run, exit_code=3)
        self.assertEqual(answer["code"], "stale_build")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "extra.pid")
        self.assertFalse((remote / "refs/heads/sisyphus").exists())
        self.assertNotIn("tag", self.calls())

    def test_stale_resume_refused_even_for_plan(self):
        self.update_package()
        self.ml("update", "--tag", "v2.0")
        self.commit()
        config = (self.repo / ".git/config").read_bytes()
        for extra in (("--plan",), ()):
            result = self.ml("update", "--resume", *extra, exit_code=3)
            self.assertEqual(result["code"], "checkpoint_changed")
        self.assertEqual((self.repo / ".git/config").read_bytes(), config)

    def test_explicit_upstream_plan_never_fetches(self):
        self.update_package()
        self.tool("git", f'exec {shutil.which("git")} "$@"')
        self.env["REPOKEEP_TEST_GIT"] = str(self.tool_dir / "git")
        remote = self.tool_dir / "origin.git"
        self.git("clone", "--bare", str(self.repo), str(remote))
        self.git("config", "remote.upstream.url", remote.as_uri())
        self.git("tag", "-d", "v2.0")
        args = ("update", "--upstream", "--tag", "v2.0")
        self.assertEqual(self.ml(*args, "--plan")["stage"], "merge")
        self.assertEqual(self.git("tag", "-l", "v2.0"), "")
        self.assertEqual(self.ml(*args)["stage"], "build")
        self.assertEqual(self.git("tag", "-l", "v2.0"), "v2.0")

    def test_prepared_tree_to_archived_gitery_only(self):
        self.update_package()
        self.ml("update", "--tag", "v2.0")
        self.git("add", ".gear/tags", "altlinux/demo.spec")
        self.publication_tools("2.0")
        self.stub_git()
        run = self.ml("build")["run"]
        result = self.command("publish", "--gitery-only", "--run", run, "--yes")
        self.assertSuccess(result)
        self.assertIn("Published: gitery:packages/demo", result.stdout)
        self.assertIn("Published to Gitery only", self.command("progress").stdout)
        self.assertNotIn("checkpoint", self.ml("status"))

    def local_remote(self):
        self.staged()
        remote = self.publication_tools()
        # The offline audit permits this fixture-only wrapper. Gitery is
        # redirected to the bare repository by the existing fixture.
        self.stub_git()
        return remote

    def test_interrupted_push_and_idempotent_retry(self):
        remote = self.local_remote()
        hook = remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\n! grep -q refs/tags/\n")
        hook.chmod(0o755)
        run = self.ml("build")["run"]
        args = ("publish", "--gitery-only", "--run", run)
        result = self.ml(*args, exit_code=4)
        self.assertEqual(result["code"], "push_tag_failed")
        self.assertEqual(result["done"], ["commit", "tag", "branch"])
        hook.unlink()
        self.ml(*args)
        self.ml(*args)
        self.assertEqual(self.calls().count("commit"), 1)
        self.assertEqual(self.calls().count("tag"), 1)

    def test_stale_publish_keeps_foreign_changes(self):
        self.local_remote()
        run = self.ml("build")["run"]
        self.write("extra.pid", "1")
        self.write("source.txt", "foreign")
        args = ("publish", "--gitery-only", "--run", run)
        self.assertEqual(self.ml(*args, exit_code=3)["code"], "stale_build")
        self.assertEqual((self.repo / "source.txt").read_text(), "foreign")
        self.write("source.txt", "prepared source\n")
        self.git("add", "extra.pid")
        self.assertEqual(self.ml(*args, exit_code=3)["code"], "stale_build")
        self.assertEqual(len(self.calls()), 1)

    def test_update_plan_then_resume_real_conflict(self):
        self.update_package()
        self.write("source.txt", "downstream\n")
        self.commit()
        head = self.git("rev-parse", "HEAD")
        config = (self.repo / ".git/config").read_bytes()
        plan = self.ml("update", "--version", "2.0", "--plan")
        self.assertEqual(plan["tag"], "v2.0")
        self.assertSuccess(self.command("update", "--tag", "v2.0", "--plan"))
        self.assertEqual(head, self.git("rev-parse", "HEAD"))
        self.assertEqual(config, (self.repo / ".git/config").read_bytes())
        self.assertFalse(self.logs.exists())
        result = self.ml("update", "--tag", "v2.0", exit_code=3)
        self.assertEqual(result["files"], ["source.txt"])
        self.assertEqual(result["stage"], "merge")
        self.write("source.txt", "merged\n")
        self.git("add", "source.txt")
        self.git("commit", "--no-edit")
        head = self.git("rev-parse", "HEAD")
        for _ in range(2):
            self.assertEqual(self.ml("update", "--resume")["stage"], "build")
        self.assertEqual(head, self.git("rev-parse", "HEAD"))
        self.assertEqual(self.calls(), ["changelog", "store-tags"])
