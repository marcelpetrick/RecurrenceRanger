# Extract Marcel's software-project guidelines from local AI history

Date: 2026-09-21, analysis completed and documented 2026-09-22

## Current priority and stop point

The capture milestone is implemented and accepted in `CAPTURE_ACCEPTANCE.md`.
The fixed private corpus is derived from raw-record watermark 385404. It has
7,882 likely human prompts and 126 uncertain-authorship prompts across the four
profiles. All stages have since run to completion: every human prompt carries a
relevance label, all 5,013 eligible prompts (instruction-labelled plus recall
candidates, own projects excluded) carry a theme review, and the resulting
guidelines, their evidence and the performance review are committed under
`docs/`. The corpus and its labels stay local; re-running is described in [docs/EVIDENCE.md](../EVIDENCE.md).

Marcel's current ordered work request is:

1. Finish and commit the direct-mention evidence audit. Complete: the audit is
   committed with a synthetic test. Its keyword counts are search aids, not
   validated guideline counts.
2. Update and commit the plan and documentation. Complete.
3. Make every commit follow patch SemVer, starting at `0.0.1` in the root
   commit and increasing by one patch number for every later commit. Rewrite
   existing commits to add the correct version to each tree, align package
   version fields where present, verify the whole sequence, and force push the
   rewritten `master` branch as explicitly requested. Complete; the rewritten
   history was verified and pushed.
4. Stop after the versioning change. The private corpus and unfinished model
   work remain resumable. Resume guideline analysis only on a later request.
5. Provide a `localpipeline` entry point for all code changes, with a gate that
   fails unless overall coverage is strictly greater than 98%, since raised to
   99% for lines and 99% for branches. Complete; see
   the section below. Guideline analysis remains paused until requested.
6. Publish the project, following the conventions of `Cullendula` and
   `myLastFmPlayer`:
   - a GitHub workflow that runs the same local pipeline,
   - a separate GitHub workflow for quality and linting,
   - a GitHub workflow that builds and publishes a release,
   - README status badges in the style of those two repositories,
   - the GPLv3-or-later license and author metadata those repositories use,
   - then push `master`, make the repository public, and publish a release.

   Complete. `local-pipeline.yml` replicates `./localpipeline.sh` and keeps the
   coverage report, `quality.yml` runs the pinned tool check, ruff and mypy for
   fast feedback, and `manual-release.yml` publishes only after the requested
   version matches `VERSION`, `pyproject.toml` and the package, the pipeline
   passes, and the built wheel installs and runs its command. The README shows
   the workflow, release, license, Python, coverage and static-analysis badges,
   and the project is licensed under GPLv3 or later. On 2026-09-21 the
   repository was made public and release `v0.0.58` was published by the release
   workflow with the wheel, the source distribution and the coverage report;
   Local Pipeline and Quality both pass on `master`. A test run with
   `publish_release=false` verified the release workflow before publishing.

7. Run the analysis on the real local data and answer the original question:
   which advice and guidance does Marcel repeat for software development?
   - catch up capture, then triage, recall and extract over the fixed corpus,
   - profile the program and the whole workflow, report findings in the style of
     a branch review, and fix them,
   - check the observations against the initial vision in this plan,
   - write the result into `docs/`: the guideline catalog, its evidence, the
     performance review, and an HTML summary of Marcel's view on agentic
     software development including its gaps and ten antitheses,
   - then push and publish a release.

   Complete on 2026-09-22. All 7,882 human prompts carry a relevance label and all
   5,013 eligible prompts a theme review, with no unparsable model answers. Both
   methods rank finishing the whole task first and planning second. The deliverables
   are [docs/GUIDELINES.md](../GUIDELINES.md), [docs/EVIDENCE.md](../EVIDENCE.md),
   [docs/PERFORMANCE_REVIEW.md](../PERFORMANCE_REVIEW.md) and
   [docs/agentic-view.html](../agentic-view.html).

   The run itself exposed five defects, each fixed with tests in its own commit: an
   unbounded answer schema that let the model answer a whole batch with nothing and
   silently recorded 18% of prompts without themes; a dead endpoint that was recorded
   as a decision; serial requests; a derivation that read stored bytes it never parsed;
   and a re-derivation that discarded finished model work. The analysed corpus stays at
   watermark 385404, so the sessions that produced these documents are captured but
   outside the snapshot, and the seed categories cannot prove themselves.

