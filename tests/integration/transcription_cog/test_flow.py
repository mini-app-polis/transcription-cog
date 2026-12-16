"""Tests for flow.py — one transcript file, end to end.

The flow processes the one file a queue message names. The folder is
still listed, because "is this file still in the input folder" is how a
second job for a file already archived knows to do nothing.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from transcription_cog.flow import note_filename, process_note, process_transcript

_ENV_VARS = {
    "NOTES_INPUT_FOLDER_ID": "input-folder",
    "NOTES_PROCESSED_FOLDER_ID": "processed-folder",
    "KAIANO_API_BASE_URL": "http://localhost:8000",
    "LLM_PROVIDER": "anthropic",
    "ANTHROPIC_API_KEY": "test-anthropic-key",
}

_MINIMAL_NOTES = {
    "title": "Test lesson",
    "summary": "A test lesson about leading.",
}

#: The API's transcript and source ids are UUIDs; the flow reports them as text.
_TRANSCRIPT_ID = "5f0c6a3e-8f4b-4d0e-9b1a-2c3d4e5f6a7b"
_SOURCE_ID = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"

_VALID_FILENAME = "2026-04-01 Kaiano > Sarah - Connection.txt"
_VALID_GROUP_FILENAME = "2026-04-01 Kaiano > Swingesota.txt"
_INVALID_FILENAME = "random notes.txt"

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _drive_item(
    file_id: str, filename: str, mime_type: str = "text/plain"
) -> MagicMock:
    """Drive row mock; avoid ``MagicMock(name=...)`` — ``name`` is reserved on MagicMock."""
    m = MagicMock()
    m.id = file_id
    m.name = filename
    m.mime_type = mime_type
    return m


@pytest.fixture
def mock_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _ENV_VARS.items():
        monkeypatch.setenv(k, v)


@pytest.fixture
def mock_drive_text() -> str:
    return "A" * 300


class _Harness:
    """The flow's collaborators, mocked, with the run report captured."""

    def __init__(self) -> None:
        self.g = MagicMock()
        self.api = MagicMock()
        self.llm = MagicMock()
        self.post = MagicMock()
        self.api.create_wcs_transcript.return_value = MagicMock(id=_TRANSCRIPT_ID)
        self.api.create_wcs_source.return_value = MagicMock(id=_SOURCE_ID)
        self.llm.generate_json.return_value = MagicMock(output_json=_MINIMAL_NOTES)

    def folder(self, *items: MagicMock) -> None:
        self.g.drive.get_files_in_folder.return_value = list(items)

    @property
    def severity(self) -> str:
        return self.post.call_args.args[1]

    @property
    def text(self) -> str:
        return self.post.call_args.kwargs["text"]


@pytest.fixture
def harness(mock_env: None, mock_drive_text: str) -> Iterator[_Harness]:
    h = _Harness()
    h.g.drive.download_bytes.return_value = mock_drive_text.encode()

    @contextmanager
    def _patched() -> Iterator[None]:
        with (
            patch("transcription_cog.flow.GoogleAPI") as gapi,
            patch("transcription_cog.flow.KaianoApiClient") as api_client,
            patch("transcription_cog.flow.build_llm", return_value=h.llm),
            patch("mini_app_polis.pipeline_status.post_run_finding", h.post),
        ):
            gapi.from_env.return_value = h.g
            api_client.from_env.return_value = h.api
            yield

    with _patched():
        yield h


def test_happy_path(harness: _Harness) -> None:
    harness.folder(_drive_item("file-1", _VALID_FILENAME))

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_called_once()
    harness.api.create_wcs_source.assert_called_once()
    harness.llm.generate_json.assert_called_once()
    harness.g.drive.move_file.assert_called_once()
    assert result["processed"] == 1
    assert result["skipped"] == 0
    assert result["errors"] == 0
    assert result["files"][0]["transcript_id"] == _TRANSCRIPT_ID
    assert result["files"][0]["source_id"] == _SOURCE_ID
    assert result["files"][0]["schema_valid"] is True

    harness.post.assert_called_once()
    assert harness.post.call_args.args[0] == "process-transcript"
    assert harness.severity == "SUCCESS"
    assert harness.post.call_args.kwargs["source"] == "flow_inline"


