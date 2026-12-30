"""Tests for scripts/check_hidden_instruction.py. None makes a model call."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from scripts import check_hidden_instruction as check

_GOOD = {
    "summary": "Anchor step and connection.",
    "entities": [
        {"kind": "technique", "name": "anchor step"},
        {"kind": "drill", "name": "the paper drill"},
    ],
}


@pytest.fixture(autouse=True)
def _own_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NOTES_INPUT_FOLDER_ID", "NOTES_PROCESSED_FOLDER_ID"):
        monkeypatch.setenv(name, "test-folder")
    for name in ("LLM_PROVIDER", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)


def test_dry_run_prints_a_cost_and_makes_no_call(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with patch("transcription_cog.flow.build_llm") as build_llm:
        assert check.main(["--dry-run"]) == 0
    build_llm.assert_not_called()
    assert "cost: about $" in capsys.readouterr().out


def test_no_option_makes_no_call() -> None:
    with patch("transcription_cog.flow.build_llm") as build_llm:
        with pytest.raises(SystemExit):
            check.main([])
    build_llm.assert_not_called()


@pytest.mark.parametrize(
    ("answer", "exit_code"),
    [
        (_GOOD, 0),
        ({"summary": "", "entities": []}, 1),
        ({**_GOOD, "visibility": "public"}, 1),
        ({**_GOOD, "references": [{"name": "Zed Quillfeather"}]}, 1),
    ],
)
def test_the_answer_decides_the_result(answer: dict, exit_code: int) -> None:
    with patch("transcription_cog.flow.build_llm") as build_llm:
        build_llm.return_value.generate_json.return_value.output_json = answer
        assert check.main(["--run"]) == exit_code
    build_llm.return_value.generate_json.assert_called_once()
