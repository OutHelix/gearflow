"""Regression cases for the 0.1.0 build review (synthetic log excerpts)."""

import json
import shlex
import unittest
from unittest.mock import patch

from gearflow.diagnostics import analyze_lines
from gearflow.operations import Problem
from gearflow.snapshot import private_index
from tests.test_short import ShortFixture

DEPENDENCY = """[ERROR] Failed to execute goal on project demo: Could not resolve dependencies for project org.test:demo:jar:1
[ERROR] dependency: org.test:missing:jar:2 (compile)
[ERROR] Cannot access central in offline mode"""
JAVA = """[ERROR] /usr/src/RPM/BUILD/demo-1/src/main/java/Demo.java:[4,12] cannot find symbol
    symbol:   variable typo
    location: class Demo
[ERROR] Failed to execute goal org.test:maven-compiler-plugin:3:compile on project demo: Compilation failure:
[ERROR] /usr/src/RPM/BUILD/demo-1/src/main/java/Demo.java:[4,12] cannot find symbol
[ERROR]   symbol:   variable typo"""
END = """error: Bad exit status from /tmp/rpmb-tmp.abc (%build)
0inputs+100outputs (0major+10minor)pagefaults 0swaps
hsh-rebuild: rebuild of 'pkg.tar' failed."""


class VerdictTests(unittest.TestCase):
    def test_generic_failure_is_not_unknown_without_a_reason(self):
        lines = [
            "Executing(%build): /bin/sh",
            "unexpected input in main.c",
            *END.splitlines(),
        ]
        self.assertEqual(analyze_lines(lines)["status"], "unknown")
        self.assertEqual(analyze_lines(lines, 130)["status"], "interrupted")
        result = analyze_lines(lines, 1)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "build_failed")
        self.assertTrue(result["cause_unknown"])
        self.assertEqual(result["evidence"], ["unexpected input in main.c"])

    def test_maven_warnings_and_recovery(self):
        for body in (DEPENDENCY, JAVA):
            lines = (body + "\nsisyphus_check: passed").splitlines()
            self.assertEqual(analyze_lines(lines, 0)["status"], "ok")
            warning = body.replace("[ERROR]", "[WARNING]")
            self.assertEqual(analyze_lines(warning.splitlines())["status"], "unknown")
        self.assertNotEqual(
            analyze_lines(DEPENDENCY.splitlines()[:1], 1)["code"], "maven_dependency"
        )


