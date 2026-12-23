"""Definitions of the tables the analysis stages add to a derived corpus.

Each stage creates the tables it writes, and the derivation needs the same definitions to
carry decisions across a re-derivation, so they are stated once here.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from recurrence_ranger.store import connect_read_only

RELEVANCE = """CREATE TABLE IF NOT EXISTS relevance (
  prompt_id INTEGER PRIMARY KEY REFERENCES prompts(id),
  label TEXT NOT NULL, model TEXT NOT NULL,
  prompt_version INTEGER NOT NULL, classified_at TEXT NOT NULL,
  truncated INTEGER NOT NULL DEFAULT 0, note TEXT)"""

EXTRACTION_REVIEWS = """CREATE TABLE IF NOT EXISTS extraction_reviews (
  prompt_id INTEGER PRIMARY KEY REFERENCES prompts(id),
  model TEXT NOT NULL, extractor_version INTEGER NOT NULL,
  reviewed_at TEXT NOT NULL, note TEXT)"""

GUIDELINE_OCCURRENCES = """CREATE TABLE IF NOT EXISTS guideline_occurrences (
  prompt_id INTEGER NOT NULL REFERENCES prompts(id), theme TEXT NOT NULL,
  PRIMARY KEY(prompt_id,theme))"""

RECALL_CANDIDATES = """CREATE TABLE IF NOT EXISTS recall_candidates (
  prompt_id INTEGER PRIMARY KEY REFERENCES prompts(id),
  matched_term TEXT NOT NULL, rule_version INTEGER NOT NULL)"""

# Marks a decision that only records that the model gave no usable answer. It keeps one run
# from asking again and again, and is no decision for any later run or derivation.
MODEL_ERROR = "model output error:"

MODEL_TABLES = (RELEVANCE, EXTRACTION_REVIEWS, GUIDELINE_OCCURRENCES)

# Prompts of uncertain authorship stay in the corpus for inspection but are no evidence.
HUMAN = "authorship='human'"

# Sessions spent building this analysis talk about the themes it measures, so recall,
# extraction, the theme counts and the audit leave them out, and all of them must agree.
# Relevance triage labels them like any other prompt, so its counts include them.
OWN_PROJECTS = ("RecurrenceRanger", "20260921_MarcelsWishlistForSoftwareProjects")


def outside_own_projects(column: str) -> str:
    """Return the SQL condition that excludes prompts from this analysis's own projects."""
    return " AND ".join(f"COALESCE({column},'') NOT LIKE '%{name}%'" for name in OWN_PROJECTS)


def eligible(*, labelled: bool = True, recalled: bool = True, by_hand: bool = False) -> str:
    """Return the SQL condition that keeps the prompts p that extraction reads.

    These have the instruction label or a recall flag. The flags leave the names of tables that
    do not exist, or whose content does not count, out of the condition. A review stays when its
    prompt loses the label, so whoever counts reviews needs the condition too, and adds by_hand:
    what a human reviewed counts whatever the label says.
    """
    wanted = ["0"]
    if labelled:
        wanted.append(
            "p.id IN (SELECT prompt_id FROM relevance WHERE label='software_instruction')"
        )
    if recalled:
        # A label made by hand may be younger than the flag, and recall does not question it.
        wanted.append(
            "p.id IN (SELECT c.prompt_id FROM recall_candidates c "
            "JOIN relevance r ON r.prompt_id=c.prompt_id WHERE r.model!='manual')"
        )
    if by_hand:
        wanted.append("p.id IN (SELECT prompt_id FROM extraction_reviews WHERE model='manual')")
    return f"p.{HUMAN} AND ({' OR '.join(wanted)}) AND {outside_own_projects('p.project')}"


def without_model_error(column: str) -> str:
    """Return the SQL condition that keeps only real decisions.

    One made by hand is real, also when the note of the failed answer it replaced is left.
    """
    return f"(COALESCE({column},'') NOT LIKE '{MODEL_ERROR}%' OR model='manual')"


def open_corpus(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    """Open an existing derived corpus, and nothing else.

    The stages add tables to what they open. Given the capture database by mistake they
    would write into the only authoritative copy of the records.
    """
    path = path.expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"no corpus at {path}")
    db = connect_read_only(path) if read_only else sqlite3.connect(path)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='prompts'").fetchone():
            raise ValueError(f"{path} is not a derived corpus")
    except BaseException:
        db.close()
        raise
    return db


def create(db: sqlite3.Connection, *statements: str) -> None:
    for statement in statements:
        db.execute(statement)
