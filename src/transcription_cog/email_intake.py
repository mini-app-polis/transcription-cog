"""Plaud transcripts by email: SES → S3 → this → the Drive input folder.

Plaud emails each finished recording's transcript: a Plaud Routine sends it
through the owner's own mailbox, and the older AutoFlow sent it from Plaud's
address. SES receives
that email on the address mini-app-polis/infra declares, stores the whole
message in an S3 bucket under its SES message id, and then invokes this
function with the message's metadata (an ``aws:ses`` event, not a queue
record: :func:`transcription_cog.worker.lambda_handler` tells them apart).

This writes the transcript into the WCS input folder, named
``YYYY-MM-DD <Plaud's title>.txt``, and does nothing else. That name never
matches the lesson convention, so the WCS flow sets the file aside in the
not-a-lesson folder; the owner renames a lesson there and moves it back,
and it is processed then. Nothing here decides what is a lesson.

**What is accepted.** Only mail from one of the senders named in
PLAUD_INTAKE_SENDERS (Plaud's own address when unset) that SES found to pass
SPF and DKIM, so a From address cannot simply be claimed. Anything else is
dropped: it is not a failure to retry, and nobody asked for it.

**Reported like a flow run.** Each email gets an ``email-intake`` run
report under its SES message id: the file written, the reason an email was
refused, or the failure that makes SES retry. A second delivery of an email
already written is reported quietly.

**Delivered at most once into Drive.** SES invokes asynchronously, and
Lambda retries a failed asynchronous invocation, so the same email can
arrive here more than once. Each file is tagged with the SES message id as
a Drive app property, and a message id already in the input, not-a-lesson
or processed folder is not written again — whatever the file has since
been renamed to.

**Failures raise.** A failure to read the email or write to Drive raises,
so Lambda retries the invocation; Sentry records it as it does every
exception this cog raises.
"""

from __future__ import annotations

import datetime as dt
import email
import importlib
import re
from collections.abc import Iterable
from email import policy
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from mini_app_polis import logger as log
from mini_app_polis.environment import is_production
from mini_app_polis.google import GoogleAPI

from ._pipeline_eval import run_report
from .config import WcsSettings

LOG = log.get_logger()

#: The sender accepted when PLAUD_INTAKE_SENDERS is unset: the address
#: Plaud's own mail comes from.
PLAUD_SENDER = "no-reply@plaud.ai"

#: The attachment that holds the transcript. Plaud also attaches
#: summary.txt, and the body carries an HTML summary and an image; none of
#: those are written.
TRANSCRIPT_ATTACHMENT = "transcript.txt"

#: The Drive app property each written file carries: the SES message id.
APP_PROPERTY = "plaud_email_id"

#: AutoFlow's subject: "[Plaud-AutoFlow] MM-DD <title>". No year.
_SUBJECT = re.compile(r"^\s*\[Plaud-AutoFlow\]\s*(?:(\d{2})-(\d{2})\s+)?(.*?)\s*$")

_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)  # fmt: skip

#: A full date anywhere in a subject: ``2026-12-15`` or ``December 15, 2026``
#: (or ``Dec 15 2026``), with any brackets around it. A Routine's email is
#: written by Plaud's agent, so where the date sits in the subject varies.
_FULL_DATE = re.compile(
    r"\(?\s*(?:"
    r"\b(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})\b"
    r"|\b(?P<month>(?:"
    + "|".join(m[:3] + "(?:" + m[3:] + ")?" for m in _MONTHS)
    + r"))"
    r"\.?\s+(?P<day>\d{1,2}),?\s+(?P<year>\d{4})\b"
    r")\s*\)?",
    re.IGNORECASE,
)

#: The label a Routine may put before the title, as in "Transcript — <title>".
_ROUTINE_LABEL = re.compile(r"^Transcript\b", re.IGNORECASE)

#: What separates a date or label from the title around it.
_SEPARATORS = " \t—–-:|,"

TEXT_MIME = "text/plain"


class IntakeConfigError(RuntimeError):
    """A setting the email intake needs is unset."""


def is_ses_event(event: Any) -> bool:
    """Whether ``event`` is SES invoking this function, not a queue batch."""
    if not isinstance(event, dict):
        return False
    records = event.get("Records")
    if not isinstance(records, list) or not records:
        return False
    return all(
        isinstance(r, dict) and r.get("eventSource") == "aws:ses" for r in records
    )


