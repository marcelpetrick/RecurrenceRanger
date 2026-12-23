"""Decisions made by hand survive every stage, whatever state the decision beside them is in."""

import json
import sqlite3

import pytest

from recurrence_ranger import classify, derived, extract, recall, report
from recurrence_ranger import corpus as corpus_module
from recurrence_ranger.capture import Collector
from recurrence_ranger.corpus import derive
from recurrence_ranger.sources import Source
from recurrence_ranger.store import Store

LABEL_VERSION = classify.PROMPT_VERSION
REVIEW_VERSION = extract.EXTRACTOR_VERSION
FAILED = f"{derived.MODEL_ERROR} KeyError"
# The model, version and note of a decision in each state; the versions count from the current.
STATES = {
    "missing": None,
    "manual": ("manual", -1, "checked"),
    "current": ("qwen", 0, None),
    "outdated": ("qwen", -1, None),
    "failed": ("qwen", 0, FAILED),
}
EVERY_LABEL = pytest.mark.parametrize("label", STATES)
EVERY_REVIEW = pytest.mark.parametrize("review", STATES)


def _turn(number, text, content=None, minute=None):
    return {
        "type": "user",
        "sessionId": "s",
        "uuid": f"u{number}",
        "timestamp": f"2026-09-22T10:{minute or number:02}:00Z",
        "cwd": "/work/project",
        "message": {"role": "user", "content": content or text},
    }


def _corpus(tmp_path, *turns):
    """Derive a corpus with one prompt for each turn, and the tables of the model stages."""
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(b"".join(json.dumps(turn).encode() + b"\n" for turn in turns))
    raw, corpus = tmp_path / "raw.sqlite3", tmp_path / "corpus.sqlite3"
    store = Store(raw)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    derive(raw, corpus)
    with sqlite3.connect(corpus) as db:
        derived.create(db, *derived.MODEL_TABLES)
    return raw, corpus


def _label(db, prompt_id, state, label="software_instruction"):
    if STATES[state]:
        model, version, note = STATES[state]
        row = (prompt_id, label, model, LABEL_VERSION + version, "earlier", 0, note)
        db.execute("INSERT INTO relevance VALUES (?,?,?,?,?,?,?)", row)


def _review(db, prompt_id, state, *themes):
    if STATES[state]:
        model, version, note = STATES[state]
        row = (prompt_id, model, REVIEW_VERSION + version, "earlier", note)
        db.execute("INSERT INTO extraction_reviews VALUES (?,?,?,?,?)", row)
        # A failed answer has no themes.
        if state != "failed":
            db.executemany(
                "INSERT INTO guideline_occurrences VALUES (?,?)",
                [(prompt_id, theme) for theme in themes],
            )


def _rows(corpus, query):
    db = sqlite3.connect(corpus)
    try:
        return db.execute(query).fetchall()
    finally:
        db.close()


LABELS = "SELECT prompt_id,label,model FROM relevance ORDER BY prompt_id"
REVIEWS = "SELECT prompt_id,model FROM extraction_reviews ORDER BY prompt_id"
THEMES = "SELECT prompt_id,theme FROM guideline_occurrences ORDER BY prompt_id,theme"


@EVERY_LABEL
@EVERY_REVIEW
def test_a_derivation_carries_labels_and_reviews_independently(tmp_path, label, review):
    raw, corpus = _corpus(tmp_path, _turn(1, "please add tests"))
    with sqlite3.connect(corpus) as db:
        _label(db, 1, label)
        _review(db, 1, review, "TESTS", "UX")
        labels = db.execute("SELECT * FROM relevance").fetchall()
        reviews = db.execute("SELECT * FROM extraction_reviews").fetchall()
    kept = {"manual", "current"}
    summary = derive(raw, corpus, carry_labels=True)
    assert summary["carried_decisions"] == int(label in kept or review in kept)
    if not {label, review} & kept:
        assert summary["manual_decisions_left_out"] == 0
        assert _rows(corpus, "SELECT name FROM sqlite_master WHERE name='relevance'") == []
        return
    assert _rows(corpus, "SELECT * FROM relevance") == (labels if label in kept else [])
    assert _rows(corpus, "SELECT * FROM extraction_reviews") == (reviews if review in kept else [])
    assert _rows(corpus, THEMES) == ([(1, "TESTS"), (1, "UX")] if review in kept else [])


