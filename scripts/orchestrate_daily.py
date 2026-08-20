from __future__ import annotations

import html
import json
import os
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = PROJECT_ROOT / "logs"
PYTHON = PROJECT_ROOT / "venv" / "bin" / "python"
MAIN = PROJECT_ROOT / "src" / "main.py"
CONFIG = PROJECT_ROOT / "config" / "preferences.toml"
RESEND_API_URL = "https://api.resend.com/emails"
DEFAULT_EMAIL_FROM = "JobPilot <onboarding@resend.dev>"
JOBS_CSV = PROJECT_ROOT / "data" / "jobs.csv"

sys.path.insert(0, str(PROJECT_ROOT / "src"))

import main as jobpilot  # noqa: E402


def run_step(args: list[str], log_file) -> int:
    command = [str(PYTHON), str(MAIN), *args]
    print(f"$ {' '.join(command)}", file=log_file, flush=True)
    result = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.stdout:
        print(result.stdout.rstrip(), file=log_file, flush=True)
    return result.returncode


def run_git(args: list[str], log_file) -> int:
    command = ["git", *args]
    print(f"$ {' '.join(command)}", file=log_file, flush=True)
    result = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.stdout:
        print(result.stdout.rstrip(), file=log_file, flush=True)
    return result.returncode


