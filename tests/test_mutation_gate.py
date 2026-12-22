import json

import pytest

from scripts import mutation_gate


def _stats(tmp_path, killed, total, **other):
    path = tmp_path / "stats.json"
    path.write_text(
        json.dumps({"killed": killed, "total": total, "check_was_interrupted_by_user": 0, **other})
    )
    return str(path)


def test_the_minimum_is_enough(tmp_path, capsys):
    assert mutation_gate.main([_stats(tmp_path, 80, 100)]) == 0
    assert capsys.readouterr().out == (
        "mutation-gate: not killed: 0 survived, 0 timeout, 0 no tests, 0 suspicious, "
        "0 segfault, 0 skipped\n"
        "mutation-gate: mutation score 80.00% (80 of 100 mutants killed), at least 80.00%\n"
    )


def test_timeouts_and_untested_mutants_are_not_kills(tmp_path, capsys):
    assert mutation_gate.main([_stats(tmp_path, 799, 1000, timeout=150, no_tests=51)]) == 1
    printed = capsys.readouterr()
    assert "not killed: 0 survived, 150 timeout, 51 no tests, 0 suspicious" in printed.out
    assert printed.err == (
        "mutation-gate: mutation score 79.90% (799 of 1000 mutants killed), below 80.00%\n"
    )


def test_a_custom_minimum_is_honoured(tmp_path):
    assert mutation_gate.main([_stats(tmp_path, 80, 100), "--minimum", "81"]) == 1
    assert mutation_gate.main([_stats(tmp_path, 50, 100), "--minimum", "50"]) == 0


@pytest.mark.parametrize(
    ("killed", "total", "other", "message"),
    [
        (0, 0, {}, "no mutant was generated"),
        (9, 9, {"check_was_interrupted_by_user": 1}, "the mutation run was interrupted"),
        (None, 9, {}, "unusable statistics"),
    ],
)
def test_statistics_without_a_result_fail(tmp_path, capsys, killed, total, other, message):
    path = _stats(tmp_path, killed, total, **other)
    assert mutation_gate.main([path]) == 1
    error = capsys.readouterr().err
    assert error.startswith(f"mutation-gate: unusable statistics {path}: ")
    assert message in error


def test_a_missing_file_fails(tmp_path, capsys):
    assert mutation_gate.main([str(tmp_path / "missing.json")]) == 1
    assert "unusable statistics" in capsys.readouterr().err


def test_a_single_mutant_is_a_measurement():
    assert mutation_gate.percent(1, 1) == 100
    with pytest.raises(ValueError, match="^no mutant was generated$"):
        mutation_gate.percent(0, 0)
