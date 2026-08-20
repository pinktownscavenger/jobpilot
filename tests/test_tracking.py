from __future__ import annotations

import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import main as jobpilot  # noqa: E402


class FakeWorksheet:
    def __init__(self, values: list[list[str]] | None = None) -> None:
        self.values = values or []
        self.cleared = False
        self.updates: list[tuple[list[list[str]], str]] = []
        self.validations: list[tuple[str, Any, list[str], bool, bool]] = []
        self.fail_update = False
        self.fail_update_count = 0
        self.fail_validation = False
        self.fail_validation_count = 0

    def get_all_values(self) -> list[list[str]]:
        return self.values

    def clear(self) -> None:
        self.cleared = True
        self.values = []

    def update(self, values: list[list[str]], range_name: str) -> None:
        if self.fail_update_count:
            self.fail_update_count -= 1
            raise RuntimeError("sheet update failed once")
        if self.fail_update:
            raise RuntimeError("sheet update failed")
        self.updates.append((values, range_name))
        if range_name == "A1":
            self.values = values

    def add_validation(
        self,
        range_name: str,
        condition_type: Any,
        values: list[str],
        strict: bool = False,
        showCustomUi: bool = False,
    ) -> None:
        if self.fail_validation_count:
            self.fail_validation_count -= 1
            raise RuntimeError("validation failed once")
        if self.fail_validation:
            raise RuntimeError("validation failed")
        self.validations.append(
            (range_name, condition_type, values, strict, showCustomUi)
        )


def preferences() -> dict:
    return jobpilot.deep_merge(jobpilot.DEFAULT_CONFIG, {})


def namespace(**overrides: object) -> argparse.Namespace:
    defaults = {
        "tracker_backend": None,
        "output": jobpilot.DEFAULT_OUTPUT_PATH,
        "sheet_id": None,
        "worksheet": None,
        "google_credentials": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


class TrackerSettingsTest(unittest.TestCase):
    def test_tracker_cli_overrides_config(self) -> None:
        prefs = preferences()
        prefs["tracking"]["backend"] = "csv"

        settings = jobpilot.resolve_tracker_settings(
            namespace(
                tracker_backend="google_sheets",
                sheet_id="sheet-123",
                worksheet="Applications",
                google_credentials=Path("config/google-service-account.json"),
            ),
            prefs,
        )

        self.assertEqual(settings["backend"], "google_sheets")
        self.assertEqual(settings["spreadsheet_id"], "sheet-123")
        self.assertEqual(settings["worksheet_name"], "Applications")
        self.assertEqual(
            settings["credentials_path"], Path("config/google-service-account.json")
        )


class CsvTrackerStoreTest(unittest.TestCase):
    def test_csv_store_round_trips_tracker_columns(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "jobs.csv"
            store = jobpilot.CsvTrackerStore(output_path)
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "Analyst",
                        "company": "Acme",
                        "location": "Remote",
                        "salary": "",
                        "job_type": "fulltime",
                        "job_link": "https://example.com/job",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "found",
                        "resume_status": "not_started",
                    }
                ]
            )

            store.write_jobs(jobs)
            read_back = store.read_jobs(preferences())

            self.assertEqual(read_back.to_dict("records"), jobs.to_dict("records"))


