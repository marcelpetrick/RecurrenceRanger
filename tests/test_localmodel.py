import contextlib
import http.server
import io
import json
import threading
import time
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
