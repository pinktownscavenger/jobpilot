from __future__ import annotations

import sys
import tempfile
import unittest
from io import StringIO
from datetime import date
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import orchestrate_daily  # noqa: E402


class ProgressEmailTest(unittest.TestCase):
    def test_ready_jobs_today_only_includes_new_ready_jobs(self) -> None:
        before = pd.DataFrame(
            [
                {
                    "job_title": "Old Analyst",
                    "company": "Acme",
                    "location": "Remote",
                    "job_link": "https://example.com/old",
                    "application_status": "ready_to_apply",
                    "resume_status": "drafted",
                }
            ]
        )
        after = pd.DataFrame(
            [
                {
                    "job_title": "Old Analyst",
                    "company": "Acme",
                    "location": "Remote",
                    "job_link": "https://example.com/old",
                    "application_status": "ready_to_apply",
                    "resume_status": "drafted",
                },
                {
                    "job_title": "New Analyst",
                    "company": "Beta",
                    "location": "Remote",
                    "job_link": "https://example.com/new",
                    "application_status": "ready_to_apply",
                    "resume_status": "drafted",
                },
            ]
        )

        ready_today = orchestrate_daily.ready_jobs_today(before, after)

        self.assertEqual(len(ready_today), 1)
        self.assertEqual(ready_today.iloc[0]["job_title"], "New Analyst")

    def test_progress_email_omits_resume_paths_and_job_links(self) -> None:
        after = pd.DataFrame(
            [
                {
                    "job_title": "New Analyst",
                    "company": "Beta",
                    "location": "Remote",
                    "job_link": "https://example.com/new",
                    "application_status": "ready_to_apply",
                    "resume_status": "drafted",
                }
            ]
        )

        _, text, html_body = orchestrate_daily.build_progress_email(
            date(2026, 8, 4), after, after
        )

        self.assertIn("New Analyst at Beta", text)
        self.assertIn("<table", html_body)
        self.assertIn("New Analyst at Beta", html_body)
        self.assertNotIn("https://example.com/new", text)
        self.assertNotIn("https://example.com/new", html_body)
        self.assertNotIn("Resume:", text)
        self.assertNotIn("Resume:", html_body)
        self.assertNotIn("resumes/generated", text)
        self.assertNotIn("resumes/generated", html_body)

    def test_daily_run_drafts_all_pending_resumes(self) -> None:
        commands: list[list[str]] = []
        original_log_dir = orchestrate_daily.LOG_DIR
        original_load_dotenv = orchestrate_daily.load_dotenv
        original_read_tracker_jobs = orchestrate_daily.read_tracker_jobs
        original_run_step = orchestrate_daily.run_step
        original_send_progress_email = orchestrate_daily.send_progress_email
        original_sync_jobs_csv_to_git = orchestrate_daily.sync_jobs_csv_to_git
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                orchestrate_daily.LOG_DIR = Path(temp_dir)
                orchestrate_daily.load_dotenv = lambda: None
                orchestrate_daily.read_tracker_jobs = (
                    lambda log_file: orchestrate_daily.jobpilot.empty_jobs_frame()
                )
                orchestrate_daily.run_step = lambda args, log_file: commands.append(args) or 0
                orchestrate_daily.send_progress_email = (
                    lambda subject, text, html_body, log_file: None
                )
                orchestrate_daily.sync_jobs_csv_to_git = (
                    lambda run_date, log_file: commands.append(["git-sync"]) or 0
                )

                exit_code = orchestrate_daily.main()
        finally:
            orchestrate_daily.LOG_DIR = original_log_dir
            orchestrate_daily.load_dotenv = original_load_dotenv
            orchestrate_daily.read_tracker_jobs = original_read_tracker_jobs
            orchestrate_daily.run_step = original_run_step
            orchestrate_daily.send_progress_email = original_send_progress_email
            orchestrate_daily.sync_jobs_csv_to_git = original_sync_jobs_csv_to_git

        self.assertEqual(exit_code, 0)
        self.assertEqual(commands, [[], ["--draft-pending-resumes"], ["git-sync"]])

    def test_sync_jobs_csv_to_git_commits_and_pushes_changed_csv(self) -> None:
        commands: list[list[str]] = []
        original_jobs_csv_has_changes = orchestrate_daily.jobs_csv_has_changes
        original_run_git = orchestrate_daily.run_git
        try:
            orchestrate_daily.jobs_csv_has_changes = lambda log_file: True
            orchestrate_daily.run_git = lambda args, log_file: commands.append(args) or 0

            exit_code = orchestrate_daily.sync_jobs_csv_to_git(
                date(2026, 8, 10), StringIO()
            )
        finally:
            orchestrate_daily.jobs_csv_has_changes = original_jobs_csv_has_changes
            orchestrate_daily.run_git = original_run_git

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            commands,
            [
                ["add", "data/jobs.csv"],
                [
                    "commit",
                    "-m",
                    "Update jobs tracker 2026-08-10",
                    "--",
                    "data/jobs.csv",
                ],
                ["push"],
            ],
        )

    def test_sync_jobs_csv_to_git_skips_when_csv_is_unchanged(self) -> None:
        commands: list[list[str]] = []
        original_jobs_csv_has_changes = orchestrate_daily.jobs_csv_has_changes
        original_run_git = orchestrate_daily.run_git
        try:
            orchestrate_daily.jobs_csv_has_changes = lambda log_file: False
            orchestrate_daily.run_git = lambda args, log_file: commands.append(args) or 0

            exit_code = orchestrate_daily.sync_jobs_csv_to_git(
                date(2026, 8, 10), StringIO()
            )
        finally:
            orchestrate_daily.jobs_csv_has_changes = original_jobs_csv_has_changes
            orchestrate_daily.run_git = original_run_git

        self.assertEqual(exit_code, 0)
        self.assertEqual(commands, [])


if __name__ == "__main__":
    unittest.main()
