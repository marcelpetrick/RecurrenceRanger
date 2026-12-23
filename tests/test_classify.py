import json
import sqlite3

import pytest

from recurrence_ranger import classify, localmodel


def test_relevance_classification_resumes_without_repeating_work(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,?)",
            [(1, "add tests", "human"), (2, "weather", "human"), (3, "attachment", "uncertain")],
        )
    calls = []

    def fake_request(rows, model, endpoint):
        calls.append([row[0] for row in rows])
        return {1: ("software_instruction", 0), 2: ("nonsoftware", 0)}

    monkeypatch.setattr(classify, "_request", fake_request)
    first = classify.classify(path)
    second = classify.classify(path)
    assert first["remaining"] == second["remaining"] == 0
    assert calls == [[1, 2]]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT label FROM relevance ORDER BY prompt_id").fetchall() == [
            ("software_instruction",),
            ("nonsoftware",),
        ]


def test_bad_model_output_is_isolated_to_one_prompt(monkeypatch):
    def fake_request(rows, model, endpoint):
        if any(row_id == 2 for row_id, _ in rows):
            raise ValueError("bad model output")
        return {row_id: ("software_instruction", 0) for row_id, _ in rows}

    monkeypatch.setattr(classify, "_request", fake_request)
    labels = classify._classify_rows([(1, "tests"), (2, "hostile text"), (3, "CI")], "m", "e")
    assert labels == {
        1: ("software_instruction", 0, None),
        2: ("uncertain", 0, "model output error: ValueError"),
        3: ("software_instruction", 0, None),
    }


def test_exact_short_inputs_skip_the_model(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,?)",
            [(1, "/exit", "human"), (2, "continue", "human")],
        )

    def should_not_run(*args):
        raise AssertionError("model should not run for exact short inputs")

    monkeypatch.setattr(classify, "_request", should_not_run)
    summary = classify.classify(path)
    assert summary["remaining"] == 0
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT label FROM relevance ORDER BY prompt_id").fetchall() == [
            ("nonsoftware",),
            ("uncertain",),
        ]


def test_local_request_batches_prompts_and_maps_codes(local_model):
    sent = local_model({"labels": ["I", "N"]})
    labels = classify._request(
        [(7, "add tests"), (9, "x" * (localmodel.REQUEST_CHARS + 1))],
        "qwen3.5:4b",
        "http://127.0.0.1:11434/api/generate",
    )
    assert labels == {7: ("software_instruction", 0), 9: ("nonsoftware", 1)}
    payload = sent[0]["payload"]
    assert sent[0]["url"] == "http://127.0.0.1:11434/api/generate"
    assert payload["model"] == "qwen3.5:4b"
    assert payload["stream"] is False
    assert payload["options"]["temperature"] == 0
    assert payload["format"]["required"] == ["labels"]
    labels_schema = payload["format"]["properties"]["labels"]
    assert (labels_schema["minItems"], labels_schema["maxItems"]) == (2, 2)
    items = json.loads(payload["prompt"][payload["prompt"].index("\n[") + 1 :])
    assert [item["id"] for item in items] == [7, 9]
    assert len(items[1]["text"]) == localmodel.item_chars(2)


def test_a_short_label_list_is_rejected(local_model):
    local_model({"labels": ["I"]})
    with pytest.raises(ValueError, match="wrong number of labels"):
        classify._request(
            [(1, "one"), (2, "two")], "qwen3.5:4b", "http://127.0.0.1:11434/api/generate"
        )


def test_truncated_prompts_are_recorded_as_truncated(tmp_path, local_model):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.execute(
            "INSERT INTO prompts VALUES (1,?,'human')",
            ("y" * (localmodel.item_chars(1) + 1),),
        )
    local_model({"labels": ["I"]})
    assert classify.classify(path)["classified_this_run"] == 1
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT truncated FROM relevance").fetchone() == (1,)


