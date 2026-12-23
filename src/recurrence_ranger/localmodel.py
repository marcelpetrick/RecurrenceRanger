"""Shared client for the local model endpoint used by the triage and extraction stages."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Container, Mapping, Sequence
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


class RequestTooLong(ValueError):
    """The request left no room for the answer, so the model read only a part of it."""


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

    The model silently drops what exceeds its context window and still answers for every
    prompt, so a request must fit from the start.
    """
    return max(MINIMUM_ITEM_CHARS, REQUEST_CHARS // count)


def excerpt(text: str, budget: int) -> str:
    """Return the longest start of a text whose JSON form keeps to the budget, or nearly so.

    JSON is what the model reads. It writes a control character with six characters and a
    quote or line break with two, so a terminal log can grow well beyond its own length.
    """
    part = text[:budget]
    while (excess := len(json.dumps(part, ensure_ascii=False)) - 2 - budget) > 0:
        part = part[: -max(1, excess // 6)]
    return part


def request_items(
    rows: Sequence[tuple[int, str]], budget: int | None = None
) -> tuple[str, set[int]]:
    """Return the prompts of one batch as JSON, and the ids of those that were shortened.

    Without a budget for each prompt, they share the one of a request.
    """
    budget = budget or item_chars(len(rows))
    items = [{"id": row_id, "text": excerpt(text, budget)} for row_id, text in rows]
    shortened = {
        row_id
        for (row_id, text), item in zip(rows, items, strict=True)
        if len(str(item["text"])) < len(text)
    }
    return json.dumps(items, ensure_ascii=False), shortened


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


def _completion(body: bytes, endpoint: str, options: Mapping[str, int]) -> str:
    """Return the completion text, or report a service that sent something else.

    A reply without a completion, such as an error message, says nothing about the prompt.
    Treating it as a malformed answer would record a failure for every prompt in the corpus.
    A request that left no room for the answer was cut by the model, so its answer is about
    something else than what was asked. It is refused as too long, not as malformed.
    """
    try:
        answer = json.loads(body)
    except ValueError as error:
        raise EndpointUnavailable(f"{endpoint} did not answer with JSON: {error}") from error
    if not isinstance(answer, dict) or not isinstance(answer.get("response"), str):
        detail = answer.get("error") if isinstance(answer, dict) else None
        raise EndpointUnavailable(f"{endpoint} sent no completion: {detail or 'unknown reply'}")
    read = answer.get("prompt_eval_count")
    if isinstance(read, int) and read + options.get("num_predict", 0) > CONTEXT_TOKENS:
        raise RequestTooLong(f"the request of {read} tokens did not fit the context window")
    return answer["response"]


def _refusal(error: urllib.error.HTTPError) -> str:
    """Return the reason the service gives for an HTTP error, such as a model it lacks."""
    try:
        detail = json.loads(error.read())["error"]
    except OSError, http.client.HTTPException, ValueError, KeyError, TypeError:
        detail = error.reason
    return f"HTTP {error.code}: {detail}"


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
            return json.loads(_completion(body_read, endpoint, payload.get("options", {})))
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            ConnectionError,
        ) as error:
            if isinstance(error, urllib.error.HTTPError):
                with error:
                    reason = _refusal(error)
                # Asking again does not install a model or correct a request.
                if error.code < 500 or attempt == TRANSPORT_ATTEMPTS:
                    raise EndpointUnavailable(f"{endpoint} answered {reason}") from error
            elif attempt == TRANSPORT_ATTEMPTS:
                raise EndpointUnavailable(
                    f"{endpoint} did not answer after {attempt} attempts: {error}"
                ) from error
            time.sleep(BACKOFF_SECONDS * attempt)


def ask(
    rows: Sequence[tuple[int, str]], payload: Callable[[str], dict], endpoint: str
) -> tuple[Any, set[int]]:
    """Return the answer for one batch, and the ids of the prompts that were shortened.

    Dense text such as a hex dump needs far more tokens than its length suggests. A single
    prompt that does not fit is therefore asked again with half the text, down to the
    smallest share of a batch. A batch is left to the caller, which splits it: only some of
    its prompts may be dense.
    """
    budget = item_chars(len(rows))
    while True:
        items, shortened = request_items(rows, budget)
        try:
            return generate(payload(items), endpoint), shortened
        except RequestTooLong:
            if len(rows) > 1 or budget == MINIMUM_ITEM_CHARS:
                raise
            # A text shorter than its budget would otherwise be sent unchanged.
            budget = max(MINIMUM_ITEM_CHARS, min(budget, len(items)) // 2)