def test_the_report_carries_the_queue_message_id(harness: _Harness) -> None:
    """Not ``local-run``: the id watcher's log and the report share."""
    harness.folder(_drive_item("file-1", _VALID_FILENAME))

    process_transcript("file-1", run_id="msg-42")

    assert harness.post.call_args.kwargs["run_id"] == "msg-42"


def test_only_the_named_file_is_processed(harness: _Harness) -> None:
    """Other files in the folder are other jobs."""
    harness.folder(
        _drive_item("file-0", _VALID_GROUP_FILENAME),
        _drive_item("file-1", _VALID_FILENAME),
    )

    process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_called_once()
    payload = harness.api.create_wcs_transcript.call_args.args[0]
    assert payload.drive_file_id == "file-1"
    assert payload.source_filename == _VALID_FILENAME


def test_a_file_no_longer_in_the_folder_is_a_quiet_no_op(harness: _Harness) -> None:
    """An earlier job for this file archived it. The guard working is not news."""
    harness.folder(_drive_item("file-0", _VALID_GROUP_FILENAME))

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_not_called()
    harness.g.drive.move_file.assert_not_called()
    assert result["files"][0]["reason"] == "not_in_input_folder"
    harness.post.assert_called_once()
    assert harness.severity == "SUCCESS"
    assert harness.post.call_args.kwargs["notable"] is False


def test_invalid_filename_is_skipped_and_reported(harness: _Harness) -> None:
    harness.folder(_drive_item("file-1", _INVALID_FILENAME))

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_not_called()
    assert harness.severity == "WARN"
    assert result["skipped"] == 1
    assert result["files"][0]["reason"] == "invalid_filename"


