import json
import tempfile
import unittest
from pathlib import Path

from gearflow.diagnostics import analyze, same_failure
from tests.test_short import ShortFixture


class MavenDetailsTests(unittest.TestCase):
    def diagnose(self, *lines, rc=1):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "build.log"
            path.write_text("Executing(%build)\n" + "\n".join(lines) + "\n")
            return analyze(path, rc)

    def test_pom_and_processor(self):
        for kind, prefix in (
            ("parent", "[FATAL] Non-resolvable parent POM for a:b:1"),
            ("import", "[ERROR] Non-resolvable import POM"),
            (
                "annotationProcessorPath",
                "[ERROR] Failed to execute goal m:compile "
                "on project a: Resolution of annotationProcessorPath dependencies failed",
            ),
        ):
            error = (
                prefix
                + ": The following artifacts could not be resolved: a:b:pom:2 (absent)"
            )
            result = self.diagnose(
                error,
                error,
                "[ERROR]   mvn <args> -rf :a",
                "error: Bad exit status (%build)",
            )
            self.assertEqual(result["maven_errors"], [kind + " a:b:pom:2"])
            self.assertEqual(result["code"], "build_failed")
            self.assertTrue(result["cause_unknown"])
            self.assertNotIn("maven_errors", self.diagnose("[WARNING] " + error))
            self.assertNotIn(
                "maven_errors", self.diagnose(error, "sisyphus_check: passed", rc=0)
            )

    def test_optional_and_paging(self):
        goal = "[ERROR] Could not resolve dependencies for project a:b:jar:1"
        deps = [f"[ERROR] dependency: g:a:jar:{n} (compile?)" for n in range(12)]
        deps.append("[ERROR]   mvn <args> -rf :a")
        first = self.diagnose(goal, *deps[:2], deps[-1])
        self.assertEqual(
            first["maven_errors"], ["g:a:jar:0 (compile?)", "g:a:jar:1 (compile?)"]
        )
        self.assertFalse(same_failure(first, dict(first, maven_errors=["other"])))
        result = self.diagnose(goal, *deps)
        self.assertEqual(len(result["maven_errors"]), 10)
        self.assertEqual(result["maven_remaining"], 2)
        self.assertFalse(same_failure(result, result))
        self.assertNotIn("maven_errors", self.diagnose(*deps))

    def test_multiple_dependencies_without_repeating_evidence(self):
        goal = "[ERROR] Could not resolve dependencies for project a:b:jar:1"
        first = "[ERROR] dependency: g:a:jar:1 (compile)"
        second = "[ERROR] dependency: g:b:jar:2 (provided?)"
        self.assertNotIn("maven_errors", self.diagnose(goal, first))
        result = self.diagnose(goal, first, second, second)
        self.assertEqual(result["dependency"], "g:a:jar:1")
        self.assertEqual(result["maven_errors"], ["g:b:jar:2 (provided?)"])


class MavenArchiveTests(ShortFixture):
    def test_upgrade_null_offset_without_claiming_same_failure(self):
        self.staged()
        log = self.tool_dir / "fixture"
        log.write_text(
            "Executing(%build)\n[ERROR] Could not resolve dependencies for project a:b:jar:1\n"
            "[ERROR] dependency: g:a:jar:1 (compile?)\n"
            "[ERROR]   mvn <args> -rf :a\nerror: Bad exit status (%build)\n"
        )
        self.env.update(LOG_FIXTURE=str(log), GEARFLOW_TEST_BUILD_RC="1")
        run = self.ml("build", "--log-path", exit_code=1)
        path = Path(run["log"]).with_suffix(".json")
        item = json.loads(path.read_text())
        item["diagnostic_offset"] = None
        item["result"].pop("maven_errors")
        item["result"]["same_as"] = "b0"
        path.write_text(json.dumps(item))
        reply = self.ml("diagnose", run["run"], exit_code=1)
        self.assertEqual(reply["maven_errors"], ["g:a:jar:1 (compile?)"])
        self.assertNotIn("same_as", reply)
        self.assertEqual(json.loads(path.read_text()), item)
