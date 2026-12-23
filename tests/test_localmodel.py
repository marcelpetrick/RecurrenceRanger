import contextlib
import http.client
import http.server
import io
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from recurrence_ranger import localmodel


def test_only_a_loopback_endpoint_is_accepted():
    localmodel.require_loopback("http://127.0.0.1:11434/api/generate", "triage")
    for endpoint in ("http://example.com/api/generate", "https://127.0.0.1:11434/api/generate"):
        with pytest.raises(ValueError, match="triage endpoint must use local loopback"):
            localmodel.require_loopback(endpoint, "triage")


def test_a_request_carries_json_and_returns_the_decoded_answer(local_model):
    sent = local_model({"labels": ["I"]})
    assert localmodel.generate(
        {"model": "m", "prompt": "p"}, "http://127.0.0.1:1/api/generate"
    ) == {"labels": ["I"]}
    assert sent[0]["payload"] == {"model": "m", "prompt": "p"}
    assert sent[0]["timeout"] == localmodel.TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (b'{"error": "model not found"}', "sent no completion: model not found"),
        (b'{"response": null}', "sent no completion: unknown reply"),
        (b"[]", "sent no completion: unknown reply"),
        (b"<html>", "did not answer with JSON"),
    ],
)
def test_a_reply_without_a_completion_is_a_service_failure(monkeypatch, reply, message):
    """A local server can answer 200 with an error payload instead of a completion."""

    def fake_urlopen(request, timeout=None):
        return contextlib.closing(io.BytesIO(reply))

    monkeypatch.setattr(localmodel, "_open", fake_urlopen)
    with pytest.raises(localmodel.EndpointUnavailable, match=message):
        localmodel.generate({}, "http://127.0.0.1:1/api/generate")


def test_a_transport_failure_is_retried_then_reported(monkeypatch):
    attempts = []
    waits = []

    def failing_urlopen(request, timeout=None):
        attempts.append(request.full_url)
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(localmodel, "_open", failing_urlopen)
    monkeypatch.setattr(localmodel.time, "sleep", waits.append)
    with pytest.raises(localmodel.EndpointUnavailable, match="did not answer after 3 attempts"):
        localmodel.generate({}, "http://127.0.0.1:1/api/generate")
    assert len(attempts) == localmodel.TRANSPORT_ATTEMPTS
    assert waits == [localmodel.BACKOFF_SECONDS, localmodel.BACKOFF_SECONDS * 2]


def test_a_recovered_endpoint_answers_after_one_retry(monkeypatch):
    calls = []

    def flaky_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise TimeoutError("timed out")
        body = json.dumps({"response": json.dumps({"labels": ["I"]})}).encode()
        return contextlib.closing(io.BytesIO(body))

    monkeypatch.setattr(localmodel, "_open", flaky_urlopen)
    monkeypatch.setattr(localmodel.time, "sleep", lambda _seconds: None)
    assert localmodel.generate({}, "http://127.0.0.1:1/api/generate") == {"labels": ["I"]}
    assert len(calls) == 2


def test_the_request_budget_shrinks_with_the_batch():
    assert localmodel.item_chars(1) == localmodel.REQUEST_CHARS
    assert localmodel.item_chars(4) == localmodel.REQUEST_CHARS // 4
    assert localmodel.item_chars(5) == localmodel.REQUEST_CHARS // 5
    assert localmodel.item_chars(100) == localmodel.MINIMUM_ITEM_CHARS
    assert localmodel.item_chars(5) * 5 <= localmodel.REQUEST_CHARS