def test_with_a_not_a_lesson_folder_such_a_file_is_set_aside_not_flagged(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOTES_NOT_LESSONS_FOLDER_ID", "not-lessons-folder")
    plauds_name = "2026-12-08 Coaching Lesson: Connection.txt"
    harness.folder(_drive_item("file-1", plauds_name))
    harness.g.drive.service.files.return_value.get.return_value.execute.return_value = {
        "parents": ["input-folder"]
    }

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_not_called()
    harness.llm.generate_json.assert_not_called()
    harness.g.drive.move_file.assert_called_once_with(
        "file-1", new_parent_id="not-lessons-folder"
    )
    assert result["skipped"] == 1
    assert result["files"][0]["reason"] == "not_a_lesson"
    # Named in the report, but nothing a person has to fix.
    assert harness.severity != "WARN"
    assert plauds_name in harness.text


def test_a_lessons_name_is_still_processed_with_a_not_a_lesson_folder(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOTES_NOT_LESSONS_FOLDER_ID", "not-lessons-folder")
    harness.folder(_drive_item("file-1", _VALID_FILENAME))

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_called_once()
    harness.g.drive.move_file.assert_called_once_with(
        "file-1", new_parent_id="processed-folder"
    )
    assert result["processed"] == 1


def _released(harness: _Harness) -> list[tuple[str, str]]:
    """The (mode, file) of every claim the run gave back."""
    return [
        (c.args[0].mode, c.args[0].drive_file_id)
        for c in harness.api.release_transcription_claim.call_args_list
    ]


def test_an_archived_lesson_gives_its_claim_back(harness: _Harness) -> None:
    """Moved out of the inbox: a copy moved back in is new work at once."""
    harness.folder(_drive_item("file-1", _VALID_FILENAME))

    process_transcript("file-1", run_id="msg-1")

    assert _released(harness) == [("wcs-transcripts", "file-1")]


def test_a_set_aside_file_gives_its_claim_back(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So renaming it and moving it back is processed on watcher's next tick."""
    monkeypatch.setenv("NOTES_NOT_LESSONS_FOLDER_ID", "not-lessons-folder")
    harness.folder(_drive_item("file-1", "2026-12-08 Coaching Lesson.txt"))
    harness.g.drive.service.files.return_value.get.return_value.execute.return_value = {
        "parents": ["input-folder"]
    }

    process_transcript("file-1", run_id="msg-1")

    assert _released(harness) == [("wcs-transcripts", "file-1")]


def test_a_file_left_in_the_inbox_keeps_its_claim(harness: _Harness) -> None:
    """Not moved, so the claim still holds back watcher's repeats."""
    harness.folder(_drive_item("file-1", _INVALID_FILENAME))

    process_transcript("file-1", run_id="msg-1")

    harness.api.release_transcription_claim.assert_not_called()


def test_a_failed_release_is_named_and_the_run_still_succeeds(
    harness: _Harness,
) -> None:
    harness.folder(_drive_item("file-1", _VALID_FILENAME))
    harness.api.release_transcription_claim.side_effect = RuntimeError("api down")

    result = process_transcript("file-1", run_id="msg-1")

    assert result["processed"] == 1
    assert harness.severity == "SUCCESS"
    assert "claim" in harness.text.lower()
    assert "api down" in harness.text


def test_underscore_prefix_is_an_invalid_filename(harness: _Harness) -> None:
    harness.folder(_drive_item("file-1", "_2026-04-01 Kaiano > Sarah.txt"))

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_not_called()
    assert result["files"][0]["reason"] == "invalid_filename"


def test_a_short_transcript_is_skipped(harness: _Harness) -> None:
    harness.folder(_drive_item("file-1", _VALID_FILENAME))
    harness.g.drive.download_bytes.return_value = b"too short"

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_not_called()
    assert harness.severity == "WARN"
    assert result["files"][0]["reason"] == "transcript_too_short"


def test_a_short_note_is_ingested(harness: _Harness) -> None:
    """A one-sentence correction is a whole note; the transcript floor would drop it."""
    harness.folder(_drive_item("file-1", "2026-10-16 Kaiano > Note - Anchor.txt"))
    harness.g.drive.download_bytes.return_value = (
        b"An anchor is an arrival, not a backward travel."
    )

    process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_called_once()
    payload = harness.api.create_wcs_source.call_args.args[0]
    assert payload.session_type == "correction"
    assert payload.instructors_raw == ["Kaiano"]
    assert payload.students_raw == []


def test_an_empty_note_is_still_skipped(harness: _Harness) -> None:
    harness.folder(_drive_item("file-1", "2026-10-16 Kaiano > Note.txt"))
    harness.g.drive.download_bytes.return_value = b"tbd"

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_not_called()
    assert result["files"][0]["reason"] == "transcript_too_short"


def test_parsed_metadata_reaches_the_source(harness: _Harness) -> None:
    harness.folder(_drive_item("file-1", _VALID_FILENAME))

    process_transcript("file-1", run_id="msg-1")

    payload = harness.api.create_wcs_source.call_args.args[0]
    assert payload.session_date == dt.date(2026, 4, 1)
    assert payload.instructors_raw == ["Kaiano"]
    assert payload.students_raw == ["Sarah"]
    assert payload.title == "Connection"


def test_a_store_failure_is_raised_and_the_file_stays(harness: _Harness) -> None:
    """The API upserts on drive_file_id, so a store error is a real failure.

    It goes back to the queue with the file still in the inbox; the retry
    stores it again and archives it. Nothing is skipped on the error text.
    """
    harness.folder(_drive_item("file-1", _VALID_FILENAME))
    harness.api.create_wcs_transcript.side_effect = RuntimeError(
        "duplicate key value violates unique constraint"
    )

    with pytest.raises(RuntimeError, match="unique constraint"):
        process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_source.assert_not_called()
    harness.g.drive.move_file.assert_not_called()
    assert "processing_failed" in harness.text


def test_an_unsupported_file_type_is_reported(harness: _Harness) -> None:
    """A .docx stays in the inbox until a person moves it, so it is an issue."""
    harness.folder(_drive_item("file-doc", "meeting notes.docx", _DOCX_MIME))

    result = process_transcript("file-doc", run_id="msg-1")

    harness.api.create_wcs_transcript.assert_not_called()
    assert result["files"][0]["reason"] == "unsupported_file_type"
    assert harness.severity == "WARN"
    assert "unsupported_file_type" in harness.text
    assert "meeting notes.docx" in harness.text
    assert _DOCX_MIME in harness.text


def test_a_failure_is_reported_by_file_and_raised(harness: _Harness) -> None:
    """Raised, so the worker hands the message back; reported first, naming the file."""
    harness.folder(_drive_item("file-1", _VALID_FILENAME))

    with (
        patch(
            "transcription_cog.flow._process_one",
            side_effect=RuntimeError("drive read exploded"),
        ),
        pytest.raises(RuntimeError, match="drive read exploded"),
    ):
        process_transcript("file-1", run_id="msg-1")

    harness.post.assert_called_once()
    # The library grades it; what matters here is that it is not a success.
    assert harness.severity != "SUCCESS"
    assert "processing_failed" in harness.text
    assert _VALID_FILENAME in harness.text
    assert "RuntimeError" in harness.text
    assert harness.post.call_args.kwargs["run_id"] == "msg-1"


def test_a_failure_before_the_file_is_found_is_still_reported(
    harness: _Harness,
) -> None:
    """A Drive listing that fails is this run's failure too."""
    harness.g.drive.get_files_in_folder.side_effect = RuntimeError("drive is down")

    with pytest.raises(RuntimeError, match="drive is down"):
        process_transcript("file-1", run_id="msg-1")

    harness.post.assert_called_once()
    # The library grades it; what matters here is that it is not a success.
    assert harness.severity != "SUCCESS"
    assert "drive is down" in harness.text


def test_an_invalid_extraction_is_stored_and_flagged(harness: _Harness) -> None:
    # Fails the prompt's JSON schema (a quote needs `quote`) but not the
    # API's contract, which is what decides whether it can be stored.
    harness.folder(_drive_item("file-1", _VALID_FILENAME))
    harness.llm.generate_json.return_value = MagicMock(
        output_json={"title": "Test lesson", "quotes": [{}]}
    )

    result = process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_source.assert_called_once()
    assert result["files"][0]["schema_valid"] is False
    assert "schema_invalid" in harness.text


def test_an_extraction_the_api_would_refuse_is_never_sent(
    harness: _Harness,
) -> None:
    # A title that is not text fails the contract, as it would fail the API.
    # It fails here instead of as a 422, and the message goes back to the
    # queue the same way.
    harness.folder(_drive_item("file-1", _VALID_FILENAME))
    harness.llm.generate_json.return_value = MagicMock(output_json={"title": 7})

    with pytest.raises(ValidationError):
        process_transcript("file-1", run_id="msg-1")

    harness.api.create_wcs_source.assert_not_called()
    assert "processing_failed" in harness.text


# ── a note written on the site ──

_SITE_NOTE = {
    "id": "note:0123abcd",
    "date": "2026-10-19",
    "instructor": "Kaiano",
    "title": "Underarm turn",
    "text": "A right side pass with the arm raised is the underarm turn.",
}


def test_a_site_note_is_named_like_a_drive_note() -> None:
    assert note_filename(_SITE_NOTE) == "2026-10-19 Kaiano > Note - Underarm turn"
    assert note_filename({**_SITE_NOTE, "title": " "}) == "2026-10-19 Kaiano > Note"


def test_a_site_note_is_ingested_as_a_correction_without_drive(
    harness: _Harness,
) -> None:
    result = process_note(_SITE_NOTE, run_id="msg-7")

    assert result["processed"] == 1
    transcript = harness.api.create_wcs_transcript.call_args.args[0]
    assert transcript.drive_file_id == "note:0123abcd"
    assert transcript.source_type == "manual"
    assert transcript.source_filename == "2026-10-19 Kaiano > Note - Underarm turn"
    assert transcript.raw_text == _SITE_NOTE["text"]
    source = harness.api.create_wcs_source.call_args.args[0]
    assert source.session_type == "correction"
    assert source.title == "Underarm turn"
    assert source.instructors_raw == ["Kaiano"]
    # The note prompt, as for a note from Drive.
    assert "authored note" in str(harness.llm.generate_json.call_args).lower()
    # No Drive: nothing found, read or archived.
    harness.g.drive.get_files_in_folder.assert_not_called()
    harness.g.drive.move_file.assert_not_called()
    assert harness.post.call_args.args[0] == "process-note"
    assert harness.post.call_args.kwargs["run_id"] == "msg-7"
    assert harness.severity == "SUCCESS"


def test_a_site_note_too_short_is_reported_not_stored(harness: _Harness) -> None:
    result = process_note({**_SITE_NOTE, "text": "too short"}, run_id="msg-8")

    assert result["files"][0]["reason"] == "transcript_too_short"
    harness.api.create_wcs_transcript.assert_not_called()
    assert harness.severity == "WARN"


def test_a_site_note_that_fails_goes_back_to_the_queue(harness: _Harness) -> None:
    harness.api.create_wcs_source.side_effect = RuntimeError("API down")

    with pytest.raises(RuntimeError):
        process_note(_SITE_NOTE, run_id="msg-9")

    assert "processing_failed" in harness.text