class GoogleSheetsTrackerStoreTest(unittest.TestCase):
    def test_empty_sheet_gets_header_row(self) -> None:
        worksheet = FakeWorksheet()
        store = jobpilot.GoogleSheetsTrackerStore(
            "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
        )

        jobs = store.read_jobs(preferences())

        self.assertTrue(jobs.empty)
        self.assertEqual(worksheet.updates, [([jobpilot.TRACKING_COLUMNS], "A1")])
        self.assertEqual(len(worksheet.validations), len(jobpilot.YES_NO_COLUMNS))

    def test_blank_sheet_row_gets_header_row(self) -> None:
        worksheet = FakeWorksheet([[]])
        store = jobpilot.GoogleSheetsTrackerStore(
            "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
        )

        jobs = store.read_jobs(preferences())

        self.assertTrue(jobs.empty)
        self.assertEqual(worksheet.updates, [([jobpilot.TRACKING_COLUMNS], "A1")])
        self.assertEqual(len(worksheet.validations), len(jobpilot.YES_NO_COLUMNS))

    def test_existing_sheet_gets_missing_yes_no_columns(self) -> None:
        old_columns = [
            column
            for column in jobpilot.TRACKING_COLUMNS
            if column not in jobpilot.YES_NO_COLUMNS
        ]
        old_row = [
            "Analyst",
            "Acme",
            "Remote",
            "",
            "fulltime",
            "https://example.com/job",
            "found",
            "not_started",
        ]
        worksheet = FakeWorksheet([old_columns, old_row])
        store = jobpilot.GoogleSheetsTrackerStore(
            "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
        )

        jobs = store.read_jobs(preferences())

        self.assertEqual(jobs.iloc[0]["applied"], "no")
        self.assertEqual(jobs.iloc[0]["resume_drafted"], "no")
        self.assertEqual(worksheet.values[0], jobpilot.TRACKING_COLUMNS)
        self.assertEqual(len(worksheet.validations), len(jobpilot.YES_NO_COLUMNS))

    def test_missing_sheet_columns_fail_clearly(self) -> None:
        worksheet = FakeWorksheet([["job_title", "company"]])
        store = jobpilot.GoogleSheetsTrackerStore(
            "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
        )

        with self.assertRaisesRegex(RuntimeError, "missing required columns"):
            store.read_jobs(preferences())

    def test_sheet_status_wins_when_duplicate_job_is_merged(self) -> None:
        existing_row = [
            "Analyst",
            "Acme",
            "Remote",
            "",
            "fulltime",
            "https://example.com/job",
            "yes",
            "yes",
            "no",
            "no",
            "no",
            "applied",
            "drafted",
        ]
        worksheet = FakeWorksheet([jobpilot.TRACKING_COLUMNS, existing_row])
        store = jobpilot.GoogleSheetsTrackerStore(
            "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
        )
        new_jobs = pd.DataFrame(
            [
                {
                    "job_title": "Analyst",
                    "company": "Acme",
                    "location": "Remote",
                    "salary": "",
                    "job_type": "fulltime",
                    "job_link": "https://example.com/job",
                    "applied": "no",
                    "resume_drafted": "no",
                    "resume_reviewed": "no",
                    "follow_up": "no",
                    "rejected": "no",
                    "application_status": "found",
                    "resume_status": "not_started",
                }
            ]
        )

        added_count, total_count = jobpilot.update_jobs_tracker(
            store, new_jobs, preferences()
        )

        self.assertEqual((added_count, total_count), (0, 1))
        self.assertTrue(worksheet.cleared)
        applied_index = jobpilot.TRACKING_COLUMNS.index("applied")
        application_status_index = jobpilot.TRACKING_COLUMNS.index("application_status")
        resume_status_index = jobpilot.TRACKING_COLUMNS.index("resume_status")
        self.assertEqual(worksheet.values[1][applied_index], "yes")
        self.assertEqual(worksheet.values[1][application_status_index], "applied")
        self.assertEqual(worksheet.values[1][resume_status_index], "drafted")

    def test_validation_failure_does_not_fail_sheet_write(self) -> None:
        worksheet = FakeWorksheet([jobpilot.TRACKING_COLUMNS])
        worksheet.fail_validation = True
        store = jobpilot.GoogleSheetsTrackerStore(
            "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
        )
        jobs = pd.DataFrame(
            [
                {
                    "job_title": "Analyst",
                    "company": "Acme",
                    "location": "Remote",
                    "salary": "",
                    "job_type": "fulltime",
                    "job_link": "https://example.com/job",
                    "applied": "no",
                    "resume_drafted": "no",
                    "resume_reviewed": "no",
                    "follow_up": "no",
                    "rejected": "no",
                    "application_status": "found",
                    "resume_status": "not_started",
                }
            ]
        )

        original_sleep = jobpilot.time.sleep
        try:
            jobpilot.time.sleep = lambda seconds: None
            store.write_jobs(jobs)
        finally:
            jobpilot.time.sleep = original_sleep

        self.assertEqual(worksheet.values[0], jobpilot.TRACKING_COLUMNS)
        self.assertEqual(worksheet.values[1][0], "Analyst")

    def test_transient_validation_failure_retries_before_warning(self) -> None:
        worksheet = FakeWorksheet([jobpilot.TRACKING_COLUMNS])
        worksheet.fail_validation_count = 1
        store = jobpilot.GoogleSheetsTrackerStore(
            "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
        )
        original_sleep = jobpilot.time.sleep
        try:
            jobpilot.time.sleep = lambda seconds: None
            store.apply_yes_no_validation()
        finally:
            jobpilot.time.sleep = original_sleep

        self.assertEqual(len(worksheet.validations), len(jobpilot.YES_NO_COLUMNS))

    def test_transient_google_sheet_write_failure_retries_before_csv_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "jobs.csv"
            worksheet = FakeWorksheet([jobpilot.TRACKING_COLUMNS])
            worksheet.fail_update_count = 1
            primary = jobpilot.GoogleSheetsTrackerStore(
                "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
            )
            fallback = jobpilot.CsvTrackerStore(output_path)
            store = jobpilot.FallbackTrackerStore(primary, fallback)
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "Retry Analyst",
                        "company": "Acme",
                        "location": "Remote",
                        "salary": "",
                        "job_type": "fulltime",
                        "job_link": "https://example.com/retry",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "found",
                        "resume_status": "not_started",
                    }
                ]
            )
            original_sleep = jobpilot.time.sleep
            try:
                jobpilot.time.sleep = lambda seconds: None
                store.write_jobs(jobs)
            finally:
                jobpilot.time.sleep = original_sleep

            self.assertFalse(output_path.exists())
            self.assertEqual(worksheet.values[1][0], "Retry Analyst")

    def test_google_sheet_write_failure_falls_back_to_csv(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "jobs.csv"
            worksheet = FakeWorksheet([jobpilot.TRACKING_COLUMNS])
            worksheet.fail_update = True
            primary = jobpilot.GoogleSheetsTrackerStore(
                "sheet-123", "Jobs", Path("creds.json"), worksheet=worksheet
            )
            fallback = jobpilot.CsvTrackerStore(output_path)
            store = jobpilot.FallbackTrackerStore(primary, fallback)
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "Fallback Analyst",
                        "company": "Acme",
                        "location": "Remote",
                        "salary": "",
                        "job_type": "fulltime",
                        "job_link": "https://example.com/fallback",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "found",
                        "resume_status": "not_started",
                    }
                ]
            )

            original_sleep = jobpilot.time.sleep
            try:
                jobpilot.time.sleep = lambda seconds: None
                store.write_jobs(jobs)
            finally:
                jobpilot.time.sleep = original_sleep
            read_back = fallback.read_jobs(preferences())

        self.assertEqual(read_back.iloc[0]["job_title"], "Fallback Analyst")

    def test_yes_no_columns_sync_to_statuses(self) -> None:
        jobs = pd.DataFrame(
            [
                {
                    "job_title": "Applied Job",
                    "company": "Acme",
                    "location": "Remote",
                    "salary": "",
                    "job_type": "fulltime",
                    "job_link": "https://example.com/applied",
                    "applied": "yes",
                    "resume_drafted": "yes",
                    "resume_reviewed": "no",
                    "follow_up": "no",
                    "rejected": "no",
                    "application_status": "found",
                    "resume_status": "not_started",
                },
                {
                    "job_title": "Rejected Job",
                    "company": "Acme",
                    "location": "Remote",
                    "salary": "",
                    "job_type": "fulltime",
                    "job_link": "https://example.com/rejected",
                    "applied": "yes",
                    "resume_drafted": "yes",
                    "resume_reviewed": "yes",
                    "follow_up": "no",
                    "rejected": "yes",
                    "application_status": "found",
                    "resume_status": "not_started",
                },
            ]
        )

        synced = jobpilot.prepare_tracker_frame(jobs)

        self.assertEqual(synced.iloc[0]["application_status"], "applied")
        self.assertEqual(synced.iloc[0]["resume_status"], "drafted")
        self.assertEqual(synced.iloc[1]["application_status"], "rejected")
        self.assertEqual(synced.iloc[1]["resume_status"], "reviewed")