def test_reviews_are_carried_from_a_corpus_without_labels(tmp_path):
    raw, corpus = _corpus(tmp_path, _turn(1, "please add tests"))
    with sqlite3.connect(corpus) as db:
        db.execute("DROP TABLE relevance")
        _review(db, 1, "manual", "TESTS")
    assert derive(raw, corpus, carry_labels=True)["carried_decisions"] == 1
    assert _rows(corpus, LABELS) == []
    assert _rows(corpus, REVIEWS) == [(1, "manual")]
    assert _rows(corpus, THEMES) == [(1, "TESTS")]


def test_a_decision_by_hand_goes_before_one_of_the_model_for_the_same_text(tmp_path):
    raw, corpus = _corpus(tmp_path, *(_turn(number, "do it like that") for number in (1, 2, 3)))
    with sqlite3.connect(corpus) as db:
        _label(db, 1, "current", "nonsoftware")
        _label(db, 2, "manual", "software_instruction")
        _review(db, 1, "current", "UX")
        _review(db, 3, "manual", "TESTS")
    assert derive(raw, corpus, carry_labels=True)["carried_decisions"] == 3
    assert _rows(corpus, LABELS) == [(n, "software_instruction", "manual") for n in (1, 2, 3)]
    assert _rows(corpus, REVIEWS) == [(n, "manual") for n in (1, 2, 3)]
    assert _rows(corpus, THEMES) == [(n, "TESTS") for n in (1, 2, 3)]


@pytest.mark.parametrize("minute", [None, 7])
def test_two_decisions_by_hand_for_the_same_text_stay_with_their_prompts(tmp_path, minute):
    # The prompts differ in their times, or only in their order.
    turns = [_turn(number, "do it like that", minute=minute) for number in (1, 2, 3)]
    raw, corpus = _corpus(tmp_path, *turns)
    with sqlite3.connect(corpus) as db:
        _label(db, 2, "manual", "software_instruction")
        _label(db, 3, "manual", "nonsoftware")
        _review(db, 2, "manual", "TESTS")
        _review(db, 3, "manual")
    summary = derive(raw, corpus, carry_labels=True)
    assert (summary["carried_decisions"], summary["manual_decisions_left_out"]) == (3, 0)
    # The first prompt has no decision of its own and takes the earliest one.
    assert _rows(corpus, LABELS) == [
        (1, "software_instruction", "manual"),
        (2, "software_instruction", "manual"),
        (3, "nonsoftware", "manual"),
    ]
    assert _rows(corpus, THEMES) == [(1, "TESTS"), (2, "TESTS")]


def test_only_decisions_by_hand_are_carried_to_a_prompt_of_uncertain_authorship(tmp_path):
    def attached(text):
        return [{"type": "image"}, {"type": "text", "text": text}]

    raw, corpus = _corpus(
        tmp_path,
        _turn(1, "add tests", attached("add tests")),
        _turn(2, "add docs", attached("add docs")),
    )
    assert _rows(corpus, "SELECT DISTINCT authorship FROM prompts") == [("uncertain",)]
    with sqlite3.connect(corpus) as db:
        for prompt_id, state in ((1, "manual"), (2, "current")):
            _label(db, prompt_id, state)
            _review(db, prompt_id, state, "TESTS")
    assert derive(raw, corpus, carry_labels=True)["carried_decisions"] == 1
    assert _rows(corpus, LABELS) == [(1, "software_instruction", "manual")]
    assert _rows(corpus, REVIEWS) == [(1, "manual")]
    assert _rows(corpus, THEMES) == [(1, "TESTS")]


def test_other_prompts_that_come_or_go_do_not_mix_up_decisions_by_hand(tmp_path):
    same = [_turn(number, "do it like that", minute=7) for number in (3, 4, 5)]
    others = [_turn(1, "add docs", minute=7), _turn(2, "do it like that", minute=5)]
    _, corpus = _corpus(tmp_path / "first", *others, *same[:2])
    with sqlite3.connect(corpus) as db:
        _label(db, 3, "manual", "software_instruction")
        _label(db, 4, "manual", "nonsoftware")
    # Two earlier prompts are gone, one with another text and one with another time, and the
    # same text was typed once more.
    raw, _ = _corpus(tmp_path / "second", *same)
    assert derive(raw, corpus, carry_labels=True)["manual_decisions_left_out"] == 0
    assert _rows(corpus, LABELS) == [
        (1, "software_instruction", "manual"),
        (2, "nonsoftware", "manual"),
        (3, "software_instruction", "manual"),
    ]


