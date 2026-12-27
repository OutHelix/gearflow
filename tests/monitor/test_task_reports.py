"""Read-only Girar views, including cross-process HTTP and CLI boundaries."""

import copy
import json
import shlex
import unittest
from unittest.mock import Mock, patch

from gearflow.cli import main
from gearflow.monitor import task_reports, task_status, tasks
from gearflow.monitor.common import CheckError
from tests.monitor.support import arguments, fixture, plain_text, streams
from tests.monitor.test_workers import server


def details(identifier, log=None):
    if identifier == 363755:
        progress = fixture("altrepo-363755")
        source = fixture("girar-events-363755")["text"]
    else:
        progress = fixture(f"altrepo-progress-{identifier}")
        source = fixture("girar-check-logs")[str(identifier)]["text"]
    row = task_status.from_progress(progress, identifier)
    client = Mock(timeout=10)
    client.request.side_effect = [json.dumps(progress), source if log is None else log]
    return task_status.load_status(client, row, include_errors=True)


class TaskReportsTest(unittest.TestCase):
    def test_grouped_elf_failure(self):
        row, _ = details(
            437493,
            "2026-Dec-21 10:55:22 :: [x86_64 i586 aarch64] ELF symbols check FAILED",
        )
        self.assertEqual(row["stage"], "ELF symbols check")
        (issue,) = task_reports.failure_items(row)
        self.assertEqual(issue["check"], row["stage"])
        self.assertEqual(issue["architectures"], ["x86_64", "i586", "aarch64"])

    def test_maven_help_is_not_evidence(self):
        report = task_reports.EventReport()
        report.line("[aarch64] [ERROR] Re-run Maven using the -X switch")
        report.line("[aarch64] [ERROR]")
        report.build("1200", "aarch64", "FAILED", "assertj-swing: build FAILED")
        self.assertEqual(
            report.items([])[0]["evidence"], ["assertj-swing: build FAILED"]
        )

    def ml(self, *args, exit_code=0):
        with streams() as (out, err):
            self.assertEqual(main(["ml", *args]), exit_code, out.getvalue())
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertNotIn("\\u001b", out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["v"], 1)
        return result

    def test_compact_is_one_line_per_task_and_fits(self):
        rows = [details(363755)[0], details(437493)[0]]
        for width in (1, 12, 44, 80, 160):
            text = tasks.render(
                rows, arguments("task", "--compact", "--color", "always"), 2, width
            )
            lines = plain_text(text).splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(all(0 < len(line) <= width for line in lines))
            if width >= 80:
                self.assertIn("#4 maven-compiler-plugin", lines[0])
                self.assertIn("ppc64le,x86_64", lines[0])
                self.assertIn("Install check", lines[1])
                self.assertIn("#100 kernel-image", lines[1])
        self.assertNotIn("_issues", tasks.failed_view(rows[0]))

    def test_compact_prioritizes_a_later_subtask_named_by_the_check(self):
        row, _ = details(437142)
        line = tasks.compact_line(row, 80, False)
        self.assertIn("#400 gem-digest-crc", line)
        self.assertNotIn("gem-setup", line)

    def test_failed_selects_before_limit_and_preserves_task_level_check(self):
        summary = fixture("taskoteka-list")
        failed = copy.deepcopy(summary[0])
        failed.update(state="FAILED", id=1, build_time="2000-01-01")
        failed["subtasks"] = {
            "100": {"type": "repo", "pkgname": "ok", "build": {"i586": "built"}}
        }

        def enrich(rows, args):
            self.assertEqual([r["id"] for r in rows], [1])
            return [
                dict(
                    rows[0],
                    stage="Dependencies check",
                    failed_check="Dependencies check",
                )
            ], []

        with (
            patch.object(tasks, "request_json", return_value=[*summary, failed]),
            patch.object(tasks, "fetch_statuses", side_effect=enrich),
            streams() as (out, err),
        ):
            self.assertEqual(main(["task", "-m", "scala", "--failed", "-n", "1"]), 0)
        self.assertIn("Dependencies check", out.getvalue())
        self.assertNotIn("#100", out.getvalue())
        self.assertNotIn("no packages", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_filter_json_only_contains_failed_subtasks(self):
        for identifier, numbers in [
            (363755, ["4"]),
            (437142, ["400"]),
            (437493, ["100"]),
        ]:
            row, _ = details(identifier)
            before = copy.deepcopy(row)
            with (
                self.subTest(identifier=identifier),
                patch.object(tasks, "snapshot", return_value=([row], 1, [])),
                streams() as (out, _),
            ):
                self.assertEqual(
                    main(
                        [
                            "task",
                            "show",
                            str(identifier),
                            "--failed",
                            "--compact",
                            "--json",
                        ]
                    ),
                    0,
                )
                data = json.loads(out.getvalue())[0]
                self.assertEqual(len(out.getvalue().splitlines()), 1)
                self.assertEqual(list(data["subtasks"]), numbers)
                self.assertNotIn("_issues", data)
                self.assertEqual(row, before)

    def test_wait_stops_on_final_frame_and_keeps_intermediate_states(self):
        for state, code in (
            ("TESTED", 0),
            ("DONE", 0),
            ("EPERM", 1),
            ("SWEPT", 1),
            ("FAILED", 1),
        ):

            def frame(s):
                return [dict(id=11, repo="p10", state=s)], 1, []

            with (
                self.subTest(state=state),
                patch.object(
                    tasks,
                    "snapshot",
                    side_effect=[
                        frame("AWAITING"),
                        frame("BUILDING"),
                        frame("FAILING" if code else "COMMITTING"),
                        frame(state),
                    ],
                ),
                patch.object(tasks, "wait") as wait,
                streams() as (out, _),
            ):
                self.assertEqual(
                    main(
                        [
                            "task",
                            "show",
                            "11",
                            "-w",
                            "5",
                            "--until-finished",
                            "--compact",
                        ]
                    ),
                    code,
                )
                self.assertEqual(wait.call_count, 3)
                self.assertIn(state, out.getvalue().splitlines()[-1])
                self.assertNotIn("\033", out.getvalue())

    def test_watch_keeps_original_ids_across_filters_missing_rows_and_errors(self):
        def row(n, state):
            return dict(id=n, repo="p10", owner="scala", state=state)

        replies = [
            [row(1, "AWAITING"), row(2, "AWAITING")],
            CheckError("timeout"),
            [row(3, "AWAITING")],
            [row(2, "BUILDING"), row(1, "DONE"), row(3, "AWAITING")],
            [row(1, "DONE"), row(2, "TESTED"), row(3, "AWAITING")],
        ]
        with (
            patch.object(tasks, "request_json", side_effect=replies),
            patch.object(
                tasks, "fetch_statuses", side_effect=lambda rows, args: (rows, [])
            ),
            patch.object(tasks, "wait") as wait,
            streams() as (out, err),
        ):
            self.assertEqual(
                main(
                    [
                        "task",
                        "-m",
                        "scala",
                        "-s",
                        "AWAITING",
                        "--compact",
                        "--until-finished",
                        "-w",
                        "5",
                    ]
                ),
                0,
            )
        self.assertEqual(wait.call_count, 4)
        self.assertIn("timeout", err.getvalue())
        self.assertIn("missing", err.getvalue())
        self.assertNotIn("3  AWAITING", out.getvalue())
        self.assertIn("1  DONE", out.getvalue())
        self.assertIn("2  TESTED", out.getvalue())

    def test_until_requires_watch(self):
        with streams() as (_, err), self.assertRaises(SystemExit) as exc:
            main(["task", "show", "1", "--until-finished"])
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("requires -w", err.getvalue())

    def test_ml_list_is_one_request_per_page_and_keeps_filters(self):
        rows = fixture("taskoteka-list")
        with (
            patch.object(tasks, "request_json", return_value=rows) as get,
            patch.object(tasks, "fetch_details") as extra,
        ):
            first = self.ml(
                "task",
                "list",
                "-m",
                "ScAlA",
                "-b",
                "sisyphus",
                "-s",
                "tested",
                "-p",
                "python3-*",
                "--limit",
                "1",
            )
            self.assertEqual(first["op"], "task list")
            self.assertEqual(first["remaining"], first["count"] - 1)
            second = self.ml(*shlex.split(first["next"])[2:])
            self.assertNotEqual(first["tasks"][0]["task"], second["tasks"][0]["task"])
            self.assertEqual(second["tasks"][0]["branch"], "sisyphus")
            self.assertEqual(get.call_count, 2)
            extra.assert_not_called()
            self.assertEqual(self.ml("task", "list", "-m", "another")["count"], 0)
            self.assertNotIn("tasks", self.ml("task", "list", "-m", "another"))

    def test_ml_http_workers_use_real_monitor_parsers_for_check_failures(self):
        row = task_status.from_progress(fixture("altrepo-progress-437142"), 437142)
        with (
            server() as (url, requests),
            patch.object(tasks, "API", url),
            patch.object(task_status, "API", url + "/progress/"),
            patch.object(task_status, "TASKS", url + "/"),
        ):
            reply = self.ml("task", "list", "-m", "scala")
            self.assertEqual(reply["tasks"][0]["task"], "435564")
            with patch.object(tasks, "request_json", return_value=row):
                result = self.ml("task", "errors", "437142")
        self.assertEqual(
            requests,
            [
                "/tasks?user=scala&repo=ALL&state=ALL",
                "/progress/437142",
                "/437142/logs/events.1.1.log",
            ],
        )
        self.assertEqual(result["op"], "task errors")
        self.assertEqual(result["source"], "events.1.1.log")
        self.assertEqual(result["count"], 1)
        issue = result["errors"][0]
        self.assertEqual(issue["check"], "Noarch check")
        self.assertEqual(issue["package"], "gem-digest-crc")
        self.assertEqual(issue["subtask"], "400")
        self.assertEqual(issue["architectures"], ["aarch64", "i586", "x86_64"])
        self.assertIn("non-identical", issue["evidence"][0])

    def test_ml_errors_merge_equal_build_evidence_and_page_different_errors(self):
        for identifier in (363755, 437493):
            row, _ = details(identifier)
            with patch.object(tasks, "snapshot", return_value=([row], 1, [])):
                reply = self.ml("task", "errors", str(identifier), "--limit", "1")
                error = reply["errors"][0]
                if identifier == 363755:
                    self.assertEqual(reply["count"], 1)
                    self.assertEqual(
                        set(error["architectures"]),
                        {"i586", "armh", "x86_64", "ppc64le", "aarch64"},
                    )
                    self.assertIn("COMPILATION ERROR", error["evidence"][0])
                else:
                    self.assertEqual(reply["remaining"], 2)
                    self.assertIn("Signature verification failed", error["evidence"])
                    second = self.ml(*shlex.split(reply["next"])[2:])
                    self.assertEqual(second["errors"][0]["architectures"], ["i586"])
                    self.assertIn("%post", second["errors"][0]["evidence"][0])

    def test_resume_clears_stale_context_and_does_not_run_text_from_logs(self):
        log = """2026-Jan-01 10:00:00 :: [armh] #4 first: build start
[armh] fatal error: OLD
2026-Jan-01 10:00:01 :: [armh] #4 first: build FAILED
2026-Jan-01 11:00:00 :: task #363755 for c9f2 resumed by cas:
2026-Jan-01 11:00:01 :: [armh] #4 pkg: build start
[armh] [ERROR] Plugin org.example:broken-plugin:1 could not be resolved token=private
2026-Jan-01 11:00:02 :: [armh] #4 pkg: build FAILED
"""
        row, _ = details(363755, log)
        with patch.object(tasks, "snapshot", return_value=([row], 1, [])):
            reply = self.ml("task", "errors", "363755")
        self.assertNotIn("OLD", str(reply))
        self.assertNotIn("private", str(reply))
        self.assertEqual(reply["errors"][0]["code"], "plugin_resolution")
        self.assertEqual(reply["errors"][0]["architectures"], ["armh"])

    def test_dependency_failure_does_not_blame_a_successful_build(self):
        log = """2026-Jan-01 10:00:00 :: task #437142 for sisyphus started by user:
2026-Jan-01 10:01:00 :: noarch check OK
    aarch64: NEW unmet dependencies detected:
 demo#1.0-alt1:sisyphus+123.100.1.1 libmissing.so.1
2026-Jan-01 10:02:00 :: dependencies check FAILED
2026-Jan-01 10:02:00 :: task #437142 for sisyphus FAILED
"""
        row, _ = details(437142, log)
        with patch.object(tasks, "snapshot", return_value=([row], 1, [])):
            reply = self.ml("task", "errors", "437142")
        issue = reply["errors"][0]
        self.assertEqual(issue["check"], "Dependencies check")
        self.assertIn("libmissing.so.1", issue["evidence"][1])
        self.assertNotIn("subtask", issue)
        self.assertEqual(tasks.failed_view(row)["subtasks"], {})

    def test_mismatched_progress_can_only_use_exact_taskoteka_log(self):
        task = tasks.normalize(fixture("taskoteka-363755"))
        progress = dict(fixture("altrepo-363755"), task_try=999)
        client = Mock(timeout=5)
        client.request.side_effect = [
            json.dumps(progress),
            fixture("girar-events-363755")["text"],
        ]
        row, warning = task_status.load_status(client, task, include_errors=True)
        self.assertIn("no matching", warning)
        self.assertEqual(tasks.failed_view(row)["subtasks"].keys(), {"4"})
        self.assertEqual(
            client.request.call_args.args[0], fixture("girar-events-363755")["url"]
        )
        client.request.reset_mock()
        client.request.side_effect = [json.dumps(progress)]
        row, _ = task_status.load_status(
            client, dict(task, iter=None), include_errors=True
        )
        client.request.assert_called_once()
        self.assertFalse(tasks.failed_view(row)["subtasks"])

    def test_ml_does_not_guess_at_incomplete_diagnostics(self):
        row, _ = details(437142, "<html>")
        with patch.object(tasks, "snapshot", return_value=([row], 1, ["no log"])):
            result = self.ml("task", "errors", "437142", exit_code=4)
            self.assertEqual(result["code"], "diagnostics_unavailable")
            self.assertNotIn("errors", result)
            row["state"] = "BUILDING"
            self.assertEqual(
                self.ml("task", "errors", "437142", exit_code=3)["code"], "task_active"
            )
            row["state"] = "TESTED"
            self.assertEqual(self.ml("task", "errors", "437142")["count"], 0)
        with patch.object(tasks, "request_json", side_effect=CheckError("offline")):
            self.assertEqual(
                self.ml("task", "list", "-m", "scala", exit_code=4)["code"],
                "task_api_unavailable",
            )

    def test_ml_help_and_arguments(self):
        self.assertIn("-m", self.ml("info", "task", "list")["params"])
        self.assertIn("ID", self.ml("info", "task", "errors")["params"])
        for argv in [
            ("list",),
            ("list", "-m", "ALL"),
            ("list", "-m", "scala", "--state", "bad"),
            ("errors", "0"),
            ("errors", "1", "--offset", "-1"),
        ]:
            result = self.ml("task", *argv, exit_code=2)
            self.assertEqual(result["op"], "task " + argv[0])
            self.assertEqual(result["code"], "arguments")