## Local pipeline and coverage gate

[localpipeline.sh](../../localpipeline.sh) is the single entry point for every code
change, and `.github/workflows/local-pipeline.yml` runs the same script on
GitHub. The exact tool versions are pinned only in
[pyproject.toml](../../pyproject.toml):

| Stage | Tool | Command |
| --- | --- | --- |
| Pinned tools | this repository | `scripts/tool_versions.py` |
| Formatting | `ruff` | `ruff format --check src tests scripts` |
| Lint | `ruff` | `ruff check src tests scripts` |
| Static analysis | `mypy` | `mypy` (`src` and `scripts`, untyped definitions rejected) |
| Tests | `pytest` | `coverage run -m pytest -q` |
| Coverage report | `coverage` | `coverage report` and `coverage json` |
| Coverage gate | this repository | `scripts/coverage_gate.py coverage.json --minimum 99` |
| Version history | this repository | `scripts/versioning.py check` |

Line and branch coverage must each reach 99%; one cannot make up for the other.
`COVERAGE_MINIMUM` and `COVERAGE_REPORT` override the threshold and report path.
On 2026-09-22, with Python 3.14.7, the measured result was 100% of 1,278
statements and 390 branches across `src` and `scripts`, from 152 tests. The code
has changed since; `./localpipeline.sh` prints the current figure. The report
file itself is not committed. The first stage fails when an installed tool
drifts from its pin, so a local run and a CI run check the same code with the
same tools.

The tests exercise real behavior: temporary git repositories
for the version history, real SQLite databases and JSONL files for capture and
derivation, SQLite triggers for storage failures, signals for the collector
service, and canned local-model answers so no prompt text and no network call
leaves the machine. Two defects surfaced while covering these paths: the version
check crashed on a repository without commits, and the collector command
dispatch had an unreachable branch. Both are fixed in their own commits.

Unit tests cover each module directly. Two end-to-end tests run the shipped
commands as separate processes over a synthetic two-profile home: the first goes
from inventory through backfill, a later scan, status, verify, backup,
restore-check, corpus derivation, the report and the evidence audit; the second
answers the model stages from a real loopback HTTP server on an ephemeral port
and checks the resulting theme evidence. Both assert private file permissions
and that no prompt text appears in diagnostic output.

Mutation testing checks whether the tests notice a changed line, which coverage
cannot show. `./mutationpipeline.sh` runs `mutmut`, configured in
[pyproject.toml](../../pyproject.toml), over `src` and `scripts` and fails below a
score of 80%. The end-to-end tests are left out of that run because they start
separate processes.

## Objective

Find the software-development guidelines Marcel repeatedly gives AI agents and
turn them into an evidence-backed, reusable set of project expectations. Inspect
all discoverable local user inputs from Claude, Claude DMO, Codex, and Codex DMO.
One prompt can express several independent guidelines; extract each separately.

The initial work documented the plan and compared two implementation
approaches, with a local commit for each step. Marcel selected Option A and
requested a detailed implementation handoff. Do not start implementing or
scanning the conversation corpus during this planning stage.

The first implementation milestone is continuous capture into a reusable local
database, with SQLite as the proposed storage. Backfill all retained in-scope
history while collecting new records as the tools run. Guideline extraction
and synthesis are later milestones to plan in detail after capture is established.
Option A (periodic incremental polling) was selected on 2026-09-21; its
implementation handoff is [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).

## Capture milestone and storage boundary

