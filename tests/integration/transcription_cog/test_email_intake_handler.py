"""An emailed Plaud transcript through the real handler, then the real flow.

The unit tests check the intake and the flow apart. These run what the two
deployed callers do in turn: SES invokes ``lambda_handler`` with an
``aws:ses`` event for an email stored in S3, and then the queue message
watcher-cog causes for the new file runs the WCS flow on it. Drive and S3
are fakes with state, because the questions are about state: where the
file ends up, and whether a second delivery of the same email writes a
second file.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from transcription_cog import worker

FIXTURE = Path(__file__).parents[2] / "fixtures" / "plaud_autoflow.eml"
ROUTINE_FIXTURE = Path(__file__).parents[2] / "fixtures" / "plaud_routine.eml"
DATED_ROUTINE_FIXTURE = (
    Path(__file__).parents[2] / "fixtures" / "plaud_routine_dated.eml"
)
OWNER = "owner@example.com"

INPUT = "input-folder"
PROCESSED = "processed-folder"
NOT_LESSONS = "not-lessons-folder"
BUCKET = "plaud-intake"

_ENV_VARS = {
    "NOTES_INPUT_FOLDER_ID": INPUT,
    "NOTES_PROCESSED_FOLDER_ID": PROCESSED,
    "NOTES_NOT_LESSONS_FOLDER_ID": NOT_LESSONS,
    "PLAUD_INTAKE_BUCKET": BUCKET,
    "PLAUD_INTAKE_SENDERS": f"{OWNER},no-reply@plaud.ai",
    "KAIANO_API_BASE_URL": "http://localhost:8000",
    "LLM_PROVIDER": "anthropic",
    "ANTHROPIC_API_KEY": "test-anthropic-key",
}


@dataclass
class _File:
    id: str
    name: str
    content: bytes
    app_properties: dict[str, str]
    mime_type: str = "text/plain"


class _FilesResource:
    def __init__(self, drive: _FakeDrive) -> None:
        self._drive = drive
        self._file_id = ""

    def get(self, *, fileId: str, fields: str) -> _FilesResource:  # noqa: N803 — Drive's name
        self._file_id = fileId
        return self

    def execute(self) -> dict[str, list[str]]:
        return {"parents": [self._drive.parent_of(self._file_id)]}


class _FakeDrive:
    """Folders of files, with the calls the intake and the flow make."""

    def __init__(self) -> None:
        self.folders: dict[str, dict[str, _File]] = {
            INPUT: {},
            PROCESSED: {},
            NOT_LESSONS: {},
        }
        self.uploads = 0
        self.service = SimpleNamespace(files=lambda: _FilesResource(self))

    def parent_of(self, file_id: str) -> str:
        return next(f for f, files in self.folders.items() if file_id in files)

    def find_files_by_app_property(
        self, parent_folder_id: str, *, key: str, value: str
    ) -> list[str]:
        return [
            f.id
            for f in self.folders.get(parent_folder_id, {}).values()
            if f.app_properties.get(key) == value
        ]

    def upload_bytes(
        self,
        *,
        parent_id: str,
        filename: str,
        content: bytes,
        mime_type: str,
        app_properties: dict[str, str] | None = None,
        resumable: bool = False,
    ) -> str:
        self.uploads += 1
        file_id = f"file-{self.uploads}"
        self.folders[parent_id][file_id] = _File(
            file_id, filename, content, dict(app_properties or {}), mime_type
        )
        return file_id

    def get_files_in_folder(
        self, folder_id: str, include_folders: bool = False
    ) -> list[_File]:
        return list(self.folders.get(folder_id, {}).values())

    def download_bytes(self, file_id: str) -> bytes:
        return self.folders[self.parent_of(file_id)][file_id].content

    def move_file(self, file_id: str, *, new_parent_id: str) -> None:
        moved = self.folders[self.parent_of(file_id)].pop(file_id)
        self.folders[new_parent_id][file_id] = moved

    def rename(self, file_id: str, name: str) -> None:
        self.folders[self.parent_of(file_id)][file_id].name = name


class _FakeS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 — S3's names
        data = self.objects[(Bucket, Key)]
        return {"Body": SimpleNamespace(read=lambda: data)}


@dataclass
class _Boundary:
    drive: _FakeDrive
    s3: _FakeS3
    api: MagicMock
    llm: MagicMock
    reports: MagicMock


@pytest.fixture
def boundary(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Boundary]:
    for k, v in _ENV_VARS.items():
        monkeypatch.setenv(k, v)
    b = _Boundary(
        drive=_FakeDrive(),
        s3=_FakeS3(),
        api=MagicMock(),
        llm=MagicMock(),
        reports=MagicMock(),
    )
    b.api.create_wcs_transcript.return_value = SimpleNamespace(
        id="5f0c6a3e-8f4b-4d0e-9b1a-2c3d4e5f6a7b"
    )
    b.api.create_wcs_source.return_value = SimpleNamespace(
        id="9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
    )
    b.llm.generate_json.return_value = MagicMock(
        output_json={"title": "Lesson", "summary": "A lesson about connection."}
    )
    google = SimpleNamespace(drive=b.drive)

    monkeypatch.setattr(worker, "load_secrets", lambda **_kw: None)
    with (
        patch("transcription_cog.email_intake.GoogleAPI") as intake_gapi,
        patch("transcription_cog.email_intake.importlib") as intake_importlib,
        patch("transcription_cog.flow.GoogleAPI") as flow_gapi,
        patch("transcription_cog.flow.KaianoApiClient") as api_client,
        patch("transcription_cog.flow.build_llm", return_value=b.llm),
        patch("mini_app_polis.pipeline_status.post_run_finding", b.reports),
    ):
        intake_gapi.from_env.return_value = google
        intake_importlib.import_module.return_value.client.return_value = b.s3
        flow_gapi.from_env.return_value = google
        api_client.from_env.return_value = b.api
        yield b


def _ses_event(
    message_id: str, sender: str = '"PLAUD.AI" <no-reply@plaud.ai>'
) -> dict[str, Any]:
    """What SES invokes Lambda with after its S3 action stored the email."""
    return {
        "Records": [
            {
                "eventSource": "aws:ses",
                "eventVersion": "1.0",
                "ses": {
                    "mail": {
                        "timestamp": "2026-12-08T23:13:10.000Z",
                        "source": "bounce@usw2.ases.plaud.ai",
                        "messageId": message_id,
                        "destination": ["plaud@transcripts.example.com"],
                        "commonHeaders": {
                            "from": [sender],
                            "to": ["plaud@transcripts.example.com"],
                            "subject": "[Plaud-AutoFlow] 12-08 Coaching Lesson",
                        },
                    },
                    "receipt": {
                        "recipients": ["plaud@transcripts.example.com"],
                        "spfVerdict": {"status": "PASS"},
                        "dkimVerdict": {"status": "PASS"},
                        "spamVerdict": {"status": "PASS"},
                        "virusVerdict": {"status": "PASS"},
                        "action": {"type": "Lambda", "invocationType": "Event"},
                    },
                },
            }
        ]
    }


def _queue_event(drive_file_id: str) -> dict[str, Any]:
    """The job api-kaianolevine-com enqueues when watcher-cog sees the file."""
    body = json.dumps(
        {
            "type": "transcription.run",
            "version": 1,
            "payload": {"mode": "wcs-transcripts", "drive_file_id": drive_file_id},
        }
    )
    return {
        "Records": [
            {
                "messageId": f"job-{drive_file_id}",
                "body": body,
                "attributes": {"ApproximateReceiveCount": "1"},
                "eventSource": "aws:sqs",
            }
        ]
    }


def test_an_emailed_transcript_lands_in_the_input_folder(boundary: _Boundary) -> None:
    boundary.s3.objects[(BUCKET, "ses-1")] = FIXTURE.read_bytes()

    worker.lambda_handler(_ses_event("ses-1"), None)

    [written] = boundary.drive.folders[INPUT].values()
    assert written.name.startswith("2026-12-08 Coaching Lesson: West Coast Swing")
    assert "stand-in transcript — written".encode() in written.content


def test_the_same_email_delivered_twice_is_written_once(boundary: _Boundary) -> None:
    boundary.s3.objects[(BUCKET, "ses-1")] = FIXTURE.read_bytes()

    worker.lambda_handler(_ses_event("ses-1"), None)
    worker.lambda_handler(_ses_event("ses-1"), None)

    assert boundary.drive.uploads == 1


def test_plauds_name_is_set_aside_and_a_renamed_lesson_is_processed(
    boundary: _Boundary,
) -> None:
    boundary.s3.objects[(BUCKET, "ses-1")] = FIXTURE.read_bytes()
    worker.lambda_handler(_ses_event("ses-1"), None)
    [file_id] = boundary.drive.folders[INPUT]

    # watcher-cog sees the new file; the flow finds Plaud's name is not a lesson's.
    assert worker.lambda_handler(_queue_event(file_id), None) == {
        "batchItemFailures": []
    }
    assert file_id in boundary.drive.folders[NOT_LESSONS]
    boundary.api.create_wcs_transcript.assert_not_called()

    # Still set aside, it is not written again by a late redelivery.
    worker.lambda_handler(_ses_event("ses-1"), None)
    assert boundary.drive.uploads == 1

    # The owner renames it to the convention and moves it back.
    boundary.drive.rename(file_id, "2026-12-08 Kaiano > Student - Connection.txt")
    boundary.drive.move_file(file_id, new_parent_id=INPUT)
    assert worker.lambda_handler(_queue_event(file_id), None) == {
        "batchItemFailures": []
    }

    boundary.api.create_wcs_transcript.assert_called_once()
    assert file_id in boundary.drive.folders[PROCESSED]
    # Each move out of the input folder gave the file's claim back, so the
    # move back in was new work rather than a wait for the claim's window.
    released = [
        c.args[0].drive_file_id
        for c in boundary.api.release_transcription_claim.call_args_list
    ]
    assert released == [file_id, file_id]


def test_a_routines_email_from_the_owner_lands_dated_by_its_recording(
    boundary: _Boundary,
) -> None:
    boundary.s3.objects[(BUCKET, "ses-r")] = ROUTINE_FIXTURE.read_bytes()

    worker.lambda_handler(_ses_event("ses-r", sender=OWNER), None)

    [written] = boundary.drive.folders[INPUT].values()
    assert written.name == "2026-12-15 12-15 Coaching Lesson: Connection.txt"
    assert b"[00:00:08] Kaiano Levine:" in written.content


def test_a_routines_email_with_its_date_first_lands_dated_by_its_recording(
    boundary: _Boundary,
) -> None:
    boundary.s3.objects[(BUCKET, "ses-d")] = DATED_ROUTINE_FIXTURE.read_bytes()

    worker.lambda_handler(_ses_event("ses-d", sender=OWNER), None)

    [written] = boundary.drive.folders[INPUT].values()
    assert written.name == "2026-12-15 12-15 Coaching Session: Connection.txt"
    assert b"Kaiano Levine  [00:08]" in written.content


def test_mail_from_an_unnamed_sender_is_not_written(boundary: _Boundary) -> None:
    boundary.s3.objects[(BUCKET, "ses-x")] = ROUTINE_FIXTURE.read_bytes()

    worker.lambda_handler(_ses_event("ses-x", sender="someone@example.com"), None)

    assert boundary.drive.uploads == 0


def test_an_emailed_transcript_shows_in_the_activity_log_twice(
    boundary: _Boundary,
) -> None:
    """Once when the email is written, once when the flow sets it aside."""
    boundary.s3.objects[(BUCKET, "ses-a")] = FIXTURE.read_bytes()

    worker.lambda_handler(_ses_event("ses-a"), None)
    [file_id] = boundary.drive.folders[INPUT]
    worker.lambda_handler(_queue_event(file_id), None)

    flows = [c.args[0] for c in boundary.reports.call_args_list]
    assert flows == ["email-intake", "process-transcript"]
    assert boundary.reports.call_args_list[0].kwargs["run_id"] == "ses-a"
