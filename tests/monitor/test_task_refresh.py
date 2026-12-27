"""Short offline reproductions of Taskoteka, ALTRepo and terminal updates."""

import json
import os
import unittest
from unittest.mock import Mock, patch

from repokeep import cli, task_status, tasks, watch
from tests.monitor.support import arguments, fixture, progress_task, streams


def enrich(
    stage,
    log="",
    *,
    repo="sisyphus",
    state="FAILED",
    archs=(),
    identifier=445535,
    attempt=1,
):
    progress = dict(
        task_id=identifier,
        task_owner="example",
        task_repo=repo,
        task_try=attempt,
        task_iter=1,
        task_state=state,
        task_testonly=1,
        task_stage=stage,
        subtasks=[
            dict(subtask_id=100, archs=[dict(arch=a, stage_status=v) for a, v in archs])
        ],
    )
    row = progress_task(progress)
    client = Mock(timeout=5)
    client.request.side_effect = [json.dumps(progress), log]
    return task_status.load_status(client, row)


def records(*events):
    return "\n".join(
        f"2026-Dec-21 12:00:{n:02d} :: {event}" for n, event in enumerate(events)
    )


class TaskRefreshTest(unittest.TestCase):
    def test_screenshot_stages_survive_unavailable_event_logs(self):
        for identifier, branch, attempt, stage, label in (
            (445535, "sisyphus", 1, "task-build", "Task build"),
            (445532, "p11", 1, "task-repo-unmets", "Dependencies check"),
            (444546, "sisyphus", 2, "task-repo-unmets", "Dependencies check"),
            (442913, "sisyphus", 4, "task-repo-unmets", "Dependencies check"),
            (423765, "sisyphus", 10, "task-repo-unmets", "Dependencies check"),
            (
                445028,
                "p11",
                4,
                "task-check-neighbour-version",
                "Neighbour version check",
            ),
            (445488, "sisyphus", 1, "task-repo-elfsym", "ELF symbols check"),
        ):
            with self.subTest(identifier=identifier):
                row, warning = enrich(
                    stage,
                    "<!doctype html><title>challenge</title>",
                    repo=branch,
                    identifier=identifier,
                    attempt=attempt,
                )
                self.assertIn("HTML", warning)
                self.assertIsNone(row["failed_check"])
                self.assertEqual(row["stage"], label)
                self.assertIn(
                    "Last stage: " + label,
                    tasks.render([row], arguments("task"), 1, 120),
                )

    def test_failed_build_and_dependency_check_are_independent(self):
        row, warning = enrich(
            "task-check-noarch",
            records(
                "noarch check OK",
                "[aarch64] #100 assertj-swing.git 3.17.1-alt1: build FAILED",
                "task #445535 for sisyphus FAILED",
            ),
            archs=[("x86_64", "processed"), ("i586", "processed")],
        )
        self.assertIsNone(warning)
        self.assertIsNone(row["failed_check"])
        self.assertEqual(tasks.stage_text(row), "Task build")
        self.assertEqual(row["subtasks"]["100"]["build"]["aarch64"], "failed")
        text = tasks.render([row], arguments("task", "--arch", "--no-color"), 1, 120)
        self.assertIn("aarch64!", text)
        self.assertIn(
            "[failed on aarch64]", tasks.render([row], arguments("task"), 1, 120)
        )
        self.assertNotIn("Noarch", text)
        row, _ = enrich(
            "task-check-noarch",
            records(
                "noarch check OK",
                "dependencies check FAILED",
                "task #445532 for p11 FAILED",
            ),
            repo="p11",
            identifier=445532,
            archs=[(a, "processed") for a in tasks.ARCHITECTURES],
        )
        self.assertEqual(tasks.stage_text(row), "Dependencies check")
        self.assertEqual(row["stage"], "Dependencies check")
        self.assertEqual(set(row["subtasks"]["100"]["build"].values()), {"built"})

    def test_new_run_and_success_remove_old_errors_and_message_noise(self):
        log = records(
            "noarch check FAILED",
            "task #445535 for sisyphus resumed by user:",
            "message: noarch check FAILED",
            "noarch check OK",
            "task #445535 for sisyphus FAILED",
        )
        row, warning = enrich("task-check-noarch", log)
        self.assertIsNone(warning)
        self.assertIsNone(tasks.stage_text(row))
        self.assertIsNone(row["failed_check"])
        row, warning = enrich(
            "task-build", records("noarch check FAILED", "task #11 for p10 FAILED")
        )
        self.assertIn("does not match", warning)
        self.assertIsNone(row["failed_check"])

    def test_all_failed_check_architectures_are_visible(self):
        data = fixture("altrepo-progress-437493")
        client = Mock(timeout=10)
        client.request.side_effect = [
            json.dumps(data),
            fixture("girar-check-logs")["437493"]["text"],
        ]
        row, warning = task_status.load_status(client, progress_task(data))
        self.assertIsNone(warning)
        self.assertEqual(row["failed_check"], "[aarch64] install check")
        for arch in tasks.ARCHITECTURES:
            self.assertIn("[" + arch + "] install check", tasks.stage_text(row))
            self.assertEqual(row["subtasks"]["100"]["build"][arch], "built")

    def test_malformed_architecture_does_not_hide_status(self):
        row, warning = enrich(
            "task-repo-elfsym", state="BUILDING", archs=[("x86_64", None)]
        )
        self.assertIn("architecture", warning)
        self.assertEqual(row["stage"], "ELF symbols check")
        self.assertEqual(row["subtasks"]["100"]["build"], {})

    def test_building_reports_in_progress_without_guessing_an_outcome(self):
        for branch in ("p10", "c9f2"):
            for stage in ("", "task-build", "task-check-noarch"):
                with self.subTest(branch=branch, stage=stage):
                    row, warning = enrich(
                        stage,
                        repo=branch,
                        state="BUILDING",
                        archs=[("x86_64", "started"), ("i586", "processed")],
                    )
                    self.assertIsNone(warning)
                    self.assertEqual(row["stage"], "Task build")
                    self.assertIn(
                        "[building on x86_64]",
                        tasks.render([row], arguments("task"), 1, 120),
                    )
                    text = tasks.render(
                        [row], arguments("task", "--arch", "--no-color"), 1, 140
                    )
                    self.assertIn("x86_64*  i586  aarch64  armh", text)
                    self.assertNotIn("ppc64le", text)
                    self.assertNotIn("Noarch check", text)
                    self.assertEqual(
                        row["subtasks"]["100"]["build"],
                        {"x86_64": "building", "i586": "built"},
                    )

    def test_older_architecture_does_not_inherit_stale_failure(self):
        task = tasks.normalize(fixture("taskoteka-363755"))
        progress = fixture("altrepo-363755")
        progress["subtasks"][0]["archs"] = [dict(arch="armh", stage_status="started")]
        progress["task_state"] = task["state"] = "BUILDING"
        client = Mock(timeout=10)
        client.request.return_value = json.dumps(progress)
        row, _ = task_status.load_status(client, task)
        text = tasks.render([row], arguments("task", "--arch", "--no-color"), 1, 180)
        self.assertEqual(text.count("ppc64le"), 4)
        self.assertEqual(text.count("armh*"), 1)
        self.assertEqual(row["subtasks"]["4"]["build"], {"armh": "building"})
        self.assertEqual(row["subtasks"]["20"]["build"], {})

    def test_watch_interval_includes_fetch_time_and_works_after_show(self):
        row = fixture("taskoteka-detail")
        with (
            patch.object(tasks, "request_json", return_value=row),
            patch.object(tasks.time, "monotonic", side_effect=[100, 102]),
            patch.object(tasks, "wait", side_effect=tasks.WatchQuit) as wait,
            streams() as (out, err),
        ):
            self.assertEqual(cli.run(["task", "show", "435564", "-w", "5"]), 0)
        self.assertEqual(wait.call_args.args[0], 3)
        self.assertIn("Every 5s", out.getvalue())
        self.assertNotIn("\033", out.getvalue())
        self.assertFalse(err.getvalue())

    def test_watch_scroll_resize_retry_and_shrinking_result(self):
        screen = watch.WatchScreen()

        def full(width):
            return "\n".join(f"row {i}" for i in range(20))

        with (
            streams() as (out, _),
            patch.object(
                watch.shutil,
                "get_terminal_size",
                return_value=os.terminal_size((50, 8)),
            ) as size,
        ):
            screen.update(full)
            self.assertIn("row 0", out.getvalue())
            self.assertNotIn("row 6", out.getvalue())
            self.assertIn("1-6/20", out.getvalue())
            screen.refresh(b"G")
            self.assertIn("row 19", out.getvalue())
            screen.refresh(b"\033[A")
            self.assertEqual(screen.offset, 13)
            screen.update(full)
            self.assertEqual(screen.offset, 13)
            self.assertEqual(out.getvalue().count("\033[2J"), 1)
            screen.update(None, "Retry in 5s")
            self.assertIn("Retry in 5s", out.getvalue())
            self.assertIn("row 13", out.getvalue().split("\033[H")[-1])
            size.return_value = os.terminal_size((28, 6))
            screen.refresh()
            frame = out.getvalue().split("\033[H")[-1]
            self.assertEqual(frame.count("\n"), 5)
            screen.update(lambda width: "short")
            self.assertEqual(screen.offset, 0)
            self.assertTrue(out.getvalue().endswith("short\033[J\r\n"))
