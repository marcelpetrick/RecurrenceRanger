import contextlib
import io
import json

import pytest

from recurrence_ranger import localmodel


@pytest.fixture(autouse=True)
def _no_profiles_of_the_caller(monkeypatch):
    """Keep the tests away from the real transcripts that these variables point to."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)


@pytest.fixture
def local_model(monkeypatch):
    """Answer local Ollama generate calls with canned responses and record what was sent."""
    sent = []

    def install(*responses):
        answers = list(responses)

        def fake_urlopen(request, timeout=None):
            sent.append(
                {
                    "url": request.full_url,
                    "payload": json.loads(request.data),
                    "timeout": timeout,
                }
            )
            body = answers.pop(0) if len(answers) > 1 else answers[0]
            encoded = json.dumps({"response": json.dumps(body)}).encode()
            return contextlib.closing(io.BytesIO(encoded))

        monkeypatch.setattr(localmodel, "_open", fake_urlopen)
        return sent

    return install


@pytest.fixture
def dense_model(monkeypatch):
    """Answer like a model that needs a given number of tokens for each character.

    Returns the lengths of the prompt texts in every request, in the order they were sent.
    """

    def install(tokens_per_char, key, value):
        sent = []

        def fake_urlopen(request, timeout=None):
            prompt = json.loads(request.data)["prompt"]
            items = json.loads(prompt[prompt.index("\n[") + 1 :])
            lengths = [len(item["text"]) for item in items]
            sent.append(lengths)
            body = {
                "response": json.dumps({key: [value] * len(items)}),
                "prompt_eval_count": sum(lengths) * tokens_per_char,
            }
            return contextlib.closing(io.BytesIO(json.dumps(body).encode()))

        monkeypatch.setattr(localmodel, "_open", fake_urlopen)
        return sent

    return install
