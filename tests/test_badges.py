import json

import pytest

from scripts import badges


def _write(tmp_path, lines, branches, killed):
    coverage, mutation = tmp_path / "coverage.json", tmp_path / "stats.json"
    totals = {
        "covered_lines": lines,
        "num_statements": 1000,
        "covered_branches": branches,
        "num_branches": 1000,
    }
    coverage.write_text(json.dumps({"totals": totals}))
    mutation.write_text(
        json.dumps({"killed": killed, "total": 1000, "check_was_interrupted_by_user": 0})
    )
    output = tmp_path / "new" / "badges"
    assert badges.main([str(coverage), str(mutation), str(output)]) == 0
    return {path.stem: json.loads(path.read_text()) for path in output.iterdir()}


def test_each_measurement_gets_its_own_badge(tmp_path):
    assert _write(tmp_path, 1000, 990, 800) == {
        "line-coverage": {
            "schemaVersion": 1,
            "label": "line coverage",
            "message": "100.0%",
            "color": "brightgreen",
        },
        "branch-coverage": {
            "schemaVersion": 1,
            "label": "branch coverage",
            "message": "99.0%",
            "color": "brightgreen",
        },
        "mutation-score": {
            "schemaVersion": 1,
            "label": "mutation score",
            "message": "80.0%",
            "color": "brightgreen",
        },
    }


def test_a_missed_gate_is_red(tmp_path):
    written = _write(tmp_path, 989, 989, 799)
    assert {badge["color"] for badge in written.values()} == {"red"}


@pytest.mark.parametrize(("percent", "message"), [(99.99, "99.9%"), (100, "100.0%"), (0, "0.0%")])
def test_a_badge_never_rounds_up(percent, message):
    assert badges.endpoint("x", percent, 99)["message"] == message


def test_the_files_of_an_earlier_run_are_replaced(tmp_path):
    _write(tmp_path, 1000, 1000, 1000)
    assert _write(tmp_path, 995, 991, 850)["mutation-score"]["message"] == "85.0%"
    text = (tmp_path / "new" / "badges" / "line-coverage.json").read_text()
    assert text.endswith('"color": "brightgreen"}\n')
