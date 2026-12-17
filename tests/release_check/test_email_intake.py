"""The release check's one real run: an emailed Plaud transcript is written.

Run with tests/release_check/test_dev_function.py by the pipeline's
release-check stage on a push to dev, as the development deploy role.

Real Plaud mail can't be sent from a test, and SES receiving is covered by
the Terraform apply and by real mail. So this does what SES does for one
email: it puts the stand-in AutoFlow email (tests/fixtures/plaud_autoflow.eml)
in the development intake bucket under a fresh id, then invokes the
development function with an SES-shaped event naming that id, from Plaud's
sender with passing verdicts. The function reads the email from the bucket
and writes its transcript to the development notes input folder. No model is
called: classifying the transcript is the transcription flow's job, not the
intake's. Refusals and failures stay in the mocked unit tests.

Once checked, the transcript is trashed: the development function is asked
to trash what that message id wrote (it refuses outside development, and
for any id that is not a release check's), so nothing is left behind. The
development bucket expires the email after a day.
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from pathlib import Path

import pytest

from transcription_cog.email_intake import PLAUD_SENDER

FUNCTION = os.environ.get("RELEASE_CHECK_FUNCTION_NAME", "")
EMAIL = Path(__file__).resolve().parents[1] / "fixtures" / "plaud_autoflow.eml"

pytestmark = pytest.mark.skipif(
    not FUNCTION,
    reason="Not in a release check: no development function is named.",
)


def _event(message_id: str) -> dict:
    return {
        "Records": [
            {
                "eventSource": "aws:ses",
                "eventVersion": "1.0",
                "ses": {
                    "mail": {
                        "messageId": message_id,
                        "source": "bounce@usw2.ases.plaud.ai",
                        "commonHeaders": {
                            "from": [f'"PLAUD.AI" <{PLAUD_SENDER}>'],
                            "subject": "[Plaud-AutoFlow] release check",
                        },
                    },
                    "receipt": {
                        "spfVerdict": {"status": "PASS"},
                        "dkimVerdict": {"status": "PASS"},
                        "action": {"type": "Lambda", "invocationType": "Event"},
                    },
                },
            }
        ]
    }


def test_an_emailed_transcript_is_written_to_the_input_folder() -> None:
    import boto3

    region = os.environ.get("AWS_REGION")
    account = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
    bucket = f"mini-app-polis-plaud-intake-dev-{account}"
    message_id = f"release-check-{uuid.uuid4()}"

    boto3.client("s3", region_name=region).put_object(
        Bucket=bucket, Key=message_id, Body=EMAIL.read_bytes()
    )
    lambda_client = boto3.client("lambda", region_name=region)
    response = lambda_client.invoke(
        FunctionName=FUNCTION,
        InvocationType="RequestResponse",
        LogType="Tail",
        Payload=json.dumps(_event(message_id)).encode(),
    )
    payload = json.loads(response["Payload"].read() or b"{}")
    log = base64.b64decode(response.get("LogResult", "")).decode(errors="replace")

    assert response["StatusCode"] == 200
    assert "FunctionError" not in response, f"{payload}\n{log}"
    results = payload.get("email_intake")
    assert isinstance(results, list) and len(results) == 1, f"{payload}\n{log}"
    assert results[0].get("message_id") == message_id, f"{payload}\n{log}"
    assert results[0].get("written") is True, f"{payload}\n{log}"

    cleanup = lambda_client.invoke(
        FunctionName=FUNCTION,
        InvocationType="RequestResponse",
        Payload=json.dumps({"trash_release_check_transcript": message_id}).encode(),
    )
    trashed = json.loads(cleanup["Payload"].read() or b"{}")
    assert "FunctionError" not in cleanup, trashed
    assert len(trashed.get("trashed") or []) == 1, trashed