"All data" means the discoverable conversation/session records for the four
requested tool profiles, including the surrounding context needed for later
analysis, not only prompts matching today's software-related keywords. Preserve
raw records alongside normalized messages so future analyses do not depend on
today's filters. Inventory other source formats before deciding how to ingest
them; token totals alone cannot reconstruct lost conversations.

Proposed SQLite entities are sources/files, ingestion checkpoints, sessions,
raw records, normalized messages/content blocks, provenance links, and parse
errors. Preserve roles, original text, timestamps, project/profile metadata,
schema/parser versions, and relationships wherever the source supplies them.
User-authorship decisions can be revised later without discarding source data.
Embedded content remains in raw records; external attachment references are
recorded, with attachment copying a separate scope decision.

Raw capture must not depend on successful normalization: retain unrecognized
record types and malformed input for later reparsing. Preserve observed incomplete
tails with their source offsets as pending fragments, without counting them as
complete messages. Reconcile them when more bytes arrive; retain their incomplete
status if the source disappears or is replaced.

Continuous capture must support an initial backfill, incremental reads, safe
restart, partial writes, file replacement/truncation, and duplicate locations.
Commit records and their checkpoints together so crashes cannot silently skip
data. Preserve provenance even when logical duplicate messages are reconciled.
The database is a private local artifact, excluded from Git along with exports
and SQLite sidecar files. Keep capture independent from later AI analysis.

## Starting hypotheses, not findings

The examples in the request provide initial categories:

- CI, including GitHub Actions and a local CI entry point.
- A polished README with useful badges.
- Meaningful testing, coverage, and verifiable results.
- Project documentation and C4 architecture documentation.

Discover additional categories from the history. Do not limit extraction to these
keywords or count this planning conversation as historical evidence for them.

## Preliminary inspection of tokenUsage2

The local project at `/home/mpetrick/repos/tokenUsage2` provides a starting point:

- `src/tokenusage2/discover.py` discovers Claude/Codex homes using configuration,
  environment variables, shell launchers, running processes, default locations,
  and home-directory scans. It resolves aliases and symlinks for account identity.
- `src/tokenusage2/ingest.py`, particularly `files_for`, enumerates Claude
  `projects/**/*.jsonl` and Codex rollout files in both `sessions/` and
  `archived_sessions/`.
- `src/tokenusage2/parsers.py` extracts assistant usage records for Claude and
  token-count events plus context for Codex. These parsers do not extract the
  requested user-input corpus.

Reuse the discovery knowledge and relevant ingestion techniques. User-message
parsing and deduplication need their own rules; token-accounting identifiers and
filters are insufficient. Actual local log schemas and availability remain to
be inspected. No conversation corpus has been scanned during this planning step.

## Work sequence

### 1. Document the investigation plan

Write this file with scope, stages, evidence requirements, and completion criteria.
Commit this step locally.

### 2. Compare two implementation plans

Create `IMPLEMENTATION_OPTIONS.md` with two concrete alternatives for historical
and continuous SQLite capture, their work packages, tradeoffs, verification
strategy, and a recommendation. Commit it separately. Marcel selected Option A;
see `IMPLEMENTATION_PLAN.md`. Defer detailed analysis-system design.

### 3. Inventory sources and inspect schemas

- Find the actual homes for all four requested profiles, including custom
  locations and aliases. Report each profile as found, missing, or inaccessible.
- Inventory retained sessions, archives, history files, and relevant backups
  where present. Record file counts, sizes, date ranges where available, and
  duplicate locations. Treat history indexes as possible supplements, not as
  proof that full transcripts survive.
- Inspect representative records from each observed schema and identify genuine
  human inputs, message identifiers, timestamps, session IDs, and project paths.
- Distinguish human prompts from tool results, injected instructions, skill
  expansions, compaction summaries, replayed context, and subagent tasks, even
  when their transport role is `user`.
- Record a scan cutoff and file metadata so active logs and future reruns can be
  reconciled. State missing or deleted history explicitly.