def test_classification_stops_at_the_requested_limit(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,'human')", [(1, "add tests"), (2, "add CI")]
        )
    monkeypatch.setattr(
        classify,
        "_request",
        lambda rows, model, endpoint: {row_id: ("software_instruction", 0) for row_id, _ in rows},
    )
    summary = classify.classify(path, batch_size=1, limit=1)
    assert (summary["classified_this_run"], summary["remaining"]) == (1, 1)


def test_an_older_relevance_table_gains_the_note_column(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.execute(
            """CREATE TABLE relevance (
                 prompt_id INTEGER PRIMARY KEY, label TEXT NOT NULL, model TEXT NOT NULL,
                 prompt_version INTEGER NOT NULL, classified_at TEXT NOT NULL,
                 truncated INTEGER NOT NULL DEFAULT 0)"""
        )
        db.execute("INSERT INTO prompts VALUES (1,'/exit','human')")
    monkeypatch.setattr(classify, "_request", lambda *args: {})
    assert classify.classify(path)["exact_short_inputs"] == 1
    with sqlite3.connect(path) as db:
        assert "note" in {row[1] for row in db.execute("PRAGMA table_info(relevance)")}


def test_classification_rejects_unsafe_settings_and_missing_corpora(tmp_path):
    with pytest.raises(ValueError, match="local loopback"):
        classify.classify(tmp_path / "corpus.sqlite3", endpoint="http://example.com/api/generate")
    with pytest.raises(ValueError, match="batch size"):
        classify.classify(tmp_path / "corpus.sqlite3", batch_size=0)
    with pytest.raises(FileNotFoundError):
        classify.classify(tmp_path / "missing.sqlite3")


def test_command_line_reports_label_counts(tmp_path, monkeypatch, capsys):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.execute("INSERT INTO prompts VALUES (1,'add tests','human')")
    monkeypatch.setattr(
        classify,
        "_request",
        lambda rows, model, endpoint: {row_id: ("software_instruction", 0) for row_id, _ in rows},
    )
    assert (
        classify.main(
            [
                str(path),
                "--batch-size",
                "2",
                "--limit",
                "5",
                "--endpoint",
                "http://127.0.0.1:9/api/generate",
            ]
        )
        == 0
    )
    printed = capsys.readouterr().out
    assert json.loads(printed[printed.index("{\n") :])["labels"] == [["software_instruction", 1]]


def test_an_unreachable_endpoint_leaves_prompts_unlabelled(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.execute("INSERT INTO prompts VALUES (1,'add tests','human')")

    def dead_endpoint(rows, model, endpoint):
        raise localmodel.EndpointUnavailable("http://127.0.0.1:1/api/generate did not answer")

    monkeypatch.setattr(classify, "_request", dead_endpoint)
    with pytest.raises(localmodel.EndpointUnavailable):
        classify.classify(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM relevance").fetchone() == (0,)


def test_the_command_reports_an_unreachable_endpoint(tmp_path, monkeypatch, capsys):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.execute("INSERT INTO prompts VALUES (1,'add tests','human')")

    def dead_endpoint(rows, model, endpoint):
        raise localmodel.EndpointUnavailable("no model listening")

    monkeypatch.setattr(classify, "_request", dead_endpoint)
    assert classify.main([str(path)]) == 1
    assert "no model listening" in capsys.readouterr().err


def test_concurrent_batches_are_all_recorded(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,'human')",
            [(number, f"add feature {number}") for number in range(1, 9)],
        )
    seen = []

    def fake_request(rows, model, endpoint):
        seen.append(tuple(row_id for row_id, _ in rows))
        return {row_id: ("software_instruction", 0) for row_id, _ in rows}

    monkeypatch.setattr(classify, "_request", fake_request)
    summary = classify.classify(path, batch_size=2, concurrency=4)
    assert summary["remaining"] == 0
    assert sorted(seen) == [(1, 2), (3, 4), (5, 6), (7, 8)]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM relevance").fetchone() == (8,)


def test_concurrency_must_be_positive(tmp_path):
    with pytest.raises(ValueError, match="concurrency must be positive"):
        classify.classify(tmp_path / "corpus.sqlite3", concurrency=0)


def test_the_answer_schema_demands_one_label_per_prompt():
    schema = classify._format(3)["properties"]["labels"]
    assert (schema["minItems"], schema["maxItems"]) == (3, 3)
    assert set(schema["items"]["enum"]) == set(classify.LABELS)


def test_a_repeated_text_is_asked_once_and_labelled_alike(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,'human')",
            [(1, "add tests"), (2, "weather"), (3, "add tests"), (4, "add tests"), (5, "weather")],
        )
    calls = []

    def fake_request(rows, model, endpoint):
        calls.append([row_id for row_id, _ in rows])
        return {
            row_id: ("software_instruction" if "tests" in text else "nonsoftware", 0)
            for row_id, text in rows
        }

    monkeypatch.setattr(classify, "_request", fake_request)
    # Two prompts per round, so repeats arrive both within a round and in later rounds.
    summary = classify.classify(path, batch_size=2, concurrency=1)
    assert calls == [[1, 2]]
    assert summary["reused_same_text"] == 3
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT prompt_id,label,note FROM relevance ORDER BY prompt_id"
        ).fetchall() == [
            (1, "software_instruction", None),
            (2, "nonsoftware", None),
            (3, "software_instruction", None),
            (4, "software_instruction", None),
            (5, "nonsoftware", None),
        ]