def jobs_csv_has_changes(log_file) -> bool:
    result = subprocess.run(
        ["git", "status", "--porcelain", "--", str(JOBS_CSV.relative_to(PROJECT_ROOT))],
        cwd=PROJECT_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.returncode != 0:
        print("$ git status --porcelain -- data/jobs.csv", file=log_file, flush=True)
        if result.stdout:
            print(result.stdout.rstrip(), file=log_file, flush=True)
        print(
            f"Could not check {JOBS_CSV.relative_to(PROJECT_ROOT)} git status.",
            file=log_file,
            flush=True,
        )
        return False
    return bool(result.stdout.strip())


def sync_jobs_csv_to_git(run_date: date, log_file) -> int:
    csv_path = JOBS_CSV.relative_to(PROJECT_ROOT)
    if not jobs_csv_has_changes(log_file):
        print(f"No changes to {csv_path}; skipped git sync.", file=log_file, flush=True)
        return 0

    print(f"Syncing updated {csv_path} to git.", file=log_file, flush=True)
    steps = [
        ["add", str(csv_path)],
        ["commit", "-m", f"Update jobs tracker {run_date.isoformat()}", "--", str(csv_path)],
        ["push"],
    ]
    for args in steps:
        return_code = run_git(args, log_file)
        if return_code != 0:
            print(
                f"Git sync failed at `git {' '.join(args)}` with exit code {return_code}.",
                file=log_file,
                flush=True,
            )
            return return_code
    return 0


def load_dotenv() -> None:
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def tracker_store() -> jobpilot.TrackerStore:
    preferences = jobpilot.load_preferences(CONFIG)
    args = type(
        "Args",
        (),
        {
            "tracker_backend": None,
            "output": jobpilot.DEFAULT_OUTPUT_PATH,
            "sheet_id": None,
            "worksheet": None,
            "google_credentials": None,
        },
    )()
    return jobpilot.build_tracker_store(
        jobpilot.resolve_tracker_settings(args, preferences)
    )


def read_tracker_jobs(log_file) -> pd.DataFrame:
    try:
        return tracker_store().read_jobs(jobpilot.load_preferences(CONFIG))
    except Exception as exc:
        print(f"Could not read tracker for email summary: {exc}", file=log_file)
        return jobpilot.empty_jobs_frame()


def ready_job_keys(jobs: pd.DataFrame) -> set[str]:
    if jobs.empty:
        return set()
    ready = jobs[jobs["application_status"].astype(str) == "ready_to_apply"]
    return {job_key(row) for _, row in ready.iterrows()}


def job_key(row: pd.Series) -> str:
    link = str(row.get("job_link", "") or "").strip()
    if link:
        return link
    return "|".join(
        str(row.get(column, "") or "").strip().lower()
        for column in ["job_title", "company", "location"]
    )


def ready_jobs_today(before_jobs: pd.DataFrame, after_jobs: pd.DataFrame) -> pd.DataFrame:
    if after_jobs.empty:
        return after_jobs
    before_ready = ready_job_keys(before_jobs)
    ready = after_jobs[
        after_jobs["application_status"].astype(str) == "ready_to_apply"
    ].copy()
    return ready[~ready.apply(lambda row: job_key(row) in before_ready, axis=1)]


def configured_recipient() -> str:
    if os.environ.get("JOBPILOT_EMAIL_TO"):
        return os.environ["JOBPILOT_EMAIL_TO"]
    if os.environ.get("RESEND_TO"):
        return os.environ["RESEND_TO"]
    if CONFIG.exists():
        with CONFIG.open("rb") as config_file:
            preferences = tomllib.load(config_file)
        return preferences.get("resume", {}).get("header", {}).get("email", "")
    return ""


def configured_sender() -> str:
    return (
        os.environ.get("JOBPILOT_EMAIL_FROM")
        or os.environ.get("RESEND_FROM")
        or DEFAULT_EMAIL_FROM
    )


def build_progress_email(
    run_date: date,
    after_jobs: pd.DataFrame,
    todays_ready_jobs: pd.DataFrame,
) -> tuple[str, str, str]:
    tracked_count = len(after_jobs)
    ready_count = count_status(after_jobs, "application_status", "ready_to_apply")
    pending_count = len(
        after_jobs[
            (after_jobs["application_status"].astype(str) == "found")
            & (after_jobs["resume_status"].astype(str).isin(["", "not_started", "nan"]))
        ]
    )
    application_statuses = status_counts(after_jobs, "application_status")
    resume_statuses = status_counts(after_jobs, "resume_status")
    ready_lines = format_ready_jobs(todays_ready_jobs)
    summary_rows = [
        ("Tracked jobs", tracked_count),
        ("Ready to apply", ready_count),
        ("Pending drafts", pending_count),
    ]

    date_text = run_date.strftime("%B %-d, %Y")
    subject = f"JobPilot daily progress - {date_text}"
    text = "\n".join(
        [
            "JobPilot daily progress",
            "",
            date_text,
            "",
            "Tracked jobs",
            f"{tracked_count} tracked",
            f"{ready_count} ready to apply",
            f"{pending_count} pending drafts",
            "",
            "Application statuses",
            *format_counts(application_statuses),
            "",
            "Resume statuses",
            *format_counts(resume_statuses),
            "",
            "Ready-to-apply jobs today",
            *ready_lines,
            "",
            "Pending resume drafts",
            "none" if pending_count == 0 else f"{pending_count} pending",
        ]
    )
    html_body = build_progress_email_html(
        date_text,
        summary_rows,
        application_statuses,
        resume_statuses,
        ready_lines,
        pending_count,
    )
    return subject, text, html_body


def build_progress_email_html(
    date_text: str,
    summary_rows: list[tuple[str, int]],
    application_statuses: Counter[str],
    resume_statuses: Counter[str],
    ready_jobs: list[str],
    pending_count: int,
) -> str:
    return "\n".join(
        [
            "<!doctype html>",
            "<html>",
            "<body style=\"font-family: Arial, sans-serif; color: #1f2937; line-height: 1.4;\">",
            "<h1 style=\"font-size: 22px; margin: 0 0 4px;\">JobPilot daily progress</h1>",
            f"<p style=\"margin: 0 0 20px; color: #6b7280;\">{html.escape(date_text)}</p>",
            section_heading("Tracked jobs"),
            html_table(["Metric", "Count"], summary_rows),
            section_heading("Application statuses"),
            html_table(["Status", "Count"], sorted(application_statuses.items()) or [("none", 0)]),
            section_heading("Resume statuses"),
            html_table(["Status", "Count"], sorted(resume_statuses.items()) or [("none", 0)]),
            section_heading("Ready-to-apply jobs today"),
            ready_jobs_table(ready_jobs),
            section_heading("Pending resume drafts"),
            html_table(
                ["Status", "Count"],
                [("Pending", pending_count)] if pending_count else [("none", 0)],
            ),
            "</body>",
            "</html>",
        ]
    )


def section_heading(label: str) -> str:
    return f"<h2 style=\"font-size: 16px; margin: 24px 0 8px;\">{html.escape(label)}</h2>"


def html_table(headers: list[str], rows: list[tuple[Any, Any]]) -> str:
    header_cells = "".join(table_header(header) for header in headers)
    row_html = []
    for row in rows:
        cells = "".join(table_cell(value) for value in row)
        row_html.append(f"<tr>{cells}</tr>")
    return (
        "<table style=\"border-collapse: collapse; min-width: 320px; margin-bottom: 8px;\">"
        f"<thead><tr>{header_cells}</tr></thead>"
        f"<tbody>{''.join(row_html)}</tbody>"
        "</table>"
    )


def ready_jobs_table(ready_jobs: list[str]) -> str:
    rows = [(job,) for job in ready_jobs]
    return html_table(["Job"], rows)


def table_header(value: Any) -> str:
    return (
        "<th style=\"border: 1px solid #d1d5db; padding: 8px 10px; "
        "text-align: left; background: #f3f4f6;\">"
        f"{html.escape(str(value))}</th>"
    )


def table_cell(value: Any) -> str:
    return (
        "<td style=\"border: 1px solid #d1d5db; padding: 8px 10px;\">"
        f"{html.escape(str(value))}</td>"
    )


def count_status(jobs: pd.DataFrame, column: str, status: str) -> int:
    if jobs.empty or column not in jobs.columns:
        return 0
    return int((jobs[column].astype(str) == status).sum())


def status_counts(jobs: pd.DataFrame, column: str) -> Counter[str]:
    if jobs.empty or column not in jobs.columns:
        return Counter()
    values = [value for value in jobs[column].astype(str) if value and value != "nan"]
    return Counter(values)


def format_counts(counts: Counter[str]) -> list[str]:
    if not counts:
        return ["none"]
    return [f"{status}: {count}" for status, count in sorted(counts.items())]


def format_ready_jobs(jobs: pd.DataFrame) -> list[str]:
    if jobs.empty:
        return ["none"]
    lines = []
    for _, row in jobs.iterrows():
        title = str(row.get("job_title", "") or "").strip()
        company = str(row.get("company", "") or "").strip()
        if title and company:
            lines.append(f"{title} at {company}")
        else:
            lines.append(title or company or "Untitled job")
    return lines


def send_progress_email(subject: str, text: str, html_body: str, log_file) -> None:
    api_key = os.environ.get("RESEND_API_KEY")
    recipient = configured_recipient()
    if not api_key:
        print("Skipped progress email: RESEND_API_KEY is not set.", file=log_file)
        return
    if not recipient:
        print("Skipped progress email: no recipient configured.", file=log_file)
        return

    payload = {
        "from": configured_sender(),
        "to": [recipient],
        "subject": subject,
        "text": text,
        "html": html_body,
    }
    request = urllib.request.Request(
        RESEND_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "JobPilot/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(
            f"Failed to send progress email via Resend: HTTP {exc.code} {detail}",
            file=log_file,
        )
        return
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"Failed to send progress email via Resend: {exc}", file=log_file)
        return

    email_id = body.get("id", "unknown")
    print(f"Sent JobPilot progress email via Resend. Email id: {email_id}", file=log_file)