def test_decisions_by_hand_without_a_prompt_are_counted(tmp_path):
    raw, corpus = _corpus(tmp_path, *(_turn(n, text) for n, text in enumerate("aab", start=1)))
    with sqlite3.connect(corpus) as db:
        for prompt_id in (1, 2, 3):
            _label(db, prompt_id, "manual")
        _review(db, 2, "manual", "TESTS")
        _review(db, 3, "current", "UX")
    # Only the first prompt is left. Its own label goes before that of the repeat. The review
    # of the repeat applies to it, but is counted too, because its own prompt is gone.
    summary = derive(raw, corpus, 1, carry_labels=True)
    assert (summary["carried_decisions"], summary["manual_decisions_left_out"]) == (1, 3)
    assert _rows(corpus, LABELS) == [(1, "software_instruction", "manual")]
    assert _rows(corpus, THEMES) == [(1, "TESTS")]
    assert "manual_decisions_left_out" not in derive(raw, corpus)


def test_a_decision_by_hand_follows_a_prompt_from_the_history_to_its_transcript(tmp_path):
    raw, corpus = tmp_path / "raw.sqlite3", tmp_path / "corpus.sqlite3"
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True)
    first = _turn(7, "do it")
    second = {**_turn(9, "do it"), "timestamp": "2026-09-22T10:09:00.500Z"}
    history = {"display": "do it", "timestamp": 1790071740000, "sessionId": "s"}
    transcript.write_text(json.dumps(first) + "\n")
    (home / "history.jsonl").write_text(json.dumps(history) + "\n")
    store = Store(raw)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    derive(raw, corpus)
    with sqlite3.connect(corpus) as db:
        derived.create(db, *derived.MODEL_TABLES)
        _label(db, 1, "manual", "nonsoftware")
        _label(db, 2, "manual", "software_instruction")
    times = "SELECT timestamp FROM prompts ORDER BY id"
    assert _rows(corpus, times) == [("2026-09-22T10:07:00Z",), ("1790071740000",)]
    with transcript.open("a") as file:
        file.write(json.dumps(second) + "\n")
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    assert derive(raw, corpus, carry_labels=True)["manual_decisions_left_out"] == 0
    assert _rows(corpus, times) == [("2026-09-22T10:07:00Z",), ("2026-09-22T10:09:00.500Z",)]
    assert _rows(corpus, LABELS) == [
        (1, "nonsoftware", "manual"),
        (2, "software_instruction", "manual"),
    ]


def _time(seconds):
    """Write a time in the form of the history, or keep one that is no number."""
    return str(1790071200000 + round(seconds * 1000)) if isinstance(seconds, float) else seconds


