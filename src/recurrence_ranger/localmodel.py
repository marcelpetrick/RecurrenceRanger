"""Shared client for the local model endpoint used by the triage and extraction stages."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Container, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

TIMEOUT_SECONDS = 300
TRANSPORT_ATTEMPTS = 3
BACKOFF_SECONDS = 2.0
CONTEXT_TOKENS = 8192
# Roughly four characters per token, leaving room for the instructions and the answer.
REQUEST_CHARS = 24_000
MINIMUM_ITEM_CHARS = 1_200
# Measured on one local GPU: four concurrent requests answer about twice as fast as
# one, while eight queue up and get slower again.
DEFAULT_CONCURRENCY = 4
DEFAULT_BATCH_SIZE = 5
DEFAULT_MODEL = "qwen3.5:4b"
DEFAULT_ENDPOINT = "http://127.0.0.1:11434/api/generate"


# Without this, urllib would send a loopback request, and the prompts in it, to whatever
# http_proxy names.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open(request: urllib.request.Request, timeout: float) -> Any:
    return _OPENER.open(request, timeout=timeout)


class EndpointUnavailable(RuntimeError):
    """The local model could not be reached; the caller must not record a decision."""


def require_loopback(endpoint: str, stage: str) -> None:
    """Refuse any endpoint that could send prompt text off the machine."""
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError(f"{stage} endpoint must use local loopback")


def check_settings(*, batch_size: int, limit: int, concurrency: int) -> None:
    """Refuse run settings that would lose answers or ask about text the model never sees."""
    largest = REQUEST_CHARS // MINIMUM_ITEM_CHARS
    if not 1 <= batch_size <= largest:
        raise ValueError(f"batch size must be positive and at most {largest}")
    if limit < 0:
        raise ValueError("limit must not be negative; 0 means no limit")
    if concurrency < 1:
        raise ValueError("concurrency must be positive")


def item_chars(count: int) -> int:
    """Share the request budget between the prompts in one batch.

    A batch that exceeds the context window is silently truncated by the model, which
    then answers for fewer prompts than were sent and forces the caller to split and
    ask again. Sizing the excerpts to the batch avoids that round trip.
    """
    return max(MINIMUM_ITEM_CHARS, REQUEST_CHARS // count)


def batches[Batch](rows: Sequence[Batch], size: int) -> list[Sequence[Batch]]:
    return [rows[start : start + size] for start in range(0, len(rows), size)]


def first_of_each_text(
    rows: Sequence[tuple[int, str]], answered: Container[str]
) -> list[tuple[int, str]]:
    """Return the first row of every text that has no answer yet.

    The model sees nothing but the text, so a repeated text needs one answer, not one per
    prompt. Asking again costs a request and can return a different answer for the same
    words, as it did for 71 of 178 repeated texts in the first run.
    """
    seen: set[str] = set()
    first = []
    for row_id, text in rows:
        if text not in answered and text not in seen:
            seen.add(text)
            first.append((row_id, text))
    return first


def map_batches[Batch, Result](
    work: Sequence[Sequence[Batch]],
    worker: Callable[[Sequence[Batch]], Result],
    concurrency: int,
) -> list[Result]:
    """Answer several batches at once; the caller keeps all database writes to itself."""
    if concurrency == 1 or len(work) <= 1:
        return [worker(batch) for batch in work]
    with ThreadPoolExecutor(max_workers=min(concurrency, len(work))) as pool:
        return list(pool.map(worker, work))


def _completion(body: bytes, endpoint: str) -> str:
    """Return the completion text, or report a service that sent something else.

    A reply without a completion, such as an error message, says nothing about the prompt.
    Treating it as a malformed answer would record a failure for every prompt in the corpus.
    """
    try:
        answer = json.loads(body)
    except ValueError as error:
        raise EndpointUnavailable(f"{endpoint} did not answer with JSON: {error}") from error
    if not isinstance(answer, dict) or not isinstance(answer.get("response"), str):
        detail = answer.get("error") if isinstance(answer, dict) else None
        raise EndpointUnavailable(f"{endpoint} sent no completion: {detail or 'unknown reply'}")
    return answer["response"]


def generate(payload: dict, endpoint: str) -> Any:
    """Post one request and return the decoded model answer.

    A transport failure is retried and then reported as EndpointUnavailable, because
    labelling a prompt from a failed connection would record the model's silence as a
    decision. Malformed answers are a different problem and stay with the caller.
    """
    body = json.dumps(payload).encode()
    attempt = 0
    while True:
        attempt += 1
        request = urllib.request.Request(
            endpoint, data=body, headers={"Content-Type": "application/json"}
        )
        try:
            with _open(request, timeout=TIMEOUT_SECONDS) as response:
                body_read = response.read()
            return json.loads(_completion(body_read, endpoint))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            if attempt == TRANSPORT_ATTEMPTS:
                raise EndpointUnavailable(
                    f"{endpoint} did not answer after {attempt} attempts: {error}"
                ) from error
            time.sleep(BACKOFF_SECONDS * attempt)
