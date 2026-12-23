"""Aggregate private corpus coverage without printing prompt text."""

from __future__ import annotations

from pathlib import Path

from recurrence_ranger import classify, derived, extract, stages

OUTSIDE_OWN_PROJECTS = derived.outside_own_projects("p.project")


def summarize(path: Path) -> dict:
    db = derived.open_corpus(path, read_only=True)
    try:
        snapshot = db.execute(
            "SELECT source_path,watermark,parser_version,created_at FROM corpus_runs"
        ).fetchone()
        if snapshot is None:
            raise ValueError("database has no corpus run")
        result = {
            "source_path": snapshot[0],
            "watermark": snapshot[1],
            "parser_version": snapshot[2],
            "created_at": snapshot[3],
            "occurrences": db.execute(
                "SELECT decision,COUNT(*) FROM occurrences GROUP BY decision ORDER BY decision"
            ).fetchall(),
            "prompts_by_profile": db.execute(
                "SELECT profile,authorship,COUNT(*) FROM prompts "
                "GROUP BY profile,authorship ORDER BY profile,authorship"
            ).fetchall(),
        }
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "relevance" in tables:
            result["relevance"] = db.execute(
                "SELECT label,COUNT(*) FROM relevance GROUP BY label ORDER BY label"
            ).fetchall()
            # A corpus labelled before the notes were added lacks the column; triage adds it.
            columns = {row[1] for row in db.execute("PRAGMA table_info(relevance)")}
            note = "note" if "note" in columns else "NULL"
            result["relevance_model_errors"] = db.execute(
                f"SELECT COUNT(*) FROM relevance WHERE NOT ({derived.without_model_error(note)})"
            ).fetchone()[0]
            result["relevance_remaining"] = db.execute(
                f"""SELECT COUNT(*) FROM prompts p LEFT JOIN relevance r
                   ON r.prompt_id=p.id AND NOT {classify.OUTDATED}
                   WHERE p.{derived.HUMAN} AND r.prompt_id IS NULL"""
            ).fetchone()[0]
            result["recall_ran"] = "recall_candidates" in tables
            wanted = "p.id IN (SELECT prompt_id FROM relevance WHERE label='software_instruction')"
            if result["recall_ran"]:
                wanted += " OR p.id IN (SELECT prompt_id FROM recall_candidates)"
            still_open = f"p.{derived.HUMAN} AND ({wanted}) AND {OUTSIDE_OWN_PROJECTS}"
            if "extraction_reviews" in tables:
                still_open += (
                    " AND p.id NOT IN (SELECT prompt_id FROM extraction_reviews "
                    f"WHERE NOT {extract.OUTDATED})"
                )
            result["extraction_remaining"] = db.execute(
                f"SELECT COUNT(*) FROM prompts p WHERE {still_open}"
            ).fetchone()[0]
        if "extraction_reviews" in tables:
            result["extraction_reviewed"] = db.execute(
                "SELECT COUNT(*) FROM extraction_reviews"
            ).fetchone()[0]
            result["extraction_model_errors"] = db.execute(
                "SELECT COUNT(*) FROM extraction_reviews "
                f"WHERE NOT ({derived.without_model_error('note')})"
            ).fetchone()[0]
            result["themes"] = [
                {
                    "theme": row[0],
                    "prompts": row[1],
                    "sessions": row[2],
                    "projects_with_path": row[3],
                    "profiles": row[4],
                }
                for row in db.execute(
                    f"""SELECT g.theme,COUNT(*),
                              COUNT(DISTINCT p.profile||':'||p.session),
                              COUNT(DISTINCT p.project),COUNT(DISTINCT p.profile)
                       FROM guideline_occurrences g JOIN prompts p ON p.id=g.prompt_id
                       WHERE p.{derived.HUMAN} AND {OUTSIDE_OWN_PROJECTS}
                       GROUP BY g.theme ORDER BY COUNT(*) DESC,g.theme"""
                )
            ]
        return result
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = stages.corpus_parser("recurrence-ranger-report", __doc__)
    args = parser.parse_args(argv)
    return stages.report_outcome(parser.prog, lambda: summarize(args.corpus))


if __name__ == "__main__":
    raise SystemExit(main())