def test_an_earlier_answer_is_reused_only_from_the_same_model_and_without_error(
    tmp_path, monkeypatch
):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,'human')",
            [
                (1, "add tests"),
                (2, "add CI"),
                (3, "add docs"),
                (4, "add tests"),
                (5, "add CI"),
                (6, "add docs"),
            ],
        )
    with sqlite3.connect(path) as db:
        classify.derived.create(db, classify.derived.RELEVANCE)
        db.executemany(
            "INSERT INTO relevance VALUES (?,?,?,?,'earlier',?,?)",
            [
                (1, "software_instruction", "qwen3.5:4b", classify.PROMPT_VERSION, 1, None),
                (
                    2,
                    "uncertain",
                    "qwen3.5:4b",
                    classify.PROMPT_VERSION,
                    0,
                    "model output error: KeyError",
                ),
                (3, "software_other", "another-model", classify.PROMPT_VERSION, 0, None),
            ],
        )
    calls = []

    def fake_request(rows, model, endpoint):
        calls.append([row_id for row_id, _ in rows])
        return {row_id: ("software_instruction", 0) for row_id, _ in rows}

    monkeypatch.setattr(classify, "_request", fake_request)
    summary = classify.classify(path)
    assert (summary["reused_same_text"], summary["model_errors"]) == (2, 0)
    assert calls == [[2, 6]]
    with sqlite3.connect(path) as db:
        # The reused answer keeps its truncation flag; the failed and foreign ones are asked.
        assert db.execute(
            "SELECT prompt_id,label,model,truncated FROM relevance WHERE prompt_id!=3 "
            "ORDER BY prompt_id"
        ).fetchall() == [
            (1, "software_instruction", "qwen3.5:4b", 1),
            (2, "software_instruction", "qwen3.5:4b", 0),
            (4, "software_instruction", "qwen3.5:4b", 1),
            (5, "software_instruction", "qwen3.5:4b", 0),
            (6, "software_instruction", "qwen3.5:4b", 0),
        ]


def test_a_failed_answer_is_not_reused_for_a_later_repeat(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,'human')", [(1, "add tests"), (2, "add tests")]
        )
    calls = []

    def fails_once(rows, model, endpoint):
        calls.append([row_id for row_id, _ in rows])
        if len(calls) == 1:
            raise ValueError("model returned wrong number of labels")
        return {row_id: ("software_instruction", 0) for row_id, _ in rows}

    monkeypatch.setattr(classify, "_request", fails_once)
    summary = classify.classify(path, batch_size=1, concurrency=1)
    assert (summary["reused_same_text"], summary["model_errors"]) == (0, 1)
    assert calls == [[1], [2]]
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT prompt_id,label,note FROM relevance ORDER BY prompt_id"
        ).fetchall() == [
            (1, "uncertain", "model output error: ValueError"),
            (2, "software_instruction", None),
        ]


