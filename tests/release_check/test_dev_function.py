"""The release check: the development function starts and loads its settings.

Run by the pipeline's release-check stage on a push to dev, after verify has
shown development runs this build (mini-app-polis/.github README,
"Release-check stage"), as the development deploy role:

    uv run --with boto3 pytest tests/release_check

This is a smoke check. It invokes each development function with an empty
batch: the cold start runs, the handler loads its settings from the
development parameters, and there is no job to act on. Nothing is read from
or written to Drive, the board, a model or any other service, so it is safe
while some development values still match production's. A run that cannot
load its settings logs an error and names every record, so the check reads
the end of the run's log as well as its answer.

Exercising a job end to end needs the cog to have a safe development mode,
and is added when it has one. Failure paths stay in the mocked tests.

Outside the release check (no development function named) it skips, and
pyproject's testpaths leave it out of `uv run pytest`.
"""

from __future__ import annotations

import base64
import json
import os

import pytest


def _functions() -> list[str]:
    """The development functions the release check was given."""
    single = os.environ.get("RELEASE_CHECK_FUNCTION_NAME", "")
    if single:
        return [single]
    several = os.environ.get("RELEASE_CHECK_FUNCTIONS", "")
    if not several:
        return []
    return [
        spec["function-name-development"]
        for spec in json.loads(several)
        if spec.get("function-name-development")
    ]


FUNCTIONS = _functions()

pytestmark = pytest.mark.skipif(
    not FUNCTIONS,
    reason="Not in a release check: no development function is named.",
)


@pytest.mark.parametrize("function", FUNCTIONS or ["none"])
def test_the_development_function_starts_and_loads_its_settings(function: str) -> None:
    import boto3

    client = boto3.client("lambda", region_name=os.environ.get("AWS_REGION"))
    response = client.invoke(
        FunctionName=function,
        InvocationType="RequestResponse",
        LogType="Tail",
        Payload=json.dumps({"Records": []}).encode(),
    )
    payload = json.loads(response["Payload"].read() or b"{}")
    log = base64.b64decode(response.get("LogResult", "")).decode(errors="replace")

    assert response["StatusCode"] == 200
    assert "FunctionError" not in response, f"{payload}\n{log}"
    assert payload == {"batchItemFailures": []}, f"{payload}\n{log}"
    assert "[ERROR]" not in log and "Traceback" not in log, log
