import unittest

from gearflow.retry import brief_reply
from tests.test_short import ShortFixture


class ReplyTests(unittest.TestCase):
    def test_java_locations_and_unknown_formats(self):
        message = "cannot find symbol"
        data = dict(
            status="error",
            code="java_compile",
            path="src/F.java",
            line=13,
            column=7,
            evidence=["src/F.java:[13,7] " + message, "symbol: G"],
        )
        result = brief_reply("build", data)
        self.assertEqual(result["evidence"], [message, "symbol: G"])
        self.assertEqual(result["line"], 13)
        data["line"] = 11
        self.assertEqual(brief_reply("build", data), data)
        data["code"] = "unpackaged"
        self.assertEqual(brief_reply("build", data), data)

    def test_project_and_scope(self):
        data = dict(
            status="error",
            code="maven_dependency",
            module="demo",
            dependency="g:a:jar:1",
            scope="compile",
            maven_errors=["b:c:jar:2 (test)"],
            evidence=[
                "[ERROR] Failed to execute goal on project demo: Could not resolve dependencies for project a:demo:jar:1",
                "[ERROR] dependency: g:a:jar:1 (compile)",
            ],
        )
        result = brief_reply("diagnose", data)
        self.assertEqual(result["project"], "a:demo:jar:1")
        self.assertEqual(result["maven_errors"], data["maven_errors"])
        self.assertNotIn("evidence", result)
        data["scope"] = "test"
        self.assertEqual(brief_reply("diagnose", data), data)

    def test_keep_nonstandard_plugin_errors(self):
        data = dict(
            status="error",
            code="plugin_resolution",
            evidence=[
                "[ERROR] Plugin g:a:1 or one of its dependencies could not be resolved:"
            ],
        )
        self.assertEqual(brief_reply("build", data)["plugin_or_dependency"], "g:a:1")
        data["evidence"][0] += " missing POM"
        self.assertEqual(brief_reply("build", data), data)


class RetryTests(ShortFixture):
    def test_status_omits_staged_names_only_when_safe(self):
        self.staged()
        for op in ("build", "diagnose", "status"):
            self.assertIn("--brief", self.ml("info", op)["params"])
        self.assertIn("changes", self.ml("status"))
        reply = self.ml("status", "--brief")
        self.assertNotIn("changes", reply)
        self.assertGreater(reply["index"], 0)
        (self.repo / "source.txt").write_text("new unstaged changes")
        self.assertEqual(self.ml("status", "--brief"), self.ml("status"))

    def test_build_keeps_record_and_log_path(self):
        self.staged()
        fixture = self.tool_dir / "failure"
        fixture.write_text(
            "Executing(%build)\n[ERROR] UndeclaredThrowableException: InvocationTargetException: Plugin g:demo:1 or one of its dependencies could not be resolved:\nerror: Bad exit status (%build)\n"
        )
        self.env.update(LOG_FIXTURE=str(fixture), GEARFLOW_TEST_BUILD_RC="1")
        reply = self.ml(
            "build", "--guard-unstaged", "--brief", "--log-path", exit_code=1
        )
        self.assertEqual(reply["plugin_or_dependency"], "g:demo:1")
        self.assertTrue(reply["log"])
        full = self.ml("diagnose", reply["run"], exit_code=1)
        self.assertIn("InvocationTargetException", full["evidence"][0])
        brief = self.ml("diagnose", reply["run"], "--brief", exit_code=1)
        self.assertNotIn("log", brief)
        self.assertEqual(reply["plugin_or_dependency"], brief["plugin_or_dependency"])
        for k in ("status", "run", "code", "phase", "rc", "builder"):
            self.assertEqual(full[k], reply[k])
        (self.repo / "source.txt").write_text("out of index")
        blocked = self.ml("build", "--guard-unstaged", "--brief", exit_code=3)
        self.assertEqual(blocked["code"], "unchanged_index")

    def test_surefire_summary_does_not_change_build(self):
        self.staged()
        fixture = self.tool_dir / "failure"
        fixture.write_text(
            "Executing(%build)\njava.io.IOException: Operation not supported\n[ERROR] Errors:\n"
            + "[ERROR]   FooTests.setUp:42 » IO Operation not supported\n" * 2
            + "[ERROR] Tests run: 3, Failures: 0, Errors: 2, Skipped: 0\n"
            "[ERROR] Failed to execute goal g:maven-surefire-plugin:1:test on project foo: There are test failures.\nerror: Bad exit status (%build)\n"
        )
        self.env.update(LOG_FIXTURE=str(fixture), GEARFLOW_TEST_BUILD_RC="1")
        brief = self.ml("build", "--brief", exit_code=1)
        self.assertNotIn("log", brief)
        self.assertEqual(brief["surefire"]["errors"], 2)
        self.assertEqual(brief["surefire"]["sites"], {"FooTests": {"setUp:42": 2}})
        full = self.ml("diagnose", brief["run"], exit_code=1)
        self.assertNotIn("surefire", full)
        self.assertEqual(brief["code"], full["code"])
        self.assertEqual(
            brief["surefire"],
            self.ml("diagnose", brief["run"], "--brief", exit_code=1)["surefire"],
        )
        fixture.write_text(
            "Executing(%build)\n[ERROR] Tests run: 1, Failures: 1, Errors: 0, Skipped: 0\nerror: Bad exit status (%build)\n"
        )
        self.assertNotIn("surefire", self.ml("build", "--brief", exit_code=1))