def test_a_prompt_seen_whole_after_a_split_is_not_marked_as_truncated(monkeypatch):
    """A batch is split after a bad answer, and the halves have more room for each prompt."""
    long = "z" * (localmodel.item_chars(4) + 1)
    seen = []

    def answer(payload, endpoint):
        items = json.loads(payload["prompt"][payload["prompt"].index("\n[") + 1 :])
        seen.append([len(item["text"]) for item in items])
        return {"labels": ["I"] * (len(items) if len(items) < 4 else 1)}

    monkeypatch.setattr(localmodel, "generate", answer)
    rows = [(1, long), (2, "a"), (3, "b"), (4, "c")]
    assert classify._classify_rows(rows, "m", "e") == {
        row_id: ("software_instruction", 0, None) for row_id, _ in rows
    }
    assert seen == [[len(long) - 1, 1, 1, 1], [len(long), 1], [1, 1]]


def test_the_whole_request_is_what_the_model_needs(local_model):
    sent = local_model({"labels": ["N", "I"]})
    classify._request([(7, "eins ü"), (9, "zwei")], "m", "http://127.0.0.1:1/")
    [request] = sent
    assert request["payload"] == {
        "model": "m",
        "prompt": classify.INSTRUCTION
        + '\n[{"id": 7, "text": "eins ü"}, {"id": 9, "text": "zwei"}]',
        "stream": False,
        "think": False,
        "format": {
            "type": "object",
            "properties": {
                "labels": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 2,
                    "items": {"type": "string", "enum": list(classify.LABELS)},
                }
            },
            "required": ["labels"],
        },
        "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 100},
    }


def test_progress_and_reuse_add_up_over_several_rounds(tmp_path, monkeypatch, capsys):
    path = tmp_path / "corpus.sqlite3"
    texts = ["a", "b", "a", "c", "b", "d", "a"]
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany("INSERT INTO prompts VALUES (?,?,'human')", enumerate(texts, start=1))
    asked = []

    def answer(rows, model, endpoint):
        asked.append((model, endpoint, [text for _, text in rows]))
        return {row_id: ("nonsoftware", 0) for row_id, _ in rows}

    monkeypatch.setattr(classify, "_request", answer)
    options = {"model": "m", "endpoint": "http://127.0.0.1:1/", "batch_size": 1}
    summary = classify.classify(path, **options, concurrency=2, limit=6)
    assert summary["classified_this_run"] == 6
    assert summary["reused_same_text"] == 2
    assert summary["remaining"] == 1
    assert sorted(asked) == [("m", "http://127.0.0.1:1/", [text]) for text in "abcd"]
    progress = [json.loads(text) for text in capsys.readouterr().out.splitlines()]
    assert progress == [{"classified": n, "last_prompt_id": n} for n in (2, 4, 6)]


def test_an_answer_to_an_earlier_request_version_is_asked_again(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    old, new = classify.PROMPT_VERSION - 1, classify.PROMPT_VERSION
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,'human')",
            [(1, "add tests"), (2, "add tests"), (3, "add CI"), (4, "add docs"), (5, "add C4")],
        )
        classify.derived.create(db, classify.derived.RELEVANCE)
        db.executemany(
            "INSERT INTO relevance VALUES (?,'software_other',?,?,'earlier',0,NULL)",
            [(1, "m", old), (3, "deterministic", old), (4, "manual", old), (5, "m", new)],
        )
    asked = []

    def answer(rows, model, endpoint):
        asked.append(list(rows))
        return {row_id: ("software_instruction", 0) for row_id, _ in rows}

    monkeypatch.setattr(classify, "_request", answer)
    summary = classify.classify(path, model="m")
    assert (summary["classified_this_run"], summary["reused_same_text"]) == (2, 1)
    assert asked == [[(1, "add tests")]]
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT prompt_id,label,model,prompt_version FROM relevance ORDER BY prompt_id"
        ).fetchall() == [
            (1, "software_instruction", "m", new),
            (2, "software_instruction", "m", new),
            (3, "software_other", "deterministic", old),
            (4, "software_other", "manual", old),
            (5, "software_other", "m", new),
        ]


