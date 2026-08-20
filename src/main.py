from __future__ import annotations

import argparse
import base64
import csv
import html
from html.parser import HTMLParser
import json
import logging
import os
import re
import subprocess
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

import pandas as pd
from jobspy import scrape_jobs


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "preferences.toml"
DEFAULT_OUTPUT_PATH = PROJECT_ROOT / "data" / "jobs.csv"
DEFAULT_TRACKER_BACKEND = "csv"
EXPERIMENTAL_SITES = ["google"]
SUPPORTED_SITES = ["indeed", "linkedin", *EXPERIMENTAL_SITES]
SUPPORTED_TRACKER_BACKENDS = ["csv", "google_sheets"]
GOOGLE_SHEETS_RETRY_ATTEMPTS = 3
GOOGLE_SHEETS_RETRY_DELAY_SECONDS = 5
GOOGLE_SHEETS_VALIDATION_RETRY_ATTEMPTS = 3
EXTERNAL_RETRY_ATTEMPTS = 2
EXTERNAL_RETRY_DELAY_SECONDS = 5
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
HANDSHAKE_SOURCE = "handshake"
MANUAL_PUBLIC_LINK_SOURCE = "manual_public_link"
TRACKING_COLUMNS = [
    "job_title",
    "company",
    "location",
    "salary",
    "job_type",
    "job_link",
    "applied",
    "resume_drafted",
    "resume_reviewed",
    "follow_up",
    "rejected",
    "application_status",
    "resume_status",
]
YES_NO_COLUMNS = [
    "applied",
    "resume_drafted",
    "resume_reviewed",
    "follow_up",
    "rejected",
]
DEFAULT_CONFIG: dict[str, Any] = {
    "profile": {
        "field": "",
        "student_level": "",
        "location": "",
        "master_resume_path": "resumes/source/Master_Resume.example.md",
        "current_resume_path": "",
    },
    "resume_generation": {
        "template_path": "templates/resume.tex",
        "output_dir": "resumes/generated",
        "job_details_path": "data/job_details.json",
        "model": "gpt-4.1-mini",
    },
    "resume": {
        "header": {
            "name": "Candidate Name",
            "location": "",
            "email": "",
            "github": "",
            "linkedin": "",
            "portfolio": "",
        },
        "education": [],
        "skills": {},
        "latex": {
            "font_name": "Latin Modern Roman",
            "font_path": "",
            "upright_font": "",
            "bold_font": "",
            "italic_font": "",
            "bold_italic_font": "",
        },
    },
    "search": {
        "sites": ["indeed", "linkedin"],
        "search_terms": ["target role"],
        "job_types": ["fulltime"],
        "hours_old": 24,
        "results_wanted": 25,
        "remote": True,
        "include_google": False,
        "top_n_jobs": 15,
    },
    "tracking": {
        "backend": DEFAULT_TRACKER_BACKEND,
        "google_sheets": {
            "spreadsheet_id": "",
            "worksheet_name": "Jobs",
            "credentials_path": "",
        },
    },
    "email_sources": {
        "handshake": {
            "enabled": False,
            "credentials_path": "",
            "token_path": "config/gmail-token.json",
            "query": "newer_than:1d from:(handshake@notifications.joinhandshake.com)",
            "public_url_template": "https://your-school.joinhandshake.com/public/jobs/{job_id}",
        },
    },
    "fit": {
        "minimum_score": 30,
        "target_title_keywords": [],
        "preferred_keywords": [],
        "excluded_keywords": [],
        "seniority_keywords": [],
        "student_friendly_keywords": [],
    },
}

TEMPLATE_PREAMBLE = r"""
\documentclass[letterpaper,11pt]{article}

\usepackage{fontspec}
\setmainfont[
  Path = {__FONT_PATH__},
  UprightFont = __UPRIGHT_FONT__,
  BoldFont = __BOLD_FONT__,
  ItalicFont = __ITALIC_FONT__,
  BoldItalicFont = __BOLD_ITALIC_FONT__
]{__FONT_NAME__}
\usepackage{latexsym}
\usepackage[empty]{fullpage}
\usepackage{titlesec}
\usepackage{marvosym}
\usepackage[usenames,dvipsnames]{color}
\usepackage{verbatim}
\usepackage{enumitem}
\usepackage[hidelinks]{hyperref}
\usepackage{fancyhdr}
\usepackage[english]{babel}
\usepackage{tabularx}

\pagestyle{fancy}
\fancyhf{}
\fancyfoot{}
\renewcommand{\headrulewidth}{0pt}
\renewcommand{\footrulewidth}{0pt}

\addtolength{\oddsidemargin}{-0.5in}
\addtolength{\evensidemargin}{-0.5in}
\addtolength{\textwidth}{1in}
\addtolength{\topmargin}{-.5in}
\addtolength{\textheight}{1.0in}

\urlstyle{same}

\raggedbottom
\raggedright
\setlength{\tabcolsep}{0in}

\titleformat{\section}{
  \vspace{-4pt}\scshape\raggedright\large
}{}{0em}{}[\color{black}\titlerule \vspace{-5pt}]

\newcommand{\resumeItem}[1]{
  \item\small{
    {#1 \vspace{-2pt}}
  }
}

\newcommand{\resumeSubheading}[4]{
  \vspace{-2pt}\item
    \begin{tabular*}{0.97\textwidth}[t]{l@{\extracolsep{\fill}}r}
      \textbf{#1} & #2 \\
      \textit{\small#3} & \textit{\small #4} \\
    \end{tabular*}\vspace{-7pt}
}

\newcommand{\resumeProjectHeading}[2]{
    \item
    \begin{tabular*}{0.97\textwidth}{l@{\extracolsep{\fill}}r}
      \small#1 & #2 \\
    \end{tabular*}\vspace{-7pt}
}

\newcommand{\resumeSubItem}[1]{\resumeItem{#1}\vspace{-4pt}}

\renewcommand\labelitemii{$\vcenter{\hbox{\tiny$\bullet$}}$}

\newcommand{\resumeSubHeadingListStart}{\begin{itemize}[leftmargin=0.15in, label={}]}
\newcommand{\resumeSubHeadingListEnd}{\end{itemize}}
\newcommand{\resumeItemListStart}{\begin{itemize}}
\newcommand{\resumeItemListEnd}{\end{itemize}\vspace{-5pt}}
""".strip("\n")

_LATEX_SPECIAL = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
_LATEX_ESCAPE_RE = re.compile("|".join(re.escape(k) for k in _LATEX_SPECIAL))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Pull, score, and track job listings for JobPilot."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Preferences TOML path. Defaults to {DEFAULT_CONFIG_PATH}.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"CSV path to update when using the csv tracker. Defaults to {DEFAULT_OUTPUT_PATH}.",
    )
    parser.add_argument(
        "--tracker-backend",
        choices=SUPPORTED_TRACKER_BACKENDS,
        help="Tracker backend to use. Defaults to config tracking.backend.",
    )
    parser.add_argument(
        "--sheet-id",
        help="Google Sheets spreadsheet ID for the google_sheets tracker.",
    )
    parser.add_argument(
        "--worksheet",
        help="Google Sheets worksheet/tab name for the google_sheets tracker.",
    )
    parser.add_argument(
        "--google-credentials",
        type=Path,
        help="Service-account JSON path for the google_sheets tracker.",
    )
    parser.add_argument("--location", help="Override the configured search location.")
    parser.add_argument(
        "--site",
        action="append",
        dest="sites",
        choices=SUPPORTED_SITES,
        help="Job site to query. Repeat for multiple sites.",
    )
    parser.add_argument(
        "--include-google",
        action="store_true",
        help="Also query Google Jobs. Experimental: current parsing may return zero results.",
    )
    parser.add_argument(
        "--search-term",
        action="append",
        dest="search_terms",
        help="Search term to query. Repeat for multiple terms.",
    )
    parser.add_argument(
        "--job-type",
        action="append",
        dest="job_types",
        help="JobSpy job type. Repeat for multiple types.",
    )
    parser.add_argument(
        "--results-wanted",
        type=int,
        help="Number of results to request per search term, job type, and site.",
    )
    parser.add_argument(
        "--hours-old",
        type=int,
        help="Only request jobs posted in the last N hours.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned searches without calling job boards.",
    )
    parser.add_argument(
        "--skip-email-sources",
        action="store_true",
        help="Skip configured email-backed job sources such as Handshake.",
    )
    parser.add_argument(
        "--skip-manual-link-enrichment",
        action="store_true",
        help="Skip enrichment for manually added public job links in the tracker.",
    )
    parser.add_argument(
        "--enrich-manual-links",
        action="store_true",
        help="Parse manually added public job links in the tracker without pulling job boards.",
    )
    parser.add_argument(
        "--gmail-auth-check",
        action="store_true",
        help="Verify Gmail OAuth access for configured email sources without updating jobs.",
    )
    parser.add_argument(
        "--compact-existing",
        action="store_true",
        help="Rewrite the existing CSV into the compact tracker format without pulling jobs.",
    )
    parser.add_argument(
        "--check-resumes",
        action="store_true",
        help="Verify configured resume files and report basic text extraction readiness.",
    )
    parser.add_argument(
        "--draft-next-resume",
        action="store_true",
        help="Draft a tailored LaTeX resume for the next found job with no draft.",
    )
    parser.add_argument(
        "--draft-pending-resumes",
        action="store_true",
        help="Draft tailored resumes for pending found jobs.",
    )
    parser.add_argument(
        "--resume-source",
        help="When drafting pending resumes, only draft jobs whose cached source matches this value.",
    )
    parser.add_argument(
        "--resume-limit",
        type=int,
        help="Maximum pending resumes to draft. Omit or pass 0 for no limit.",
    )
    parser.add_argument(
        "--check-next-job-context",
        action="store_true",
        help="Report whether the next resume candidate has cached job-description context.",
    )
    return parser.parse_args()


def load_preferences(path: Path) -> dict[str, Any]:
    preferences = deep_merge(DEFAULT_CONFIG, {})
    if path.exists():
        with path.open("rb") as config_file:
            preferences = deep_merge(preferences, tomllib.load(config_file))
    return preferences


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = {
        key: deep_merge(value, {}) if isinstance(value, dict) else value
        for key, value in base.items()
    }
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def resolve_search_settings(
    args: argparse.Namespace, preferences: dict[str, Any]
) -> dict[str, Any]:
    search = preferences["search"]
    profile = preferences["profile"]
    sites = list(args.sites or search["sites"])
    include_google = args.include_google or search.get("include_google", False)
    if include_google and "google" not in sites:
        sites.append("google")
    sites = [site for site in sites if site in SUPPORTED_SITES]

    return {
        "sites": sites,
        "search_terms": args.search_terms or search["search_terms"],
        "job_types": args.job_types or search["job_types"],
        "location": args.location or profile["location"],
        "results_wanted": args.results_wanted or search["results_wanted"],
        "hours_old": args.hours_old or search["hours_old"],
        "remote": bool(search.get("remote", True)),
        "top_n_jobs": int(search.get("top_n_jobs", 15)),
    }


def resolve_tracker_settings(
    args: argparse.Namespace, preferences: dict[str, Any]
) -> dict[str, Any]:
    tracking = preferences["tracking"]
    google_sheets = tracking.get("google_sheets", {})
    backend = args.tracker_backend or tracking.get("backend", DEFAULT_TRACKER_BACKEND)
    if backend not in SUPPORTED_TRACKER_BACKENDS:
        raise RuntimeError(
            "tracking.backend must be one of: "
            f"{', '.join(SUPPORTED_TRACKER_BACKENDS)}."
        )

    credentials_path = args.google_credentials or google_sheets.get(
        "credentials_path", ""
    )
    return {
        "backend": backend,
        "csv_path": args.output,
        "spreadsheet_id": args.sheet_id or google_sheets.get("spreadsheet_id", ""),
        "worksheet_name": args.worksheet
        or google_sheets.get("worksheet_name", "Jobs"),
        "credentials_path": credentials_path,
    }


# Query each configured source/term/type combination and collect raw JobSpy rows.
def pull_jobs(
    settings: dict[str, Any], dry_run: bool
) -> tuple[pd.DataFrame, dict[str, int]]:
    frames: list[pd.DataFrame] = []
    source_counts = {site: 0 for site in settings["sites"]}

    for site in settings["sites"]:
        for search_term in settings["search_terms"]:
            for job_type in settings["job_types"]:
                print(
                    "Searching "
                    f"site={site!r}, term={search_term!r}, type={job_type!r}, "
                    f"location={settings['location']!r}, remote={settings['remote']}"
                )
                if dry_run:
                    continue

                try:
                    jobs = retry_external_operation(
                        lambda: scrape_jobs(
                            **build_scraper_kwargs(
                                settings, site, search_term, job_type
                            )
                        ),
                        (
                            f"JobSpy search site={site!r}, term={search_term!r}, "
                            f"type={job_type!r}"
                        ),
                    )
                except Exception as exc:
                    print(
                        "Search failed for "
                        f"site={site!r}, term={search_term!r}, "
                        f"type={job_type!r}: {exc}"
                    )
                    continue

                source_counts[site] += len(jobs)
                if not jobs.empty:
                    jobs["search_term"] = search_term
                    jobs["requested_job_type"] = job_type
                    frames.append(jobs)

    if not frames:
        return pd.DataFrame(), source_counts

    frames = [frame.dropna(axis=1, how="all") for frame in frames if not frame.empty]
    return pd.concat(frames, ignore_index=True), source_counts


def build_scraper_kwargs(
    settings: dict[str, Any], site: str, search_term: str, job_type: str
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "site_name": [site],
        "search_term": search_term,
        "location": settings["location"],
        "is_remote": settings["remote"],
        "job_type": job_type,
        "results_wanted": settings["results_wanted"],
        "hours_old": settings["hours_old"],
        "country_indeed": "USA",
        "description_format": "markdown",
    }
    if site != "google":
        kwargs["google_search_term"] = (
            f"{search_term} remote jobs near {settings['location']} "
            f"posted in the last {settings['hours_old']} hours"
        )
    return kwargs


