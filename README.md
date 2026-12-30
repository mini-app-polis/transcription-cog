# transcription-cog

[![CI](https://github.com/mini-app-polis/transcription-cog/actions/workflows/ci.yml/badge.svg)](https://github.com/mini-app-polis/transcription-cog/actions/workflows/ci.yml)
[![Version](https://img.shields.io/github/v/tag/mini-app-polis/transcription-cog?label=version)](https://github.com/mini-app-polis/transcription-cog/releases)

Pipeline cog that hosts two related pipelines in **one Lambda function**
behind its own FIFO SQS queue, both declared in `mini-app-polis/infra`.
One message is one file:

| Mode (`mode=…`)         | What it does                                                       | Source folder | Sink                                  |
| ----------------------- | ------------------------------------------------------------------ | ------------- | ------------------------------------- |
| `wcs-transcripts`       | WCS lesson transcripts → structured notes (LLM) → Postgres        | `NOTES_INPUT_FOLDER_ID`            | `api-kaianolevine-com` (`/v1/wcs/transcripts`, `/v1/wcs/sources`) |
| `voicenotes`            | Voice notes → Whisper transcription → Claude extraction → task request | `GOOGLE_DRIVE_VOICE_INBOX_FOLDER_ID` | `api-kaianolevine-com` (`/v1/tasks`) |
| `voicenotes-cleanup`    | Manual operator sweep: trash archived audio older than retention  | `GOOGLE_DRIVE_VOICE_INBOX_FOLDER_ID/processed/` | (trashes in Drive)                  |
| `wcs-note`              | A note written on the site → structured notes (LLM) → Postgres    | (none: the message carries the text) | `api-kaianolevine-com` (`/v1/wcs/transcripts`, `/v1/wcs/sources`) |

`watcher-cog` asks `api-kaianolevine-com` for one run per changed file —
`POST /v1/transcription/runs` with `{"mode", "drive_file_id"}` — and the
API enqueues it. A `wcs-note` message is enqueued by the API itself when a
note is written on the site (`POST /v1/wcs/wiki/admin/notes`): it carries the
note's text and names no file, and takes the same path as an authored note
from Drive.

The same function also takes one call that is not a queue message: SES
invoking it with an emailed Plaud transcript (`email_intake.py`), which it
writes into `NOTES_INPUT_FOLDER_ID` under Plaud's title. A name that is not
a lesson's is set aside, unprocessed, in `NOTES_NOT_LESSONS_FOLDER_ID`; see
[docs/PIPELINE.md](docs/PIPELINE.md#emailed-plaud-transcripts). The `voicenotes` mode runs the retention sweep after every
note, so `voicenotes-cleanup` (which names no file) is for an operator's
manual sweep only. One file per job rather than a folder sweep, because a
sweep outlives Lambda's 900-second ceiling; see
[ADR-0007](docs/decisions/ADR-0007-lambda-behind-sqs.md).

**WCS pipeline** — `wcs.kaianolevine.com` reads notes via `/v1/wcs/notes`.  
**Voicenotes pipeline** — the extracted note is handed to task-manager-cog through `POST /v1/tasks`, which puts it on the board ([ADR-0008](docs/decisions/ADR-0008-hand-tasks-to-the-task-manager.md)); original audio is archived to `voice-inbox/processed/YYYY-MM-DD/` (one folder per processing day; legacy `YYYY-MM/` monthly folders from before the daily-bucket change remain in place and are still drained by the cleanup flow).

See [docs/PIPELINE.md](docs/PIPELINE.md) for the full ecosystem flow diagram.

> The `voicenotes` and `voicenotes-cleanup` modes share one deployment with
> the WCS pipeline — one Lambda function behind its SQS queue
> ([ADR-0004](docs/decisions/ADR-0004-voicenotes-merge.md),
> [ADR-0007](docs/decisions/ADR-0007-lambda-behind-sqs.md)). Sub-package code
> lives under `src/transcription_cog/voicenotes/`.

---

## Running locally

### Prerequisites

- Python 3.14+
- [uv](https://docs.astral.sh/uv/) installed
- Access to Doppler's `dev` config (the names are listed in `.env.example`)
- Google service account credentials with Drive access
- Anthropic or OpenAI API key

### Setup

Secrets come from this repo's own Doppler `dev` config through the
[Doppler CLI](https://docs.doppler.com/docs/install-cli) — nothing reads a
`.env` file, and local runs never use `prd` — the one exception is the paid
hidden-instruction check below, which reads a single key from it.

```bash
brew install gnupg dopplerhq/cli/doppler   # once per machine
doppler login                              # once per machine

git clone git@github.com:mini-app-polis/transcription-cog.git
cd transcription-cog
doppler setup                              # reads doppler.yaml: mini-app-polis-ecosystem / dev
uv sync --all-extras
uv run pre-commit install
uv run pre-commit run --all-files
uv run check-doppler-keys                  # every required .env.example name is in dev
```

Anything that needs secrets runs under `doppler run -- …`; the tests do not.

### Run tests

```bash
uv run pytest
```

### Lint and format

```bash
uv run ruff check src tests
uv run ruff format src tests
```

### Run one file locally (development)

The flows are plain functions:

```bash
doppler run -- uv run python -c "from transcription_cog.flow import process_transcript; print(process_transcript('<drive file id>'))"
doppler run -- uv run python -c "from transcription_cog.voicenotes.flows.ingest import voicenotes_ingest; print(voicenotes_ingest('<drive file id>'))"
```

Run reports are posted only in production, so a local run logs its report
rather than sending it.

### Check that a hidden instruction is not followed

`scripts/check_hidden_instruction.py` sends one invented lesson, with an
instruction to the model hidden in it, through the real prompt and model. It
passes when the teaching is extracted and the instruction is not followed. It
stores nothing. `--run` makes one paid model call; `--dry-run` makes none and
prints the estimated cost. No test or CI job makes the paid call. The model key is
only in the vault's `prd` config, so the paid run reads that one value.

```bash
uv run python scripts/check_hidden_instruction.py --dry-run
ANTHROPIC_API_KEY="$(doppler secrets get ANTHROPIC_API_KEY --plain -p mini-app-polis-secrets -c prd)" \
  uv run python scripts/check_hidden_instruction.py --run
```

---

## Environment variables

Every variable this cog reads is listed, with its default and whether it is
required, in [`.env.example`](.env.example).
[docs/CONFIGURATION.md](docs/CONFIGURATION.md) covers how the deployed
worker loads them and when a change takes effect.

---

## Deployment

A Lambda function behind an SQS queue, both declared in [`mini-app-polis/infra`](https://github.com/mini-app-polis/infra).
CI is the canonical pipeline from `mini-app-polis/.github`
(`.github/workflows/ci.yml`): every commit is tested and built into one
Lambda zip, and on `main` that zip is released, deployed to the function in
the `production` environment and verified; on `dev` a commit is tested and
built, and deploy and verify skip development, which has no function.
Terraform owns the function's configuration. Secrets are
synced from Doppler to SSM Parameter Store and loaded by the worker at cold
start (`mini_app_polis.ssm_secrets`); which ones, by name, is declared in
`mini-app-polis/infra`.

### Prerequisites

1. **api-kaianolevine-com** — `POST /v1/transcription/runs` and migration
   033 (the `transcription-trigger` role).
2. **watcher-cog** — the `wcs-notes` and `voice-notes` watchers post once
   per changed file, with `mode=wcs-transcripts` and `mode=voicenotes`.
3. **mini-app-polis/infra** applied, and the GitHub repository variables
   `AWS_DEPLOY_ROLE_ARN`, `AWS_REGION`, `AWS_FUNCTION_NAME` set from
   `terraform output cogs` there.

### Observability

1. **Liveness** — the `transcription-dlq-not-empty` alarm, with an email
   action (confirm the SNS subscription). There is no process to be alive
   between jobs; a job that fails every retry is what must reach a person.
2. **Logs** — the shared structured logger, in CloudWatch.
3. **Exceptions** — Sentry, from `SENTRY_DSN_COGS`. Voicenotes errors flow
   through the same DSN.
4. **Run history** — every run reports to Discord under its queue message
   id, including a run that failed.

---

## Versioning

Versioning is managed by [semantic-release](https://semantic-release.gitbook.io/).
**Do not manually edit `pyproject.toml` version or `CHANGELOG.md`.**

Commit message format:
- `feat: description` — minor bump
- `fix: description` — patch bump
- `feat: description` + `BREAKING CHANGE: explanation` footer — major bump

---

## Project structure

```
src/transcription_cog/
  __init__.py       package init
  config.py         pydantic-settings WcsSettings and typed Config (WCS pipeline)
  schema.py         LLM JSON schema for structured notes output
  prompt.py         LLM system + user message builder
  source_text.py    marks transcript text as data in both prompts
  drive.py          Google Drive read, archive and set-aside helpers (WCS pipeline)
  email_intake.py   emailed Plaud transcripts: SES → S3 → the input folder
  flow.py           process_transcript — one WCS transcript file
  worker.py         Lambda entrypoint: one queue message, one run (or an SES email)
  voicenotes/       voice sticky-note sub-pipeline (merged from voicenotes-cog)
    _shared.py
    config.py       pydantic-settings Settings (voicenotes-specific env)
    clients/        whisper, claude, drive
    flows/          ingest (one note), cleanup (retention sweep)
    models/         ExtractedTask
    prompts/        extract.md (Claude extraction prompt)
    tasks/          download, transcribe, extract, request_task, archive, emit_evaluation

scripts/
  check_hidden_instruction.py  opt-in paid check of the lesson prompt

tests/
  conftest.py                env bootstrap
  fixtures/                  plaud_autoflow.eml, a stand-in AutoFlow email
  voicenotes_fixtures.py     shared voicenotes fixtures
  unit/
    transcription_cog/       WCS pipeline tests
    voicenotes/              voicenotes sub-pipeline tests
  integration/
    transcription_cog/
    voicenotes/

docs/
  PIPELINE.md       ecosystem flow diagram and storage schema
  CONFIGURATION.md  how configuration reaches the worker

```