CURRENT = classify.PROMPT_VERSION
FAILED = f"{classify.derived.MODEL_ERROR} KeyError"


@pytest.mark.parametrize(
    ("text", "stored", "recall_is_kept"),
    [
        # Nothing to do: the label is current, also one that an exact rule sets again.
        ("add tests", ("nonsoftware", "m", CURRENT, None), True),
        ("add tests", ("nonsoftware", "manual", CURRENT - 1, None), True),
        ("continue", ("uncertain", "deterministic", CURRENT, "exact short input"), True),
        # A label is new, removed or replaced.
        ("add tests", None, False),
        ("continue", None, False),
        ("add tests", ("nonsoftware", "m", CURRENT - 1, None), False),
        ("add tests", ("uncertain", "m", CURRENT, FAILED), False),
        ("continue", ("software_instruction", "m", CURRENT, None), False),
    ],
)
def test_a_recall_result_is_dropped_only_when_a_label_changes(
    tmp_path, monkeypatch, text, stored, recall_is_kept
):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.execute("INSERT INTO prompts VALUES (1,?,'human')", (text,))
        classify.derived.create(db, classify.derived.RELEVANCE, classify.derived.RECALL_CANDIDATES)
        db.execute("INSERT INTO recall_candidates VALUES (1,'tests',1)")
        if stored:
            label, model, version, note = stored
            db.execute(
                "INSERT INTO relevance VALUES (1,?,?,?,'earlier',0,?)",
                (label, model, version, note),
            )
    monkeypatch.setattr(classify, "_request", lambda *args: {1: ("nonsoftware", 0)})
    classify.classify(path, model="m")
    with sqlite3.connect(path) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        if recall_is_kept:
            assert tables.fetchall() == [("prompts",), ("recall_candidates",), ("relevance",)]
            assert db.execute("SELECT * FROM recall_candidates").fetchall() == [(1, "tests", 1)]
        else:
            assert tables.fetchall() == [("prompts",), ("relevance",)]


def test_one_changed_short_input_among_others_drops_the_recall_result(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany("INSERT INTO prompts VALUES (?,'continue','human')", [(1,), (2,)])
        classify.derived.create(db, classify.derived.RELEVANCE, classify.derived.RECALL_CANDIDATES)
        db.executemany(
            "INSERT INTO relevance VALUES (?,?,'m',?,'earlier',0,NULL)",
            [(1, "software_instruction", CURRENT), (2, "uncertain", CURRENT)],
        )
    assert classify.classify(path)["labels"] == [("uncertain", 2)]
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall() == [("prompts",), ("relevance",)]


def test_an_interrupted_run_drops_the_recall_result_with_the_outdated_labels(tmp_path, monkeypatch):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.execute("INSERT INTO prompts VALUES (1,'add tests','human')")
        classify.derived.create(db, classify.derived.RELEVANCE, classify.derived.RECALL_CANDIDATES)
        db.execute(
            "INSERT INTO relevance VALUES (1,'nonsoftware','m',?,'earlier',0,NULL)", (CURRENT - 1,)
        )

    def dead_endpoint(rows, model, endpoint):
        raise localmodel.EndpointUnavailable("no model listening")

    monkeypatch.setattr(classify, "_request", dead_endpoint)
    with pytest.raises(localmodel.EndpointUnavailable):
        classify.classify(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM relevance").fetchall() == []
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall() == [("prompts",), ("relevance",)]


def test_a_dense_prompt_is_labelled_from_the_start_that_fits(tmp_path, dense_model):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,'human')", [(1, "0" * 30_000), (2, "add tests")]
        )
    sent = dense_model(2, "labels", "I")
    summary = classify.classify(path, model="m", concurrency=1)
    assert (summary["model_errors"], summary["remaining"]) == (0, 0)
    # The batch is split first, so the other prompt loses nothing to the dense one.
    assert sent == [[12_000, 9], [24_000], [12_000], [6_000], [3_000], [9]]
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT prompt_id,label,model,truncated,note FROM relevance ORDER BY prompt_id"
        ).fetchall() == [
            (1, "software_instruction", "m", 1, None),
            (2, "software_instruction", "m", 0, None),
        ]