Deliverable: `SOURCE_INVENTORY.md` and a machine-readable source manifest.

### 4. Build historical and continuous database capture

- Capture all in-scope conversation records before applying software-relevance
  filters. Store original records and normalized representations in SQLite.
- Start monitoring active sources while backfill runs. Interleave bounded
  historical batches with new-file discovery and appended-record capture so a
  large archive cannot starve live collection. Provide one-shot catch-up and
  resumable continuous operation.
- Track file identity, generations, offsets, parser versions, and ingestion
  status. Handle rotation/replacement and report collection failures visibly.
- Verify restart behavior, transactional checkpoints, deduplication, and reading
  the database for later analysis while capture is active.
- Report disk-full, database-lock, and permission failures without advancing the
  affected checkpoint. Retry recoverable failures and show pending backlog.

Deliverable: a populated reusable local database, working continuous collector,
capture status/coverage report, and operational instructions. This is the first
implementation milestone. Review its results with Marcel before planning the
analysis stages below in detail.

### 5. Derive a traceable user-input corpus from the database

Done: `recurrence_ranger.corpus`, with `--carry-labels` to keep current model
decisions across a re-derivation. Not built: reparsing stored raw records. The derivation reads the
messages as they were normalized at capture. It reads raw bytes only to decide authorship:
the flags of Claude records and the first record of each Codex session.

- Derive this corpus from the retained database, using a recorded ingestion
  watermark and parser version so ongoing collection does not change the input
  halfway through analysis. Reparse stored raw records when needed; do not rely
  on the original log files still existing.
- Preserve original text and provenance: tool/profile, file, line or byte offset,
  session, message ID when present, timestamp, and project.
- Reconcile duplicate representations of one message, copied homes, resumed or
  forked sessions, and history/transcript overlap. Keep genuinely repeated prompts
  in separate turns; repetition is the signal we want to measure.
- Keep uncertain authorship separate for review. Record attachment references
  and unavailable/nontext content without inventing what they contain.
- Store corpus and intermediate evidence locally; avoid committing raw private
  transcripts or secrets. Commit extraction code and sanitized documentation.

Deliverable: a normalized local corpus, exclusion/error ledger, and extraction
statistics with stable IDs linking all later results to source records.

### 6. Extract individual software guidelines

Done: `recurrence_ranger.classify`, `recall` and `extract`; 5,013 eligible prompts
reviewed. These are the 4,560 instruction prompts plus 471 recall candidates, minus 18
instruction prompts from this analysis's own projects.

Three requirements below were not built:

- Nearby conversation context: both model stages send each prompt without the messages
  around it. Triage is told to answer "uncertain" when a short follow-up needs its context.
- Qualifiers: an occurrence is a theme from a fixed list, so a condition such as "for this
  project" is lost.
- Evidence excerpts: an occurrence stores the prompt ID and the theme. The full text is
  found through the ID, but the words that led to the theme are not marked.

- Examine every extracted human input for software relevance, using nearby
  conversation context when a short follow-up depends on it. Do not make keyword
  matches the only inclusion gate.
- Handle typos, abbreviations, and any languages found in the corpus.
- Split each relevant prompt into atomic instructions while preserving qualifiers
  such as "for this project," "before committing," "when applicable," or "never."
- Separate reusable preferences from one-time feature requests, questions,
  examples, quoted material, and assistant suggestions that Marcel did not adopt.
- Preserve evidence excerpts and prompt IDs for every extracted instruction;
  record uncertain interpretations instead of turning them into hard rules.

Deliverable: structured guideline occurrences, each linked to its source prompt.

### 7. Consolidate recurring preferences

Done: `recurrence_ranger.report` and `evidence_audit`; the ranked catalog is
[docs/GUIDELINES.md](../GUIDELINES.md). Not built: date coverage per theme and changes over
time. The reports count prompts, sessions, project paths and profiles, and the catalog
describes conflicts and conditions but no development over time.

