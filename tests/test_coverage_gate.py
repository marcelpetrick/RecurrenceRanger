import json

import pytest

from scripts import coverage_gate


def _report(tmp_path, lines=(100, 100), branches=(100, 100)):
    path = tmp_path / "coverage.json"
    path.write_text(
        json.dumps(
            {
                "totals": {
                    "covered_lines": lines[0],
                    "num_statements": lines[1],
                    "covered_branches": branches[0],
                    "num_branches": branches[1],
                }
            }
        )
    )
    return str(path)


def test_both_measurements_are_reported(tmp_path, capsys):
    assert coverage_gate.main([_report(tmp_path, (199, 200), (50, 50))]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "coverage-gate: line coverage 99.50% (199 of 200), at least 99.00%",
        "coverage-gate: branch coverage 100.00% (50 of 50), at least 99.00%",
    ]
    assert printed.err == ""


def test_exactly_the_minimum_passes(tmp_path):
    assert coverage_gate.main([_report(tmp_path, (99, 100), (99, 100))]) == 0


@pytest.mark.parametrize(
    ("lines", "branches", "message"),
    [
        ((989, 1000), (100, 100), "line coverage 98.90% (989 of 1000), below 99.00%"),
        ((9999, 9999), (98, 100), "branch coverage 98.00% (98 of 100), below 99.00%"),
    ],
)
def test_either_measurement_alone_fails_the_gate(tmp_path, capsys, lines, branches, message):
    assert coverage_gate.main([_report(tmp_path, lines, branches)]) == 1
    printed = capsys.readouterr()
    assert message in printed.err
    assert "at least" in printed.out


def test_a_custom_minimum_is_honoured(tmp_path):
    report = _report(tmp_path, (995, 1000))
    assert coverage_gate.main([report, "--minimum", "99.6"]) == 1
    assert coverage_gate.main([report, "--minimum", "90"]) == 0


@pytest.mark.parametrize(
    "content",
    ["not json", "{}", '{"totals": {"covered_lines": 1, "num_statements": 1}}', "[]"],
)
def test_an_unusable_report_fails_the_gate(tmp_path, capsys, content):
    path = tmp_path / "coverage.json"
    path.write_text(content)
    assert coverage_gate.main([str(path)]) == 1
    assert f"coverage-gate: unusable report {path}: " in capsys.readouterr().err


def test_a_missing_or_empty_measurement_fails_the_gate(tmp_path, capsys):
    assert coverage_gate.main([str(tmp_path / "missing.json")]) == 1
    assert "unusable report" in capsys.readouterr().err
    assert coverage_gate.main([_report(tmp_path, branches=(0, 0))]) == 1
    assert "nothing was measured" in capsys.readouterr().err


def test_a_single_line_is_a_measurement():
    assert coverage_gate.percent(1, 1) == 100
    with pytest.raises(ValueError, match="^nothing was measured$"):
        coverage_gate.percent(0, 0)
