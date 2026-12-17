"""Tests for email_intake.py — which emails are accepted, and what is written."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from transcription_cog.email_intake import (
    APP_PROPERTY,
    PLAUD_SENDER,
    IntakeConfigError,
    accepted_senders,
    filename_for,
    handle_ses_event,
    is_ses_event,
    refusal,
    transcript_of,
    trash_release_check_transcript,
)

FIXTURE = Path(__file__).parents[2] / "fixtures" / "plaud_autoflow.eml"
ROUTINE_FIXTURE = Path(__file__).parents[2] / "fixtures" / "plaud_routine.eml"
DATED_ROUTINE_FIXTURE = (
    Path(__file__).parents[2] / "fixtures" / "plaud_routine_dated.eml"
)
OWNER = "owner@example.com"

INPUT = "input-folder"
NOT_LESSONS = "not-lessons-folder"
PROCESSED = "processed-folder"
BUCKET = "plaud-intake-bucket"


def _ses(
    message_id: str = "ses-message-1",
    *,
    sender: str = f'"PLAUD.AI" <{PLAUD_SENDER}>',
    spf: str = "PASS",
    dkim: str = "PASS",
) -> dict[str, Any]:
    """The ``ses`` object of one record SES invokes Lambda with."""
    return {
        "mail": {
            "messageId": message_id,
            "source": "bounce@usw2.ases.plaud.ai",
            "commonHeaders": {"from": [sender], "subject": "[Plaud-AutoFlow] x"},
        },
        "receipt": {
            "spfVerdict": {"status": spf},
            "dkimVerdict": {"status": dkim},
            "action": {"type": "Lambda", "invocationType": "Event"},
        },
    }


def _event(*ses: dict[str, Any]) -> dict[str, Any]:
    return {
        "Records": [
            {"eventSource": "aws:ses", "eventVersion": "1.0", "ses": s} for s in ses
        ]
    }


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLAUD_INTAKE_BUCKET", BUCKET)
    monkeypatch.setenv("NOTES_INPUT_FOLDER_ID", INPUT)
    monkeypatch.setenv("NOTES_NOT_LESSONS_FOLDER_ID", NOT_LESSONS)
    monkeypatch.setenv("NOTES_PROCESSED_FOLDER_ID", PROCESSED)


@pytest.fixture(autouse=True)
def reports() -> Iterator[MagicMock]:
    """Every run report the intake sends, caught before it leaves."""
    with patch("mini_app_polis.pipeline_status.post_run_finding") as post:
        yield post


def _s3() -> MagicMock:
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=lambda: FIXTURE.read_bytes())}
    return s3


def _drive(already_in: str | None = None) -> MagicMock:
    g = MagicMock()
    g.drive.find_files_by_app_property.side_effect = lambda folder, **_kw: (
        ["existing-file"] if folder == already_in else []
    )
    g.drive.upload_bytes.return_value = "new-file-id"
    return g


# ── is_ses_event ─────────────────────────────────────────────────────────────


def test_an_ses_invocation_is_recognised() -> None:
    assert is_ses_event(_event(_ses()))


@pytest.mark.parametrize(
    "event",
    [
        {"Records": [{"eventSource": "aws:sqs", "body": "{}"}]},
        {"Records": []},
        {},
        None,
        "not an event",
        {"Records": [{"eventSource": "aws:ses"}, {"eventSource": "aws:sqs"}]},
    ],
)
def test_anything_else_is_not_an_ses_invocation(event: object) -> None:
    assert not is_ses_event(event)


# ── refusal ──────────────────────────────────────────────────────────────────


def test_plauds_mail_that_passes_spf_and_dkim_is_accepted() -> None:
    assert refusal(_ses()) is None


def test_the_sender_is_compared_without_case() -> None:
    assert refusal(_ses(sender="PLAUD <No-Reply@Plaud.AI>")) is None


@pytest.mark.parametrize(
    ("ses", "why"),
    [
        (_ses(sender="someone@example.com"), "not from"),
        (_ses(sender="no-reply@plaud.ai.example.com"), "not from"),
        (_ses(spf="FAIL"), "spfVerdict is FAIL"),
        (_ses(dkim="GRAY"), "dkimVerdict is GRAY"),
        (_ses(message_id=""), "no SES message id"),
    ],
)
def test_other_mail_is_refused_with_the_reason(ses: dict[str, Any], why: str) -> None:
    reason = refusal(ses)
    assert reason is not None
    assert why in reason


def test_a_missing_verdict_is_refused() -> None:
    ses = _ses()
    del ses["receipt"]["dkimVerdict"]
    assert refusal(ses) == "dkimVerdict is missing"


def test_a_second_sender_beside_plaud_is_refused() -> None:
    ses = _ses()
    ses["mail"]["commonHeaders"]["from"].append("someone@example.com")
    assert "not from" in (refusal(ses) or "")


def test_unset_senders_accept_plauds_address_only() -> None:
    assert accepted_senders("") == frozenset({PLAUD_SENDER})


def test_senders_are_read_comma_separated_without_case() -> None:
    assert accepted_senders(" Owner@Example.com , no-reply@plaud.ai,") == frozenset(
        {OWNER, PLAUD_SENDER}
    )


def test_a_named_sender_is_accepted() -> None:
    ses = _ses(sender=OWNER)
    assert refusal(ses, accepted_senders(OWNER)) is None


def test_plaud_is_refused_once_the_senders_leave_it_out() -> None:
    reason = refusal(_ses(), accepted_senders(OWNER))
    assert reason is not None
    assert "not from" in reason


def test_a_named_sender_still_needs_dkim_to_pass() -> None:
    reason = refusal(_ses(sender=OWNER, dkim="FAIL"), accepted_senders(OWNER))
    assert reason == "dkimVerdict is FAIL"


# ── filename_for ─────────────────────────────────────────────────────────────


def test_a_routine_subject_gives_its_full_recording_date() -> None:
    name = filename_for(
        "Transcript — 12-15 Swing Coaching: Connection (2026-12-15)",
        "Wed, 16 Dec 2026 14:55:26 -0600",
    )
    assert name == "2026-12-15 12-15 Swing Coaching: Connection.txt"


def test_a_routine_subject_with_a_plain_dash_is_read_the_same() -> None:
    name = filename_for(
        "Transcript - Lesson (2026-12-15)", "Wed, 16 Dec 2026 14:55:26 -0600"
    )
    assert name == "2026-12-15 Lesson.txt"


def test_an_impossible_routine_date_falls_back_to_the_emails_date() -> None:
    name = filename_for(
        "Transcript — Lesson (2026-13-40)", "Wed, 16 Dec 2026 14:55:26 -0600"
    )
    assert name == "2026-12-16 Lesson.txt"


def test_a_subject_that_opens_with_its_date_gives_that_date() -> None:
    name = filename_for(
        "December 15, 2026 — 12-15 Coaching Session: Connection",
        "Wed, 16 Dec 2026 16:26:55 -0500",
    )
    assert name == "2026-12-15 12-15 Coaching Session: Connection.txt"


def test_a_date_inside_the_subject_is_taken_out_of_the_title() -> None:
    name = filename_for(
        "Lesson notes — 2026-12-15 — part 2", "Wed, 16 Dec 2026 16:26:55 -0500"
    )
    assert name == "2026-12-15 Lesson notes part 2.txt"


@pytest.mark.parametrize(
    "subject",
    ["Dec 15 2026: Lesson", "dec. 15, 2026 - Lesson", "Transcript 2026-12-15 Lesson"],
)
def test_other_ways_of_writing_the_date_are_read(subject: str) -> None:
    assert filename_for(subject, "Wed, 16 Dec 2026 16:26:55 -0500") == (
        "2026-12-15 Lesson.txt"
    )


def test_an_impossible_written_date_falls_back_to_the_emails_date() -> None:
    name = filename_for("February 30, 2026 — Lesson", "Wed, 16 Dec 2026 16:26:55 -0500")
    assert name == "2026-12-16 Lesson.txt"


def test_a_subject_that_is_only_a_date_is_named_for_plaud() -> None:
    name = filename_for("Transcript (2026-12-15)", "Wed, 16 Dec 2026 16:26:55 -0500")
    assert name == "2026-12-15 Plaud recording.txt"


def test_the_name_is_the_full_date_and_plauds_title() -> None:
    name = filename_for(
        "[Plaud-AutoFlow] 12-08 Coaching Lesson: Connection",
        "Tue, 8 Dec 2026 23:13:09 +0000",
    )
    assert name == "2026-12-08 Coaching Lesson: Connection.txt"


def test_a_december_recording_emailed_in_january_is_last_years() -> None:
    name = filename_for(
        "[Plaud-AutoFlow] 12-31 Lesson", "Fri, 1 Jan 2027 06:00:00 +0000"
    )
    assert name == "2026-12-31 Lesson.txt"


def test_a_subject_without_a_day_takes_the_emails_date() -> None:
    name = filename_for("[Plaud-AutoFlow] Lesson", "Tue, 8 Dec 2026 23:13:09 +0000")
    assert name == "2026-12-08 Lesson.txt"


def test_a_subject_in_another_form_is_kept_whole() -> None:
    name = filename_for("Your recording is ready", "Tue, 8 Dec 2026 23:13:09 +0000")
    assert name == "2026-12-08 Your recording is ready.txt"


def test_an_impossible_day_falls_back_to_the_emails_date() -> None:
    name = filename_for(
        "[Plaud-AutoFlow] 02-30 Lesson", "Tue, 3 Mar 2026 10:00:00 +0000"
    )
    assert name == "2026-03-03 Lesson.txt"


def test_a_slash_in_the_title_cannot_make_a_path() -> None:
    name = filename_for(
        "[Plaud-AutoFlow] 12-08 A/B test", "Tue, 8 Dec 2026 23:13:09 +0000"
    )
    assert name == "2026-12-08 A-B test.txt"


def test_an_empty_title_is_named_for_plaud() -> None:
    name = filename_for("[Plaud-AutoFlow] 12-08 ", "Tue, 8 Dec 2026 23:13:09 +0000")
    assert name == "2026-12-08 Plaud recording.txt"


def test_an_unreadable_date_header_still_gives_a_dated_name() -> None:
    name = filename_for("[Plaud-AutoFlow] 12-08 Lesson", "not a date")
    assert name.endswith("-12-08 Lesson.txt")
    assert len(name.split(" ")[0]) == len("2026-12-08")


# ── transcript_of ────────────────────────────────────────────────────────────


def test_the_transcript_attachment_is_read_as_utf8() -> None:
    name, content = transcript_of(FIXTURE.read_bytes())

    assert name == (
        "2026-12-08 Coaching Lesson: West Coast Swing Connection, "
        "Partner Choice, Rhythmic Variation.txt"
    )
    text = content.decode("utf-8")
    # Plaud declares no charset; these only survive a UTF-8 read.
    assert "stand-in transcript — written" in text
    assert "Let’s work" in text
    assert "Café" in text


def test_only_the_transcript_is_taken_not_the_summary() -> None:
    _, content = transcript_of(FIXTURE.read_bytes())
    assert b"Action Items" not in content


def test_a_routines_transcript_is_read_with_its_recording_date() -> None:
    name, content = transcript_of(ROUTINE_FIXTURE.read_bytes())

    assert name == "2026-12-15 12-15 Coaching Lesson: Connection.txt"
    text = content.decode("utf-8")
    assert "[00:00:00] Speaker 1: This is a stand-in transcript — written" in text
    assert "Café" in text
    # The body's note about the attachment is not the transcript.
    assert "Best regards" not in text


def test_a_routines_transcript_with_its_date_first_is_read() -> None:
    name, content = transcript_of(DATED_ROUTINE_FIXTURE.read_bytes())

    assert name == "2026-12-15 12-15 Coaching Session: Connection.txt"
    text = content.decode("utf-8")
    assert "Kaiano Levine  [00:08]\nLet’s work on connection" in text
    assert "Café" in text
    assert "Best regards" not in text


def test_an_email_without_a_transcript_is_an_error() -> None:
    raw = FIXTURE.read_bytes().replace(
        b'filename="transcript.txt"', b'filename="other.txt"'
    )
    with pytest.raises(ValueError, match="transcript.txt"):
        transcript_of(raw)


# ── handle_ses_event ─────────────────────────────────────────────────────────


@pytest.mark.usefixtures("env")
def test_an_accepted_email_is_written_to_the_input_folder_tagged_with_its_id() -> None:
    s3, g = _s3(), _drive()

    [result] = handle_ses_event(_event(_ses("ses-1")), s3=s3, g=g)

    s3.get_object.assert_called_once_with(Bucket=BUCKET, Key="ses-1")
    kwargs = g.drive.upload_bytes.call_args.kwargs
    assert kwargs["parent_id"] == INPUT
    assert kwargs["filename"].startswith("2026-12-08 Coaching Lesson")
    assert kwargs["mime_type"] == "text/plain"
    assert kwargs["app_properties"] == {APP_PROPERTY: "ses-1"}
    assert b"stand-in transcript" in kwargs["content"]
    assert result == {
        "message_id": "ses-1",
        "written": True,
        "file": kwargs["filename"],
        "file_id": "new-file-id",
    }


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize("folder", [INPUT, NOT_LESSONS, PROCESSED])
def test_an_email_already_written_is_not_written_again(folder: str) -> None:
    s3, g = _s3(), _drive(already_in=folder)

    [result] = handle_ses_event(_event(_ses("ses-1")), s3=s3, g=g)

    assert result == {
        "message_id": "ses-1",
        "written": False,
        "reason": "already_written",
    }
    g.drive.upload_bytes.assert_not_called()
    s3.get_object.assert_not_called()


def test_a_routine_email_from_a_named_sender_is_written(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLAUD_INTAKE_SENDERS", OWNER)
    s3, g = _s3(), _drive()
    s3.get_object.return_value = {
        "Body": MagicMock(read=lambda: ROUTINE_FIXTURE.read_bytes())
    }

    [result] = handle_ses_event(_event(_ses("ses-2", sender=OWNER)), s3=s3, g=g)

    assert result["written"] is True
    assert result["file"] == "2026-12-15 12-15 Coaching Lesson: Connection.txt"


@pytest.mark.usefixtures("env")
def test_a_refused_email_is_dropped_without_reading_it() -> None:
    s3, g = _s3(), _drive()

    [result] = handle_ses_event(
        _event(_ses("ses-1", sender="someone@example.com")), s3=s3, g=g
    )

    assert result["written"] is False
    assert "not from" in result["reason"]
    s3.get_object.assert_not_called()
    g.drive.upload_bytes.assert_not_called()


@pytest.mark.usefixtures("env")
def test_a_failed_drive_write_raises_so_the_invocation_is_retried() -> None:
    s3, g = _s3(), _drive()
    g.drive.upload_bytes.side_effect = RuntimeError("drive is down")

    with pytest.raises(RuntimeError, match="drive is down"):
        handle_ses_event(_event(_ses()), s3=s3, g=g)


def test_the_bucket_is_required(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PLAUD_INTAKE_BUCKET")
    with pytest.raises(IntakeConfigError, match="PLAUD_INTAKE_BUCKET"):
        handle_ses_event(_event(_ses()), s3=_s3(), g=_drive())


def test_the_input_folder_is_required(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOTES_INPUT_FOLDER_ID")
    with pytest.raises(IntakeConfigError, match="NOTES_INPUT_FOLDER_ID"):
        handle_ses_event(_event(_ses()), s3=_s3(), g=_drive())


def test_without_the_other_folders_only_the_input_folder_is_checked(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOTES_NOT_LESSONS_FOLDER_ID")
    monkeypatch.delenv("NOTES_PROCESSED_FOLDER_ID")
    g = _drive()

    handle_ses_event(_event(_ses()), s3=_s3(), g=g)

    checked = [c.args[0] for c in g.drive.find_files_by_app_property.call_args_list]
    assert checked == [INPUT]


# ── run reports ──────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("env")
def test_a_written_email_is_reported_with_its_file(reports: MagicMock) -> None:
    [result] = handle_ses_event(_event(_ses("ses-1")), s3=_s3(), g=_drive())

    reports.assert_called_once()
    assert reports.call_args.args[:2] == ("email-intake", "SUCCESS")
    assert reports.call_args.kwargs["run_id"] == "ses-1"
    assert reports.call_args.kwargs["notable"] is True
    assert result["file"] in reports.call_args.kwargs["text"]


@pytest.mark.usefixtures("env")
def test_a_refused_email_is_reported_with_the_reason(reports: MagicMock) -> None:
    handle_ses_event(
        _event(_ses("ses-1", sender="someone@example.com")), s3=_s3(), g=_drive()
    )

    reports.assert_called_once()
    assert reports.call_args.kwargs["notable"] is True
    assert "someone@example.com" in reports.call_args.kwargs["text"]


@pytest.mark.usefixtures("env")
def test_a_second_delivery_is_reported_quietly(reports: MagicMock) -> None:
    handle_ses_event(_event(_ses("ses-1")), s3=_s3(), g=_drive(already_in=INPUT))

    reports.assert_called_once()
    assert reports.call_args.kwargs["notable"] is False


@pytest.mark.usefixtures("env")
def test_a_failed_write_is_reported_before_it_raises(reports: MagicMock) -> None:
    g = _drive()
    g.drive.upload_bytes.side_effect = RuntimeError("drive is down")

    with pytest.raises(RuntimeError):
        handle_ses_event(_event(_ses("ses-1")), s3=_s3(), g=g)

    reports.assert_called_once()
    assert reports.call_args.args[1] == "WARN"
    assert "drive is down" in reports.call_args.kwargs["text"]


# ── trash_release_check_transcript ───────────────────────────────────────────


def _found(files: dict[str, list[str]]) -> MagicMock:
    g = MagicMock()
    g.drive.find_files_by_app_property.side_effect = lambda folder, **_kw: files.get(
        folder, []
    )
    return g


def test_a_release_check_transcript_is_trashed_wherever_it_is(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    g = _found({INPUT: ["file-a"], NOT_LESSONS: ["file-b"]})

    trashed = trash_release_check_transcript("release-check-1", g=g)

    assert trashed == ["file-a", "file-b"]
    assert [c.args[0] for c in g.drive.trash_file.call_args_list] == [
        "file-a",
        "file-b",
    ]
    for call in g.drive.find_files_by_app_property.call_args_list:
        assert call.kwargs == {"key": APP_PROPERTY, "value": "release-check-1"}


def test_nothing_is_trashed_in_production(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    g = _found({INPUT: ["file-a"]})

    with pytest.raises(IntakeConfigError, match="only in development"):
        trash_release_check_transcript("release-check-1", g=g)
    g.drive.trash_file.assert_not_called()


def test_only_a_release_checks_own_message_is_trashed(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    g = _found({INPUT: ["real-transcript"]})

    with pytest.raises(IntakeConfigError, match="not a release check"):
        trash_release_check_transcript("0100018f-real-ses-id", g=g)
    g.drive.trash_file.assert_not_called()