- Group semantically equivalent instructions without erasing useful distinctions
  such as hosted CI versus local CI, tests versus coverage, or README versus
  architecture documentation.
- Count distinct supporting prompts, sessions, and projects; report profile/date
  coverage. Count a guideline once per prompt even if phrased twice within it.
- Show broadly repeated preferences separately from project-specific or one-off
  requirements. Retain one-off guidelines in the evidence catalog.
- Surface exceptions, conflicting instructions, and changes over time. Do not
  silently choose a universal rule where the history is conditional.
- Distinguish explicit user requirements from inferred preferences, and explain
  confidence using evidence rather than unsupported numerical scores.

Deliverable: a ranked catalog with evidence, counts, scope, and conflicts.

### 8. Validate coverage and write the reusable guidance

Done: [docs/EVIDENCE.md](../EVIDENCE.md) records the counts, the hand-checked
label quality and the limits; [docs/agentic-view.html](../agentic-view.html)
summarises the result and argues against it.

- Test extraction against representative schemas, mixed content blocks,
  duplicates, injected context, malformed records, and multiple rules per prompt.
- Audit both included and excluded prompts across profiles, projects, dates, and
  schemas. Review uncertain cases and missed guidelines; refine and rerun.
- Reconcile discovered files, processed records, retained prompts, exclusions,
  and failures. Separate measured coverage from unavailable history and remaining
  uncertainty; do not claim perfect semantic recall.
- Produce [docs/GUIDELINES.md](../GUIDELINES.md) as a concise reusable set of agent
  instructions, and [docs/EVIDENCE.md](../EVIDENCE.md) as the supporting catalog with
  counts and source references rather than private excerpts.
- Document how to reproduce the extraction and update it with new sessions.

## Capture milestone completion criteria

- All four requested profiles have an explicit inventory result.
- All discovered in-scope retained records are stored, or failures and unsupported
  formats are explicitly accounted for, without a software-keyword filter.
- New records are collected continuously within a documented target delay.
- Historical backfill does not block live ingestion indefinitely; report separate
  progress and lag for active capture and historical work.
- Restarting or rescanning neither loses complete records nor creates duplicate
  physical ingestion records; source aliases retain their provenance.
- Partial writes, truncation/replacement, malformed records, and unavailable
  sources have tested behavior and visible status.
- Unknown schemas remain available as raw data; pending fragments are accounted
  for separately. Storage failures do not advance checkpoints past uncaptured data.
- SQLite can be queried for sessions, user messages, and original records, with
  traceable source locations; backup and restore instructions are documented.
- Code, schema, checks, and documentation are committed locally; database contents
  and private exports remain outside version control.

Capture completeness is bounded by what local logs retain and what the collector
can observe. Neither approach can recover data deleted before it was read or
changes made entirely while collection was unavailable. Report those limits and
detected gaps rather than promising lossless capture under all circumstances.

## Eventual guideline-analysis completion criteria

- All four requested profiles have an explicit inventory result.
- Every discovered in-scope source is processed or has a recorded reason it was
  not processed; all extracted human prompts receive a relevance decision.
- Multi-guideline prompts produce multiple independently traceable occurrences.
- Duplicate log copies do not inflate recurrence, while genuine repetition does.
- Every final guideline has evidence, scope, and an explicit confidence rationale.
- The report includes new themes beyond the seed categories where the data
  supports them, along with contradictions and coverage limitations.
- Each completed work step has a separate commit. The SemVer history rewrite is
  explicitly authorized for a force push; private corpus data remains local.

## Local commit practice

Review each step's diff and run `./localpipeline.sh` for every code change;
its version-history stage expects a clean working tree, so run it right after
committing. Stage only that step's files. Keep source logs unchanged and private
corpus artifacts untracked/ignored. Increment the patch version once in every
commit, starting with `0.0.1` in the root commit; keep package version fields in
sync whenever those files exist. Record the commit for each completed step in
the progress report to Marcel.