@pytest.mark.parametrize(
    ("earlier", "now", "expected"),
    [
        # Each new prompt with the number of the earlier one that is the same prompt.
        pytest.param([0.0, 60.0], [0.0, 60.0], [1, 2], id="unchanged"),
        pytest.param([0.0, 60.0], [60.0, 120.0], [2, None], id="same time before closest"),
        pytest.param([0.0], [60.0], [1], id="a minute later"),
        pytest.param([60.0], [0.0], [1], id="a minute earlier"),
        pytest.param([0.0], [60.001], [None], id="more than a minute later"),
        pytest.param([60.001], [0.0], [None], id="more than a minute earlier"),
        pytest.param([0.0, 50.0], [45.0], [2], id="closest earlier prompt"),
        pytest.param([45.0], [0.0, 50.0], [None, 1], id="closest new prompt"),
        pytest.param([0.0, 0.0, 0.0], [0.5, 0.5, 0.5], [1, 2, 3], id="moved together"),
        pytest.param([0.0, 10.0], [30.0, 31.0], [1, 2], id="moved far but in order"),
        pytest.param([0.0, 10.0, 20.0], [12.0, 22.0, 32.0], [1, 2, 3], id="moved past others"),
        pytest.param([0.0, 100.0], [100.5, 1.0], [2, 1], id="captured in another order"),
        pytest.param([0.0, 0.0], [0.0, 3.0], [1, 2], id="one of two at the same time moved"),
        pytest.param([0.0, 300.0], [1.0, 200.0, 301.0], [1, None, 2], id="new one between"),
        pytest.param([None, None], [None, None, None], [1, 2, None], id="without a time"),
        pytest.param(["odd", None], [None, "odd"], [2, 1], id="unreadable time"),
        pytest.param([None, "odd", 0.0], [1.0, "other"], [3, None], id="no time to compare"),
    ],
)
def test_a_decision_by_hand_belongs_to_the_prompt_with_the_closest_time(
    tmp_path, earlier, now, expected
):
    def corpus_with(name, times):
        turns = [_turn(n, "do it") for n in range(1, len(times) + 1)]
        for turn, time in zip(turns, times, strict=True):
            turn["timestamp"] = _time(time)
        raw, corpus = _corpus(tmp_path / name, *turns)
        stored = _rows(corpus, "SELECT timestamp FROM prompts ORDER BY id")
        assert stored == [(_time(time),) for time in times]
        return raw, corpus

    _, corpus = corpus_with("earlier", earlier)
    with sqlite3.connect(corpus) as db:
        for number in range(1, len(earlier) + 1):
            _label(db, number, "manual")
            _review(db, number, "manual", f"THEME {number}")
        db.execute("UPDATE relevance SET classified_at='label '||prompt_id")
    raw, _ = corpus_with("now", now)
    summary = derive(raw, corpus, carry_labels=True)
    # A prompt without a decision of its own takes the earliest one.
    numbers = list(enumerate((number or 1 for number in expected), start=1))
    times = "SELECT prompt_id,classified_at FROM relevance ORDER BY prompt_id"
    assert _rows(corpus, times) == [(n, f"label {number}") for n, number in numbers]
    assert _rows(corpus, THEMES) == [(n, f"THEME {number}") for n, number in numbers]
    # The label and the review of each earlier prompt that is gone.
    gone = set(range(1, len(earlier) + 1)) - set(expected)
    assert summary["manual_decisions_left_out"] == 2 * len(gone)


def test_a_prompt_without_a_decision_by_hand_is_not_taken_for_its_neighbour(tmp_path):
    _, corpus = _corpus(tmp_path / "first", *(_turn(n, "do it") for n in (1, 2, 3)))
    with sqlite3.connect(corpus) as db:
        _label(db, 1, "manual", "software_other")
        _label(db, 2, "current", "software_instruction")
        _label(db, 3, "manual", "nonsoftware")
    # The third prompt is gone. The second one is within a minute of it, but was there before.
    raw, _ = _corpus(tmp_path / "second", _turn(1, "do it"), _turn(2, "do it"))
    assert derive(raw, corpus, carry_labels=True)["manual_decisions_left_out"] == 1
    assert _rows(corpus, LABELS) == [(n, "software_other", "manual") for n in (1, 2)]


@pytest.mark.parametrize("label", ["software_other", "nonsoftware", "uncertain"])
def test_a_review_is_not_copied_beside_a_label_by_hand_that_wants_none(tmp_path, label):
    raw, corpus = _corpus(tmp_path, *(_turn(n, "do it") for n in range(1, 7)))
    with sqlite3.connect(corpus) as db:
        _label(db, 1, "manual", label)
        _label(db, 2, "manual", "software_instruction")
        _review(db, 2, "manual", "TESTS")
        # A review of its own is no copy, whoever made it.
        _label(db, 3, "manual", label)
        _review(db, 3, "manual", "UX")
        _label(db, 4, "manual", label)
        _review(db, 4, "current", "DOCS")
        _label(db, 5, "manual", "software_instruction")
    before = report.summarize(corpus)
    assert (before["extraction_reviewed"], _themes(before)) == (2, [("TESTS", 1), ("UX", 1)])
    summary = derive(raw, corpus, carry_labels=True)
    assert (summary["carried_decisions"], summary["manual_decisions_left_out"]) == (6, 0)
    # The last prompt has no decision of its own. It takes the first label, so no review.
    assert _rows(corpus, "SELECT label FROM relevance ORDER BY prompt_id") == [
        (label,),
        ("software_instruction",),
        (label,),
        (label,),
        ("software_instruction",),
        (label,),
    ]
    assert _rows(corpus, REVIEWS) == [(2, "manual"), (3, "manual"), (4, "qwen"), (5, "manual")]
    assert _rows(corpus, THEMES) == [(2, "TESTS"), (3, "UX"), (4, "DOCS"), (5, "TESTS")]
    # Only the copy beside the instruction label is added to what counts.
    after = report.summarize(corpus)
    assert (after["extraction_reviewed"], _themes(after)) == (3, [("TESTS", 2), ("UX", 1)])


