"""Decide which failed model calls are worth repeating, and what each failure is charged."""

from dataclasses import dataclass

import httpx
import openai
from langchain.agents.structured_output import StructuredOutputValidationError

MODEL_ATTEMPTS = 3
WAITS = (5, 20)
MAX_WAIT = 60
UNREADABLE_NOTE = (
    "Your previous reply could not be read as the required structured answer: it was not valid JSON for the "
    "schema, or it was cut off at the output limit. Return only the final structured answer now, complete and "
    "concise. Do not send an interim status update, and do not invent support to fill a gap."
)

# What a failed call costs. REPORTED: the provider returned usage. NOTHING: it was rejected or never sent.
# BOUNDED: it may have run, so it keeps the full amount reserved for it before dispatch.
REPORTED, NOTHING, BOUNDED = "reported", "nothing", "reserved_upper_bound"

_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_ACCOUNT_CODES = {"insufficient_quota", "billing_not_active", "billing_hard_limit_reached"}


@dataclass(frozen=True)
class Failure:
    reason: str
    charge: str
    retry: bool = True
    wait: float = 0


LOST = Failure("interrupted before its response was saved", BOUNDED)


class ModelCallFailed(Exception):
    """A classified failure whose charge is already recorded."""

    def __init__(self, failure):
        self.failure = failure
        super().__init__(failure.reason)


def unreadable(metadata):
    """A reply that ended normally or at its length limit; anything else was stopped on purpose."""
    details = metadata.get("incomplete_details") or {}
    if metadata.get("error") or details and details.get("reason") != "max_output_tokens":
        return None
    return Failure("unreadable answer", REPORTED)


def _refused(message):
    content = message.content if isinstance(message.content, list) else []
    return (
        message.response_metadata.get("refusal")
        or message.additional_kwargs.get("refusal")
        or any(isinstance(block, dict) and block.get("type") == "refusal" for block in content)
    )


def _requested_wait(response):
    try:
        return max(0.0, float(response.headers.get("retry-after", 0)))
    except ValueError:
        return 0


def classify(error):
    """Return how to treat a failed model call, or None to stop exactly as before."""
    if isinstance(error, StructuredOutputValidationError):
        message = error.ai_message
        if not message.usage_metadata or _refused(message):
            return None
        return unreadable(message.response_metadata)
    if isinstance(error, openai.APIStatusError):
        status, reason = error.status_code, f"provider returned HTTP {error.status_code}"
        if status == 429 and error.code not in _ACCOUNT_CODES:
            return Failure(reason, NOTHING, wait=_requested_wait(error.response))
        if status in (408, 409) or status >= 500:
            return Failure(reason, BOUNDED, wait=_requested_wait(error.response))
        if 400 <= status < 500:
            return Failure(reason + (f" ({error.code})" if error.code else ""), NOTHING, retry=False)
        return None
    cause = error
    while cause is not None and not isinstance(cause, httpx.TransportError):
        cause = cause.__cause__
    if cause is None:
        return None
    if isinstance(cause, _NEVER_SENT):
        return Failure("could not connect to the provider", NOTHING)
    if isinstance(cause, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return Failure("connection lost before the response", BOUNDED)
    return None
