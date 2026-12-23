"""Flag possible software instructions missed by local relevance triage."""

from __future__ import annotations

import re
from pathlib import Path

from recurrence_ranger import derived, stages

OUTSIDE_OWN_PROJECTS = derived.outside_own_projects("p.project")

RULE_VERSION = 1
SOFTWARE_TERMS = re.compile(
    r"\b(?:ci|pipeline|github actions|readme|badges?|tests?|coverage|commits?|"
    r"review|architecture|c4|docs?|documentation|dependenc\w*|robust|"
    r"plan|finish|privacy|secrets?|delegate|performance|workflow)\b",
    re.IGNORECASE,
)


def flag(path: Path) -> dict:
    db = derived.open_corpus(path)
    try:
        rows = db.execute(
            f"""SELECT p.id,p.text FROM prompts p JOIN relevance r ON r.prompt_id=p.id
               WHERE p.{derived.HUMAN} AND r.label!='software_instruction'
               AND {OUTSIDE_OWN_PROJECTS}"""
        )
        found = []
        for row_id, text in rows:
            if match := SOFTWARE_TERMS.search(text[:750]):
                found.append((row_id, match.group(0).lower(), RULE_VERSION))
        with db:
            # The table shows that recall has run, so it may appear only together with its
            # rows. Creating a table does not open a transaction by itself.
            db.execute("BEGIN")
            derived.create(db, derived.RECALL_CANDIDATES)
            db.execute("DELETE FROM recall_candidates")
            db.executemany("INSERT INTO recall_candidates VALUES (?,?,?)", found)
        return {"flagged": len(found), "rule_version": RULE_VERSION}
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = stages.corpus_parser("recurrence-ranger-recall", __doc__)
    args = parser.parse_args(argv)
    return stages.report_outcome(parser.prog, lambda: flag(args.corpus))


if __name__ == "__main__":
    raise SystemExit(main())