def handle_ses_event(
    event: dict[str, Any],
    *,
    s3: Any = None,
    g: GoogleAPI | None = None,
) -> list[dict[str, Any]]:
    """Write each accepted email's transcript to the input folder.

    ``s3`` and ``g`` default to the real clients; tests pass fakes. Returns
    one result per record. Raises when a transcript could not be read or
    written, so the invocation is retried.
    """
    settings = WcsSettings()
    bucket = settings.plaud_intake_bucket
    input_folder = settings.notes_input_folder_id
    if not bucket:
        raise IntakeConfigError(
            "Missing required environment variable: PLAUD_INTAKE_BUCKET"
        )
    if not input_folder:
        raise IntakeConfigError(
            "Missing required environment variable: NOTES_INPUT_FOLDER_ID"
        )
    # Every folder a file this wrote can be in by now.
    folders = [
        f
        for f in (
            input_folder,
            settings.notes_not_lessons_folder_id,
            settings.notes_processed_folder_id,
        )
        if f
    ]

    senders = accepted_senders(settings.plaud_intake_senders)

    results: list[dict[str, Any]] = []
    for record in event.get("Records", []):
        ses = record.get("ses") or {}
        message_id = str((ses.get("mail") or {}).get("messageId") or "")
        # One run report per email, sent however it ends: a failure is
        # reported on its way out and still raises, so SES's invocation is
        # retried.
        with run_report(
            "email-intake", notable=True, run_id=message_id or None
        ) as report:
            refused = refusal(ses, senders)
            if refused:
                LOG.warning(
                    log.with_log_prefix(
                        log.LOG_WARNING,
                        f"email intake: dropped message {message_id or '?'}: {refused}",
                    )
                )
                report.notice("email_refused", refused)
                results.append(
                    {"message_id": message_id, "written": False, "reason": refused}
                )
                continue

            if s3 is None:
                s3 = importlib.import_module("boto3").client("s3")
            if g is None:
                g = GoogleAPI.from_env()
            result = _intake_one(
                message_id,
                s3=s3,
                g=g,
                bucket=bucket,
                input_folder=input_folder,
                folders=folders,
            )
            if result["written"]:
                report.ok()
                report.created("transcript file", result["file"])
            else:
                report.note("already_written", message_id)
                report.send(notable=False)
            results.append(result)
    return results


#: The key of the event that asks the development function to trash what the
#: release check wrote, and the prefix every such message id carries.
RELEASE_CHECK_CLEANUP = "trash_release_check_transcript"
RELEASE_CHECK_PREFIX = "release-check-"


def is_release_check_cleanup(event: Any) -> bool:
    """Whether ``event`` asks to trash a release check's transcript."""
    return isinstance(event, dict) and RELEASE_CHECK_CLEANUP in event


def trash_release_check_transcript(
    message_id: str, *, g: GoogleAPI | None = None
) -> list[str]:
    """Trash every file the release check's email ``message_id`` wrote.

    The pipeline's release check writes one transcript through the intake in
    development and asks for it to be trashed once it has checked it. Only in
    development, and only for a release check's own message id, so nothing
    else can be removed this way. Returns the trashed file ids.
    """
    if is_production():
        raise IntakeConfigError(
            "A release check's transcript is trashed only in development."
        )
    if not message_id.startswith(RELEASE_CHECK_PREFIX):
        raise IntakeConfigError(
            f"{message_id!r} is not a release check's message id ({RELEASE_CHECK_PREFIX}…)."
        )
    settings = WcsSettings()
    folders = [
        f
        for f in (
            settings.notes_input_folder_id,
            settings.notes_not_lessons_folder_id,
            settings.notes_processed_folder_id,
        )
        if f
    ]
    if g is None:
        g = GoogleAPI.from_env()
    trashed: list[str] = []
    for folder in dict.fromkeys(folders):
        for file_id in g.drive.find_files_by_app_property(
            folder, key=APP_PROPERTY, value=message_id
        ):
            if file_id not in trashed:
                g.drive.trash_file(file_id)
                trashed.append(file_id)
    return trashed


def accepted_senders(setting: str) -> frozenset[str]:
    """The sender addresses PLAUD_INTAKE_SENDERS names, comma-separated.

    Unset or empty: Plaud's own address only.
    """
    named = {s.strip().lower() for s in setting.split(",") if s.strip()}
    return frozenset(named or {PLAUD_SENDER})


def refusal(
    ses: dict[str, Any], senders: frozenset[str] = frozenset({PLAUD_SENDER})
) -> str | None:
    """Why an email is not accepted, or None when it is."""
    mail = ses.get("mail") or {}
    receipt = ses.get("receipt") or {}
    if not mail.get("messageId"):
        return "no SES message id"
    from_headers = (mail.get("commonHeaders") or {}).get("from") or []
    addresses = {parseaddr(str(s))[1].lower() for s in from_headers}
    if len(addresses) != 1 or not addresses <= senders:
        return f"not from an accepted sender: {sorted(addresses)}"
    for verdict in ("spfVerdict", "dkimVerdict"):
        status = str((receipt.get(verdict) or {}).get("status") or "")
        if status != "PASS":
            return f"{verdict} is {status or 'missing'}"
    return None