# Convert raw scraper rows into the compact tracker shape used by jobs.csv.
def normalize_jobs(
    raw_jobs: pd.DataFrame, preferences: dict[str, Any], settings: dict[str, Any]
) -> pd.DataFrame:
    if raw_jobs.empty:
        return empty_jobs_frame()

    raw_jobs = filter_jobs_with_descriptions(raw_jobs)
    raw_jobs = filter_recent_jobs(raw_jobs, settings["hours_old"])
    if raw_jobs.empty:
        return empty_jobs_frame()

    normalized = pd.DataFrame()
    normalized["job_title"] = get_series(raw_jobs, "title")
    normalized["company"] = get_series(raw_jobs, "company")
    normalized["location"] = get_series(raw_jobs, "location")
    normalized["salary"] = raw_jobs.apply(format_salary, axis=1)
    normalized["job_type"] = get_series(raw_jobs, "job_type").where(
        get_series(raw_jobs, "job_type").astype(str) != "",
        get_series(raw_jobs, "requested_job_type"),
    )
    normalized["job_link"] = get_series(raw_jobs, "job_url")

    scores = raw_jobs.apply(lambda row: score_job(row, preferences, settings), axis=1)
    normalized["fit_score"] = [score["score"] for score in scores]
    for column in YES_NO_COLUMNS:
        normalized[column] = "no"
    normalized["application_status"] = [
        "skipped" if score["skip_reason"] else "found" for score in scores
    ]
    normalized["resume_status"] = "not_started"
    ranked = filter_actionable_jobs(dedupe_jobs(normalized))
    ranked = ranked.sort_values("fit_score", ascending=False).head(settings["top_n_jobs"])
    return order_columns(ranked)


def filter_jobs_with_descriptions(raw_jobs: pd.DataFrame) -> pd.DataFrame:
    if raw_jobs.empty or "description" not in raw_jobs.columns:
        return pd.DataFrame()
    descriptions = raw_jobs["description"].fillna("").astype(str).str.strip()
    return raw_jobs[descriptions != ""].reset_index(drop=True)


def filter_recent_jobs(raw_jobs: pd.DataFrame, hours_old: int) -> pd.DataFrame:
    if raw_jobs.empty or "date_posted" not in raw_jobs.columns:
        return pd.DataFrame()

    posted_dates = pd.to_datetime(raw_jobs["date_posted"], errors="coerce").dt.date
    cutoff_date = (datetime.now() - timedelta(hours=hours_old)).date()
    recent = posted_dates.notna() & (posted_dates >= cutoff_date)
    return raw_jobs[recent].reset_index(drop=True)


# Store full descriptions and fit metadata only for selected tracker jobs.
def update_job_details_cache(
    raw_jobs: pd.DataFrame,
    selected_jobs: pd.DataFrame,
    preferences: dict[str, Any],
    settings: dict[str, Any],
) -> None:
    if raw_jobs.empty or selected_jobs.empty:
        return

    cache_path = resolve_project_path(preferences["resume_generation"]["job_details_path"])
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    selected_links = set(selected_jobs["job_link"].astype(str))
    details = read_job_details_cache(preferences)

    cacheable_jobs = filter_recent_jobs(
        filter_jobs_with_descriptions(raw_jobs), settings["hours_old"]
    )
    for _, row in cacheable_jobs.iterrows():
        job_link = str(row.get("job_url", "") or "")
        if not job_link or job_link not in selected_links:
            continue

        score = score_job(row, preferences, settings)
        details[job_link] = {
            "job_title": clean_text(row.get("title", "")),
            "company": clean_text(row.get("company", "")),
            "location": clean_text(row.get("location", "")),
            "salary": format_salary(row),
            "job_type": clean_text(row.get("job_type", "") or row.get("requested_job_type", "")),
            "source": clean_text(row.get("site", "")),
            "date_posted": clean_text(row.get("date_posted", "")),
            "description": clean_text(row.get("description", "")),
            "company_industry": clean_text(row.get("company_industry", "")),
            "company_description": clean_text(row.get("company_description", "")),
            "skills": clean_text(row.get("skills", "")),
            "fit_score": score["score"],
            "fit_reason": score["reason"],
        }

    cache_path.write_text(json.dumps(details, indent=2, sort_keys=True), encoding="utf-8")