class FakeTrackerStore:
    label = "fake"

    def __init__(self, jobs: pd.DataFrame) -> None:
        self.jobs = jobs
        self.written_jobs: pd.DataFrame | None = None

    def read_jobs(self, preferences: dict[str, Any]) -> pd.DataFrame:
        return self.jobs.copy()

    def write_jobs(self, jobs: pd.DataFrame) -> None:
        self.written_jobs = jobs.copy()


class ResumeDraftTrackingTest(unittest.TestCase):
    def stub_resume_result(self) -> dict[str, Any]:
        return {
            "content": {
                "experience": [
                    {
                        "title": "Analyst",
                        "company": "Acme",
                        "location": "Remote",
                        "dates": "January 2024 - June 2024",
                        "bullets": ["Built Python reports.", "Queried SQL data.", "Improved reporting."],
                    }
                ],
                "projects": [
                    {
                        "name": "Forecasting Project",
                        "tools": "Python, SQL",
                        "bullets": ["Modeled trends.", "Presented findings."],
                    }
                ],
                "skills_additions": {"Programming & Data Tools": ["Python", "SQL"]},
            },
            "selection": {"selected_project_ids": []},
            "drafting": {"project_bullets": {}},
        }

    def test_draft_next_resume_sets_resume_drafted_yes(self) -> None:
        prefs = preferences()
        with tempfile.TemporaryDirectory() as temp_dir:
            prefs["resume_generation"]["output_dir"] = temp_dir
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "Analyst",
                        "company": "Acme",
                        "location": "Remote",
                        "salary": "",
                        "job_type": "fulltime",
                        "job_link": "https://example.com/job",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "found",
                        "resume_status": "not_started",
                    }
                ]
            )
            tracker = FakeTrackerStore(jobs)
            original_generate = jobpilot.generate_tailored_resume_result
            original_render = jobpilot.render_resume
            original_compile = jobpilot.compile_latex
            try:
                jobpilot.generate_tailored_resume_result = (
                    lambda job, prefs: self.stub_resume_result()
                )
                jobpilot.render_resume = lambda content, prefs: "resume"
                jobpilot.compile_latex = lambda tex_path, output_dir: None

                jobpilot.draft_next_resume(tracker, prefs)

                resume_dir = Path(temp_dir) / "acme-analyst"
                self.assertTrue((resume_dir / "acme-analyst.selection.json").exists())
                self.assertTrue((resume_dir / "acme-analyst.drafting.json").exists())
                self.assertTrue((resume_dir / "acme-analyst.ats-input.txt").exists())
            finally:
                jobpilot.generate_tailored_resume_result = original_generate
                jobpilot.render_resume = original_render
                jobpilot.compile_latex = original_compile

        self.assertIsNotNone(tracker.written_jobs)
        written = tracker.written_jobs.iloc[0]
        self.assertEqual(written["application_status"], "ready_to_apply")
        self.assertEqual(written["resume_status"], "drafted")
        self.assertEqual(written["resume_drafted"], "yes")

    def test_draft_next_resume_scores_ats_text_when_description_exists(self) -> None:
        prefs = preferences()
        with tempfile.TemporaryDirectory() as temp_dir:
            prefs["resume_generation"]["output_dir"] = temp_dir
            prefs["resume_generation"]["job_details_path"] = str(
                Path(temp_dir) / "job_details.json"
            )
            Path(prefs["resume_generation"]["job_details_path"]).write_text(
                json.dumps(
                    {
                        "https://example.com/job": {
                            "description": "Required: Python and SQL."
                        }
                    }
                ),
                encoding="utf-8",
            )
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "Analyst",
                        "company": "Acme",
                        "location": "Remote",
                        "salary": "",
                        "job_type": "fulltime",
                        "job_link": "https://example.com/job",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "found",
                        "resume_status": "not_started",
                    }
                ]
            )
            tracker = FakeTrackerStore(jobs)
            original_generate = jobpilot.generate_tailored_resume_result
            original_render = jobpilot.render_resume
            original_compile = jobpilot.compile_latex
            original_score = jobpilot.score_generated_resume_with_ats
            calls = []
            try:
                jobpilot.generate_tailored_resume_result = (
                    lambda job, prefs: self.stub_resume_result()
                )
                jobpilot.render_resume = lambda content, prefs: "resume"

                def fake_compile(tex_path: Path, output_dir: Path) -> Path:
                    pdf_path = output_dir / f"{tex_path.stem}.pdf"
                    pdf_path.write_text("pdf", encoding="utf-8")
                    return pdf_path

                def fake_score(
                    resume_path: Path, job_description: str, output_path: Path
                ) -> dict[str, Any]:
                    calls.append((resume_path, job_description, output_path))
                    report = {"success": True, "score": 88, "source": "test"}
                    output_path.write_text(json.dumps(report), encoding="utf-8")
                    return report

                jobpilot.compile_latex = fake_compile
                jobpilot.score_generated_resume_with_ats = fake_score

                jobpilot.draft_next_resume(tracker, prefs)

                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0].name, "acme-analyst.ats-input.txt")
                self.assertTrue(calls[0][0].exists())
                self.assertEqual(calls[0][1], "Required: Python and SQL.")
                self.assertEqual(calls[0][2].name, "acme-analyst.ats.json")
                self.assertTrue(calls[0][2].exists())
            finally:
                jobpilot.generate_tailored_resume_result = original_generate
                jobpilot.render_resume = original_render
                jobpilot.compile_latex = original_compile
                jobpilot.score_generated_resume_with_ats = original_score

    def test_draft_next_resume_scores_ats_when_pdf_compile_fails(self) -> None:
        prefs = preferences()
        with tempfile.TemporaryDirectory() as temp_dir:
            prefs["resume_generation"]["output_dir"] = temp_dir
            prefs["resume_generation"]["job_details_path"] = str(
                Path(temp_dir) / "job_details.json"
            )
            Path(prefs["resume_generation"]["job_details_path"]).write_text(
                json.dumps(
                    {
                        "https://example.com/job": {
                            "description": "Required: Python and SQL."
                        }
                    }
                ),
                encoding="utf-8",
            )
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "Analyst",
                        "company": "Acme",
                        "location": "Remote",
                        "salary": "",
                        "job_type": "fulltime",
                        "job_link": "https://example.com/job",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "found",
                        "resume_status": "not_started",
                    }
                ]
            )
            tracker = FakeTrackerStore(jobs)
            original_generate = jobpilot.generate_tailored_resume_result
            original_render = jobpilot.render_resume
            original_compile = jobpilot.compile_latex
            original_score = jobpilot.score_generated_resume_with_ats
            calls = []
            try:
                jobpilot.generate_tailored_resume_result = (
                    lambda job, prefs: self.stub_resume_result()
                )
                jobpilot.render_resume = lambda content, prefs: "resume"
                jobpilot.compile_latex = lambda tex_path, output_dir: None

                def fake_score(
                    resume_path: Path, job_description: str, output_path: Path
                ) -> dict[str, Any]:
                    calls.append((resume_path, job_description, output_path))
                    report = {"success": True, "score": 88, "source": "test"}
                    output_path.write_text(json.dumps(report), encoding="utf-8")
                    return report

                jobpilot.score_generated_resume_with_ats = fake_score

                jobpilot.draft_next_resume(tracker, prefs)

                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0].name, "acme-analyst.ats-input.txt")
            finally:
                jobpilot.generate_tailored_resume_result = original_generate
                jobpilot.render_resume = original_render
                jobpilot.compile_latex = original_compile
                jobpilot.score_generated_resume_with_ats = original_score

    def test_score_generated_resume_with_ats_skips_missing_description(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "resume.ats.json"

            result = jobpilot.score_generated_resume_with_ats(
                Path(temp_dir) / "resume.pdf",
                "",
                output_path,
            )

            self.assertIsNone(result)
            self.assertFalse(output_path.exists())

    def test_clean_ats_job_description_drops_usajobs_noise_sections(self) -> None:
        description = """
        Overview:
        Serve as a Program Analyst supporting data-driven reporting.

        Duties
        Build Python reports and SQL queries for operational metrics.

        Qualifications:
        Specialized Experience: Experience analyzing program data and presenting findings.

        Education:
        Degree in data science, statistics, computer science, or a related quantitative field.

        Required Documents:
        Resume
        SF-50
        26-13018177-PUBLIC

        How to Apply:
        Click the Apply Online button on USAJobs.

        Agency Contact Information:
        HR Specialist
        hr@example.gov

        Fair and Transparent:
        The Federal hiring process is set up to be fair and transparent.
        """

        cleaned = jobpilot.clean_ats_job_description(description)

        self.assertIn("Serve as a Program Analyst", cleaned)
        self.assertIn("Build Python reports and SQL queries", cleaned)
        self.assertIn("Specialized Experience", cleaned)
        self.assertIn("Degree in data science", cleaned)
        self.assertNotIn("SF-50", cleaned)
        self.assertNotIn("26-13018177-PUBLIC", cleaned)
        self.assertNotIn("Apply Online", cleaned)
        self.assertNotIn("Agency Contact Information", cleaned)
        self.assertNotIn("Federal hiring process", cleaned)

    def test_clean_ats_job_description_preserves_private_sector_posting(self) -> None:
        description = """
        About the role
        You will build forecasting workflows with Python, SQL, and Tableau.
        Collaborate with product teams to explain model performance.

        Requirements:
        Experience with analytics, reports, and stakeholder communication.
        Equal opportunity employer.
        """

        cleaned = jobpilot.clean_ats_job_description(description)

        self.assertIn("You will build forecasting workflows", cleaned)
        self.assertIn("Experience with analytics", cleaned)
        self.assertNotIn("Equal opportunity employer", cleaned)

    def test_clean_ats_job_description_handles_markdown_and_uppercase_headings(self) -> None:
        description = """
        ### REQUIRED SKILLS
        Python, SQL, and machine learning.

        BENEFITS
        $116,000 - $130,000 per year
        Benefits are a valuable part of federal compensation.

        QUALIFICATIONS:
        One year of specialized experience building reports.
        """

        cleaned = jobpilot.clean_ats_job_description(description)

        self.assertIn("Python, SQL, and machine learning", cleaned)
        self.assertIn("One year of specialized experience", cleaned)
        self.assertNotIn("$116,000", cleaned)
        self.assertNotIn("federal compensation", cleaned)

    def test_render_ats_scoring_text_uses_parser_friendly_format(self) -> None:
        prefs = preferences()
        prefs["resume"]["education"] = [
            {
                "institution": "Example University",
                "location": "City, ST",
                "degree": "M.S. Data Science",
                "dates": "May 2027",
            }
        ]

        text = jobpilot.render_ats_scoring_text(self.stub_resume_result()["content"], prefs)

        self.assertIn("ACADEMIC BACKGROUND:", text)
        self.assertIn("Example University | City, ST", text)
        self.assertIn("Master of Science Data Science", text)
        self.assertIn("EXPERIENCE:", text)
        self.assertIn("Analyst | Acme | January 2024 - June 2024", text)
        self.assertIn("PROJECTS:", text)
        self.assertIn("Forecasting Project | Python, SQL", text)
        self.assertIn("SKILLS:", text)

    def test_normalize_ats_degree_expands_common_abbreviations(self) -> None:
        self.assertEqual(
            jobpilot.normalize_ats_degree("M.S. in Data Science & Analytics"),
            "Master of Science in Data Science & Analytics",
        )
        self.assertEqual(
            jobpilot.normalize_ats_degree("B.S. in Computer Science"),
            "Bachelor of Science in Computer Science",
        )


class ResumeGenerationPipelineTest(unittest.TestCase):
    def sample_catalog(self) -> dict[str, Any]:
        return {
            "experience": [
                {
                    "id": "exp_001",
                    "heading": "Analyst, Acme, January 2024 - June 2024",
                    "title": "Analyst",
                    "company": "Acme",
                    "location": "",
                    "dates": "January 2024 - June 2024",
                    "raw_text": "1. Analyst, Acme, January 2024 - June 2024\n- Built reports.",
                },
                {
                    "id": "exp_002",
                    "heading": "Scientist, Beta, July 2023 - December 2023",
                    "title": "Scientist",
                    "company": "Beta",
                    "location": "",
                    "dates": "July 2023 - December 2023",
                    "raw_text": "2. Scientist, Beta, July 2023 - December 2023\n- Built models.",
                },
                {
                    "id": "exp_003",
                    "heading": "Intern, Core, January 2023 - June 2023",
                    "title": "Intern",
                    "company": "Core",
                    "location": "",
                    "dates": "January 2023 - June 2023",
                    "raw_text": "3. Intern, Core, January 2023 - June 2023\n- Queried data.",
                }
            ],
            "projects": [
                {
                    "id": "proj_001",
                    "heading": "Classification Project",
                    "tools": "Python, XGBoost",
                    "raw_text": "### Classification Project\n*Python, XGBoost*\nBuilt a model.",
                },
                {
                    "id": "proj_002",
                    "heading": "Reporting Project",
                    "tools": "",
                    "raw_text": "### Reporting Project\nBuilt reports.",
                },
                {
                    "id": "proj_003",
                    "heading": "SQL Project",
                    "tools": "SQL",
                    "raw_text": "### SQL Project\n*SQL*\nQueried data.",
                },
            ],
            "skills": {"Programming & Data Tools": ["Python", "SQL"]},
        }

    def valid_selection(self) -> dict[str, Any]:
        return {
            "keyword_ledger": {
                "must_match": ["Python"],
                "nice_to_have": ["reports"],
                "domain_signals": ["analytics"],
                "seniority_signals": ["internship"],
            },
            "selected_experience_ids": ["exp_001", "exp_002", "exp_003"],
            "selected_project_ids": ["proj_001", "proj_002", "proj_003"],
            "selected_skill_evidence": {"Programming & Data Tools": ["Python"]},
        }

    def valid_drafting(self) -> dict[str, Any]:
        return {
            "experience_bullets": {
                "exp_001": ["Built one.", "Built two.", "Built three."],
                "exp_002": ["Built one.", "Built two.", "Built three."],
                "exp_003": ["Built one.", "Built two.", "Built three."],
            },
            "project_bullets": {
                "proj_001": ["Built one.", "Built two."],
                "proj_002": ["Built one.", "Built two."],
                "proj_003": ["Built one.", "Built two."],
            },
            "ats_keyword_coverage": {
                "matched": ["Python"],
                "unmatched": ["internship"],
            },
        }

    def test_parse_master_resume_catalog_current_shape(self) -> None:
        master_resume = (
            PROJECT_ROOT / "resumes/source/Master_Resume.example.md"
        ).read_text(encoding="utf-8")

        catalog = jobpilot.parse_master_resume_catalog(master_resume)

        self.assertEqual(len(catalog["experience"]), 2)
        self.assertEqual(len(catalog["projects"]), 2)
        self.assertEqual(catalog["experience"][0]["id"], "exp_001")
        self.assertEqual(catalog["projects"][0]["id"], "proj_001")
        self.assertIn("Built or analyzed", catalog["experience"][0]["raw_text"])
        self.assertEqual(catalog["projects"][0]["tools"], "Python, SQL, Machine Learning")
        self.assertIn("Programming & Data Tools", catalog["skills"])

    def test_validate_resume_selection_rejects_unknown_ids(self) -> None:
        selection = self.valid_selection()
        selection["selected_project_ids"] = ["proj_001", "proj_002", "proj_999"]

        with self.assertRaisesRegex(RuntimeError, "unknown project ids"):
            jobpilot.validate_resume_selection(selection, self.sample_catalog(), preferences())

    def test_validate_resume_selection_rejects_missing_required_fields(self) -> None:
        selection = self.valid_selection()
        del selection["keyword_ledger"]

        with self.assertRaisesRegex(RuntimeError, "missing: keyword_ledger"):
            jobpilot.validate_resume_selection(selection, self.sample_catalog(), preferences())

    def test_validate_resume_selection_rejects_non_dict_skill_evidence(self) -> None:
        selection = self.valid_selection()
        selection["selected_skill_evidence"] = []

        with self.assertRaisesRegex(RuntimeError, "selected_skill_evidence"):
            jobpilot.validate_resume_selection(selection, self.sample_catalog(), preferences())

    def test_validate_resume_selection_enforces_exactly_three_projects(self) -> None:
        selection = self.valid_selection()
        selection["selected_project_ids"] = ["proj_001", "proj_002"]

        with self.assertRaisesRegex(RuntimeError, "exactly 3 project"):
            jobpilot.validate_resume_selection(selection, self.sample_catalog(), preferences())

    def test_validate_resume_selection_enforces_exactly_three_experience_entries(self) -> None:
        selection = self.valid_selection()
        selection["selected_experience_ids"] = ["exp_001", "exp_002"]

        with self.assertRaisesRegex(RuntimeError, "exactly 3 experience"):
            jobpilot.validate_resume_selection(selection, self.sample_catalog(), preferences())

    def test_validate_resume_drafting_rejects_extra_ids(self) -> None:
        drafting = self.valid_drafting()
        drafting["project_bullets"]["proj_999"] = ["Built one.", "Built two."]

        with self.assertRaisesRegex(RuntimeError, "unexpected: proj_999"):
            jobpilot.validate_resume_drafting(
                drafting,
                ["exp_001", "exp_002", "exp_003"],
                ["proj_001", "proj_002", "proj_003"],
            )

    def test_validate_resume_drafting_rejects_missing_ids(self) -> None:
        drafting = self.valid_drafting()
        del drafting["experience_bullets"]["exp_001"]

        with self.assertRaisesRegex(RuntimeError, "missing: exp_001"):
            jobpilot.validate_resume_drafting(
                drafting,
                ["exp_001", "exp_002", "exp_003"],
                ["proj_001", "proj_002", "proj_003"],
            )

    def test_validate_resume_drafting_enforces_bullet_counts(self) -> None:
        drafting = self.valid_drafting()
        drafting["experience_bullets"]["exp_001"] = ["Only one."]

        with self.assertRaisesRegex(RuntimeError, "exactly 3 bullets"):
            jobpilot.validate_resume_drafting(
                drafting,
                ["exp_001", "exp_002", "exp_003"],
                ["proj_001", "proj_002", "proj_003"],
            )

    def test_assemble_resume_content_uses_catalog_metadata(self) -> None:
        catalog = self.sample_catalog()
        content = jobpilot.assemble_resume_content(
            catalog,
            self.valid_selection(),
            self.valid_drafting(),
        )

        self.assertEqual(content["experience"][0]["title"], "Analyst")
        self.assertEqual(content["projects"][0]["name"], "Classification Project")
        self.assertEqual(content["projects"][0]["tools"], "Python, XGBoost")
        self.assertEqual(
            content["skills_additions"],
            {"Programming & Data Tools": ["Python"]},
        )

    def test_normalize_ats_report_extracts_score_keywords_and_recommendations(self) -> None:
        report = jobpilot.normalize_ats_report(
            {
                "overall_score": 82.5,
                "grade": "B",
                "job_match_analysis": {
                    "matched_required_skills": ["python"],
                    "matched_preferred_skills": ["sql"],
                    "missing_required_skills": ["tableau"],
                    "missing_preferred_skills": ["aws"],
                },
                "recommendations": ["Add Tableau if truthful."],
                "detailed_breakdown": {"keyword_match": 75},
            }
        )

        self.assertTrue(report["success"])
        self.assertEqual(report["score"], 82.5)
        self.assertEqual(report["grade"], "B")
        self.assertEqual(report["matched_keywords"], ["python", "sql"])
        self.assertEqual(report["missing_keywords"], ["aws", "tableau"])
        self.assertEqual(report["recommendations"], ["Add Tableau if truthful."])

    def test_normalize_ats_failure_returns_saved_error_shape(self) -> None:
        report = jobpilot.normalize_ats_failure("boom")

        self.assertFalse(report["success"])
        self.assertIsNone(report["score"])
        self.assertEqual(report["error"], "boom")


class HandshakeGmailSourceTest(unittest.TestCase):
    PUBLIC_HTML = """
    <html><head>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org/",
      "@type": "JobPosting",
      "title": "AI Machine Learning Intern | Academic Eye, Inc. | Handshake",
      "description": "<p>Overview</p><p>Build machine learning models.</p>",
      "hiringOrganization": {"@type": "Organization", "name": "Academic Eye, Inc."},
      "employmentType": ["PART_TIME", "INTERN"],
      "jobLocation": {
        "@type": "Place",
        "address": {
          "@type": "PostalAddress",
          "addressLocality": "St. Louis",
          "addressRegion": "Missouri",
          "addressCountry": "United States"
        }
      },
      "datePosted": "2026-07-31T21:11:25Z",
      "validThrough": "2026-08-31T04:59:59Z"
    }
    </script>
    </head><body></body></html>
    """

    def test_parse_public_handshake_job_posting(self) -> None:
        posting = jobpilot.parse_handshake_job_posting(self.PUBLIC_HTML)

        self.assertIsNotNone(posting)
        assert posting is not None
        row = jobpilot.handshake_posting_to_tracker_row(
            posting, "https://example.joinhandshake.com/public/jobs/11263225"
        )

        self.assertEqual(row["job_title"], "AI Machine Learning Intern")
        self.assertEqual(row["company"], "Academic Eye, Inc.")
        self.assertEqual(row["location"], "St. Louis, Missouri, United States")
        self.assertEqual(row["job_type"], "part_time, intern")
        self.assertEqual(row["application_status"], "found")
        self.assertEqual(row["resume_status"], "not_started")
        self.assertIn("Build machine learning models", posting["description"])

    def test_missing_public_job_posting_is_skipped(self) -> None:
        self.assertIsNone(jobpilot.parse_handshake_job_posting("<html></html>"))

    def test_extract_handshake_job_id_from_tracking_redirect(self) -> None:
        original_fetch_url = jobpilot.fetch_url
        try:
            jobpilot.fetch_url = lambda url, headers=None: {
                "status": 200,
                "final_url": "https://example.joinhandshake.com/job-search/11263225",
                "content_type": "text/html",
                "text": "",
            }
            ids = jobpilot.extract_handshake_job_ids(
                '<a href="https://email.notifications.joinhandshake.com/c/abc">View job</a>'
            )
        finally:
            jobpilot.fetch_url = original_fetch_url

        self.assertEqual(
            ids,
            {
                "11263225": "https://example.joinhandshake.com/job-search/11263225",
            },
        )

    def test_pull_handshake_gmail_jobs_skips_unparseable_public_pages(self) -> None:
        source = {
            "name": "handshake",
            "query": "newer_than:1d",
            "public_url_template": "https://example.joinhandshake.com/public/jobs/{job_id}",
            "token_path": "config/gmail-token.json",
            "credentials_path": "config/client_secret.json",
        }
        encoded_body = (
            "PGFwIGhyZWY9Imh0dHBzOi8vZW1haWwubm90aWZpY2F0aW9ucy5qb2luaGFuZHNo"
            "YWtlLmNvbS9jL2FiYyI+VmlldyBqb2I8L2E+"
        )
        message = {
            "id": "message-1",
            "threadId": "thread-1",
            "snippet": "New AI Machine Learning Intern",
            "payload": {
                "headers": [
                    {"name": "Subject", "value": "New AI Machine Learning Intern at Academic Eye, Inc."},
                    {"name": "From", "value": "Handshake <handshake@notifications.joinhandshake.com>"},
                    {"name": "Date", "value": "Thu, 6 Aug 2026 21:08:17 +0000"},
                ],
                "mimeType": "text/html",
                "body": {"data": encoded_body},
            },
        }

        def fake_gmail_api_get(
            credentials: object,
            path: str,
            params: dict | None = None,
        ) -> dict:
            if path == "messages":
                return {"messages": [{"id": "message-1"}]}
            return message

        def fake_fetch_url(url: str, headers: dict | None = None) -> dict:
            if "email.notifications" in url:
                return {
                    "status": 200,
                    "final_url": "https://example.joinhandshake.com/job-search/11263225",
                    "content_type": "text/html",
                    "text": "",
                }
            return {
                "status": 200,
                "final_url": url,
                "content_type": "text/html",
                "text": self.PUBLIC_HTML,
            }

        original_get_credentials = jobpilot.get_gmail_credentials
        original_gmail_api_get = jobpilot.gmail_api_get
        original_fetch_url = jobpilot.fetch_url
        try:
            jobpilot.get_gmail_credentials = lambda source, interactive: object()
            jobpilot.gmail_api_get = fake_gmail_api_get
            jobpilot.fetch_url = fake_fetch_url

            jobs, details = jobpilot.pull_handshake_gmail_jobs(source)
        finally:
            jobpilot.get_gmail_credentials = original_get_credentials
            jobpilot.gmail_api_get = original_gmail_api_get
            jobpilot.fetch_url = original_fetch_url

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs.iloc[0]["job_title"], "AI Machine Learning Intern")
        link = "https://example.joinhandshake.com/public/jobs/11263225"
        self.assertIn(link, details)
        self.assertEqual(details[link]["source"], "handshake")
        self.assertEqual(details[link]["handshake_job_id"], "11263225")

    def test_pull_handshake_gmail_jobs_skips_timed_out_message(self) -> None:
        source = {
            "name": "handshake",
            "query": "newer_than:1d",
            "public_url_template": "https://example.joinhandshake.com/public/jobs/{job_id}",
            "token_path": "config/gmail-token.json",
            "credentials_path": "config/client_secret.json",
        }
        encoded_body = (
            "PGFwIGhyZWY9Imh0dHBzOi8vZ2VvcmdldG93bi5qb2luaGFuZHNoYWtlLmNvbS9q"
            "b2Itc2VhcmNoLzExMjYzMjI1Ij5WaWV3IGpvYjwvYT4="
        )
        good_message = {
            "id": "message-2",
            "threadId": "thread-2",
            "snippet": "New AI Machine Learning Intern",
            "payload": {
                "headers": [],
                "mimeType": "text/html",
                "body": {"data": encoded_body},
            },
        }

        def fake_gmail_api_get(
            credentials: object,
            path: str,
            params: dict | None = None,
        ) -> dict:
            if path == "messages":
                return {"messages": [{"id": "message-1"}, {"id": "message-2"}]}
            if path == "messages/message-1":
                raise TimeoutError("The read operation timed out")
            return good_message

        original_get_credentials = jobpilot.get_gmail_credentials
        original_gmail_api_get = jobpilot.gmail_api_get
        original_fetch_url = jobpilot.fetch_url
        original_sleep = jobpilot.time.sleep
        try:
            jobpilot.get_gmail_credentials = lambda source, interactive: object()
            jobpilot.gmail_api_get = fake_gmail_api_get
            jobpilot.fetch_url = lambda url: {
                "status": 200,
                "final_url": url,
                "content_type": "text/html",
                "text": self.PUBLIC_HTML,
            }
            jobpilot.time.sleep = lambda seconds: None

            jobs, details = jobpilot.pull_handshake_gmail_jobs(source)
        finally:
            jobpilot.get_gmail_credentials = original_get_credentials
            jobpilot.gmail_api_get = original_gmail_api_get
            jobpilot.fetch_url = original_fetch_url
            jobpilot.time.sleep = original_sleep

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs.iloc[0]["job_title"], "AI Machine Learning Intern")
        self.assertIn(
            "https://example.joinhandshake.com/public/jobs/11263225",
            details,
        )

    def test_fetch_url_wraps_read_timeout(self) -> None:
        original_urlopen = jobpilot.urlopen
        try:
            jobpilot.urlopen = lambda request, timeout: (_ for _ in ()).throw(
                TimeoutError("The read operation timed out")
            )

            with self.assertRaisesRegex(RuntimeError, "read operation timed out"):
                jobpilot.fetch_url("https://example.com/slow")
        finally:
            jobpilot.urlopen = original_urlopen

    def test_pull_jobs_retries_transient_jobspy_timeout(self) -> None:
        settings = {
            "sites": ["indeed"],
            "search_terms": ["data science intern"],
            "job_types": ["internship"],
            "location": "City, ST",
            "remote": True,
            "results_wanted": 1,
            "hours_old": 24,
        }
        calls = 0

        def fake_scrape_jobs(**kwargs: object) -> pd.DataFrame:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TimeoutError("Read timed out")
            return pd.DataFrame(
                [
                    {
                        "title": "Data Science Intern",
                        "company": "Acme",
                        "location": "Remote",
                        "job_type": "internship",
                        "job_url": "https://example.com/job",
                        "description": "Build data science models.",
                        "date_posted": "2026-08-09",
                    }
                ]
            )

        original_scrape_jobs = jobpilot.scrape_jobs
        original_sleep = jobpilot.time.sleep
        try:
            jobpilot.scrape_jobs = fake_scrape_jobs
            jobpilot.time.sleep = lambda seconds: None

            jobs, source_counts = jobpilot.pull_jobs(settings, dry_run=False)
        finally:
            jobpilot.scrape_jobs = original_scrape_jobs
            jobpilot.time.sleep = original_sleep

        self.assertEqual(calls, 2)
        self.assertEqual(source_counts["indeed"], 1)
        self.assertEqual(len(jobs), 1)

    def test_pending_resume_indices_can_filter_by_cached_source(self) -> None:
        prefs = preferences()
        with tempfile.TemporaryDirectory() as temp_dir:
            prefs["resume_generation"]["job_details_path"] = str(
                Path(temp_dir) / "job_details.json"
            )
            Path(prefs["resume_generation"]["job_details_path"]).write_text(
                json.dumps(
                    {
                        "https://example.com/handshake": {"source": "handshake"},
                        "https://example.com/jobspy": {"source": "indeed"},
                    }
                ),
                encoding="utf-8",
            )
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "Handshake Job",
                        "company": "Acme",
                        "location": "Remote",
                        "salary": "",
                        "job_type": "intern",
                        "job_link": "https://example.com/handshake",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "found",
                        "resume_status": "not_started",
                    },
                    {
                        "job_title": "JobSpy Job",
                        "company": "Beta",
                        "location": "Remote",
                        "salary": "",
                        "job_type": "intern",
                        "job_link": "https://example.com/jobspy",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "found",
                        "resume_status": "not_started",
                    },
                ]
            )

            indices = jobpilot.pending_resume_candidate_indices(
                jobs, prefs, "handshake"
            )

        self.assertEqual(indices, [0])

    def test_sparse_manual_public_link_is_enriched_from_job_posting(self) -> None:
        prefs = preferences()
        with tempfile.TemporaryDirectory() as temp_dir:
            prefs["resume_generation"]["job_details_path"] = str(
                Path(temp_dir) / "job_details.json"
            )
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "",
                        "company": "",
                        "location": "",
                        "salary": "",
                        "job_type": "",
                        "job_link": "https://example.com/jobs/ai-intern",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "",
                        "resume_status": "",
                    }
                ]
            )
            tracker = FakeTrackerStore(jobs)
            original_fetch_url = jobpilot.fetch_url
            try:
                jobpilot.fetch_url = lambda url, headers=None: {
                    "status": 200,
                    "final_url": url,
                    "content_type": "text/html",
                    "text": self.PUBLIC_HTML,
                }

                enriched_count, skipped_count = jobpilot.enrich_manual_public_links(
                    tracker, prefs
                )
            finally:
                jobpilot.fetch_url = original_fetch_url

            cache = json.loads(
                Path(prefs["resume_generation"]["job_details_path"]).read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual((enriched_count, skipped_count), (1, 0))
        self.assertIsNotNone(tracker.written_jobs)
        written = tracker.written_jobs.iloc[0]
        self.assertEqual(written["job_title"], "AI Machine Learning Intern")
        self.assertEqual(written["company"], "Academic Eye, Inc.")
        self.assertEqual(written["application_status"], "found")
        self.assertEqual(written["resume_status"], "not_started")
        self.assertEqual(
            cache["https://example.com/jobs/ai-intern"]["source"],
            "manual_public_link",
        )
        self.assertIn(
            "Build machine learning models",
            cache["https://example.com/jobs/ai-intern"]["description"],
        )

    def test_manual_public_link_skip_marks_parse_failed(self) -> None:
        prefs = preferences()
        with tempfile.TemporaryDirectory() as temp_dir:
            prefs["resume_generation"]["job_details_path"] = str(
                Path(temp_dir) / "job_details.json"
            )
            jobs = pd.DataFrame(
                [
                    {
                        "job_title": "",
                        "company": "",
                        "location": "",
                        "salary": "",
                        "job_type": "",
                        "job_link": "https://example.com/jobs/private",
                        "applied": "no",
                        "resume_drafted": "no",
                        "resume_reviewed": "no",
                        "follow_up": "no",
                        "rejected": "no",
                        "application_status": "",
                        "resume_status": "",
                    }
                ]
            )
            tracker = FakeTrackerStore(jobs)
            original_fetch_url = jobpilot.fetch_url
            try:
                jobpilot.fetch_url = lambda url, headers=None: {
                    "status": 404,
                    "final_url": url,
                    "content_type": "text/html",
                    "text": "",
                }

                enriched_count, skipped_count = jobpilot.enrich_manual_public_links(
                    tracker, prefs
                )
            finally:
                jobpilot.fetch_url = original_fetch_url

            cache_path = Path(prefs["resume_generation"]["job_details_path"])

        self.assertEqual((enriched_count, skipped_count), (0, 1))
        self.assertIsNotNone(tracker.written_jobs)
        assert tracker.written_jobs is not None
        self.assertEqual(tracker.written_jobs.iloc[0]["resume_status"], "parse_failed")
        self.assertFalse(cache_path.exists())

    def test_manual_public_link_enrichment_preserves_user_fields(self) -> None:
        posting = jobpilot.parse_public_job_posting(self.PUBLIC_HTML)
        self.assertIsNotNone(posting)
        assert posting is not None
        jobs = pd.DataFrame(
            [
                {
                    "job_title": "Custom Title",
                    "company": "",
                    "location": "",
                    "salary": "",
                    "job_type": "",
                    "job_link": "https://example.com/jobs/custom",
                    "applied": "no",
                    "resume_drafted": "no",
                    "resume_reviewed": "no",
                    "follow_up": "no",
                    "rejected": "no",
                    "application_status": "found",
                    "resume_status": "",
                }
            ]
        )

        jobpilot.apply_public_job_posting_to_tracker_row(jobs, 0, posting)

        self.assertEqual(jobs.iloc[0]["job_title"], "Custom Title")
        self.assertEqual(jobs.iloc[0]["company"], "Academic Eye, Inc.")
        self.assertEqual(jobs.iloc[0]["application_status"], "found")
        self.assertEqual(jobs.iloc[0]["resume_status"], "not_started")


if __name__ == "__main__":
    unittest.main()