def main() -> int:
    load_dotenv()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    run_date = datetime.now().date()
    log_path = LOG_DIR / f"daily-{run_date.isoformat()}.log"
    with log_path.open("a", encoding="utf-8") as log_file:
        print(
            f"=== JobPilot daily run started {datetime.now().isoformat()} ===",
            file=log_file,
            flush=True,
        )
        before_jobs = read_tracker_jobs(log_file)

        pull_code = run_step([], log_file)
        after_jobs = read_tracker_jobs(log_file)
        if pull_code != 0:
            print(
                f"Job pull failed with exit code {pull_code}.",
                file=log_file,
                flush=True,
            )
            subject, text, html_body = build_progress_email(
                run_date, after_jobs, ready_jobs_today(before_jobs, after_jobs)
            )
            send_progress_email(subject, text, html_body, log_file)
            git_code = sync_jobs_csv_to_git(run_date, log_file)
            print(
                f"=== JobPilot daily run finished {datetime.now().isoformat()} ===",
                file=log_file,
                flush=True,
            )
            return pull_code or git_code

        draft_code = run_step(["--draft-pending-resumes"], log_file)
        after_jobs = read_tracker_jobs(log_file)
        if draft_code != 0:
            print(
                f"Pending resume draft step failed with exit code {draft_code}.",
                file=log_file,
                flush=True,
            )

        subject, text, html_body = build_progress_email(
            run_date,
            after_jobs,
            ready_jobs_today(before_jobs, after_jobs),
        )
        send_progress_email(subject, text, html_body, log_file)
        git_code = sync_jobs_csv_to_git(run_date, log_file)

        print(
            f"=== JobPilot daily run finished {datetime.now().isoformat()} ===",
            file=log_file,
            flush=True,
        )
        return draft_code or git_code


if __name__ == "__main__":
    sys.exit(main())
