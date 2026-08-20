# JobPilot

JobPilot is a local command-line assistant for job search and resume drafting. It pulls job listings, filters for fit, tracks applications in CSV or Google Sheets, caches job descriptions locally, drafts tailored LaTeX resumes with the OpenAI API, and scores generated resumes with a deterministic ATS scorer.

It does not submit applications automatically. You stay in control of every application.

## Features

- Pull jobs from configured sources with `python-jobspy`.
- Score jobs by title, keywords, recency, flexibility, seniority, location, and experience requirements.
- Track applications in `data/jobs.csv` by default, with optional Google Sheets tracking.
- Add public job links manually and enrich them from structured `JobPosting` metadata.
- Optionally import Handshake job recommendations from Gmail.
- Draft one resume or all pending resumes from a master resume.
- Save selection JSON, drafting JSON, resume JSON, LaTeX, PDF, ATS input text, and ATS report JSON.
- Run a daily orchestration script that pulls jobs, drafts pending resumes, logs progress, sends an optional email summary, and syncs changed CSV data to git.

## Setup

Create and activate a virtual environment:

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

For resume drafting, set your OpenAI API key:

```bash
export OPENAI_API_KEY="your_openai_api_key_here"
```

You can also store environment variables in a local `.env` file. `.env` is ignored by git.

Resume PDF generation requires XeLaTeX. On macOS, install MacTeX or BasicTeX. On Linux, install a TeX Live package that includes `xelatex`.

ATS scoring uses `ats-resume-scorer` locally and does not make an additional LLM call. For better parsing quality, you can optionally run:

```bash
python -m spacy download en_core_web_sm
```

## Configure

Edit `config/preferences.toml`:

- Replace placeholder contact details in `[resume.header]`.
- Set your preferred field, location, search terms, job types, and fit keywords.
- Replace `resumes/source/Master_Resume.example.md` with your private master resume path.
- Optionally set `current_resume_path` to a PDF or text resume used as a style reference.
- Keep `tracking.backend = "csv"` for local-only use, or configure Google Sheets.
- Keep email sources disabled unless you add your own Gmail OAuth files and source settings.

Private resume files under `resumes/source/` are ignored by git by default, except the checked-in example.

## Environment Variables

Required for resume drafting:

- `OPENAI_API_KEY`

Optional for daily email summaries:

- `RESEND_API_KEY`
- `JOBPILOT_EMAIL_TO`
- `JOBPILOT_EMAIL_FROM`

The daily script also accepts `RESEND_TO` and `RESEND_FROM` as fallbacks.

## Usage

Preview planned searches without calling job boards:

```bash
python src/main.py --dry-run
```

Pull jobs and update the configured tracker:

```bash
python src/main.py
```

Run a targeted search:

```bash
python src/main.py --search-term "data analyst intern" --site indeed --results-wanted 10
```

Check resume inputs:

```bash
python src/main.py --check-resumes
```

Draft the next pending resume:

```bash
python src/main.py --draft-next-resume
```

Draft all pending resumes:

```bash
python src/main.py --draft-pending-resumes
```

Limit pending drafts:

```bash
python src/main.py --draft-pending-resumes --resume-limit 3
```

## Tracking

`data/jobs.csv` is the default tracker. It stores:

- `job_title`
- `company`
- `location`
- `salary`
- `job_type`
- `job_link`
- `applied`
- `resume_drafted`
- `resume_reviewed`
- `follow_up`
- `rejected`
- `application_status`
- `resume_status`

Common statuses:

- `application_status`: `found`, `ready_to_apply`, `applied`, `rejected`, `interview`
- `resume_status`: `not_started`, `drafted`, `reviewed`, `parse_failed`

The yes/no columns sync into the status columns. For example, `applied=yes` marks the application as `applied`, and `resume_reviewed=yes` marks the resume as `reviewed`.

## Google Sheets

CSV is enabled by default. To use Google Sheets:

1. Enable the Google Sheets API in a Google Cloud project.
2. Create a service account and download its JSON key.
3. Save the key outside git, for example `config/google-service-account.json`.
4. Share your spreadsheet with the service-account email as Editor.
5. Fill in `[tracking.google_sheets]` in `config/preferences.toml`.

Run once with Google Sheets:

```bash
python src/main.py --tracker-backend google_sheets
```

Or set this in config:

```toml
[tracking]
backend = "google_sheets"
```

If Google Sheets is unavailable, JobPilot retries and then falls back to `data/jobs.csv`.

## Manual Public Links

You can add a sparse row to the tracker with only `job_link` filled in. JobPilot can fetch public pages that expose structured `JobPosting` JSON-LD, fill missing tracker fields, cache the description, and make the job available for resume drafting.

Enrich manual links without pulling job boards:

```bash
python src/main.py --enrich-manual-links
```

Skip manual-link enrichment during a normal pull:

```bash
python src/main.py --skip-manual-link-enrichment
```

Links that are private, blocked, missing structured data, or missing a description are marked with `resume_status=parse_failed`.

## Gmail And Handshake

Email-backed intake is optional and disabled by default. To use it:

1. Configure a Gmail OAuth client JSON path in `config/preferences.toml`.
2. Set `enabled = true` under `[email_sources.handshake]`.
3. Adjust the Gmail query and public URL template for your institution or source.
4. Run an interactive auth check once:

```bash
python src/main.py --gmail-auth-check
```

Normal runs include enabled email sources unless you pass:

```bash
python src/main.py --skip-email-sources
```

## Daily Automation

Run the daily orchestrator:

```bash
python scripts/orchestrate_daily.py
```

It pulls jobs, drafts pending resumes, writes a log under `logs/`, optionally sends a Resend email summary, and commits/pushes changed `data/jobs.csv`.

## Generated Files

Generated resumes are written under:

```text
resumes/generated/<company-title-slug>/
```

Each generated resume can include:

- `<slug>.selection.json`
- `<slug>.drafting.json`
- `<slug>.json`
- `<slug>.tex`
- `<slug>.pdf`
- `<slug>.ats-input.txt`
- `<slug>.ats.json`

Generated resumes are ignored by git.

## Privacy

The public repo intentionally ignores:

- `.env`
- `config/google-service-account*.json`
- `config/client_secret*.json`
- `config/gmail-oauth-client*.json`
- `config/gmail-token*.json`
- `data/job_details.json`
- `resumes/generated/`
- private resume files in `resumes/source/`
- `logs/`
- Python caches and virtualenvs

Review `config/preferences.toml` and anything in `resumes/source/` before publishing your own fork.

## License

MIT
