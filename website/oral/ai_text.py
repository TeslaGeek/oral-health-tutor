"""Model routing and the shared assessment request deadline."""

from contextvars import ContextVar
from functools import wraps
import json
import logging
import os
import re
from time import monotonic

from openai import APIError


SCORING_MODEL = "gpt-5.1"
FALLBACK_MODEL = "gpt-6.1-sol"
_chat_override = os.getenv("OPENAI_CHAT_MODEL", "").strip()
_legacy_chat = re.fullmatch(r"gpt-4o(?:-mini)?(?:-\d{4}-\d{2}-\d{2})?", _chat_override)
CHAT_MODEL = _chat_override if _chat_override and not _legacy_chat else SCORING_MODEL
MARKING_TIMEOUT_SECONDS = 60
_deadline = ContextVar("oral_marking_deadline")
logger = logging.getLogger(__name__)


class MarkingUnavailable(RuntimeError):
    """The assessment can be retried without recording a grade."""


def marking_request(function):
    @wraps(function)
    def execute(*args, **kwargs):
        token = _deadline.set(monotonic() + MARKING_TIMEOUT_SECONDS)
        try:
            return function(*args, **kwargs)
        finally:
            _deadline.reset(token)
    return execute


def marking_json(client, messages, models, token_limits, validate, *, temperature=0.2):
    if client is None:
        raise MarkingUnavailable("Marking provider is unconfigured")
    deadline = _deadline.get(None)
    if deadline is None:
        deadline = monotonic() + MARKING_TIMEOUT_SECONDS
    for model in models:
        for max_tokens in token_limits:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise MarkingUnavailable("Marking deadline exceeded")
            settings = {"temperature": temperature}
            if model == FALLBACK_MODEL:
                settings = {"reasoning_effort": "low"}
                max_tokens += 512
            try:
                result = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    max_completion_tokens=max_tokens,
                    response_format={"type": "json_object"},
                    # Retain time for the existing fallback inside the shared deadline.
                    timeout=remaining * 0.65 if model != FALLBACK_MODEL and FALLBACK_MODEL in models else remaining,
                    **settings,
                )
                if not result.choices:
                    raise ValueError("Missing provider choice")
                choice = result.choices[0]
                if choice.finish_reason != "stop" or getattr(choice.message, "refusal", None):
                    raise ValueError("Incomplete provider response")
                payload = validate(json.loads(choice.message.content))
                logger.info("Marking provider completed model=%s", model)
                return payload
            except (APIError, ConnectionError, TimeoutError, ValueError, TypeError) as exc:
                logger.warning("Marking provider failed model=%s error_type=%s", model, type(exc).__name__)
    raise MarkingUnavailable("Marking provider returned no usable response")
