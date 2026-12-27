import json
import tempfile
import unittest
from pathlib import Path

from gearflow.diagnostics import analyze, tail
from tests.support import ROOT
from tests.test_short import ShortFixture

CASES = json.loads((ROOT / "tests/fixtures/builds.json").read_text())


class DiagnosisTests(unittest.TestCase):
    def test_generic_failures_noise_and_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "old"
            for line, code in (
                (
                    "error: failed build dependencies:\n  libfoo-devel is needed by demo",
                    "build_requires",
                ),
                (
                    "FAIL: test_add\nerror: Bad exit status from /tmp/x (%check)",
                    "check_failed",
                ),
                ("error: File not found: /usr/bin/test", "file_not_found"),
                (
                    "file /usr/bin/demo conflicts with file from package foo",
                    "file_conflict",
                ),
                ("hsh: No space left on device", "environment"),
                ("^C", "interrupted"),
                (
                    "sisyphus_check: passed\nWrote: /demo.rpm\n[ERROR] BUILD FAILURE",
                    "unknown",
                ),
                ("[INFO] ERROR is just a string", "unknown"),
                ("sisyphus_check: passed\nsisyphus_check: failed", "sisyphus_check"),
            ):
                path.write_bytes(
                    b"a" * 200000 + b"\xff\r\x1b[31m" + line.encode() + b"\x1b[m"
                )
                self.assertEqual(analyze(path)["code"], code)
                self.assertNotIn("\x1b", str(analyze(path)))
                self.assertLessEqual(len("".join(tail(path))), 131072)


class EndToEnd(ShortFixture):
    def test_page_all_paths_and_skipped_files(self):
        self.staged()
        for i in range(10):
            self.write(f"extra{i}.pid", "pid")
        paths = [f"/usr/share/example/file-{i}" for i in range(15)]
        log = self.tool_dir / "fixture"
        log.write_text(
            "warning: Installed (but unpackaged) file(s) found:\n"
            + "\n".join(paths)
            + "\nsisyphus_check: passed\n"
        )
        self.env["LOG_FIXTURE"] = str(log)
        first = self.ml("build", exit_code=3)
        self.assertEqual(first["remaining"], 7)
        self.assertEqual(first["skipped_remaining"], 5)
        self.assertIn("--source skipped", first["skipped_next"])
        second = self.ml(*first["next"].split()[2:], exit_code=3)
        self.assertEqual(first["files"] + second["files"], paths)
        skipped = self.ml(
            "explain", first["run"], "--source", "skipped", "--offset", "5", exit_code=3
        )
        self.assertEqual(len(skipped["skipped"]), 5)
        self.assertEqual(skipped["source"], "skipped")

    def test_agent_measurements(self):
        self.staged()
        self.write(
            "altlinux/demo.spec",
            "Name: microprofile-openapi-api\nVersion: 4.2\nRelease: alt1\n",
        )
        self.git("add", "altlinux/demo.spec")
        log = self.tool_dir / "fixture"
        self.env["LOG_FIXTURE"] = str(log)
        for case in CASES:
            log.write_text("\n".join(case["lines"]) + "\n")
            self.env["GEARFLOW_TEST_BUILD_RC"] = str(case["rc"])
            code = case.get("code")
            result = self.ml("build", exit_code=1 if case["rc"] else 3 if code else 0)
            self.assertEqual(result.get("code"), code)
            self.assertEqual(result["rc"], case["rc"])
            if code in ("javadoc", "baseline_missing"):
                self.assertEqual(result["module"], "api")
            raw = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            for fact in case["keep"]:
                self.assertIn(fact, raw)
            self.assertLess(len(raw.encode()), 800 if code else 250)
            if code == "unpackaged":
                self.assertEqual(result["count"], 3)
                page = self.ml(
                    "explain",
                    result["run"],
                    "--limit",
                    "1",
                    "--offset",
                    "1",
                    exit_code=3,
                )
                self.assertEqual(page["files"], case["keep"][1:2])
                self.assertEqual(page["remaining"], 1)
                self.assertEqual(
                    self.ml(
                        "publish", "--run", result["run"], "--gitery-only", exit_code=3
                    )["code"],
                    "unpackaged",
                )
            if not code:
                self.assertEqual(result["rpms"], 3)

    def test_old_log_has_no_exit_code_or_writes(self):
        log = self.tool_dir / "old"
        log.write_text("Wrote: /demo.rpm\nsisyphus_check: passed\n")
        result = self.ml("diagnose", "--log", str(log), exit_code=4)
        self.assertNotIn("rc", result)
        self.assertFalse(self.logs.exists())
        self.assertEqual(self.calls(), [])

    def test_human_fix_and_retry(self):
        self.staged()
        self.commit()
        self.tool("gear", 'shift 3; exec "$@"')
        log = self.tool_dir / "fixture"
        self.env.update(LOG_FIXTURE=str(log), GEARFLOW_TEST_BUILD_RC="1")
        log.write_text("\n".join(CASES[1]["lines"]))
        result = self.command("build")
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "org.codehaus.mojo:build-helper-maven-plugin:3.6.0", result.stdout
        )
        self.assertNotIn("\x1b", result.stdout)
        self.assertIn("plugin_resolution", self.command("diagnose", "1").stdout)
        spec = self.repo / "altlinux/demo.spec"
        spec.write_text(spec.read_text() + "\n# fix\n")
        log.write_text("\n".join(CASES[4]["lines"]))
        self.env["GEARFLOW_TEST_BUILD_RC"] = "0"
        result = self.command("build")
        self.assertSuccess(result)
        self.assertIn("b2 OK", result.stdout)
        self.assertIn("Wrote:", self.command("log").stdout)
        self.assertIn("b1", self.command("runs").stdout)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