def test_a_prompt_that_never_fits_is_recorded_as_too_long(dense_model):
    sent = dense_model(100, "labels", "I")
    assert classify._classify_rows([(1, "0" * 30_000)], "m", "http://127.0.0.1:1/") == {
        1: ("uncertain", 0, "model output error: RequestTooLong")
    }
    assert sent == [[24_000], [12_000], [6_000], [3_000], [1_500], [1_200]]


@pytest.mark.parametrize(
    ("text", "label", "version", "note"),
    [
        ("continue", "software_instruction", CURRENT, None),
        ("continue", "software_instruction", CURRENT - 1, "checked"),
        # The rule would choose the same label, but the decision stays one made by hand.
        ("continue", "uncertain", CURRENT, "checked"),
        (" /EXIT ", "software_other", CURRENT, None),
        # The note of the failed answer that was corrected by hand is still there.
        ("continue", "nonsoftware", CURRENT, FAILED),
        ("add tests", "nonsoftware", CURRENT, FAILED),
    ],
)
def test_a_label_set_by_hand_survives_another_run(
    tmp_path, monkeypatch, text, label, version, note
):
    path = tmp_path / "corpus.sqlite3"
    stored = (1, label, "manual", version, "earlier", 1, note)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.execute("INSERT INTO prompts VALUES (1,?,'human')", (text,))
        classify.derived.create(db, classify.derived.RELEVANCE, classify.derived.RECALL_CANDIDATES)
        db.execute("INSERT INTO recall_candidates VALUES (1,'tests',1)")
        db.execute("INSERT INTO relevance VALUES (?,?,?,?,?,?,?)", stored)
    monkeypatch.setattr(classify, "_request", lambda *args: pytest.fail("the model was asked"))
    assert classify.classify(path) == {
        "classified_this_run": 0,
        "reused_same_text": 0,
        "model_errors": 0,
        "exact_short_inputs": 0,
        "labels": [(label, 1)],
        "remaining": 0,
    }
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM relevance").fetchall() == [stored]
        assert db.execute("SELECT * FROM recall_candidates").fetchall() == [(1, "tests", 1)]


def test_the_exact_rule_replaces_only_labels_not_set_by_hand(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT)")
        db.executemany("INSERT INTO prompts VALUES (?,'continue','human')", [(1,), (2,), (3,)])
        classify.derived.create(db, classify.derived.RELEVANCE, classify.derived.RECALL_CANDIDATES)
        db.executemany(
            "INSERT INTO relevance VALUES (?,'nonsoftware',?,?,'earlier',0,NULL)",
            [(1, "manual", CURRENT), (2, "m", CURRENT)],
        )
    assert classify.classify(path)["exact_short_inputs"] == 2
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT prompt_id,label,model,note FROM relevance ORDER BY prompt_id"
        ).fetchall() == [
            (1, "nonsoftware", "manual", None),
            (2, "uncertain", "deterministic", "exact short input"),
            (3, "uncertain", "deterministic", "exact short input"),
        ]
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='recall_candidates'"
        ).fetchone()
