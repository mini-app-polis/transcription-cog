"""The Lambda entrypoint: message shape, dispatch, and the delete rule."""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock

import pytest
from mini_app_polis.lambda_worker import RunOutOfTime

from transcription_cog import worker


def _body(
    mode: object = "wcs-transcripts", drive_file_id: object = "f-1", **overrides: object
) -> str:
    payload: dict[str, object] = {"mode": mode}
    if drive_file_id is not None:
        payload["drive_file_id"] = drive_file_id
    message: dict[str, object] = {
        "type": "transcription.run",
        "version": 1,
        "payload": payload,
    }
    message.update(overrides)
    return json.dumps(message)


def _event(*bodies: str) -> dict:
    return {
        "Records": [
            {
                "messageId": f"m-{i}",
                "body": body,
                "attributes": {"ApproximateReceiveCount": "1"},
            }
            for i, body in enumerate(bodies)
        ]
    }


@pytest.fixture
def flows(monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
    """Replace every flow; the tests are about routing, not the flows."""
    file_fakes = {mode: MagicMock(name=mode) for mode in worker.FILE_MODES}
    sweep_fakes = {mode: MagicMock(name=mode) for mode in worker.SWEEP_MODES}
    note_fakes = {mode: MagicMock(name=mode) for mode in worker.NOTE_MODES}
    monkeypatch.setattr(worker, "FILE_MODES", file_fakes)
    monkeypatch.setattr(worker, "SWEEP_MODES", sweep_fakes)
    monkeypatch.setattr(worker, "NOTE_MODES", note_fakes)
    return {**file_fakes, **sweep_fakes, **note_fakes}


@pytest.fixture
def reported(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock()
    monkeypatch.setattr(worker, "post_run_finding", fake)
    return fake


def test_the_router_covers_exactly_the_modes_the_api_accepts() -> None:
    """The API's TranscriptionRunRequest accepts these three and no others."""
    assert set(worker.FILE_MODES) == {"wcs-transcripts", "voicenotes"}
    assert set(worker.SWEEP_MODES) == {"voicenotes-cleanup"}


def test_the_router_covers_the_modes_the_api_produces_itself() -> None:
    """POST /v1/wcs/wiki/admin/notes sends this one."""
    assert set(worker.NOTE_MODES) == {"wcs-note"}


_NOTE = {
    "id": "note:0123abcd",
    "date": "2026-10-19",
    "instructor": "Kaiano",
    "title": "Underarm turn",
    "text": "A right side pass with the arm raised is the underarm turn.",
}


def _note_body(note: object, **payload: object) -> str:
    return json.dumps(
        {
            "type": "transcription.run",
            "version": 1,
            "payload": {"mode": "wcs-note", "note": note, **payload},
        }
    )


def test_a_note_message_runs_the_note_under_the_message_id(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    result = worker.lambda_handler(_event(_note_body(_NOTE)), None)

    assert result == {"batchItemFailures": []}
    flows["wcs-note"].assert_called_once_with(_NOTE, run_id="m-0")
    reported.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        _note_body(None),
        _note_body("text"),
        _note_body({**_NOTE, "text": ""}),
        _note_body({k: v for k, v in _NOTE.items() if k != "id"}),
        _note_body({**_NOTE, "title": 3}),
        _note_body(_NOTE, drive_file_id="f-1"),
    ],
)
def test_an_incomplete_note_is_unprocessable(
    flows: dict[str, MagicMock], reported: MagicMock, body: str
) -> None:
    result = worker.lambda_handler(_event(body), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-0"}]}
    for flow in flows.values():
        flow.assert_not_called()
    reported.assert_called_once()


@pytest.mark.parametrize("mode", ["wcs-transcripts", "voicenotes"])
def test_a_file_message_runs_its_mode_on_its_file_under_the_message_id(
    flows: dict[str, MagicMock], reported: MagicMock, mode: str
) -> None:
    result = worker.lambda_handler(_event(_body(mode, "f-9")), None)

    assert result == {"batchItemFailures": []}
    flows[mode].assert_called_once_with("f-9", run_id="m-0")
    reported.assert_not_called()


def test_the_cleanup_message_runs_the_sweep(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    result = worker.lambda_handler(
        _event(_body("voicenotes-cleanup", drive_file_id=None)), None
    )

    assert result == {"batchItemFailures": []}
    flows["voicenotes-cleanup"].assert_called_once_with(run_id="m-0")


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        json.dumps([1, 2]),
        _body(version=2),
        _body(type="deejay.run"),
        _body(payload="nope"),
        _body("guess"),
        # The old voicenotes-router's own mode names are not this queue's.
        _body("ingest"),
        # A file mode with no file is the folder sweep this replaced.
        _body("wcs-transcripts", drive_file_id=None),
        _body("voicenotes", drive_file_id=""),
        _body("voicenotes", drive_file_id=7),
        _body("voicenotes-cleanup", drive_file_id="f-1"),
    ],
)
def test_an_unprocessable_message_is_returned_not_dropped(
    flows: dict[str, MagicMock], reported: MagicMock, body: str
) -> None:
    """It dead-letters where someone can see it, and says so once."""
    result = worker.lambda_handler(_event(body), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-0"}]}
    for flow in flows.values():
        flow.assert_not_called()
    reported.assert_called_once()
    assert reported.call_args.kwargs["run_id"] == "m-0"
    assert reported.call_args.args[1] == "ERROR"


def test_a_failed_run_is_returned_and_not_reported_twice(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    """The flow reported itself on its way out; a second message is noise."""
    flows["voicenotes"].side_effect = RuntimeError("whisper down")

    result = worker.lambda_handler(_event(_body("voicenotes")), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-0"}]}
    reported.assert_not_called()


def test_only_the_failed_record_comes_back(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    flows["wcs-transcripts"].side_effect = [None, RuntimeError("boom")]

    result = worker.lambda_handler(
        _event(_body("wcs-transcripts", "a"), _body("wcs-transcripts", "b")), None
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert [c.args for c in flows["wcs-transcripts"].call_args_list] == [("a",), ("b",)]
    reported.assert_not_called()


def test_a_failing_report_does_not_turn_a_retry_into_a_delete(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    reported.side_effect = RuntimeError("notify down")

    result = worker.lambda_handler(_event("not json"), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-0"}]}
    reported.assert_called_once()
    for flow in flows.values():
        flow.assert_not_called()


@pytest.mark.parametrize("event", [{}, {"Records": []}, None, "junk"])
def test_an_empty_or_malformed_event_is_not_an_error(event: object) -> None:
    assert worker.lambda_handler(event, None) == {"batchItemFailures": []}  # type: ignore[arg-type]


# ── the deadline ─────────────────────────────────────────────────────────


class _Context:
    """Lambda's context, as far as the worker reads it."""

    def __init__(self, remaining_ms: int) -> None:
        self._remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self) -> int:
        return self._remaining_ms


def test_a_run_that_outlives_the_deadline_fails_the_ordinary_way(
    flows: dict[str, MagicMock],
    reported: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopped before Lambda kills it, so the flow can report and the message
    comes back — rather than a hard kill that tells nobody anything."""
    import time

    monkeypatch.setattr(worker, "DEADLINE_MARGIN_SECONDS", 0)
    raised: list[BaseException] = []

    def _slow(*_args: object, **_kwargs: object) -> None:
        try:
            time.sleep(2)
        except BaseException as exc:
            raised.append(exc)
            raise

    flows["wcs-transcripts"].side_effect = _slow

    result = worker.lambda_handler(_event(_body()), _Context(remaining_ms=100))

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-0"}]}
    assert len(raised) == 1
    assert isinstance(raised[0], RunOutOfTime)
    flows["wcs-transcripts"].assert_called_once_with("f-1", run_id="m-0")
    # The flow reports its own failure; the worker sends nothing more.
    reported.assert_not_called()


def test_the_deadline_is_cleared_after_a_run(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    import signal

    result = worker.lambda_handler(_event(_body()), _Context(remaining_ms=900_000))

    assert result == {"batchItemFailures": []}
    flows["wcs-transcripts"].assert_called_once_with("f-1", run_id="m-0")
    reported.assert_not_called()
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_no_time_left_to_start_is_a_retry_not_a_run(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    result = worker.lambda_handler(_event(_body()), _Context(remaining_ms=1_000))

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-0"}]}
    flows["wcs-transcripts"].assert_not_called()


def test_the_shared_run_deadline_is_set_a_request_before_the_stop(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    """The library's retry loops stop starting attempts early enough that
    the last one they start still ends before the worker stops the run."""
    from mini_app_polis.deadline import remaining_seconds

    seen: list[float | None] = []
    flows["wcs-transcripts"].side_effect = lambda *_a, **_kw: seen.append(
        remaining_seconds()
    )

    worker.lambda_handler(_event(_body()), _Context(remaining_ms=900_000))

    expected = 900 - worker.DEADLINE_MARGIN_SECONDS - (worker.REQUEST_HEADROOM_SECONDS)
    assert seen == [pytest.approx(expected, abs=1)]
    # Scoped to the run: nothing after it inherits a spent deadline.
    assert remaining_seconds() is None


def test_the_shared_run_deadline_never_goes_negative(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    """Less left than the margin and the headroom: already reached, not a
    deadline in the past that reads as more time than none."""
    from mini_app_polis.deadline import remaining_seconds

    seen: list[float | None] = []
    flows["wcs-transcripts"].side_effect = lambda *_a, **_kw: seen.append(
        remaining_seconds()
    )
    remaining_ms = int(
        (worker.DEADLINE_MARGIN_SECONDS + worker.REQUEST_HEADROOM_SECONDS / 2) * 1000
    )

    worker.lambda_handler(_event(_body()), _Context(remaining_ms=remaining_ms))

    assert seen == [pytest.approx(0, abs=1)]


def test_no_context_sets_no_shared_run_deadline(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    from mini_app_polis.deadline import remaining_seconds

    seen: list[float | None] = []
    flows["wcs-transcripts"].side_effect = lambda *_a, **_kw: seen.append(
        remaining_seconds()
    )

    worker.lambda_handler(_event(_body()), None)

    assert seen == [None]


def test_a_run_refused_by_the_shared_deadline_fails_like_one_stopped_at_it(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    """RunDeadlineReached takes the RunOutOfTime path: handed back for
    redelivery, and reported by the flow, not a second time here."""
    from mini_app_polis.deadline import RunDeadlineReached

    outcomes = []
    for exc in (
        RunOutOfTime("stopped"),
        RunDeadlineReached("Run deadline reached while listing"),
    ):
        flows["wcs-transcripts"].side_effect = exc
        outcomes.append(
            worker.lambda_handler(_event(_body()), _Context(remaining_ms=900_000))
        )

    assert outcomes == [{"batchItemFailures": [{"itemIdentifier": "m-0"}]}] * 2
    reported.assert_not_called()


def test_an_unprocessable_message_is_reported_once_not_per_receive(
    flows: dict[str, MagicMock], reported: MagicMock
) -> None:
    """A redelivery fails the same way; the DLQ alarm covers where it ends."""
    event = _event("not json")
    event["Records"][0]["attributes"]["ApproximateReceiveCount"] = "2"

    result = worker.lambda_handler(event, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m-0"}]}
    reported.assert_not_called()
    for flow in flows.values():
        flow.assert_not_called()


def test_settings_are_refreshed_before_any_record_runs(
    flows: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warm container must not run on what it loaded at cold start."""
    order: list[str] = []
    monkeypatch.setattr(
        worker, "load_secrets", lambda **kw: order.append(f"refresh={kw}")
    )
    flows["wcs-transcripts"].side_effect = lambda *_a, **_kw: order.append("run")

    worker.lambda_handler(_event(_body()), None)

    assert order == ["refresh={'refresh': True}", "run"]


def test_settings_that_cannot_load_send_every_record_back(
    flows: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(**_kwargs: object) -> None:
        raise RuntimeError("Required parameters are not in Parameter Store")

    monkeypatch.setattr(worker, "load_secrets", missing)

    result = worker.lambda_handler(_event(_body(), _body()), None)

    assert result == {
        "batchItemFailures": [{"itemIdentifier": "m-0"}, {"itemIdentifier": "m-1"}]
    }
    for fake in flows.values():
        fake.assert_not_called()


def test_each_record_writes_one_timing_line(
    flows: dict[str, MagicMock],
    reported: MagicMock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    flows["wcs-transcripts"].side_effect = RuntimeError("truncated at max_tokens")

    worker.lambda_handler(_event(_body("voicenotes"), _body()), None)

    lines = [
        json.loads(x)["timing"]
        for x in capsys.readouterr().out.splitlines()
        if '"timing"' in x
    ]
    assert [(t["labels"]["mode"], t["labels"]["outcome"]) for t in lines] == [
        ("voicenotes", "ok"),
        ("wcs-transcripts", "failed"),
    ]
    assert all(t["labels"]["cog"] == "transcription" for t in lines)


_SECRET = "credentials-that-must-not-be-logged"


def test_settings_log_shows_values_only_for_allowlisted_names(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A default, a value from the environment, and a secret kept out of the log."""
    monkeypatch.setenv("SETTINGS_ALLOWLIST", "LLM_PROVIDER,MIN_TRANSCRIPT_CHARS")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.delenv("MIN_TRANSCRIPT_CHARS", raising=False)
    monkeypatch.setenv("GOOGLE_CREDENTIALS_JSON", _SECRET)

    with caplog.at_level(logging.INFO):
        worker.log_effective_settings()

    lines = [r.getMessage() for r in caplog.records]
    assert "LLM_PROVIDER=openai (set)" in lines
    assert "MIN_TRANSCRIPT_CHARS=200 (default)" in lines
    assert "GOOGLE_CREDENTIALS_JSON (set)" in lines
    assert "TRANSCRIPTION_COG_API_KEY (set)" in lines
    for record in caplog.records:
        assert _SECRET not in record.getMessage()
        assert "test-api-key" not in record.getMessage()


def test_settings_are_logged_at_cold_start_not_per_message(
    flows: dict[str, MagicMock],
    reported: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every mode runs without logging the settings again."""
    logged = MagicMock()
    monkeypatch.setattr(worker, "log_settings", logged)
    monkeypatch.setattr(worker, "load_secrets", lambda **_kw: [])

    worker.lambda_handler(
        _event(_body(), _body("voicenotes"), _body("voicenotes-cleanup", None)), None
    )

    logged.assert_not_called()
    for mode in ("wcs-transcripts", "voicenotes", "voicenotes-cleanup"):
        flows[mode].assert_called_once()


# ── SES: an emailed Plaud transcript ─────────────────────────────────────────


def _ses_event() -> dict:
    return {
        "Records": [
            {"eventSource": "aws:ses", "eventVersion": "1.0", "ses": {"mail": {}}}
        ]
    }


def test_an_ses_invocation_goes_to_the_email_intake_not_the_queue(
    monkeypatch: pytest.MonkeyPatch, flows: dict[str, MagicMock]
) -> None:
    intake = MagicMock(return_value=[{"message_id": "ses-1", "written": True}])
    monkeypatch.setattr(worker, "load_secrets", lambda **_kw: None)
    monkeypatch.setattr(worker.email_intake, "handle_ses_event", intake)
    event = _ses_event()

    result = worker.lambda_handler(event, None)

    intake.assert_called_once_with(event)
    assert result == {"email_intake": [{"message_id": "ses-1", "written": True}]}
    for flow in flows.values():
        flow.assert_not_called()


def test_an_ses_invocation_that_fails_raises_for_lambda_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker, "load_secrets", lambda **_kw: None)
    monkeypatch.setattr(
        worker.email_intake,
        "handle_ses_event",
        MagicMock(side_effect=RuntimeError("drive is down")),
    )

    with pytest.raises(RuntimeError, match="drive is down"):
        worker.lambda_handler(_ses_event(), None)


def test_an_ses_invocation_without_its_settings_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_ssm(**_kw: object) -> None:
        raise RuntimeError("ssm unreachable")

    intake = MagicMock()
    monkeypatch.setattr(worker, "load_secrets", _no_ssm)
    monkeypatch.setattr(worker.email_intake, "handle_ses_event", intake)

    with pytest.raises(RuntimeError, match="ssm unreachable"):
        worker.lambda_handler(_ses_event(), None)
    intake.assert_not_called()


# ── The release check's cleanup ──────────────────────────────────────────────


def test_a_release_check_cleanup_trashes_its_transcript_and_runs_no_flow(
    monkeypatch: pytest.MonkeyPatch, flows: dict[str, MagicMock]
) -> None:
    trash = MagicMock(return_value=["file-a"])
    monkeypatch.setattr(worker, "load_secrets", lambda **_kw: None)
    monkeypatch.setattr(worker.email_intake, "trash_release_check_transcript", trash)

    result = worker.lambda_handler(
        {"trash_release_check_transcript": "release-check-1"}, None
    )

    trash.assert_called_once_with("release-check-1")
    assert result == {"trashed": ["file-a"]}
    for flow in flows.values():
        flow.assert_not_called()