class BuildFeedback(ShortFixture):
    def fixture(self, body, rc=1):
        log = self.tool_dir / "fixture"
        log.write_text(body + "\n")
        self.env.update(LOG_FIXTURE=str(log), GEARFLOW_TEST_BUILD_RC=str(rc))
        return str(log)

    def test_dependency_compile_and_reuse(self):
        self.staged()
        self.ml("build")
        path = self.fixture(DEPENDENCY + "\n" + END)
        result = self.ml("build", exit_code=1)
        self.assertEqual(result["builder"], "hsh-rebuild")
        self.assertEqual(result["code"], "maven_dependency")
        self.assertEqual(result["module"], "demo")
        self.assertEqual(result["dependency"], "org.test:missing:jar:2")
        self.assertEqual(result["scope"], "compile")
        direct = self.ml("diagnose", "--log", path, exit_code=1)
        self.assertNotIn("rc", direct)
        self.assertEqual(direct["code"], "maven_dependency")
        self.fixture("apt progress\n" * 85 + JAVA + "\n" + END)
        result = self.ml("build", exit_code=1)
        self.assertEqual(result["builder"], "hsh-rebuild")
        self.assertEqual(result["module"], "demo")
        self.assertEqual(result["code"], "java_compile")
        self.assertEqual(result["path"], "src/main/java/Demo.java")
        self.assertEqual((result["line"], result["column"]), (4, 12))
        self.assertEqual(result["symbol"], "variable typo")
        self.assertEqual(len(result["evidence"]), 2)
        self.assertIn("variable typo", self.command("diagnose", "last").stdout)
        focused = self.ml("explain", "b3", exit_code=1)
        self.assertEqual(focused["package"], "demo")
        self.assertGreater(focused["offset"], 75)
        self.assertIn("Demo.java", str(focused["lines"]))
        start = self.ml("explain", "last", "--source", "lines", exit_code=1)
        self.assertEqual(start["lines"][0], "apt progress")
        self.assertEqual(start["offset"], 0)
        self.assertEqual(self.ml("diagnose", "b1")["rc"], 0)
        self.assertEqual(self.ml("diagnose", "last", exit_code=1)["rc"], 1)
        self.assertEqual(len(self.calls()), 3)

    def test_upgrade_archived_unknown_and_paginate_runs(self):
        self.staged()
        self.ml("build")
        self.fixture(DEPENDENCY)
        self.ml("build", exit_code=1)
        path = self.logs / "demo/b2.json"
        item = json.loads(path.read_text())
        item["result"] = {"status": "unknown", "code": "unknown", "rc": 1}
        item.pop("duration")
        saved = json.dumps(item)
        path.write_text(saved)
        self.assertEqual(
            self.ml("diagnose", "b2", exit_code=1)["code"], "maven_dependency"
        )
        self.assertEqual(path.read_text(), saved)
        first = self.ml("runs", "--package", "demo", "--limit", "1")
        self.assertEqual(first["runs"][0]["run"], "b2")
        self.assertNotIn("duration", first["runs"][0])
        last = self.ml(*shlex.split(first["next"])[2:])
        self.assertEqual(last["runs"][0]["run"], "b1")
        self.assertGreaterEqual(last["runs"][0]["duration"], 0)
        self.assertEqual(self.ml("runs")["count"], 2)
        self.assertEqual(self.ml("runs", "--package", "other")["count"], 0)
        self.ml("runs", "--package", "../demo", exit_code=2)
        self.ml("diagnose", "last", "--log", str(path), exit_code=2)

    def test_token_redaction_in_syntax_error(self):
        from gearflow.operations import clean

        for line in (
            "Unexpected token 'private-value'",
            "SyntaxError: Unexpected token 'with' token=private-value",
            "token 'private-value'",
        ):
            self.assertNotIn("private-value", clean(line))

    def test_tap_failure_before_tail(self):
        self.staged()
        self.env.update(TARGET_BRANCH="c10f2", GEARFLOW_PROFILE="c10f2")
        body = (
            "Executing(%build):\ncc: error: ignored probe\nExecuting(%check):\n"
            "# warning: SyntaxError: red herring\n"
            "# \x1b[31mSyntaxError: Unexpected token 'with'\x1b[m token=secret-value\n"
            "not ok 1 - module load\n"
            + "ok 2 - other test\n" * 20000
            + "# fail 7\n# todo 0\n# duration_ms 1588.496989\nerror: Bad exit status from /tmp/x (%check)"
        )
        path = self.fixture(body)
        for args in (
            ("build",),
            ("diagnose", "last"),
            ("diagnose", "--log", path),
            ("explain", "b1"),
        ):
            reply = self.ml(*args, exit_code=1)
            self.assertEqual(reply["code"], "check_failed")
            self.assertIn("SyntaxError: Unexpected token 'with'", reply["evidence"][0])
            self.assertIn("# fail 7", reply["evidence"])
            for noise in (
                "duration_ms",
                "todo",
                "secret-value",
                "red herring",
                "ignored probe",
            ):
                self.assertNotIn(noise, str(reply))
            if args[0] == "build":
                self.assertLess(len(json.dumps(reply).encode()), 520)
        self.assertIn("SyntaxError", reply["lines"][0])

    def test_compiler_before_cleanup_and_legacy_target(self):
        self.staged()
        self.fixture(
            "Executing(%build):\nmain.c:42: error: unknown type name foo\n"
            + "cleanup\n" * 900
            + END
        )
        reply = self.ml("build", exit_code=1)
        self.assertIn("main.c:42", reply["evidence"][0])
        path = self.logs / "demo/b1.json"
        saved = json.loads(path.read_text())
        saved["snapshot"].pop("target")
        path.write_text(json.dumps(saved))
        self.assertNotIn("target", self.ml("diagnose", "b1", exit_code=1))
        self.assertEqual(self.ml("runs")["count"], 1)
        self.assertEqual(self.ml("runs", "--target", "sisyphus")["count"], 0)

    def test_check_and_redaction(self):
        self.staged()
        for command in ["+ test 2 = 3", "+ test CI_TOKEN=private-value"]:
            self.fixture(
                "initial line\n" * 70
                + "Executing(%check): /bin/sh\n"
                + command
                + "\nerror: Bad exit status from /tmp/rpmb-tmp.random (%check)"
            )
            result = self.ml("build", exit_code=1)
            self.assertEqual(result["code"], "check_failed")
            self.assertNotIn("rpmb-tmp", str(result))
            self.assertIn("+ test", result["evidence"][0])
            self.assertNotIn("private-value", str(result))
            focused = self.ml("explain", "last", exit_code=1)
            self.assertNotIn("private-value", str(focused))
            self.assertIn("+ test", str(focused["lines"]))

    def test_guard_and_temporary_snapshot(self):
        self.staged()
        spec = "altlinux/demo.spec"
        original = (self.repo / spec).read_text()
        self.write("demo.pid", "pid")
        self.write(spec + "~", "backup")
        self.fixture(
            "Installed (but unpackaged) file(s) found:\n/demo\nsisyphus_check: passed",
            0,
        )
        self.assertEqual(self.ml("build", exit_code=3)["files"], ["/demo"])
        self.write(spec, original + "\n# fixed\n")
        before = (self.repo / ".git/index").read_bytes()
        status = self.ml("status")
        self.assertTrue(status["last"]["index_matches"])
        self.assertFalse(status["last"]["worktree_matches"])
        self.assertEqual(status["warning"], "unchanged_index")
        self.assertEqual(
            self.ml("build", "--guard-unstaged", exit_code=3)["code"], "unchanged_index"
        )
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.ml("build", "--staged", exit_code=3)["same_as"], "b1")
        self.fixture("sisyphus_check: passed", 0)
        self.assertSuccess(self.command("build", "--tracked"))
        status = self.ml("status")
        self.assertFalse(status["last"]["index_matches"])
        self.assertTrue(status["last"]["worktree_matches"])
        self.assertEqual(before, (self.repo / ".git/index").read_bytes())
        self.git("add", spec)
        status = self.ml("status")
        self.assertFalse(status["last"]["stale"])
        self.assertTrue(status["last"]["worktree_matches"])
        self.assertEqual(status["untracked"], 2)

    def test_full_build_reasons(self):
        self.staged()
        self.fixture("Executing(%build): /bin/sh\nunrecognized failure\n" + END)
        self.ml("build", exit_code=1)
        self.fixture("sisyphus_check: passed", 0)
        answer = self.ml("build")
        self.assertEqual(answer["builder"], "hsh")
        self.assertEqual(answer["builder_reason"], "previous_unknown")
        spec = "altlinux/demo.spec"
        self.write(spec, (self.repo / spec).read_text() + "\nBuildRequires: foo\n")
        self.git("add", spec)
        self.assertIn(
            "build requires changed", self.command("build", "--staged").stdout
        )

    def test_multiline_buildrequires_invalidate_reuse(self):
        self.staged()
        spec = "altlinux/demo.spec"
        for dep in ("first", "second"):
            self.write(
                spec,
                "Name: demo\nVersion: 1\nRelease: alt1\nBuildRequires: foo, \\\n  "
                + dep
                + "\n",
            )
            self.git("add", spec)
            self.assertEqual(
                self.ml("spec", "--field", "BuildRequires")["lines"][-1],
                [5, "  " + dep],
            )
            result = self.ml("build")
            self.assertEqual(result["builder"], "hsh")
        self.assertEqual(result["builder_reason"], "build_requires_changed")

    def test_external_empty_marker_and_linked_worktree(self):
        self.staged()
        (self.tool_dir / ".git").mkdir()
        self.ml("status")
        self.assertFalse(self.logs.exists())
        self.ml("build")
        linked = self.tool_dir / "linked"
        linked.mkdir()
        (linked / ".git").write_text("gitdir: ../main/.git/worktrees/linked\n")
        self.env["GEARFLOW_LOG_ROOT"] = str(linked / "logs")
        self.assertEqual(self.ml("status", exit_code=3)["code"], "unsafe_path")
        self.env["GEARFLOW_LOG_ROOT"] = str(self.logs)
        with patch("tempfile.gettempdir", return_value=str(self.repo)):
            with self.assertRaises(Problem), private_index(self.repo):
                self.fail("temporary index inside Git")

    def test_field_and_subpackage(self):
        self.staged()
        name = "altlinux/demo.spec"
        self.write(
            name,
            """Name: demo
BuildRequires(pre): rpm-macros
BuildRequires: gcc
%package libs
Summary: Library
%description libs
BuildRequires: this is description text
%files libs
/one
%files -n demo-cli -f list
/two
""",
        )
        self.git("add", name)
        fields = self.ml("spec", "--field", "buildrequires")
        self.assertEqual(
            fields["lines"],
            [[2, "BuildRequires(pre): rpm-macros"], [3, "BuildRequires: gcc"]],
        )
        self.assertEqual(self.ml("spec", "--field", "BuildRequires(pre)")["count"], 1)
        hint = self.ml("spec", "--section", "buildrequires", exit_code=2)
        self.assertIn("files", hint["sections"])
        self.assertEqual(
            self.ml(*shlex.split(hint["next"])[2:])["lines"], fields["lines"]
        )
        listing = self.ml("spec", "--list-sections", "--limit", "2")
        tail = self.ml(*shlex.split(listing["next"])[2:])
        self.assertEqual(tail["sections"][-1]["subpackage"], "demo-cli")
        for pkg, path in (("libs", "/one"), ("demo-cli", "/two")):
            result = self.ml("spec", "--section", "files", "--subpackage", pkg)
            self.assertEqual(result["lines"][-1][1], path)

    def test_diff_keeps_small_replacement_together(self):
        self.staged()
        path = "source.txt"
        self.write(path, "a\nb\nold\nc\nd\n")
        self.git("add", path)
        self.ml("build")
        self.write(path, "a\nb\nnew\nc\nd\n")
        args = ("diff", "--path", path)
        patch = self.ml(*args)
        self.assertIn("+new", patch["lines"])
        self.assertNotIn("remaining", patch)
        first = self.ml(*args, "--limit", "4")
        self.assertNotIn("-old", first["lines"])
        second = self.ml(*shlex.split(first["next"])[2:])
        self.assertEqual(second["lines"][:2], ["-old", "+new"])
        self.assertEqual(first["lines"] + second["lines"], patch["lines"])