def test_rows_are_split_into_batches():
    assert localmodel.batches([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    assert localmodel.batches([], 3) == []


def test_batches_run_serially_or_in_parallel():
    work = [[1], [2], [3], [4]]
    assert localmodel.map_batches(work, lambda batch: batch[0] * 10, 1) == [10, 20, 30, 40]
    threads = set()

    def note_thread(batch):
        threads.add(threading.current_thread().name)
        time.sleep(0.05)
        return batch[0]

    assert localmodel.map_batches(work, note_thread, 4) == [1, 2, 3, 4]
    assert len(threads) > 1
    single = localmodel.map_batches([[7]], note_thread, 4)
    assert single == [7]


def test_only_the_first_row_of_each_unanswered_text_is_asked():
    rows = [(1, "a"), (2, "b"), (3, "a"), (4, "c"), (5, "b")]
    assert localmodel.first_of_each_text(rows, {"c"}) == [(1, "a"), (2, "b")]


def test_no_batches_means_no_work():
    assert localmodel.map_batches([], lambda batch: batch, 4) == []


class _Recorder(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.seen.append(self.path)
        body = json.dumps({"response": json.dumps({"labels": ["I"]})}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def _server():
    with http.server.HTTPServer(("127.0.0.1", 0), _Recorder) as server:
        server.seen = []
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def test_a_configured_proxy_never_receives_a_prompt(monkeypatch):
    with _server() as model, _server() as proxy:
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_port}")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        endpoint = f"http://127.0.0.1:{model.server_port}/api/generate"
        assert localmodel.generate({"prompt": "private"}, endpoint) == {"labels": ["I"]}
        assert model.seen == ["/api/generate"]
        assert proxy.seen == []


def test_run_settings_are_bounded():
    localmodel.check_settings(batch_size=1, limit=0, concurrency=1)
    localmodel.check_settings(batch_size=20, limit=1, concurrency=9)
    # The largest batch still fits the request budget; one more prompt would not.
    assert localmodel.item_chars(20) * 20 <= localmodel.REQUEST_CHARS
    assert localmodel.item_chars(21) * 21 > localmodel.REQUEST_CHARS
    for size in (0, 21):
        with pytest.raises(ValueError, match="batch size must be positive and at most 20"):
            localmodel.check_settings(batch_size=size, limit=0, concurrency=1)
    with pytest.raises(ValueError, match="limit must not be negative"):
        localmodel.check_settings(batch_size=5, limit=-1, concurrency=1)
    with pytest.raises(ValueError, match="concurrency must be positive"):
        localmodel.check_settings(batch_size=5, limit=0, concurrency=0)


@pytest.mark.parametrize("budget", [1, 7, 50, 1000])
@pytest.mark.parametrize(
    "text", ["plain words " * 50, '\x1b[31m"C:\\tmp"\n' * 50, "\x00" * 400, "äöü€" * 100]
)
def test_an_excerpt_keeps_to_the_budget_as_the_model_reads_it(text, budget):
    part = localmodel.excerpt(text, budget)
    assert text.startswith(part)
    assert len(json.dumps(part, ensure_ascii=False)) - 2 <= budget
    # Nothing is given away: one more character might take six in JSON, but not much more.
    if part != text:
        assert len(json.dumps(part, ensure_ascii=False)) - 2 > budget - 6


def test_the_items_of_a_request_name_the_shortened_prompts():
    budget = localmodel.item_chars(2)
    encoded, shortened = localmodel.request_items([(4, "x" * budget), (6, "ü\n" * budget)])
    assert shortened == {6}
    items = json.loads(encoded)
    assert [item["id"] for item in items] == [4, 6]
    assert items[0]["text"] == "x" * budget
    # Two characters, but three in JSON: a line break is written as a backslash and an n.
    assert items[1]["text"] == "ü\n" * (budget // 3)
    assert "ü" in encoded


def _reply(monkeypatch, **answer):
    body = json.dumps({"response": '{"labels": ["I"]}', **answer}).encode()
    monkeypatch.setattr(
        localmodel, "_open", lambda request, timeout: contextlib.closing(io.BytesIO(body))
    )


def test_an_answer_to_a_request_that_did_not_fit_is_refused(monkeypatch):
    payload = {"options": {"num_predict": 400}}
    _reply(monkeypatch, prompt_eval_count=localmodel.CONTEXT_TOKENS - 400)
    assert localmodel.generate(payload, "http://127.0.0.1:1/") == {"labels": ["I"]}
    _reply(monkeypatch, prompt_eval_count=localmodel.CONTEXT_TOKENS - 399)
    with pytest.raises(
        localmodel.RequestTooLong, match="7793 tokens did not fit the context window"
    ):
        localmodel.generate(payload, "http://127.0.0.1:1/")


def _failing(monkeypatch, error):
    """Let every request fail, and return the list of waits between the attempts."""
    waits = []

    def fail(request, timeout):
        raise error()

    monkeypatch.setattr(localmodel, "_open", fail)
    monkeypatch.setattr(localmodel.time, "sleep", waits.append)
    return waits


def _http_error(code, body):
    return lambda: urllib.error.HTTPError(
        "http://127.0.0.1:1/", code, "Reason", http.client.HTTPMessage(), io.BytesIO(body)
    )


@pytest.mark.parametrize(
    ("code", "body", "message", "waits"),
    [
        (404, b'{"error": "model x not found"}', "answered HTTP 404: model x not found", []),
        (400, b"<html>", "answered HTTP 400: Reason", []),
        (400, b"[]", "answered HTTP 400: Reason", []),
        (500, b"{}", "answered HTTP 500: Reason", [2.0, 4.0]),
    ],
)
def test_an_http_error_is_explained_and_only_a_server_fault_is_retried(
    monkeypatch, code, body, message, waits
):
    seen = _failing(monkeypatch, _http_error(code, body))
    with pytest.raises(localmodel.EndpointUnavailable, match=message):
        localmodel.generate({}, "http://127.0.0.1:1/")
    assert seen == waits


def test_a_reply_that_breaks_off_is_retried(monkeypatch):
    seen = _failing(monkeypatch, lambda: http.client.IncompleteRead(b"{"))
    with pytest.raises(localmodel.EndpointUnavailable, match="did not answer after 3 attempts"):
        localmodel.generate({}, "http://127.0.0.1:1/")
    assert seen == [2.0, 4.0]


def test_a_request_is_sent_as_json_and_names_its_endpoint_in_errors(monkeypatch):
    seen = []

    def answer(request, timeout):
        seen.append((request.full_url, request.get_header("Content-type"), timeout))
        return contextlib.closing(io.BytesIO(b"{}"))

    monkeypatch.setattr(localmodel, "_open", answer)
    with pytest.raises(localmodel.EndpointUnavailable, match="^http://127.0.0.1:1/ sent no"):
        localmodel.generate({}, "http://127.0.0.1:1/")
    assert seen == [("http://127.0.0.1:1/", "application/json", 300)]


def test_an_unanswered_request_ends_after_its_timeout():
    with _server() as silent:
        silent.RequestHandlerClass = type(
            "Silent", (_Recorder,), {"do_POST": lambda self: time.sleep(0.5)}
        )
        request = urllib.request.Request(f"http://127.0.0.1:{silent.server_port}/", data=b"{}")
        with pytest.raises(TimeoutError):
            localmodel._open(request, 0.05)


def test_no_more_batches_run_at_once_than_asked_for():
    running, most = set(), []
    lock = threading.Lock()

    def work(batch):
        with lock:
            running.add(batch[0])
            most.append(len(running))
        time.sleep(0.02)
        with lock:
            running.remove(batch[0])
        return batch[0]

    assert localmodel.map_batches([[n] for n in range(12)], work, 2) == list(range(12))
    assert max(most) == 2


def _payload(items):
    return {"prompt": "\n" + items}


def test_a_text_below_the_budget_is_shortened_at_once_when_it_does_not_fit(dense_model):
    sent = dense_model(2, "labels", "I")
    answer = localmodel.ask([(1, "0" * 10_000)], _payload, "http://127.0.0.1:1/")
    assert answer == ({"labels": ["I"]}, {1})
    # Half of the 10,023 characters of the JSON, then half of that budget.
    assert sent == [[10_000], [5_011], [2_505]]


def test_a_batch_that_does_not_fit_is_left_to_the_caller(dense_model):
    sent = dense_model(2, "labels", "I")
    rows = [(1, "0" * 3_000), (2, "1" * 3_000)]
    with pytest.raises(localmodel.RequestTooLong, match="^the request of 12000 tokens did not"):
        localmodel.ask(rows, _payload, "http://127.0.0.1:1/")
    assert sent == [[3_000, 3_000]]