def _intake_one(
    message_id: str,
    *,
    s3: Any,
    g: GoogleAPI,
    bucket: str,
    input_folder: str,
    folders: Iterable[str],
) -> dict[str, Any]:
    """Write one stored email's transcript, unless an earlier delivery did."""
    for folder in folders:
        if g.drive.find_files_by_app_property(
            folder, key=APP_PROPERTY, value=message_id
        ):
            LOG.info(
                log.with_log_prefix(
                    log.LOG_SUCCESS,
                    f"email intake: message {message_id} already written; nothing to do",
                )
            )
            return {
                "message_id": message_id,
                "written": False,
                "reason": "already_written",
            }

    raw = s3.get_object(Bucket=bucket, Key=message_id)["Body"].read()
    filename, content = transcript_of(raw)
    file_id = g.drive.upload_bytes(
        parent_id=input_folder,
        filename=filename,
        content=content,
        mime_type=TEXT_MIME,
        app_properties={APP_PROPERTY: message_id},
    )
    LOG.info(
        log.with_log_prefix(
            log.LOG_SUCCESS,
            f"email intake: wrote {filename!r} (file_id={file_id}) from message {message_id}",
        )
    )
    return {
        "message_id": message_id,
        "written": True,
        "file": filename,
        "file_id": file_id,
    }


def transcript_of(raw: bytes) -> tuple[str, bytes]:
    """The file name and UTF-8 text of an AutoFlow email's transcript.

    Raises ValueError when the email carries no transcript attachment.
    """
    message = email.message_from_bytes(raw, policy=policy.default)
    for part in message.walk():
        if part.is_multipart():
            continue
        if (part.get_filename() or "").lower() != TRANSCRIPT_ATTACHMENT:
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        # Plaud declares no charset on its text attachments, and they are
        # UTF-8: read them so, whatever a default would assume.
        text = payload.decode("utf-8", errors="replace")
        name = filename_for(str(message.get("Subject") or ""), message.get("Date"))
        return name, text.encode("utf-8")
    raise ValueError(f"the email has no {TRANSCRIPT_ATTACHMENT} attachment")


def filename_for(subject: str, date_header: str | None) -> str:
    """``YYYY-MM-DD <title>.txt`` from the subject and the Date header.

    AutoFlow's subject carries the month and day but no year; the year is
    the email's, or the one before when the email was sent in January about
    a December recording. Any other subject is dated by the first full date
    in it, which is taken out of the title, or else by the email.
    """
    sent = _sent_date(date_header)
    match = _SUBJECT.match(subject)
    if match is None:
        recorded, title = _dated_title(subject)
        return _name(recorded or sent, title)
    mm, dd, title = match.groups()
    if mm and dd:
        month, day = int(mm), int(dd)
    else:
        month, day = sent.month, sent.day
    year = sent.year - 1 if month > sent.month else sent.year
    try:
        recorded = dt.date(year, month, day)
    except ValueError:
        recorded = sent
    return _name(recorded, title)


def _dated_title(subject: str) -> tuple[dt.date | None, str]:
    """The first full date in a subject, and the subject without it.

    The date is None when the subject has none, or names one that does not
    exist. A leading "Transcript" label is dropped from the title.
    """
    found = _FULL_DATE.search(subject)
    if found is None:
        title = subject
        recorded = None
    else:
        before = subject[: found.start()].strip(_SEPARATORS)
        after = subject[found.end() :].strip(_SEPARATORS)
        title = " ".join(part for part in (before, after) if part)
        recorded = _date_of(found)
    title = _ROUTINE_LABEL.sub("", title.strip()).strip(_SEPARATORS)
    return recorded, title


def _date_of(found: re.Match[str]) -> dt.date | None:
    """The date a ``_FULL_DATE`` match names, or None when it does not exist."""
    try:
        if found["y"]:
            return dt.date(int(found["y"]), int(found["m"]), int(found["d"]))
        month = [m[:3] for m in _MONTHS].index(found["month"][:3].lower()) + 1
        return dt.date(int(found["year"]), month, int(found["day"]))
    except ValueError:
        return None


def _name(recorded: dt.date, title: str | None) -> str:
    """The file name for a recording's date and title."""
    title = (title or "").replace("/", "-").strip() or "Plaud recording"
    return f"{recorded.isoformat()} {title}.txt"


def _sent_date(date_header: str | None) -> dt.date:
    """The email's date, or today's (UTC) when the header is missing or unreadable."""
    if date_header:
        try:
            return parsedate_to_datetime(str(date_header)).date()
        except (TypeError, ValueError):
            pass
    return dt.datetime.now(dt.UTC).date()