def test_a_review_by_hand_is_copied_beside_a_label_of_the_model(tmp_path):
    raw, corpus = _corpus(tmp_path, _turn(1, "do it"), _turn(2, "do it"))
    with sqlite3.connect(corpus) as db:
        _label(db, 1, "current", "nonsoftware")
        _label(db, 2, "current", "nonsoftware")
        _review(db, 2, "manual", "TESTS")
    derive(raw, corpus, carry_labels=True)
    assert _rows(corpus, REVIEWS) == [(1, "manual"), (2, "manual")]


def test_the_work_of_carrying_grows_with_the_number_of_repeats(tmp_path, monkeypatch):
    work = []

    class CountedDecision(corpus_module.Decision):
        @property
        def by_hand(self):
            work.append("decision")
            return self[1]

    class CountedTime(float):
        def __sub__(self, other):
            work.append("time")
            return float(self) - other

    seconds = corpus_module._seconds
    monkeypatch.setattr(corpus_module, "Decision", CountedDecision)
    monkeypatch.setattr(corpus_module, "_seconds", lambda value: CountedTime(seconds(value)))

    def steps(repeats):
        turns = [_turn(n, "do it") for n in range(repeats)]
        for number, turn in enumerate(turns):
            turn["timestamp"] = _time(number / 1000)
        raw, corpus = _corpus(tmp_path / str(repeats), *turns)
        with sqlite3.connect(corpus) as db:
            # Every prompt moves by a second, and all of them are within a minute.
            db.execute("UPDATE prompts SET timestamp=timestamp-1000")
            for number in range(1, repeats + 1):
                _label(db, number, "manual" if number % 2 else "current")
                _review(db, number, "manual" if number % 3 else "current", "TESTS")
        work.clear()
        summary = derive(raw, corpus, carry_labels=True)
        assert summary["carried_decisions"] == repeats
        assert summary["manual_decisions_left_out"] == 0
        return work.count("decision"), work.count("time")

    # The same steps for each repeat, and a few for the ends of the line.
    for few, many in zip(steps(40), steps(80), strict=True):
        assert 40 <= few <= 10 * 40
        assert many <= 2 * few + 2


def _themes(summary):
    return [(theme["theme"], theme["prompts"]) for theme in summary["themes"]]