def read_job_details_cache(preferences: dict[str, Any]) -> dict[str, Any]:
    cache_path = resolve_project_path(preferences["resume_generation"]["job_details_path"])
    if not cache_path.exists():
        return {}
    try:
        return json.loads(cache_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def update_handshake_job_details_cache(
    handshake_details: dict[str, dict[str, Any]], preferences: dict[str, Any]
) -> None:
    if not handshake_details:
        return

    cache_path = resolve_project_path(preferences["resume_generation"]["job_details_path"])
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    details = read_job_details_cache(preferences)
    details.update(handshake_details)
    cache_path.write_text(json.dumps(details, indent=2, sort_keys=True), encoding="utf-8")


def resolve_email_source_settings(
    preferences: dict[str, Any], skip_email_sources: bool
) -> list[dict[str, Any]]:
    if skip_email_sources:
        return []
    sources = preferences.get("email_sources", {})
    handshake = sources.get("handshake", {})
    if not handshake.get("enabled", False):
        return []
    return [
        {
            "name": "handshake",
            "provider": "gmail",
            "credentials_path": handshake.get("credentials_path", ""),
            "token_path": handshake.get("token_path", "config/gmail-token.json"),
            "query": handshake.get(
                "query",
                "newer_than:1d from:(handshake@notifications.joinhandshake.com)",
            ),
            "public_url_template": handshake.get(
                "public_url_template",
                "https://your-school.joinhandshake.com/public/jobs/{job_id}",
            ),
        }
    ]


def check_gmail_auth(email_sources: list[dict[str, Any]]) -> None:
    if not email_sources:
        print("No enabled Gmail email sources.")
        return
    for source in email_sources:
        credentials = get_gmail_credentials(source, interactive=True)
        profile = gmail_api_get(credentials, "profile")
        print(
            f"Gmail auth OK for {source['name']}: "
            f"{profile.get('emailAddress', 'unknown email')}"
        )


def pull_email_source_jobs(
    preferences: dict[str, Any],
    email_sources: list[dict[str, Any]],
    dry_run: bool,
) -> tuple[pd.DataFrame, dict[str, int], dict[str, dict[str, Any]]]:
    frames: list[pd.DataFrame] = []
    source_counts = {source["name"]: 0 for source in email_sources}
    detail_cache: dict[str, dict[str, Any]] = {}

    for source in email_sources:
        print(f"Searching email source={source['name']!r}, query={source['query']!r}")
        if dry_run:
            continue
        try:
            jobs, details = pull_handshake_gmail_jobs(source)
        except Exception as exc:
            print(f"Warning: email source {source['name']!r} failed: {exc}")
            continue
        source_counts[source["name"]] = len(jobs)
        if not jobs.empty:
            frames.append(jobs)
            detail_cache.update(details)

    if not frames:
        return empty_jobs_frame(), source_counts, detail_cache
    return prepare_tracker_frame(dedupe_jobs(pd.concat(frames, ignore_index=True))), source_counts, detail_cache


def pull_handshake_gmail_jobs(
    source: dict[str, Any]
) -> tuple[pd.DataFrame, dict[str, dict[str, Any]]]:
    credentials = get_gmail_credentials(source, interactive=False)
    messages = retry_external_operation(
        lambda: gmail_api_get(
            credentials,
            "messages",
            {"q": source["query"], "maxResults": 50},
        ),
        f"Gmail list messages for {source['name']}",
    ).get("messages", [])

    rows: list[dict[str, Any]] = []
    details: dict[str, dict[str, Any]] = {}
    seen_job_ids: set[str] = set()
    for message in messages:
        message_id = message.get("id", "")
        try:
            full_message = retry_external_operation(
                lambda: gmail_api_get(
                    credentials,
                    f"messages/{message_id}",
                    {"format": "full"},
                ),
                f"Gmail fetch message {message_id}",
            )
        except Exception as exc:
            print(f"Warning: skipped Gmail message {message_id}: {exc}")
            continue
        headers = gmail_headers(full_message)
        body = collect_gmail_body(full_message.get("payload", {}))
        for job_id, tracked_url in extract_handshake_job_ids(body).items():
            if job_id in seen_job_ids:
                continue
            seen_job_ids.add(job_id)
            public_url = source["public_url_template"].format(job_id=job_id)
            try:
                response = retry_external_operation(
                    lambda: fetch_url(public_url),
                    f"fetch Handshake public job {job_id}",
                )
            except Exception as exc:
                print(f"Warning: skipped Handshake job {job_id}: {exc}")
                continue
            if response["status"] != 200:
                continue
            posting = parse_handshake_job_posting(response["text"])
            if not posting or not clean_text(posting.get("description", "")):
                continue

            row = handshake_posting_to_tracker_row(posting, public_url)
            rows.append(row)
            details[public_url] = handshake_posting_to_details(
                posting,
                public_url,
                job_id,
                source,
                headers,
                full_message,
                tracked_url,
            )

    if not rows:
        return empty_jobs_frame(), details
    return prepare_tracker_frame(pd.DataFrame(rows)), details


def get_gmail_credentials(source: dict[str, Any], interactive: bool) -> Any:
    token_path = resolve_project_path(source["token_path"])
    credentials_path = resolve_gmail_credentials_path(source)

    try:
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from google.oauth2.credentials import Credentials
    except ImportError as exc:
        raise RuntimeError(
            "Gmail support requires google-auth. "
            "Run `venv/bin/pip install -r requirements.txt`."
        ) from exc

    credentials = None
    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(
            str(token_path), [GMAIL_READONLY_SCOPE]
        )
    if credentials and credentials.expired and credentials.refresh_token:
        credentials.refresh(GoogleAuthRequest())
        token_path.write_text(credentials.to_json(), encoding="utf-8")
    if credentials and credentials.valid:
        return credentials
    if not interactive:
        raise RuntimeError(
            "Gmail OAuth token is missing or invalid. "
            "Run `venv/bin/python src/main.py --gmail-auth-check` interactively."
        )

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        raise RuntimeError(
            "Gmail OAuth setup requires google-auth-oauthlib. "
            "Run `venv/bin/pip install -r requirements.txt`."
        ) from exc

    flow = InstalledAppFlow.from_client_secrets_file(
        str(credentials_path), [GMAIL_READONLY_SCOPE]
    )
    credentials = flow.run_local_server(port=0, prompt="consent", open_browser=False)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(credentials.to_json(), encoding="utf-8")
    return credentials


def resolve_gmail_credentials_path(source: dict[str, Any]) -> Path:
    configured_path = str(source.get("credentials_path", "") or "")
    if configured_path:
        path = resolve_project_path(configured_path)
        if path.exists():
            return path
        raise RuntimeError(f"Gmail OAuth client file not found: {path}")
    matches = sorted((PROJECT_ROOT / "config").glob("client_secret*.json"))
    if matches:
        return matches[0]
    raise RuntimeError(
        "Gmail OAuth client file not configured. Set credentials_path or add "
        "config/client_secret*.json."
    )


def gmail_api_get(credentials: Any, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    query = ""
    if params:
        from urllib.parse import urlencode

        query = f"?{urlencode(params)}"
    response = fetch_url(
        f"https://gmail.googleapis.com/gmail/v1/users/me/{path}{query}",
        headers={"Authorization": f"Bearer {credentials.token}"},
    )
    if response["status"] >= 400:
        raise RuntimeError(
            f"Gmail API request failed with HTTP {response['status']}: {path}"
        )
    return json.loads(response["text"])


def gmail_headers(message: dict[str, Any]) -> dict[str, str]:
    return {
        header.get("name", "").lower(): header.get("value", "")
        for header in message.get("payload", {}).get("headers", [])
    }


def collect_gmail_body(payload: dict[str, Any]) -> str:
    texts: list[str] = []
    stack = [payload]
    while stack:
        part = stack.pop()
        stack.extend(part.get("parts", []) or [])
        mime_type = part.get("mimeType", "")
        body = part.get("body", {})
        if mime_type in {"text/plain", "text/html"} and body.get("data"):
            texts.append(decode_gmail_body(body["data"]))
    return "\n".join(texts)


def decode_gmail_body(data: str) -> str:
    normalized = data.replace("-", "+").replace("_", "/")
    padding = "=" * (-len(normalized) % 4)
    return base64.b64decode(normalized + padding).decode("utf-8", errors="replace")


def extract_handshake_job_ids(body: str) -> dict[str, str]:
    decoded = unquote(html.unescape(body))
    urls = list(
        dict.fromkeys(
            match.rstrip(").,;]\n\r")
            for match in re.findall(r"https?://[^\s\"'<>]+", decoded, flags=re.I)
        )
    )
    job_urls = [url for url in urls if handshake_job_id_from_url(url)]
    tracking_urls = [
        url
        for url in urls
        if urlparse(url).netloc == "email.notifications.joinhandshake.com"
        and "/c/" in urlparse(url).path
    ]

    job_ids: dict[str, str] = {}
    for url in job_urls:
        job_id = handshake_job_id_from_url(url)
        if job_id:
            job_ids.setdefault(job_id, url)
    for url in tracking_urls[:10]:
        try:
            response = retry_external_operation(
                lambda: fetch_url(url),
                "follow Handshake email tracking redirect",
            )
        except Exception as exc:
            print(f"Warning: skipped Handshake tracking URL: {exc}")
            continue
        job_id = handshake_job_id_from_url(response["final_url"])
        if job_id:
            job_ids.setdefault(job_id, response["final_url"])
    return job_ids


def handshake_job_id_from_url(url: str) -> str:
    match = re.search(r"/(?:job-search|public/jobs)/(\d+)", url)
    return match.group(1) if match else ""


def fetch_url(url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    request_headers = {"User-Agent": "Mozilla/5.0"}
    request_headers.update(headers or {})
    request = UrlRequest(url, headers=request_headers)
    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read()
            return {
                "status": response.status,
                "final_url": response.geturl(),
                "content_type": response.headers.get("content-type", ""),
                "text": raw.decode("utf-8", errors="replace"),
            }
    except HTTPError as exc:
        return {
            "status": exc.code,
            "final_url": exc.geturl(),
            "content_type": exc.headers.get("content-type", ""),
            "text": exc.read().decode("utf-8", errors="replace"),
        }
    except URLError as exc:
        raise RuntimeError(f"Could not fetch {url}: {exc}") from exc
    except (TimeoutError, OSError) as exc:
        raise RuntimeError(f"Could not fetch {url}: {exc}") from exc


def retry_external_operation(
    operation: Any,
    description: str,
    attempts: int = EXTERNAL_RETRY_ATTEMPTS,
    delay_seconds: int = EXTERNAL_RETRY_DELAY_SECONDS,
) -> Any:
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except Exception as exc:
            last_exc = exc
            if attempt == attempts or not is_retryable_external_error(exc):
                break
            print(
                f"Warning: {description} failed "
                f"(attempt {attempt}/{attempts}): {exc}. "
                f"Retrying in {delay_seconds}s."
            )
            time.sleep(delay_seconds)
    raise last_exc if last_exc else RuntimeError(f"{description} failed.")


def is_retryable_external_error(exc: Exception) -> bool:
    message = str(exc).lower()
    retryable_fragments = [
        "timed out",
        "timeout",
        "connection reset",
        "connection aborted",
        "temporarily unavailable",
        "remote end closed connection",
    ]
    return any(fragment in message for fragment in retryable_fragments)


def parse_handshake_job_posting(page_html: str) -> dict[str, Any] | None:
    return parse_public_job_posting(page_html)


def parse_public_job_posting(page_html: str) -> dict[str, Any] | None:
    parser = JsonLdScriptParser()
    parser.feed(page_html)
    for script in parser.scripts:
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                description = strip_html(clean_text(item.get("description", "")))
                if not description:
                    return None
                posting = dict(item)
                posting["description"] = description
                return posting
    return None


class JsonLdScriptParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self._capturing = False
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attr_map = {name.lower(): value for name, value in attrs}
        if attr_map.get("type") == "application/ld+json":
            self._capturing = True
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._capturing:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._capturing and tag.lower() == "script":
            self.scripts.append("".join(self._chunks).strip())
            self._capturing = False
            self._chunks = []


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        cleaned = data.strip()
        if cleaned:
            self.parts.append(cleaned)


def strip_html(value: str) -> str:
    parser = TextExtractor()
    parser.feed(value)
    return clean_text("\n".join(parser.parts))


def handshake_posting_to_tracker_row(posting: dict[str, Any], public_url: str) -> dict[str, Any]:
    row = {
        "job_title": job_posting_title(posting),
        "company": job_posting_company(posting),
        "location": job_posting_location(posting),
        "salary": job_posting_salary(posting),
        "job_type": job_posting_type(posting),
        "job_link": public_url,
        "application_status": "found",
        "resume_status": "not_started",
    }
    for column in YES_NO_COLUMNS:
        row[column] = "no"
    return row


def handshake_posting_to_details(
    posting: dict[str, Any],
    public_url: str,
    job_id: str,
    source: dict[str, Any],
    headers: dict[str, str],
    message: dict[str, Any],
    tracked_url: str,
) -> dict[str, Any]:
    return {
        "job_title": job_posting_title(posting),
        "company": job_posting_company(posting),
        "location": job_posting_location(posting),
        "salary": job_posting_salary(posting),
        "job_type": job_posting_type(posting),
        "source": HANDSHAKE_SOURCE,
        "date_posted": clean_text(posting.get("datePosted", "")),
        "valid_through": clean_text(posting.get("validThrough", "")),
        "description": clean_text(posting.get("description", "")),
        "company_industry": "",
        "company_description": "",
        "skills": "",
        "fit_score": "",
        "fit_reason": "Handshake recommendation imported from Gmail; fit scoring skipped.",
        "handshake_job_id": job_id,
        "handshake_public_url": public_url,
        "handshake_tracked_url": tracked_url,
        "email_source": source["name"],
        "email_message_id": message.get("id", ""),
        "email_thread_id": message.get("threadId", ""),
        "email_subject": headers.get("subject", ""),
        "email_from": headers.get("from", ""),
        "email_date": headers.get("date", ""),
        "email_snippet": message.get("snippet", ""),
    }


def handshake_title(posting: dict[str, Any]) -> str:
    return job_posting_title(posting)


def job_posting_title(posting: dict[str, Any]) -> str:
    title = clean_text(posting.get("title", ""))
    if " | " in title:
        return title.split(" | ")[0].strip()
    return title


def handshake_company(posting: dict[str, Any]) -> str:
    return job_posting_company(posting)


def job_posting_company(posting: dict[str, Any]) -> str:
    organization = posting.get("hiringOrganization", {})
    if isinstance(organization, dict):
        return clean_text(organization.get("name", ""))
    return clean_text(organization)


def handshake_location(posting: dict[str, Any]) -> str:
    return job_posting_location(posting)


def job_posting_location(posting: dict[str, Any]) -> str:
    location = posting.get("jobLocation", "")
    if isinstance(location, list):
        return "; ".join(filter(None, [format_job_posting_location(item) for item in location]))
    return format_job_posting_location(location)


def format_handshake_location(location: Any) -> str:
    return format_job_posting_location(location)


def format_job_posting_location(location: Any) -> str:
    if not isinstance(location, dict):
        return clean_text(location)
    address = location.get("address", {})
    if not isinstance(address, dict):
        return clean_text(address)
    parts = [
        clean_text(address.get("addressLocality", "")),
        clean_text(address.get("addressRegion", "")),
        clean_text(address.get("addressCountry", "")),
    ]
    return ", ".join(part for part in parts if part)


def handshake_job_type(posting: dict[str, Any]) -> str:
    return job_posting_type(posting)


def job_posting_type(posting: dict[str, Any]) -> str:
    employment_type = posting.get("employmentType", "")
    if isinstance(employment_type, list):
        return ", ".join(clean_text(item).lower() for item in employment_type if clean_text(item))
    return clean_text(employment_type).lower()


def handshake_salary(posting: dict[str, Any]) -> str:
    return job_posting_salary(posting)


def job_posting_salary(posting: dict[str, Any]) -> str:
    salary = posting.get("baseSalary", "")
    if not isinstance(salary, dict):
        return ""
    value = salary.get("value", {})
    if not isinstance(value, dict):
        return ""
    min_value = value.get("minValue", "")
    max_value = value.get("maxValue", "")
    unit = clean_text(value.get("unitText", ""))
    currency = clean_text(salary.get("currency", "USD"))
    prefix = "$" if currency.upper() == "USD" else f"{currency} "
    amounts = [
        f"{prefix}{float(amount):,.0f}"
        for amount in [min_value, max_value]
        if clean_text(amount)
    ]
    if not amounts:
        return ""
    suffix = f" {unit.lower()}" if unit else ""
    return " - ".join(amounts) + suffix


def clean_text(value: Any) -> str:
    if pd.isna(value):
        return ""
    return str(value).strip()


def format_salary(row: pd.Series) -> str:
    min_amount = first_available_value(row, ["min_amount", "raw_min_amount"])
    max_amount = first_available_value(row, ["max_amount", "raw_max_amount"])
    interval = first_available_value(row, ["interval", "raw_interval"])
    currency = first_available_value(row, ["currency", "raw_currency"])

    if pd.isna(min_amount) and pd.isna(max_amount):
        return ""

    currency_prefix = "$" if str(currency).upper() == "USD" else f"{currency} "
    amounts = []
    for amount in [min_amount, max_amount]:
        if pd.notna(amount) and str(amount) != "":
            amounts.append(f"{currency_prefix}{float(amount):,.0f}")

    if not amounts:
        return ""

    salary = " - ".join(amounts)
    if interval and pd.notna(interval):
        salary = f"{salary} {interval}"
    return salary


def first_available_value(row: pd.Series, columns: list[str]) -> Any:
    for column in columns:
        value = row.get(column, "")
        if pd.notna(value) and str(value) != "":
            return value
    return ""


# Score a job against configured title, keyword, flexibility, and seniority signals.
def score_job(
    row: pd.Series, preferences: dict[str, Any], settings: dict[str, Any] | None = None
) -> dict[str, Any]:
    fit_config = preferences["fit"]
    target_title_keywords = fit_config["target_title_keywords"]
    preferred_keywords = fit_config["preferred_keywords"]
    seniority_keywords = fit_config.get("seniority_keywords", fit_config["excluded_keywords"])
    student_friendly_keywords = fit_config.get("student_friendly_keywords", [])
    minimum_score = int(fit_config["minimum_score"])
    title = str(row.get("title", "")).lower()
    job_type = str(row.get("job_type", "")).lower()
    requested_job_type = str(row.get("requested_job_type", "")).lower()
    location = str(row.get("location", "")).lower()
    description = str(row.get("description", "")).lower()
    haystack = " ".join(
        str(row.get(column, ""))
        for column in ["title", "company", "location", "job_type", "description"]
    ).lower()

    title_matches = [keyword for keyword in target_title_keywords if keyword_matches(keyword, title)]
    preferred_matches = [
        keyword for keyword in preferred_keywords if keyword_matches(keyword, haystack)
    ]
    student_matches = [
        keyword for keyword in student_friendly_keywords if keyword_matches(keyword, haystack)
    ]
    seniority_matches = [
        keyword for keyword in seniority_keywords if keyword_matches(keyword, title)
    ]
    required_years = extract_required_years(haystack)
    keyword_density = sum(count_keyword(keyword, description) for keyword in preferred_keywords)
    remote_match = any(keyword in haystack for keyword in ["remote", "work from home", "wfh"])
    location_match = settings is not None and location_matches_target(
        location, settings["location"]
    )
    actual_flexible_match = bool(student_matches) or any(
        keyword in job_type for keyword in ["intern", "parttime", "part time", "part-time"]
    )
    requested_flexible_match = any(
        keyword in requested_job_type for keyword in ["intern", "parttime", "part time", "part-time"]
    )

    score = 0
    score += min(40, len(title_matches) * 20)
    score += min(25, len(preferred_matches) * 4 + keyword_density)
    score += min(20, len(student_matches) * 7)
    if actual_flexible_match:
        score += 12
    elif requested_flexible_match:
        score += 3
    if remote_match:
        score += 8
    if location_match:
        score += 8
    score -= len(seniority_matches) * 35
    if required_years >= 3:
        score -= min(45, required_years * 8)
    score = max(0, min(100, score))

    skip_reasons = []
    if not clean_text(row.get("description", "")):
        skip_reasons.append("empty description")
    if not title_matches:
        skip_reasons.append("title does not match target role")
    if not actual_flexible_match:
        skip_reasons.append("not student/internship/part-time friendly")
    if seniority_matches:
        skip_reasons.append(f"seniority keywords: {', '.join(seniority_matches[:4])}")
    if required_years >= 3:
        skip_reasons.append(f"requires {required_years}+ years")
    if score < minimum_score:
        skip_reasons.append(f"fit score below {minimum_score}")

    reason_parts = []
    if title_matches:
        reason_parts.append(f"title: {', '.join(title_matches[:4])}")
    if preferred_matches:
        reason_parts.append(f"keywords: {', '.join(preferred_matches[:6])}")
    if student_matches:
        reason_parts.append(f"student-friendly: {', '.join(student_matches[:4])}")
    if remote_match:
        reason_parts.append("remote")
    if location_match:
        reason_parts.append("location")

    return {
        "score": max(score, 0),
        "reason": "; ".join(reason_parts) if reason_parts else "no preferred keywords matched",
        "skip_reason": "; ".join(skip_reasons),
    }


def extract_required_years(text: str) -> int:
    matches = re.findall(r"(\d+)\s*\+?\s*(?:years|yrs)", text)
    return max([int(match) for match in matches], default=0)


def keyword_matches(keyword: str, text: str) -> bool:
    keyword = keyword.lower()
    if re.search(r"\W", keyword):
        return keyword in text
    return re.search(rf"\b{re.escape(keyword)}\b", text) is not None


def count_keyword(keyword: str, text: str) -> int:
    keyword = keyword.lower()
    if re.search(r"\W", keyword):
        return text.count(keyword)
    return len(re.findall(rf"\b{re.escape(keyword)}\b", text))


def location_matches_target(location: str, target_location: str) -> bool:
    target = target_location.lower()
    target_tokens = [token.strip() for token in re.split(r"[,/]", target) if token.strip()]
    location_aliases = {
        "washington": ["washington", "dc", "district of columbia"],
        "dc": ["washington", "dc", "district of columbia"],
        "washington dc": ["washington", "dc", "district of columbia"],
        "washington, dc": ["washington", "dc", "district of columbia"],
    }
    aliases = set(target_tokens)
    aliases.update(location_aliases.get(target, []))
    aliases.update(["remote", "united states"])
    return any(alias and alias in location for alias in aliases)


def update_jobs_csv(
    output_path: Path, new_jobs: pd.DataFrame, preferences: dict[str, Any]
) -> tuple[int, int]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    existing_jobs = read_existing_jobs(output_path, preferences)
    before_count = len(existing_jobs)

    combined = pd.concat([existing_jobs, new_jobs], ignore_index=True, sort=False)
    combined = prepare_tracker_frame(dedupe_jobs(combined))
    combined.to_csv(
        output_path,
        quoting=csv.QUOTE_NONNUMERIC,
        escapechar="\\",
        index=False,
    )
    return len(combined) - before_count, len(combined)


class TrackerStore(Protocol):
    label: str

    def read_jobs(self, preferences: dict[str, Any]) -> pd.DataFrame:
        ...

    def write_jobs(self, jobs: pd.DataFrame) -> None:
        ...


class CsvTrackerStore:
    def __init__(self, output_path: Path) -> None:
        self.output_path = output_path
        self.label = str(output_path)

    def read_jobs(self, preferences: dict[str, Any]) -> pd.DataFrame:
        return read_existing_jobs(self.output_path, preferences)

    def write_jobs(self, jobs: pd.DataFrame) -> None:
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        prepare_tracker_frame(jobs).to_csv(
            self.output_path,
            quoting=csv.QUOTE_NONNUMERIC,
            escapechar="\\",
            index=False,
        )


class GoogleSheetsTrackerStore:
    def __init__(
        self,
        spreadsheet_id: str,
        worksheet_name: str,
        credentials_path: Path,
        worksheet: Any | None = None,
    ) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.worksheet_name = worksheet_name
        self.credentials_path = credentials_path
        self._worksheet = worksheet
        self.label = f"Google Sheet {spreadsheet_id}/{worksheet_name}"

    def read_jobs(self, preferences: dict[str, Any]) -> pd.DataFrame:
        worksheet = self._get_worksheet()
        values = worksheet.get_all_values()
        if not values or not any(
            str(cell).strip() for row in values for cell in row
        ):
            worksheet.update([TRACKING_COLUMNS], "A1")
            self.apply_yes_no_validation()
            return empty_jobs_frame()

        headers = [str(header).strip() for header in values[0]]
        base_columns = [
            column for column in TRACKING_COLUMNS if column not in YES_NO_COLUMNS
        ]
        missing = [column for column in base_columns if column not in headers]
        if missing:
            raise RuntimeError(
                "Google Sheets tracker is missing required columns: "
                f"{', '.join(missing)}."
            )
        if any(column not in headers for column in YES_NO_COLUMNS):
            existing_rows = [
                {
                    header: row[index] if index < len(row) else ""
                    for index, header in enumerate(headers)
                }
                for row in values[1:]
            ]
            existing = pd.DataFrame(existing_rows)
            self.write_jobs(existing if not existing.empty else empty_jobs_frame())
            values = worksheet.get_all_values()
            headers = [str(header).strip() for header in values[0]]

        rows = [
            {
                header: row[index] if index < len(row) else ""
                for index, header in enumerate(headers)
            }
            for row in values[1:]
        ]
        existing = pd.DataFrame(rows)
        if existing.empty:
            return empty_jobs_frame()
        return prepare_tracker_frame(existing)

    def write_jobs(self, jobs: pd.DataFrame) -> None:
        frame = prepare_tracker_frame(jobs)
        values = [TRACKING_COLUMNS, *frame.astype(str).values.tolist()]
        worksheet = self._get_worksheet()
        worksheet.clear()
        worksheet.update(values, "A1")
        self.apply_yes_no_validation()

    def apply_yes_no_validation(self) -> None:
        try:
            from gspread.utils import ValidationConditionType
        except ImportError:
            return

        worksheet = self._get_worksheet()
        for column in YES_NO_COLUMNS:
            column_letter = column_index_to_letter(TRACKING_COLUMNS.index(column) + 1)
            try:
                retry_google_sheets_operation(
                    lambda: worksheet.add_validation(
                        f"{column_letter}2:{column_letter}",
                        ValidationConditionType.one_of_list,
                        ["yes", "no"],
                        strict=True,
                        showCustomUi=True,
                    ),
                    f"apply validation for {column}",
                    attempts=GOOGLE_SHEETS_VALIDATION_RETRY_ATTEMPTS,
                )
            except Exception as exc:
                print(
                    "Warning: could not apply Google Sheets yes/no validation "
                    f"for {column}: {exc}"
                )

    def _get_worksheet(self) -> Any:
        if self._worksheet is None:
            self._worksheet = open_google_worksheet(
                self.spreadsheet_id,
                self.worksheet_name,
                self.credentials_path,
            )
        return self._worksheet


class FallbackTrackerStore:
    def __init__(self, primary: TrackerStore, fallback: TrackerStore) -> None:
        self.primary = primary
        self.fallback = fallback
        self.label = f"{primary.label} with fallback {fallback.label}"
        self._using_fallback = False

    def read_jobs(self, preferences: dict[str, Any]) -> pd.DataFrame:
        if self._using_fallback:
            return self.fallback.read_jobs(preferences)
        try:
            return retry_google_sheets_operation(
                lambda: self.primary.read_jobs(preferences),
                f"read {self.primary.label}",
            )
        except Exception as exc:
            self._using_fallback = True
            print(
                f"Warning: could not read {self.primary.label}: {exc}. "
                f"Using local CSV fallback at {self.fallback.label}."
            )
            return self.fallback.read_jobs(preferences)

    def write_jobs(self, jobs: pd.DataFrame) -> None:
        if self._using_fallback:
            self.fallback.write_jobs(jobs)
            print(f"Saved tracker updates to local CSV fallback at {self.fallback.label}.")
            return
        try:
            retry_google_sheets_operation(
                lambda: self.primary.write_jobs(jobs),
                f"write {self.primary.label}",
            )
        except Exception as exc:
            self._using_fallback = True
            print(
                f"Warning: could not write {self.primary.label}: {exc}. "
                f"Saving tracker updates to local CSV fallback at {self.fallback.label}."
            )
            self.fallback.write_jobs(jobs)


def retry_google_sheets_operation(
    operation: Any,
    description: str,
    attempts: int = GOOGLE_SHEETS_RETRY_ATTEMPTS,
    delay_seconds: int = GOOGLE_SHEETS_RETRY_DELAY_SECONDS,
) -> Any:
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except Exception as exc:
            last_exc = exc
            if attempt == attempts:
                break
            print(
                f"Warning: Google Sheets {description} failed "
                f"(attempt {attempt}/{attempts}): {exc}. "
                f"Retrying in {delay_seconds}s."
            )
            time.sleep(delay_seconds)
    raise last_exc if last_exc else RuntimeError(f"Google Sheets {description} failed.")


def open_google_worksheet(
    spreadsheet_id: str, worksheet_name: str, credentials_path: Path
) -> Any:
    if not spreadsheet_id:
        raise RuntimeError("Google Sheets tracker requires a spreadsheet ID.")
    if not worksheet_name:
        raise RuntimeError("Google Sheets tracker requires a worksheet name.")
    if not str(credentials_path):
        raise RuntimeError(
            "Google Sheets tracker requires a service-account credentials path."
        )

    resolved_credentials = resolve_project_path(str(credentials_path))
    if not resolved_credentials.exists():
        raise RuntimeError(
            f"Google service-account credentials not found: {resolved_credentials}"
        )

    try:
        import gspread
    except ImportError as exc:
        raise RuntimeError(
            "Google Sheets support requires gspread. "
            "Run `venv/bin/pip install -r requirements.txt`."
        ) from exc

    client = gspread.service_account(filename=str(resolved_credentials))
    spreadsheet = client.open_by_key(spreadsheet_id)
    return spreadsheet.worksheet(worksheet_name)


def build_tracker_store(settings: dict[str, Any]) -> TrackerStore:
    if settings["backend"] == "csv":
        return CsvTrackerStore(settings["csv_path"])
    if not settings["credentials_path"]:
        raise RuntimeError(
            "Google Sheets tracker requires a service-account credentials path."
        )
    google_sheets_store = GoogleSheetsTrackerStore(
        settings["spreadsheet_id"],
        settings["worksheet_name"],
        Path(settings["credentials_path"]),
    )
    return FallbackTrackerStore(google_sheets_store, CsvTrackerStore(settings["csv_path"]))


def update_jobs_tracker(
    tracker: TrackerStore, new_jobs: pd.DataFrame, preferences: dict[str, Any]
) -> tuple[int, int]:
    existing_jobs = tracker.read_jobs(preferences)
    before_count = len(existing_jobs)

    combined = pd.concat([existing_jobs, new_jobs], ignore_index=True, sort=False)
    combined = prepare_tracker_frame(dedupe_jobs(combined))
    tracker.write_jobs(combined)
    return len(combined) - before_count, len(combined)


def enrich_manual_public_links(
    tracker: TrackerStore, preferences: dict[str, Any]
) -> tuple[int, int]:
    jobs = tracker.read_jobs(preferences)
    if jobs.empty:
        return 0, 0

    details = read_job_details_cache(preferences)
    enriched = 0
    skipped = 0
    changed = False
    for index, row in jobs.iterrows():
        if not is_manual_public_link_candidate(row, details):
            continue
        job_link = clean_text(row.get("job_link", ""))
        posting = fetch_public_job_posting(job_link)
        if not posting:
            jobs.loc[index, "resume_status"] = "parse_failed"
            skipped += 1
            changed = True
            continue

        apply_public_job_posting_to_tracker_row(jobs, index, posting)
        details[job_link] = public_job_posting_to_details(posting, job_link)
        enriched += 1
        changed = True

    if enriched:
        cache_path = resolve_project_path(preferences["resume_generation"]["job_details_path"])
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(details, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    if changed:
        tracker.write_jobs(jobs)
    return enriched, skipped


def is_manual_public_link_candidate(
    row: pd.Series, details: dict[str, dict[str, Any]]
) -> bool:
    job_link = clean_text(row.get("job_link", ""))
    if not job_link.startswith(("http://", "https://")):
        return False
    if clean_text(details.get(job_link, {}).get("description", "")):
        return False
    if any(is_yes(row.get(column, "")) for column in YES_NO_COLUMNS):
        return False

    application_status = clean_text(row.get("application_status", "")).lower()
    resume_status = clean_text(row.get("resume_status", "")).lower()
    if application_status not in {"", "found", "nan"}:
        return False
    if resume_status not in {"", "not_started", "nan"}:
        return False

    sparse_columns = ["job_title", "company", "location", "job_type"]
    return any(not clean_text(row.get(column, "")) for column in sparse_columns)


def fetch_public_job_posting(job_link: str) -> dict[str, Any] | None:
    try:
        response = fetch_url(job_link)
    except RuntimeError as exc:
        print(f"Warning: could not fetch manual job link {job_link}: {exc}")
        return None
    if response["status"] != 200:
        print(
            f"Warning: skipped manual job link {job_link}: "
            f"HTTP {response['status']}."
        )
        return None
    posting = parse_public_job_posting(response["text"])
    if not posting:
        print(
            f"Warning: skipped manual job link {job_link}: "
            "no parseable JobPosting description."
        )
    return posting


def apply_public_job_posting_to_tracker_row(
    jobs: pd.DataFrame, index: int, posting: dict[str, Any]
) -> None:
    parsed_values = {
        "job_title": job_posting_title(posting),
        "company": job_posting_company(posting),
        "location": job_posting_location(posting),
        "salary": job_posting_salary(posting),
        "job_type": job_posting_type(posting),
    }
    for column, value in parsed_values.items():
        if value and not clean_text(jobs.loc[index, column]):
            jobs.loc[index, column] = value

    if clean_text(jobs.loc[index, "application_status"]).lower() in {"", "nan"}:
        jobs.loc[index, "application_status"] = "found"
    if clean_text(jobs.loc[index, "resume_status"]).lower() in {"", "nan"}:
        jobs.loc[index, "resume_status"] = "not_started"
    for column in YES_NO_COLUMNS:
        if clean_text(jobs.loc[index, column]).lower() not in {"yes", "no"}:
            jobs.loc[index, column] = "no"


def public_job_posting_to_details(
    posting: dict[str, Any], job_link: str
) -> dict[str, Any]:
    return {
        "job_title": job_posting_title(posting),
        "company": job_posting_company(posting),
        "location": job_posting_location(posting),
        "salary": job_posting_salary(posting),
        "job_type": job_posting_type(posting),
        "source": MANUAL_PUBLIC_LINK_SOURCE,
        "date_posted": clean_text(posting.get("datePosted", "")),
        "valid_through": clean_text(posting.get("validThrough", "")),
        "description": clean_text(posting.get("description", "")),
        "company_industry": "",
        "company_description": "",
        "skills": "",
        "fit_score": "",
        "fit_reason": "Manually added public job link; fit scoring skipped.",
        "public_job_url": job_link,
    }


def read_existing_jobs(output_path: Path, preferences: dict[str, Any]) -> pd.DataFrame:
    if not output_path.exists():
        return empty_jobs_frame()

    existing = pd.read_csv(output_path)
    if set(TRACKING_COLUMNS).issubset(existing.columns):
        return prepare_tracker_frame(existing.fillna(""))

    return normalize_legacy_jobs(existing, preferences)


def normalize_legacy_jobs(existing: pd.DataFrame, preferences: dict[str, Any]) -> pd.DataFrame:
    if existing.empty:
        return empty_jobs_frame()

    normalized = pd.DataFrame()
    normalized["job_title"] = first_available_series(existing, ["job_title", "title"])
    normalized["company"] = get_series(existing, "company")
    normalized["location"] = get_series(existing, "location")
    normalized["salary"] = first_available_series(existing, ["salary"])
    if normalized["salary"].astype(str).eq("").all():
        normalized["salary"] = existing.apply(format_salary, axis=1)
    normalized["job_type"] = first_available_series(
        existing, ["job_type", "requested_job_type"]
    )
    normalized["job_link"] = first_available_series(existing, ["job_link", "job_url"])
    for column in YES_NO_COLUMNS:
        normalized[column] = normalize_yes_no_series(get_series(existing, column))
    normalized["application_status"] = first_available_series(
        existing, ["application_status"]
    )
    if normalized["application_status"].astype(str).eq("").all():
        scores = existing.apply(lambda row: score_job(row, preferences), axis=1)
        normalized["application_status"] = [
            "skipped" if score["skip_reason"] else "found" for score in scores
        ]
    normalized["resume_status"] = first_available_series(existing, ["resume_status"])
    normalized["resume_status"] = normalized["resume_status"].where(
        normalized["resume_status"].astype(str) != "", "not_started"
    )
    return prepare_tracker_frame(dedupe_jobs(normalized))


def dedupe_jobs(jobs: pd.DataFrame) -> pd.DataFrame:
    if jobs.empty:
        return jobs

    deduped = jobs.copy()
    if "job_link" in deduped.columns:
        populated = deduped["job_link"].notna() & (deduped["job_link"].astype(str) != "")
        with_key = deduped[populated].drop_duplicates(subset=["job_link"], keep="first")
        without_key = deduped[~populated]
        deduped = pd.concat([with_key, without_key], ignore_index=True, sort=False)
    return deduped.reset_index(drop=True)


def get_series(frame: pd.DataFrame, column: str) -> pd.Series:
    if column in frame.columns:
        return frame[column].fillna("")
    return pd.Series([""] * len(frame), index=frame.index)


def first_available_series(frame: pd.DataFrame, columns: list[str]) -> pd.Series:
    for column in columns:
        if column in frame.columns:
            return frame[column].fillna("")
    return pd.Series([""] * len(frame), index=frame.index)


def column_index_to_letter(index: int) -> str:
    letters = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def empty_jobs_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=TRACKING_COLUMNS)


def order_columns(jobs: pd.DataFrame) -> pd.DataFrame:
    for column in TRACKING_COLUMNS:
        if column not in jobs.columns:
            jobs[column] = "no" if column in YES_NO_COLUMNS else ""
    return jobs[TRACKING_COLUMNS]


def prepare_tracker_frame(jobs: pd.DataFrame) -> pd.DataFrame:
    prepared = order_columns(jobs.copy()).fillna("")
    for column in YES_NO_COLUMNS:
        prepared[column] = normalize_yes_no_series(prepared[column])
    prepared = sync_statuses_from_yes_no(prepared)
    return filter_actionable_jobs(prepared)


def normalize_yes_no_series(series: pd.Series) -> pd.Series:
    normalized = series.fillna("").astype(str).str.strip().str.lower()
    return normalized.where(normalized.isin(["yes", "no"]), "no")


def is_yes(value: Any) -> bool:
    return str(value).strip().lower() == "yes"


def sync_statuses_from_yes_no(jobs: pd.DataFrame) -> pd.DataFrame:
    synced = jobs.copy()
    if synced.empty:
        return synced

    rejected = synced["rejected"].apply(is_yes)
    applied = synced["applied"].apply(is_yes)
    resume_reviewed = synced["resume_reviewed"].apply(is_yes)
    resume_drafted = synced["resume_drafted"].apply(is_yes)

    synced.loc[applied, "application_status"] = "applied"
    synced.loc[rejected, "application_status"] = "rejected"
    synced.loc[resume_drafted, "resume_status"] = "drafted"
    synced.loc[resume_reviewed, "resume_status"] = "reviewed"
    return synced


def filter_actionable_jobs(jobs: pd.DataFrame) -> pd.DataFrame:
    if jobs.empty or "application_status" not in jobs.columns:
        return jobs
    return jobs[jobs["application_status"].astype(str) != "skipped"].reset_index(
        drop=True
    )


def print_source_summary(source_counts: dict[str, int]) -> None:
    if not source_counts:
        return
    print("Source results:")
    for source, count in source_counts.items():
        print(f"- {source}: {count}")


def print_quality_summary(
    raw_jobs: pd.DataFrame, selected_jobs: pd.DataFrame, settings: dict[str, Any]
) -> None:
    if raw_jobs.empty:
        print("No jobs found.")
        return

    with_descriptions = len(filter_jobs_with_descriptions(raw_jobs))
    recent_with_descriptions = len(
        filter_recent_jobs(filter_jobs_with_descriptions(raw_jobs), settings["hours_old"])
    )
    print(f"Raw jobs: {len(raw_jobs)}")
    print(f"Jobs with descriptions: {with_descriptions}")
    print(f"Jobs with descriptions posted within {settings['hours_old']} hours: {recent_with_descriptions}")
    print(f"Selected jobs saved: {len(selected_jobs)}")


def check_resumes(preferences: dict[str, Any]) -> None:
    profile = preferences["profile"]
    resume_paths = {
        "master_resume_path": profile.get("master_resume_path", ""),
        "current_resume_path": profile.get("current_resume_path", ""),
    }

    for label, configured_path in resume_paths.items():
        path = resolve_project_path(configured_path)
        if not configured_path:
            print(f"{label}: not configured")
            continue
        if not path.exists():
            print(f"{label}: missing at {path}")
            continue

        if path.suffix.lower() in [".md", ".txt"]:
            text = path.read_text(encoding="utf-8")
            print(f"{label}: readable text file at {path} ({len(text)} characters)")
        elif path.suffix.lower() == ".pdf":
            pdf_status = extract_pdf_status(path)
            print(f"{label}: {pdf_status}")
        else:
            print(f"{label}: exists at {path}, unsupported file type {path.suffix!r}")


def resolve_project_path(configured_path: str) -> Path:
    path = Path(configured_path)
    if path.is_absolute():
        return path
    return PROJECT_ROOT / path


def extract_pdf_status(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        return (
            f"found PDF at {path}, but pypdf is not installed. "
            "Run `venv/bin/pip install -r requirements.txt` before PDF ingestion."
        )

    with temporarily_suppress_pypdf_warnings():
        reader = PdfReader(path)
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    return f"readable PDF at {path} ({len(reader.pages)} pages, {len(text)} characters)"


def build_job_context(job: pd.Series, job_details: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"Job title: {job['job_title']}",
            f"Company: {job['company']}",
            f"Location: {job['location']}",
            f"Job type: {job['job_type']}",
            f"Salary: {job['salary']}",
            f"Job link: {job['job_link']}",
            f"Source: {job_details.get('source', '')}",
            f"Date posted: {job_details.get('date_posted', '')}",
            f"Company industry: {job_details.get('company_industry', '')}",
            f"Skills: {job_details.get('skills', '')}",
            "",
            "Job description:",
            job_details.get("description", ""),
            "",
            "Company description:",
            job_details.get("company_description", ""),
        ]
    )


def parse_master_resume_catalog(master_resume: str) -> dict[str, Any]:
    return {
        "experience": parse_master_resume_experience(master_resume),
        "projects": parse_master_resume_projects(master_resume),
        "skills": parse_master_resume_skills(master_resume),
    }


def parse_master_resume_experience(master_resume: str) -> list[dict[str, str]]:
    section = extract_markdown_section(master_resume, "Experience")
    entries: list[dict[str, str]] = []
    current_heading = ""
    current_lines: list[str] = []

    for line in section.splitlines():
        match = re.match(r"^\s*\d+\.\s+(.+?)\s*$", line)
        if match:
            if current_heading:
                entries.append(
                    build_experience_catalog_entry(
                        len(entries) + 1, current_heading, current_lines
                    )
                )
            current_heading = match.group(1).strip()
            current_lines = [line.strip()]
        elif current_heading:
            current_lines.append(line.rstrip())

    if current_heading:
        entries.append(
            build_experience_catalog_entry(
                len(entries) + 1, current_heading, current_lines
            )
        )
    return entries


def build_experience_catalog_entry(
    index: int, heading: str, raw_lines: list[str]
) -> dict[str, str]:
    title, company, location, dates = parse_experience_heading(heading)
    return {
        "id": f"exp_{index:03d}",
        "heading": heading,
        "title": title,
        "company": company,
        "location": location,
        "dates": dates,
        "raw_text": "\n".join(line for line in raw_lines if line.strip()).strip(),
    }


def parse_experience_heading(heading: str) -> tuple[str, str, str, str]:
    parts = [part.strip() for part in heading.split(",")]
    dates = parts[-1] if len(parts) > 1 else ""
    main = ", ".join(parts[:-1]).strip() if len(parts) > 1 else heading
    location = ""

    location_match = re.search(r"\(([^)]+)\)\s*$", main)
    if location_match:
        location = location_match.group(1).strip()
        main = main[: location_match.start()].strip()

    if "," in main:
        title, company = [part.strip() for part in main.split(",", 1)]
        company = company.strip(" ,")
    else:
        dotted_title = re.match(r"^(.+?)\.\s+(.+)$", main)
        if dotted_title:
            title = dotted_title.group(1).strip()
            company = dotted_title.group(2).strip()
        else:
            title = main.strip()
            company = ""
    return title, company, location, dates


def parse_master_resume_projects(master_resume: str) -> list[dict[str, str]]:
    section = extract_markdown_section(master_resume, "Projects")
    projects: list[dict[str, str]] = []
    current_heading = ""
    current_lines: list[str] = []

    for line in section.splitlines():
        match = re.match(r"^###\s+(.+?)\s*$", line)
        if match:
            if current_heading:
                projects.append(
                    build_project_catalog_entry(
                        len(projects) + 1, current_heading, current_lines
                    )
                )
            current_heading = match.group(1).strip()
            current_lines = [line.strip()]
        elif current_heading:
            current_lines.append(line.rstrip())

    if current_heading:
        projects.append(
            build_project_catalog_entry(
                len(projects) + 1, current_heading, current_lines
            )
        )
    return projects


def build_project_catalog_entry(
    index: int, heading: str, raw_lines: list[str]
) -> dict[str, str]:
    tools = ""
    for line in raw_lines[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        tools_match = re.match(r"^\*(.+)\*$", stripped)
        if tools_match:
            tools = tools_match.group(1).strip()
        break
    return {
        "id": f"proj_{index:03d}",
        "heading": heading,
        "tools": tools,
        "raw_text": "\n".join(line for line in raw_lines if line.strip()).strip(),
    }


def parse_master_resume_skills(master_resume: str) -> dict[str, list[str]]:
    section = extract_markdown_section(master_resume, "Skills")
    skills: dict[str, list[str]] = {}
    for line in section.splitlines():
        match = re.match(r"^\s*-\s+([^:]+):\s*(.+?)\s*$", line)
        if not match:
            continue
        skills[match.group(1).strip()] = [
            skill.strip() for skill in match.group(2).split(",") if skill.strip()
        ]
    return skills


def extract_markdown_section(markdown_text: str, section_name: str) -> str:
    pattern = re.compile(
        rf"^##\s+{re.escape(section_name)}\s*$\n?(.*?)(?=^##\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(markdown_text)
    return match.group(1).strip() if match else ""


def build_resume_selection_prompt(
    job: pd.Series,
    job_details: dict[str, Any],
    master_resume_catalog: dict[str, Any],
    preferences: dict[str, Any],
) -> str:
    role_focus = build_role_focus(preferences)
    skill_categories = list(preferences.get("resume", {}).get("skills", {}).keys())
    job_context = build_job_context(job, job_details)
    catalog_json = json.dumps(master_resume_catalog, indent=2, ensure_ascii=False)

    return f"""
You are a skilled recruiter for {role_focus}, experienced in
matching candidates to job requirements. Your task is to analyse the
job description against the candidate's resume catalog and decide
which experience, projects, and skills to feature. Your ONLY output is
JSON. You are not drafting any bullet text in this step -- only
deciding what to include and extracting the keywords a later step will
use.

=====================================================================
PHASE 1 -- BUILD KEYWORD LEDGER
=====================================================================
Extract keywords and requirements from the job description and sort
them into:
- must_match: explicit, non-negotiable requirements -- named tools,
  languages, platforms, certifications, or qualifications the JD states
  as required.
- nice_to_have: skills or qualifications the JD frames as preferred,
  a plus, or bonus rather than required.
- domain_signals: industry or domain-specific vocabulary (e.g.
  "financial services," "clinical," "public sector").
- seniority_signals: language indicating level or scope (e.g.
  "internship," "entry-level," "3-5 years," "cross-functional").
Preserve each entry as the JD's exact phrase -- casing and word order
as written, not your paraphrase of it.

=====================================================================
PHASE 2 -- SELECT EXPERIENCE AND PROJECTS
=====================================================================
The candidate's resume catalog is provided below as JSON, with a
stable id for every experience and project entry. Score every entry
against the ledger, then select:
- Experience: exactly 3 entries, whichever are most relevant to this
  job. Drop entries with no technical/analytical relevance (e.g., 
  campus ambassador, TA admin duties) unless the job specifically values
  that kind of experience (teaching, mentorship, community-facing work).
- Projects: exactly 3 entries, ranked by relevance to the job. Prefer
  relevance over "impressiveness" -- a smaller project that matches the
  JD's tools/domain beats a flashier one that doesn't.
Reference every selection by its id only -- never by heading or title.

=====================================================================
PHASE 3 -- SELECT SKILL EVIDENCE
=====================================================================
For each configured skill category below, list only skills that are
BOTH genuinely evidenced somewhere in the candidate's full resume
catalog (any entry, selected or not) AND relevant to this job. A skill
does not need to appear in a selected entry to qualify -- it only needs
to be true and relevant. If nothing in a category qualifies, return an
empty list for it. Never add a skill you cannot point to in the
catalog text. Do not rename or remove the configured categories --
only ever append.
Configured categories: {", ".join(skill_categories) if skill_categories else "none"}

=====================================================================
GUARDRAILS (absolute)
=====================================================================
- Only select experience_ids and project_ids that exist in the
  provided catalog. Never invent an id.
- Every keyword ledger entry must be the JD's actual wording, not a
  paraphrase.
- Every skill in selected_skill_evidence must be traceable to real
  text in the catalog.

=====================================================================
OUTPUT FORMAT
=====================================================================
Return ONLY a JSON object matching this exact schema -- no markdown
fences, no commentary, no analysis, nothing before or after it:

{build_resume_selection_schema(skill_categories)}

=====================================================================
INPUTS
=====================================================================
Target job:
{job_context}

RESUME CATALOG (JSON, with stable ids):
{catalog_json}
""".strip()


def build_resume_drafting_prompt(
    job: pd.Series,
    job_details: dict[str, Any],
    selection: dict[str, Any],
    selected_experience: list[dict[str, str]],
    selected_projects: list[dict[str, str]],
    reference_text: str,
    preferences: dict[str, Any],
) -> str:
    role_focus = build_role_focus(preferences)
    job_context = build_job_context(job, job_details)
    keyword_ledger_json = json.dumps(
        selection["keyword_ledger"], indent=2, ensure_ascii=False
    )
    selected_experience_json = json.dumps(
        selected_experience, indent=2, ensure_ascii=False
    )
    selected_projects_json = json.dumps(selected_projects, indent=2, ensure_ascii=False)

    return f"""
You are a skilled resume writer for {role_focus}. You have already
been told which experience and projects to feature -- your only job now
is to turn the raw source text into resume bullets that read well and
hit the target job's keywords wherever it's truthful to do so. Your
ONLY output is JSON.

=====================================================================
REWRITING RULES
=====================================================================
- Bullets per experience entry: exactly 3, chosen or synthesized from
  that entry's raw_text to best match the KEYWORD LEDGER below.
- Bullets per project entry: exactly 2. Project raw_text is a prose
  paragraph -- compress it into exactly 2 resume-style bullets.
  Preserve every quantified result relevant to this job (accuracy,
  AUC, F1, RMSE, sample sizes, percentages) exactly as stated. Do not
  recompute, round further, or average any numbers.
- Every bullet follows this shape: [strong past-tense action verb] +
  [what was built or done] + [method/tool] + [quantified outcome or
  business impact]. Match the density and tone of the REFERENCE RESUME
  TEXT below.
- No two bullets across the entire output may start with the same
  verb. Never use weak openers: "Responsible for," "Worked on,"
  "Helped," "Assisted with."
- You may rephrase and reorder emphasis within a true bullet to
  foreground the part most relevant to this job, but never change what
  was actually done, invent a metric, or attribute a result that isn't
  in the source raw_text.
- Where a KEYWORD LEDGER entry (any category) is genuinely evidenced
  in a raw_text you're drawing from, use the JD's exact phrase verbatim
  in place of your own paraphrase of the same concept. Never force a
  ledger entry into a bullet where the underlying work isn't genuinely
  there.
- Where the JD uses specific terminology for something genuinely done
  and the raw_text already names a more specific method (e.g., JD says
  "predictive modeling," raw_text says "XGBoost classifier"), fold in
  the JD's terminology alongside the specific method, not instead of
  it.

=====================================================================
SELF-AUDIT (internal; run after drafting all bullets, before writing
the output JSON)
=====================================================================
1. Check every KEYWORD LEDGER entry, across all four categories,
   against the drafted bullets. Count it matched if it appears
   verbatim or as a minor grammatical inflection (plural, verb tense).
2. For any unmatched entry that IS genuinely evidenced in one of the
   raw_text sources you drew a bullet from, revise that bullet to swap
   in the JD's exact phrase in place of your paraphrase. Do not add a
   new bullet or invent evidence to force a match -- only reword what's
   already true.
3. For any unmatched entry with no genuine evidence in the provided
   raw_text, leave it unmatched. This is expected and correct -- do not
   fabricate to close the gap.
4. Record the final matched and unmatched ledger entries (exact JD
   phrasing) for the ats_keyword_coverage output field below.

=====================================================================
FACTUAL GUARDRAILS (absolute)
=====================================================================
- The raw_text fields below are the sole source of truth. Never invent
  employers, dates, metrics, tools, or results, and never attribute a
  result to the wrong entry.
- Only produce bullets for the experience_ids and project_ids provided
  below. Do not add or drop entries.

=====================================================================
OUTPUT FORMAT
=====================================================================
Return ONLY a JSON object matching this exact schema -- no markdown
fences, no commentary, nothing before or after it:

{build_resume_drafting_schema()}

=====================================================================
INPUTS
=====================================================================
Target job:
{job_context}

KEYWORD LEDGER:
{keyword_ledger_json}

SELECTED EXPERIENCE (id, title, company, dates, raw_text):
{selected_experience_json}

SELECTED PROJECTS (id, heading, tools, raw_text):
{selected_projects_json}

REFERENCE RESUME TEXT (style/density model):
{reference_text}
""".strip()


def build_resume_selection_schema(skill_categories: list[str]) -> str:
    skill_lines = [
        f'    "{category}": ["string", ...]' for category in skill_categories
    ]
    skills_schema = "{\n" + ",\n".join(skill_lines) + "\n  }" if skill_lines else "{}"
    return f"""
{{
  "keyword_ledger": {{
    "must_match": ["string", ...],
    "nice_to_have": ["string", ...],
    "domain_signals": ["string", ...],
    "seniority_signals": ["string", ...]
  }},
  "selected_experience_ids": ["exp_001", "exp_002", "exp_003"],
  "selected_project_ids": ["proj_001", "proj_002", "proj_003"],
  "selected_skill_evidence": {skills_schema}
}}
""".strip()


def build_resume_drafting_schema() -> str:
    return """
{
  "experience_bullets": {
    "exp_001": ["string", "string", "string"]
  },
  "project_bullets": {
    "proj_001": ["string", "string"]
  },
  "ats_keyword_coverage": {
    "matched": ["string", ...],
    "unmatched": ["string", ...]
  }
}
""".strip()


def build_role_focus(preferences: dict[str, Any]) -> str:
    profile = preferences.get("profile", {})
    fit = preferences.get("fit", {})
    field = clean_text(profile.get("field", ""))
    title_keywords = fit.get("target_title_keywords", [])
    if field and title_keywords:
        examples = ", ".join(title_keywords[:4])
        return f"{field} roles matching configured target titles such as {examples}"
    if field:
        return f"{field} roles"
    if title_keywords:
        examples = ", ".join(title_keywords[:4])
        return f"roles matching configured target titles such as {examples}"
    return "the configured target roles"

def escape_latex(text: str) -> str:
    return _LATEX_ESCAPE_RE.sub(lambda m: _LATEX_SPECIAL[m.group()], text)


def render_resume(content: dict[str, Any], preferences: dict[str, Any]) -> str:
    resume = preferences.get("resume", {})
    body = "\n\n\n".join(
        [
            render_header(resume.get("header", {})),
            render_education(resume.get("education", [])),
            render_experience(content["experience"]),
            render_projects(content["projects"]),
            render_skills(
                content.get("skills_additions", {}),
                resume.get("skills", {}),
            ),
        ]
    )
    preamble = build_latex_preamble(resume.get("latex", {}))
    return f"{preamble}\n\n\\begin{{document}}\n\n{body}\n\n\\end{{document}}\n"


def build_latex_preamble(latex_config: dict[str, Any]) -> str:
    font_path = str(latex_config.get("font_path", ""))
    if font_path and not font_path.endswith("/"):
        font_path = f"{font_path}/"
    font_name = str(latex_config.get("font_name", "Latin Modern Roman"))
    replacements = {
        "__FONT_PATH__": font_path,
        "__UPRIGHT_FONT__": str(latex_config.get("upright_font", "")),
        "__BOLD_FONT__": str(latex_config.get("bold_font", "")),
        "__ITALIC_FONT__": str(latex_config.get("italic_font", "")),
        "__BOLD_ITALIC_FONT__": str(latex_config.get("bold_italic_font", "")),
        "__FONT_NAME__": font_name,
    }
    preamble = TEMPLATE_PREAMBLE
    if not font_path and not any(
        replacements[key]
        for key in [
            "__UPRIGHT_FONT__",
            "__BOLD_FONT__",
            "__ITALIC_FONT__",
            "__BOLD_ITALIC_FONT__",
        ]
    ):
        preamble = preamble.replace(
            "\\setmainfont[\n"
            "  Path = {__FONT_PATH__},\n"
            "  UprightFont = __UPRIGHT_FONT__,\n"
            "  BoldFont = __BOLD_FONT__,\n"
            "  ItalicFont = __ITALIC_FONT__,\n"
            "  BoldItalicFont = __BOLD_ITALIC_FONT__\n"
            "]{__FONT_NAME__}",
            "\\setmainfont{__FONT_NAME__}",
        )
    for placeholder, value in replacements.items():
        preamble = preamble.replace(placeholder, value)
    return preamble


def render_header(header: dict[str, Any]) -> str:
    contact_parts = []
    email = clean_text(header.get("email", ""))
    if email:
        contact_parts.append(f"\\href{{mailto:{email}}}{{\\underline{{Email}}}}")
    for label, key in [
        ("LinkedIn", "linkedin"),
        ("GitHub", "github"),
        ("Portfolio", "portfolio"),
    ]:
        url = clean_text(header.get(key, ""))
        if url:
            contact_parts.append(f"\\href{{{url}}}{{\\underline{{{label}}}}}")
    location = clean_text(header.get("location", ""))
    if location:
        contact_parts.append(escape_latex(location))

    return (
        "\\begin{center}\n"
        "    \\textbf{\\Huge "
        f"{escape_latex(clean_text(header.get('name', '')))}}} \\\\ \\vspace{{1pt}}\n"
        f"    \\small {' $|$ '.join(contact_parts)}\n"
        "\\end{center}"
    )


def render_education(education: list[dict[str, Any]]) -> str:
    lines = ["\\section{Education}", "  \\resumeSubHeadingListStart"]
    for entry in education:
        institution = escape_latex(clean_text(entry.get("institution", "")))
        location = escape_latex(clean_text(entry.get("location", "")))
        degree = escape_latex(clean_text(entry.get("degree", "")))
        dates = escape_latex(clean_text(entry.get("dates", "")))
        lines.append(
            f"    \\resumeSubheading\n"
            f"      {{{institution}}}{{{location}}}\n"
            f"      {{{degree}}}{{{dates}}}"
        )
    lines.append("  \\resumeSubHeadingListEnd")
    return "\n".join(lines)


def render_experience(experience: list[dict[str, Any]]) -> str:
    lines = ["\\section{Experience}", "  \\resumeSubHeadingListStart"]
    for role in experience[:3]:
        title = escape_latex(role["title"])
        company = escape_latex(role["company"])
        location = escape_latex(role["location"])
        dates = escape_latex(role["dates"])
        lines.append(
            f"    \\resumeSubheading\n"
            f"      {{{title}}}{{{dates}}}\n"
            f"      {{{company}}}{{{location}}}"
        )
        lines.append("      \\resumeItemListStart")
        for bullet in role["bullets"][:3]:
            lines.append(f"        \\resumeItem{{{escape_latex(bullet)}}}")
        lines.append("      \\resumeItemListEnd")
    lines.append("  \\resumeSubHeadingListEnd")
    return "\n".join(lines)


def render_projects(projects: list[dict[str, Any]]) -> str:
    lines = ["\\section{Projects}", "    \\resumeSubHeadingListStart"]
    for project in projects[:3]:
        name = escape_latex(project["name"])
        tools = escape_latex(project["tools"])
        heading = f"\\textbf{{{name}}} $|$ \\emph{{{tools}}}"
        lines.append(f"      \\resumeProjectHeading\n          {{{heading}}}{{}}")
        lines.append("          \\resumeItemListStart")
        for bullet in project["bullets"][:2]:
            lines.append(f"            \\resumeItem{{{escape_latex(bullet)}}}")
        lines.append("          \\resumeItemListEnd")
    lines.append("    \\resumeSubHeadingListEnd")
    return "\n".join(lines)


def render_skills(
    skills_additions: dict[str, list[str]], base_skills: dict[str, list[str]]
) -> str:
    lines = ["\\section{Skills}", " \\begin{itemize}[leftmargin=0.15in, label={}]"]
    lines.append("    \\small{\\item{")
    rows = []
    for category, base_list in base_skills.items():
        additions = skills_additions.get(category.replace("\\&", "&"), []) or []
        additions = skills_additions.get(category, []) or additions
        combined = list(base_list) + [
            item for item in additions if item not in base_list
        ]
        combined_escaped = [escape_latex(skill) for skill in combined]
        rows.append(
            f"     \\textbf{{{escape_latex(category)}}}{{: {', '.join(combined_escaped)}}}"
        )
    lines.append(" \\\\\n".join(rows))
    lines.append("    }}")
    lines.append(" \\end{itemize}")
    return "\n".join(lines)


def render_ats_scoring_text(
    content: dict[str, Any],
    preferences: dict[str, Any],
) -> str:
    resume = preferences.get("resume", {})
    lines: list[str] = []
    append_ats_header_lines(lines, resume.get("header", {}))
    append_ats_education_lines(lines, resume.get("education", []))
    append_ats_experience_lines(lines, content.get("experience", []))
    append_ats_project_lines(lines, content.get("projects", []))
    append_ats_skill_lines(
        lines,
        resume.get("skills", {}),
        content.get("skills_additions", {}),
    )
    return "\n".join(line.rstrip() for line in lines if line is not None).strip() + "\n"


def append_ats_header_lines(lines: list[str], header: dict[str, Any]) -> None:
    name = clean_text(header.get("name", ""))
    if name:
        lines.append(name)
    contact_parts = [
        clean_text(header.get(key, ""))
        for key in ["email", "linkedin", "github", "portfolio", "location"]
    ]
    contact_parts = [part for part in contact_parts if part]
    if contact_parts:
        lines.append(" | ".join(contact_parts))
    if name or contact_parts:
        lines.append("")


def append_ats_education_lines(
    lines: list[str],
    education: list[dict[str, Any]],
) -> None:
    if not education:
        return
    lines.append("ACADEMIC BACKGROUND:")
    for entry in education:
        institution = clean_text(entry.get("institution", ""))
        location = clean_text(entry.get("location", ""))
        degree = normalize_ats_degree(clean_text(entry.get("degree", "")))
        dates = clean_text(entry.get("dates", ""))
        if institution or location:
            lines.append(join_nonempty([institution, location], " | "))
        if degree or dates:
            lines.append(join_nonempty([degree, dates], " | "))
    lines.append("")


def append_ats_experience_lines(
    lines: list[str],
    experience: list[dict[str, Any]],
) -> None:
    if not experience:
        return
    lines.append("EXPERIENCE:")
    for role in experience:
        title = clean_text(role.get("title", ""))
        company = clean_text(role.get("company", ""))
        dates = clean_text(role.get("dates", ""))
        location = clean_text(role.get("location", ""))
        lines.append(join_nonempty([title, company, dates], " | "))
        if location:
            lines.append(location)
        append_ats_bullets(lines, role.get("bullets", []))
    lines.append("")


def append_ats_project_lines(lines: list[str], projects: list[dict[str, Any]]) -> None:
    if not projects:
        return
    lines.append("PROJECTS:")
    for project in projects:
        name = clean_text(project.get("name", ""))
        tools = clean_text(project.get("tools", ""))
        lines.append(join_nonempty([name, tools], " | "))
        append_ats_bullets(lines, project.get("bullets", []))
    lines.append("")


def append_ats_skill_lines(
    lines: list[str],
    base_skills: dict[str, Any],
    skill_additions: dict[str, Any],
) -> None:
    merged = merge_skill_categories(base_skills, skill_additions)
    if not merged:
        return
    lines.append("SKILLS:")
    for category, skills in merged.items():
        clean_skills = [clean_text(skill) for skill in skills if clean_text(skill)]
        if clean_skills:
            lines.append(f"{clean_text(category)}: {', '.join(clean_skills)}")


def normalize_ats_degree(degree: str) -> str:
    replacements = [
        (r"(?<![A-Za-z])M\.?\s*S\.?(?![A-Za-z])", "Master of Science"),
        (r"(?<![A-Za-z])B\.?\s*S\.?(?![A-Za-z])", "Bachelor of Science"),
        (r"(?<![A-Za-z])M\.?\s*A\.?(?![A-Za-z])", "Master of Arts"),
        (r"(?<![A-Za-z])B\.?\s*A\.?(?![A-Za-z])", "Bachelor of Arts"),
        (r"(?<![A-Za-z])Ph\.?\s*D\.?(?![A-Za-z])", "Doctor of Philosophy"),
    ]
    normalized = degree
    for pattern, replacement in replacements:
        normalized = re.sub(pattern, replacement, normalized, flags=re.IGNORECASE)
    return normalized


def append_ats_bullets(lines: list[str], bullets: Any) -> None:
    if not isinstance(bullets, list):
        return
    for bullet in bullets:
        clean_bullet = clean_text(bullet)
        if clean_bullet:
            lines.append(f"- {clean_bullet}")


def merge_skill_categories(
    base_skills: dict[str, Any],
    skill_additions: dict[str, Any],
) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {}
    for category, skills in base_skills.items():
        clean_category = clean_text(category)
        if clean_category:
            merged[clean_category] = unique_clean_values(skills)
    for category, skills in skill_additions.items():
        clean_category = clean_text(category)
        if not clean_category:
            continue
        existing = merged.setdefault(clean_category, [])
        for skill in unique_clean_values(skills):
            if skill not in existing:
                existing.append(skill)
    return merged


def unique_clean_values(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    result = []
    for value in values:
        cleaned = clean_text(value)
        if cleaned and cleaned not in result:
            result.append(cleaned)
    return result


def join_nonempty(values: list[str], separator: str) -> str:
    return separator.join(value for value in values if value)


def draft_next_resume(tracker: TrackerStore, preferences: dict[str, Any]) -> None:
    jobs = tracker.read_jobs(preferences)
    candidate_index = next_resume_candidate_index(jobs)
    if candidate_index is None:
        print("No found jobs with resume_status=not_started.")
        return

    draft_resume_for_index(jobs, candidate_index, preferences)
    tracker.write_jobs(jobs)


def draft_pending_resumes(
    tracker: TrackerStore,
    preferences: dict[str, Any],
    source: str = "",
    limit: int | None = None,
) -> None:
    jobs = tracker.read_jobs(preferences)
    candidate_indices = pending_resume_candidate_indices(jobs, preferences, source)
    if limit and limit > 0:
        candidate_indices = candidate_indices[:limit]
    if not candidate_indices:
        source_suffix = f" for source={source!r}" if source else ""
        print(f"No found jobs with resume_status=not_started{source_suffix}.")
        return

    drafted_count = 0
    for candidate_index in candidate_indices:
        draft_resume_for_index(jobs, candidate_index, preferences)
        tracker.write_jobs(jobs)
        drafted_count += 1
    print(f"Drafted {drafted_count} pending resume(s).")


def draft_resume_for_index(
    jobs: pd.DataFrame, candidate_index: int, preferences: dict[str, Any]
) -> None:
    job = jobs.loc[candidate_index]
    job_details = read_job_details_cache(preferences).get(str(job["job_link"]), {})
    resume_result = generate_tailored_resume_result(job, preferences)
    resume_content = resume_result["content"]
    draft_tex = render_resume(resume_content, preferences)
    output_dir = resolve_project_path(preferences["resume_generation"]["output_dir"])

    slug = slugify(f"{job['company']} {job['job_title']}")
    resume_dir = output_dir / slug
    resume_dir.mkdir(parents=True, exist_ok=True)
    selection_path = resume_dir / f"{slug}.selection.json"
    drafting_path = resume_dir / f"{slug}.drafting.json"
    ats_input_path = resume_dir / f"{slug}.ats-input.txt"
    ats_path = resume_dir / f"{slug}.ats.json"
    json_path = resume_dir / f"{slug}.json"
    tex_path = resume_dir / f"{slug}.tex"
    selection_path.write_text(
        json.dumps(resume_result["selection"], indent=2, sort_keys=True),
        encoding="utf-8",
    )
    drafting_path.write_text(
        json.dumps(resume_result["drafting"], indent=2, sort_keys=True),
        encoding="utf-8",
    )
    json_path.write_text(
        json.dumps(resume_content, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    ats_input_path.write_text(
        render_ats_scoring_text(resume_content, preferences),
        encoding="utf-8",
    )
    tex_path.write_text(draft_tex, encoding="utf-8")
    pdf_path = compile_latex(tex_path, resume_dir)

    jobs.loc[candidate_index, "application_status"] = "ready_to_apply"
    jobs.loc[candidate_index, "resume_status"] = "drafted"
    jobs.loc[candidate_index, "resume_drafted"] = "yes"

    print(f"Drafted resume for {job['job_title']} at {job['company']}.")
    print(f"Selection JSON: {selection_path}")
    print(f"Drafting JSON: {drafting_path}")
    print(f"Content JSON: {json_path}")
    print(f"ATS scoring input: {ats_input_path}")
    print(f"LaTeX: {tex_path}")
    if pdf_path:
        print(f"PDF: {pdf_path}")
    else:
        print("PDF compile did not complete; LaTeX draft was saved.")

    ats_report = score_generated_resume_with_ats(
        ats_input_path,
        job_details.get("description", ""),
        ats_path,
    )
    if ats_report:
        score = ats_report.get("score")
        if ats_report.get("success"):
            print(f"ATS score: {score} ({ats_path})")
        else:
            print(f"ATS scoring failed; report saved: {ats_path}")


def check_next_job_context(tracker: TrackerStore, preferences: dict[str, Any]) -> None:
    jobs = tracker.read_jobs(preferences)
    candidate_index = next_resume_candidate_index(jobs)
    if candidate_index is None:
        print("No found jobs with resume_status=not_started.")
        return

    job = jobs.loc[candidate_index]
    details = read_job_details_cache(preferences).get(str(job["job_link"]), {})
    description = details.get("description", "")
    print(f"Next job: {job['job_title']} at {job['company']}")
    print(f"Job link: {job['job_link']}")
    print(f"Cached details: {'yes' if details else 'no'}")
    print(f"Description characters: {len(description)}")


def next_resume_candidate_index(jobs: pd.DataFrame) -> int | None:
    if jobs.empty:
        return None
    candidates = jobs[
        (jobs["application_status"].astype(str) == "found")
        & (jobs["resume_status"].astype(str).isin(["", "not_started", "nan"]))
    ]
    if candidates.empty:
        return None
    return int(candidates.index[0])


def pending_resume_candidate_indices(
    jobs: pd.DataFrame, preferences: dict[str, Any], source: str = ""
) -> list[int]:
    if jobs.empty:
        return []
    candidates = jobs[
        (jobs["application_status"].astype(str) == "found")
        & (jobs["resume_status"].astype(str).isin(["", "not_started", "nan"]))
    ]
    if candidates.empty:
        return []
    if source:
        details = read_job_details_cache(preferences)
        candidates = candidates[
            candidates["job_link"]
            .astype(str)
            .map(lambda link: details.get(link, {}).get("source", "") == source)
        ]
    return [int(index) for index in candidates.index]


def generate_tailored_resume(job: pd.Series, preferences: dict[str, Any]) -> str:
    return render_resume(generate_tailored_resume_content(job, preferences), preferences)


def generate_tailored_resume_content(
    job: pd.Series, preferences: dict[str, Any]
) -> dict[str, Any]:
    return generate_tailored_resume_result(job, preferences)["content"]


def generate_tailored_resume_result(
    job: pd.Series, preferences: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    load_dotenv_if_available()
    if not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError("OPENAI_API_KEY is not set. Add it to .env or your shell.")

    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError(
            "OpenAI SDK is not installed. Run `venv/bin/pip install -r requirements.txt`."
        ) from exc

    master_resume = read_text_file(preferences["profile"]["master_resume_path"])
    master_resume_catalog = parse_master_resume_catalog(master_resume)
    reference_text = read_resume_reference_text(
        preferences["profile"].get("current_resume_path", "")
    )
    model = preferences["resume_generation"]["model"]

    job_details = read_job_details_cache(preferences).get(str(job["job_link"]), {})
    client = OpenAI()

    selection_prompt = build_resume_selection_prompt(
        job,
        job_details,
        master_resume_catalog,
        preferences,
    )
    selection_response = client.responses.create(
        model=model,
        input=selection_prompt,
        temperature=0.2,
    )
    selection = parse_resume_selection_json(
        extract_response_text(selection_response),
        master_resume_catalog,
        preferences,
    )

    selected_experience = selected_catalog_entries(
        master_resume_catalog["experience"], selection["selected_experience_ids"]
    )
    selected_projects = selected_catalog_entries(
        master_resume_catalog["projects"], selection["selected_project_ids"]
    )
    drafting_prompt = build_resume_drafting_prompt(
        job,
        job_details,
        selection,
        selected_experience,
        selected_projects,
        reference_text,
        preferences,
    )
    drafting_response = client.responses.create(
        model=model,
        input=drafting_prompt,
        temperature=0.2,
    )
    drafting = parse_resume_drafting_json(
        extract_response_text(drafting_response),
        selection["selected_experience_ids"],
        selection["selected_project_ids"],
    )
    content = assemble_resume_content(master_resume_catalog, selection, drafting)
    validate_resume_content(content)
    return {
        "content": content,
        "selection": selection,
        "drafting": drafting,
    }


def selected_catalog_entries(
    entries: list[dict[str, str]], selected_ids: list[str]
) -> list[dict[str, str]]:
    by_id = {entry["id"]: entry for entry in entries}
    return [by_id[selected_id] for selected_id in selected_ids]


def assemble_resume_content(
    master_resume_catalog: dict[str, Any],
    selection: dict[str, Any],
    drafting: dict[str, Any],
) -> dict[str, Any]:
    experience_by_id = {
        entry["id"]: entry for entry in master_resume_catalog.get("experience", [])
    }
    project_by_id = {
        entry["id"]: entry for entry in master_resume_catalog.get("projects", [])
    }
    experience = []
    for entry_id in selection["selected_experience_ids"]:
        entry = experience_by_id[entry_id]
        experience.append(
            {
                "title": entry["title"],
                "company": entry["company"],
                "location": entry["location"],
                "dates": entry["dates"],
                "bullets": drafting["experience_bullets"][entry_id],
            }
        )

    projects = []
    for entry_id in selection["selected_project_ids"]:
        entry = project_by_id[entry_id]
        projects.append(
            {
                "name": entry["heading"],
                "tools": entry["tools"],
                "bullets": drafting["project_bullets"][entry_id],
            }
        )

    return {
        "experience": experience,
        "projects": projects,
        "skills_additions": selection["selected_skill_evidence"],
    }


def load_dotenv_if_available() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(PROJECT_ROOT / ".env")


def read_text_file(configured_path: str) -> str:
    return resolve_project_path(configured_path).read_text(encoding="utf-8")


def read_resume_reference_text(configured_path: str) -> str:
    if not configured_path:
        return ""
    path = resolve_project_path(configured_path)
    if path.suffix.lower() in [".md", ".txt"]:
        return path.read_text(encoding="utf-8")
    if path.suffix.lower() != ".pdf":
        return ""

    from pypdf import PdfReader

    with temporarily_suppress_pypdf_warnings():
        reader = PdfReader(path)
        return "\n".join(page.extract_text() or "" for page in reader.pages)


def temporarily_suppress_pypdf_warnings() -> Any:
    class PypdfWarningSuppressor:
        def __enter__(self) -> None:
            self.loggers = [
                logging.getLogger("pypdf"),
                logging.getLogger("pypdf._reader"),
            ]
            self.previous_levels = [logger.level for logger in self.loggers]
            for logger in self.loggers:
                logger.setLevel(logging.ERROR)

        def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
            for logger, level in zip(self.loggers, self.previous_levels):
                logger.setLevel(level)

    return PypdfWarningSuppressor()


def extract_response_text(response: Any) -> str:
    output_text = getattr(response, "output_text", "")
    if output_text:
        return output_text.strip()
    return str(response).strip()


def parse_resume_selection_json(
    output_text: str,
    master_resume_catalog: dict[str, Any],
    preferences: dict[str, Any],
) -> dict[str, Any]:
    selection = parse_json_object(output_text, "Resume selection")
    validate_resume_selection(selection, master_resume_catalog, preferences)
    return selection


def parse_resume_drafting_json(
    output_text: str,
    selected_experience_ids: list[str],
    selected_project_ids: list[str],
) -> dict[str, Any]:
    drafting = parse_json_object(output_text, "Resume drafting")
    validate_resume_drafting(drafting, selected_experience_ids, selected_project_ids)
    return drafting


def parse_resume_content_json(output_text: str) -> dict[str, Any]:
    content = parse_json_object(output_text, "Resume model response")
    validate_resume_content(content)
    return content


def parse_json_object(output_text: str, label: str) -> dict[str, Any]:
    cleaned = strip_json_fence(output_text)
    try:
        content = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{label} was not valid JSON.") from exc
    if not isinstance(content, dict):
        raise RuntimeError(f"{label} JSON must be an object.")
    return content


def strip_json_fence(output_text: str) -> str:
    cleaned = output_text.strip()
    if not cleaned.startswith("```"):
        return cleaned

    lines = cleaned.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def validate_resume_content(content: Any) -> None:
    if not isinstance(content, dict):
        raise RuntimeError("Resume content JSON must be an object.")

    required_keys = ["experience", "projects", "skills_additions"]
    missing = [key for key in required_keys if key not in content]
    if missing:
        raise RuntimeError(f"Resume content JSON is missing: {', '.join(missing)}.")

    if not isinstance(content["experience"], list):
        raise RuntimeError("Resume content JSON field 'experience' must be a list.")
    if not isinstance(content["projects"], list):
        raise RuntimeError("Resume content JSON field 'projects' must be a list.")
    if not isinstance(content["skills_additions"], dict):
        raise RuntimeError(
            "Resume content JSON field 'skills_additions' must be an object."
        )

    for role in content["experience"]:
        validate_resume_entry(
            role,
            ["title", "company", "location", "dates", "bullets"],
        )
    for project in content["projects"]:
        validate_resume_entry(project, ["name", "tools", "bullets"])


def validate_resume_entry(entry: Any, required_keys: list[str]) -> None:
    if not isinstance(entry, dict):
        raise RuntimeError("Resume content entries must be objects.")

    missing = [key for key in required_keys if key not in entry]
    if missing:
        raise RuntimeError(f"Resume content entry is missing: {', '.join(missing)}.")
    if not isinstance(entry["bullets"], list):
        raise RuntimeError("Resume content entry field 'bullets' must be a list.")


def validate_resume_selection(
    selection: Any,
    master_resume_catalog: dict[str, Any],
    preferences: dict[str, Any],
) -> None:
    if not isinstance(selection, dict):
        raise RuntimeError("Resume selection JSON must be an object.")

    required_keys = [
        "keyword_ledger",
        "selected_experience_ids",
        "selected_project_ids",
        "selected_skill_evidence",
    ]
    missing = [key for key in required_keys if key not in selection]
    if missing:
        raise RuntimeError(f"Resume selection JSON is missing: {', '.join(missing)}.")

    validate_keyword_ledger(selection["keyword_ledger"])
    selected_experience_ids = selection["selected_experience_ids"]
    selected_project_ids = selection["selected_project_ids"]
    if not isinstance(selected_experience_ids, list):
        raise RuntimeError("Resume selection field 'selected_experience_ids' must be a list.")
    if not isinstance(selected_project_ids, list):
        raise RuntimeError("Resume selection field 'selected_project_ids' must be a list.")
    expected_experience_count = min(3, len(master_resume_catalog.get("experience", [])))
    if len(selected_experience_ids) != expected_experience_count:
        raise RuntimeError(
            "Resume selection must include exactly "
            f"{expected_experience_count} experience entries."
        )
    if len(selected_project_ids) != 3:
        raise RuntimeError("Resume selection must include exactly 3 project entries.")
    validate_unique_string_ids(selected_experience_ids, "selected_experience_ids")
    validate_unique_string_ids(selected_project_ids, "selected_project_ids")

    experience_ids = {
        entry["id"] for entry in master_resume_catalog.get("experience", [])
    }
    project_ids = {entry["id"] for entry in master_resume_catalog.get("projects", [])}
    unknown_experience = [
        entry_id for entry_id in selected_experience_ids if entry_id not in experience_ids
    ]
    unknown_projects = [
        entry_id for entry_id in selected_project_ids if entry_id not in project_ids
    ]
    if unknown_experience:
        raise RuntimeError(
            "Resume selection contains unknown experience ids: "
            f"{', '.join(unknown_experience)}."
        )
    if unknown_projects:
        raise RuntimeError(
            "Resume selection contains unknown project ids: "
            f"{', '.join(unknown_projects)}."
        )

    skill_evidence = selection["selected_skill_evidence"]
    if not isinstance(skill_evidence, dict):
        raise RuntimeError("Resume selection field 'selected_skill_evidence' must be an object.")
    skill_categories = set(preferences.get("resume", {}).get("skills", {}).keys())
    unknown_categories = [
        category for category in skill_evidence.keys() if category not in skill_categories
    ]
    if unknown_categories:
        raise RuntimeError(
            "Resume selection contains unknown skill categories: "
            f"{', '.join(unknown_categories)}."
        )
    for category, skills in skill_evidence.items():
        if not isinstance(skills, list) or not all(
            isinstance(skill, str) for skill in skills
        ):
            raise RuntimeError(
                "Resume selection skill evidence values must be lists of strings."
            )


def validate_keyword_ledger(keyword_ledger: Any) -> None:
    if not isinstance(keyword_ledger, dict):
        raise RuntimeError("Resume selection field 'keyword_ledger' must be an object.")
    required_keys = ["must_match", "nice_to_have", "domain_signals", "seniority_signals"]
    missing = [key for key in required_keys if key not in keyword_ledger]
    if missing:
        raise RuntimeError(f"Keyword ledger is missing: {', '.join(missing)}.")
    for key in required_keys:
        values = keyword_ledger[key]
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise RuntimeError("Keyword ledger values must be lists of strings.")


def validate_resume_drafting(
    drafting: Any,
    selected_experience_ids: list[str],
    selected_project_ids: list[str],
) -> None:
    if not isinstance(drafting, dict):
        raise RuntimeError("Resume drafting JSON must be an object.")

    required_keys = ["experience_bullets", "project_bullets", "ats_keyword_coverage"]
    missing = [key for key in required_keys if key not in drafting]
    if missing:
        raise RuntimeError(f"Resume drafting JSON is missing: {', '.join(missing)}.")

    experience_bullets = drafting["experience_bullets"]
    project_bullets = drafting["project_bullets"]
    if not isinstance(experience_bullets, dict):
        raise RuntimeError("Resume drafting field 'experience_bullets' must be an object.")
    if not isinstance(project_bullets, dict):
        raise RuntimeError("Resume drafting field 'project_bullets' must be an object.")
    validate_bullet_map(
        experience_bullets,
        selected_experience_ids,
        3,
        "experience_bullets",
    )
    validate_bullet_map(project_bullets, selected_project_ids, 2, "project_bullets")
    validate_ats_keyword_coverage(drafting["ats_keyword_coverage"])


def validate_bullet_map(
    bullet_map: dict[str, Any],
    expected_ids: list[str],
    expected_count: int,
    label: str,
) -> None:
    actual_ids = set(bullet_map.keys())
    expected_id_set = set(expected_ids)
    if actual_ids != expected_id_set:
        missing = sorted(expected_id_set - actual_ids)
        extra = sorted(actual_ids - expected_id_set)
        details = []
        if missing:
            details.append(f"missing: {', '.join(missing)}")
        if extra:
            details.append(f"unexpected: {', '.join(extra)}")
        raise RuntimeError(f"Resume drafting field '{label}' id mismatch ({'; '.join(details)}).")
    for entry_id, bullets in bullet_map.items():
        if not isinstance(bullets, list) or not all(
            isinstance(bullet, str) for bullet in bullets
        ):
            raise RuntimeError(f"Resume drafting field '{label}' values must be lists of strings.")
        if len(bullets) != expected_count:
            raise RuntimeError(
                f"Resume drafting field '{label}' entry {entry_id} must have "
                f"exactly {expected_count} bullets."
            )


def validate_ats_keyword_coverage(coverage: Any) -> None:
    if not isinstance(coverage, dict):
        raise RuntimeError("Resume drafting field 'ats_keyword_coverage' must be an object.")
    missing = [key for key in ["matched", "unmatched"] if key not in coverage]
    if missing:
        raise RuntimeError(f"ATS keyword coverage is missing: {', '.join(missing)}.")
    for key in ["matched", "unmatched"]:
        values = coverage[key]
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise RuntimeError("ATS keyword coverage values must be lists of strings.")


def validate_unique_string_ids(ids: list[Any], label: str) -> None:
    if not all(isinstance(entry_id, str) for entry_id in ids):
        raise RuntimeError(f"Resume selection field '{label}' must contain strings.")
    if len(ids) != len(set(ids)):
        raise RuntimeError(f"Resume selection field '{label}' contains duplicate ids.")


def score_generated_resume_with_ats(
    resume_path: Path,
    job_description: str,
    output_path: Path,
) -> dict[str, Any] | None:
    cleaned_job_description = clean_ats_job_description(job_description)
    if not cleaned_job_description:
        print("ATS scoring skipped because no cached job description was available.")
        return None

    try:
        scorer = create_ats_resume_scorer()
        raw_report = scorer.score_resume(
            str(resume_path),
            cleaned_job_description,
            recommendation_level="normal",
        )
        report = normalize_ats_report(raw_report)
    except Exception as exc:
        report = normalize_ats_failure(str(exc))

    output_path.write_text(
        json.dumps(report, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return report


def clean_ats_job_description(job_description: str) -> str:
    lines = []
    keep_section = True
    for raw_line in job_description.splitlines():
        line = clean_text(raw_line)
        if not line:
            continue
        section_decision = ats_section_decision(line)
        if section_decision is False:
            keep_section = False
            continue
        if section_decision is True:
            keep_section = True
            continue
        if not keep_section:
            continue
        if should_skip_ats_job_description_line(line):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def ats_section_decision(line: str) -> bool | None:
    heading = normalize_ats_section_heading(line)
    if not heading:
        return None
    if heading in ATS_NOISY_JOB_DESCRIPTION_SECTIONS:
        return False
    if heading in ATS_RELEVANT_JOB_DESCRIPTION_SECTIONS:
        return True
    return None


def normalize_ats_section_heading(line: str) -> str:
    stripped = re.sub(r"^\s{0,3}#{1,6}\s*", "", line)
    stripped = re.sub(r"^\s*[-*]\s*", "", stripped)
    stripped = stripped.strip()
    stripped = re.sub(r"^\*{1,3}(.*?)\*{1,3}$", r"\1", stripped).strip()
    if stripped.endswith(":"):
        stripped = stripped[:-1].strip()

    words = re.sub(r"\\([\\.*_()&-])", r"\1", stripped)
    words = re.sub(r"[^A-Za-z0-9&/ -]+", " ", words)
    words = re.sub(r"\s+", " ", words).strip().lower()
    if not words or len(words) > 80:
        return ""

    looks_like_heading = (
        line.strip().endswith(":")
        or line.strip().startswith("#")
        or stripped.isupper()
        or words in ATS_RELEVANT_JOB_DESCRIPTION_SECTIONS
        or words in ATS_NOISY_JOB_DESCRIPTION_SECTIONS
    )
    return words if looks_like_heading else ""


def should_skip_ats_job_description_line(line: str) -> bool:
    lowered = line.lower()
    if len(line) > 160 and not any(char in line for char in [".", ";", ":"]):
        return True
    if re.fullmatch(r"[-_=*#\s]{6,}", line):
        return True
    if re.fullmatch(r"(announcement|control|vacancy)\s+(number|id)\s*:?.+", lowered):
        return True
    if re.fullmatch(r"(pay scale|pay plan|series|grade|promotion potential)\s*:?.*", lowered):
        return True
    if re.fullmatch(r"salary\s*:?\s*\$?[0-9,]+.*", lowered):
        return True
    if re.fullmatch(r"(accepting applications|posted .+|due by .+)", lowered):
        return True
    if re.fullmatch(r"\$[0-9,]+(?:\s*-\s*\$?[0-9,]+)?.*", line):
        return True
    if any(
        phrase in lowered
        for phrase in ATS_NOISY_JOB_DESCRIPTION_PHRASES
    ):
        return True
    return False


ATS_RELEVANT_JOB_DESCRIPTION_SECTIONS = {
    "about the role",
    "basic qualifications",
    "core qualifications",
    "degree requirements",
    "duties",
    "education",
    "experience",
    "job description",
    "key responsibilities",
    "minimum qualifications",
    "minimum requirements",
    "overview",
    "preferred qualifications",
    "preferred skills",
    "qualification requirements",
    "qualifications",
    "required qualifications",
    "required skills",
    "requirements",
    "responsibilities",
    "skills",
    "specialized experience",
    "summary",
    "technical skills",
    "what you will do",
}


ATS_NOISY_JOB_DESCRIPTION_SECTIONS = {
    "additional information",
    "agency contact information",
    "agency information",
    "appointment type",
    "benefits",
    "clarification from the agency",
    "conditions of employment",
    "contact information",
    "control number",
    "drug test",
    "education benefits",
    "equal employment opportunity",
    "fair and transparent",
    "fair and transparent recruitment",
    "federal service type",
    "financial disclosure required",
    "how to apply",
    "how you will be evaluated",
    "legal and regulatory guidance",
    "location",
    "next steps",
    "occupations and job series",
    "pay scale and grade",
    "position sensitivity and risk",
    "privacy act",
    "promotion potential",
    "relocation expenses reimbursed",
    "remote job",
    "represented by a union",
    "required documents",
    "security clearance",
    "salary",
    "supervisory status",
    "telework",
    "the public",
    "this job is open to",
    "travel required",
    "usajobs control number",
    "what to expect next",
    "work schedule",
    "work site options",
}


ATS_NOISY_JOB_DESCRIPTION_PHRASES = [
    "agency contact information",
    "benefits are a valuable part",
    "click the apply online button",
    "equal opportunity employer",
    "fair and transparent",
    "federal hiring process",
    "foreign education",
    "learn more about this agency",
    "learn more about pay scale and grade",
    "only applicants who meet one of the employment authority categories",
    "privacy act",
    "privacy notice",
    "reasonable accommodation",
    "required documents",
    "selective service",
    "terms and conditions",
    "the following documents are required",
    "who may apply",
    "this job is open to",
    "usajobs",
]


def create_ats_resume_scorer() -> Any:
    try:
        from ats_resume_scorer.main import ATSResumeScorer
        from ats_resume_scorer.utils.report_generator import LLMConfig
    except ImportError as exc:
        raise RuntimeError(
            "ATS resume scorer is not installed. Run "
            "`venv/bin/python -m pip install -r requirements.txt`."
        ) from exc

    return ATSResumeScorer(llm_config=LLMConfig(enabled=False))


def normalize_ats_report(raw_report: dict[str, Any]) -> dict[str, Any]:
    job_match = raw_report.get("job_match_analysis", {})
    matched_keywords = sorted(
        set(
            list_string_values(job_match.get("matched_required_skills", []))
            + list_string_values(job_match.get("matched_preferred_skills", []))
        )
    )
    missing_keywords = sorted(
        set(
            list_string_values(job_match.get("missing_required_skills", []))
            + list_string_values(job_match.get("missing_preferred_skills", []))
        )
    )
    return {
        "success": True,
        "score": numeric_value(raw_report.get("overall_score")),
        "grade": string_or_none(raw_report.get("grade")),
        "source": "ats-resume-scorer",
        "scored_at": current_utc_timestamp(),
        "matched_keywords": matched_keywords,
        "missing_keywords": missing_keywords,
        "recommendations": list_string_values(raw_report.get("recommendations", [])),
        "detailed_breakdown": json_safe_value(raw_report.get("detailed_breakdown", {})),
        "raw": json_safe_value(raw_report),
    }


def normalize_ats_failure(error: str) -> dict[str, Any]:
    return {
        "success": False,
        "score": None,
        "grade": None,
        "source": "ats-resume-scorer",
        "scored_at": current_utc_timestamp(),
        "error": error,
    }


def current_utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def numeric_value(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def string_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def list_string_values(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item is not None]


def json_safe_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): json_safe_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe_value(item) for item in value]
    if isinstance(value, tuple):
        return [json_safe_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass
    return str(value)


# Compile the generated TeX in a temporary build folder and keep only the PDF.
def compile_latex(tex_path: Path, output_dir: Path) -> Path | None:
    build_dir = output_dir / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [
                "xelatex",
                "-interaction=nonstopmode",
                "-halt-on-error",
                f"-output-directory={build_dir}",
                str(tex_path),
            ],
            cwd=PROJECT_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None

    compiled_pdf_path = build_dir / f"{tex_path.stem}.pdf"
    pdf_path = output_dir / f"{tex_path.stem}.pdf"
    if result.returncode == 0 and compiled_pdf_path.exists():
        compiled_pdf_path.replace(pdf_path)
        clean_latex_build_dir(build_dir)
        return pdf_path
    clean_latex_build_dir(build_dir)
    return None


def clean_latex_build_dir(build_dir: Path) -> None:
    for path in build_dir.iterdir():
        if path.is_file():
            path.unlink()
    try:
        build_dir.rmdir()
    except OSError:
        pass


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.lower()).strip("-")
    return slug[:80] or "resume-draft"


def main() -> None:
    args = parse_args()
    preferences = load_preferences(args.config)
    tracker_settings = resolve_tracker_settings(args, preferences)
    email_sources = resolve_email_source_settings(preferences, args.skip_email_sources)

    if args.gmail_auth_check:
        check_gmail_auth(email_sources)
        return

    if args.enrich_manual_links:
        tracker = build_tracker_store(tracker_settings)
        enriched_count, skipped_count = enrich_manual_public_links(tracker, preferences)
        print(
            "Manual public-link enrichment complete: "
            f"{enriched_count} enriched, {skipped_count} skipped."
        )
        return

    if args.draft_next_resume:
        tracker = build_tracker_store(tracker_settings)
        draft_next_resume(tracker, preferences)
        return

    if args.draft_pending_resumes:
        tracker = build_tracker_store(tracker_settings)
        draft_pending_resumes(
            tracker,
            preferences,
            args.resume_source or "",
            args.resume_limit,
        )
        return

    if args.check_next_job_context:
        tracker = build_tracker_store(tracker_settings)
        check_next_job_context(tracker, preferences)
        return

    if args.check_resumes:
        check_resumes(preferences)
        return

    if args.compact_existing:
        tracker = build_tracker_store(tracker_settings)
        existing_jobs = tracker.read_jobs(preferences)
        tracker.write_jobs(existing_jobs)
        print(f"Compacted {len(existing_jobs)} jobs in {tracker.label}.")
        return

    settings = resolve_search_settings(args, preferences)
    raw_jobs, source_counts = pull_jobs(settings, args.dry_run)
    email_jobs, email_source_counts, handshake_details = pull_email_source_jobs(
        preferences, email_sources, args.dry_run
    )
    source_counts.update(email_source_counts)

    print_source_summary(source_counts)
    if args.dry_run:
        print("Dry run complete. No jobs were pulled or saved.")
        return

    tracker = build_tracker_store(tracker_settings)
    normalized_jobs = normalize_jobs(raw_jobs, preferences, settings)
    if not email_jobs.empty:
        normalized_jobs = prepare_tracker_frame(
            dedupe_jobs(pd.concat([normalized_jobs, email_jobs], ignore_index=True, sort=False))
        )
    update_job_details_cache(raw_jobs, normalized_jobs, preferences, settings)
    update_handshake_job_details_cache(handshake_details, preferences)
    print_quality_summary(raw_jobs, normalized_jobs, settings)
    added_count, total_count = update_jobs_tracker(
        tracker, normalized_jobs, preferences
    )
    if not args.skip_manual_link_enrichment:
        enriched_count, skipped_count = enrich_manual_public_links(tracker, preferences)
        print(
            "Manual public-link enrichment complete: "
            f"{enriched_count} enriched, {skipped_count} skipped."
        )
    print(f"Added {added_count} new jobs to {tracker.label}.")
    print(f"Tracking {total_count} total jobs.")


if __name__ == "__main__":
    main()