@pytest.mark.parametrize("carry", [False, True], ids=["in place", "carried"])
@pytest.mark.parametrize("stored", ["software_instruction", "nonsoftware"])
@EVERY_LABEL
@EVERY_REVIEW
def test_every_stage_keeps_decisions_by_hand_and_agrees_on_the_counts(
    tmp_path, monkeypatch, label, review, stored, carry
):
    # Recall finds no software term in this text, so only the label asks for a review.
    raw, corpus = _corpus(tmp_path, _turn(1, "move the button"))
    with sqlite3.connect(corpus) as db:
        _label(db, 1, label, stored)
        _review(db, 1, review, "TESTS")
        labels = db.execute("SELECT * FROM relevance").fetchall()
        reviews = db.execute("SELECT * FROM extraction_reviews").fetchall()
    answer = "nonsoftware" if stored == "software_instruction" else "software_instruction"
    monkeypatch.setattr(classify, "_request", lambda rows, *_: {n: (answer, 0) for n, _ in rows})
    monkeypatch.setattr(extract, "_request", lambda rows, *_: {n: ["UX"] for n, _ in rows})

    # Before any stage runs again, the counts follow the stored label.
    wanted = label != "missing" and stored == "software_instruction"
    summary = report.summarize(corpus)
    has_themes = review == "manual" or (wanted and review in {"current", "outdated"})
    assert _themes(summary) == ([("TESTS", 1)] if has_themes else [])
    assert summary["extraction_remaining"] == int(wanted and review in {"missing", "outdated"})
    counted = review == "manual" or (wanted and review != "missing")
    assert summary["extraction_reviewed"] == int(counted)
    assert summary["extraction_model_errors"] == int(wanted and review == "failed")
    assert summary["recall_ran"] is False

    if carry:
        derive(raw, corpus, carry_labels=True)
    classify.classify(corpus)
    recall.flag(corpus)
    extracted = extract.extract(corpus)

    kept = {"manual", "current"}
    final = stored if label in kept else answer
    if review == "manual" or (final == "software_instruction" and review == "current"):
        expected = [("TESTS", 1)]
    else:
        expected = [("UX", 1)] if final == "software_instruction" else []
    summary = report.summarize(corpus)
    assert _themes(summary) == extracted["themes"] == expected
    assert summary["extraction_reviewed"] == len(expected)
    assert summary["extraction_remaining"] == extracted["remaining"] == 0
    assert summary["extraction_model_errors"] == extracted["model_errors"] == 0
    assert (summary["relevance"], summary["relevance_remaining"]) == ([(final, 1)], 0)
    assert summary["recall_ran"] is True
    if label == "manual":
        assert _rows(corpus, "SELECT * FROM relevance") == labels
    if review == "manual":
        assert _rows(corpus, "SELECT * FROM extraction_reviews") == reviews
        assert _rows(corpus, THEMES) == [(1, "TESTS")]


def test_only_reviews_by_hand_count_in_a_corpus_without_labels(tmp_path):
    _, corpus = _corpus(tmp_path, _turn(1, "add tests"), _turn(2, "add docs"))
    with sqlite3.connect(corpus) as db:
        db.execute("DROP TABLE relevance")
        _review(db, 1, "manual", "TESTS")
        _review(db, 2, "current", "DOCS")
    summary = report.summarize(corpus)
    assert _themes(summary) == [("TESTS", 1)]
    assert summary["extraction_reviewed"] == 1


def test_themes_of_a_prompt_that_recall_flagged_count_only_with_the_recall_result(tmp_path):
    _, corpus = _corpus(tmp_path, _turn(1, "please add tests"))
    with sqlite3.connect(corpus) as db:
        _label(db, 1, "current", "nonsoftware")
        _review(db, 1, "current", "TESTS")
    assert _themes(report.summarize(corpus)) == []
    assert recall.flag(corpus)["flagged"] == 1
    assert _themes(report.summarize(corpus)) == [("TESTS", 1)]
    assert extract.extract(corpus)["themes"] == [("TESTS", 1)]


@pytest.mark.parametrize("before", [False, True], ids=["flagged earlier", "flagged now"])
@pytest.mark.parametrize("label", ["software_other", "nonsoftware", "uncertain"])
def test_recall_does_not_question_a_label_made_by_hand(tmp_path, monkeypatch, label, before):
    _, corpus = _corpus(tmp_path, _turn(1, "please add tests"), _turn(2, "run the tests"))
    with sqlite3.connect(corpus) as db:
        _label(db, 1, "manual" if before else "current", label)
        _label(db, 2, "current", label)
        _review(db, 1, "current", "UX")
    assert recall.flag(corpus)["flagged"] == (1 if before else 2)
    if not before:
        # The label is corrected by hand after recall has flagged the prompt.
        with sqlite3.connect(corpus) as db:
            db.execute("UPDATE relevance SET model='manual' WHERE prompt_id=1")
    summary = report.summarize(corpus)
    assert (summary["extraction_remaining"], _themes(summary)) == (1, [])
    asked = []

    def answer(rows, *_):
        asked.extend(rows)
        return {n: ["TESTS"] for n, _ in rows}

    monkeypatch.setattr(extract, "_request", answer)
    extracted = extract.extract(corpus)
    assert asked == [(2, "run the tests")]
    assert (extracted["themes"], extracted["remaining"]) == ([("TESTS", 1)], 0)
    assert _themes(report.summarize(corpus)) == [("TESTS", 1)]
