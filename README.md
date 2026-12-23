# Recurrence Ranger

[![Local Pipeline](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/local-pipeline.yml/badge.svg?branch=master)](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/local-pipeline.yml)
[![Quality](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/quality.yml/badge.svg?branch=master)](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/quality.yml)
[![Manual Release](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/manual-release.yml/badge.svg)](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/manual-release.yml)
[![Dependency Drift](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/dependency-drift.yml/badge.svg)](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/dependency-drift.yml)
[![Latest Release](https://img.shields.io/github/v/release/marcelpetrick/RecurrenceRanger?sort=semver)](https://github.com/marcelpetrick/RecurrenceRanger/releases/latest)
[![License: GPL v3 or later](https://img.shields.io/badge/license-GPLv3%20or%20later-blue.svg)](LICENSE)
[![Python 3.15+](https://img.shields.io/badge/Python-3.15%2B-3776ab.svg)](https://www.python.org/)
[![Line coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmarcelpetrick%2FRecurrenceRanger%2Fbadges%2Fline-coverage.json)](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/local-pipeline.yml?query=branch%3Amaster)
[![Branch coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmarcelpetrick%2FRecurrenceRanger%2Fbadges%2Fbranch-coverage.json)](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/local-pipeline.yml?query=branch%3Amaster)
[![Mutation score](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmarcelpetrick%2FRecurrenceRanger%2Fbadges%2Fmutation-score.json)](https://github.com/marcelpetrick/RecurrenceRanger/actions/workflows/local-pipeline.yml?query=branch%3Amaster)
[![Checked with mypy](https://img.shields.io/badge/mypy-checked-2a6db2.svg)](https://mypy-lang.org/)
[![Linted with ruff](https://img.shields.io/badge/ruff-linted-d7ff64.svg)](https://docs.astral.sh/ruff/)

Recurrence Ranger keeps a private, reusable SQLite copy of local Claude and
Codex conversation records, derives an auditable corpus of the prompts a human
actually typed, and turns that corpus into an evidence-backed set of recurring
software-project guidelines. Capture preserves the original JSONL bytes. A
backup and a recorded watermark fix the input of every later stage; model labels
and later code versions can still change the results.

**Author: Marcel Petrick <mail@marcelpetrick.it>**

**License: GPLv3 or later. See [`LICENSE`](LICENSE).**

**Note: project is generated with AI.**

All stages are implemented and have been run over the real local history:
385,404 captured records, 7,882 likely human prompts, every prompt classified
and 5,013 eligible prompts (instruction-labelled plus recall candidates, own
projects excluded) reviewed for the expectations they state. The results are in
[docs/](docs/); the plan and its history are in [PLAN.md](docs/project/PLAN.md).

Authorship stays explicit rather than assumed: captured message rows keep the
source role and are marked `unclassified`, because a transport `user` role alone
does not prove that a human typed the text. The derivation decides authorship
from record flags and content, and keeps 126 prompts as uncertain.

## Results at a glance

The summary page [docs/agentic-view.html](docs/agentic-view.html) presents the
findings, the ranked themes and ten antitheses. GitHub shows it as source; open
the file in a browser or through
[htmlpreview](https://htmlpreview.github.io/?https://github.com/marcelpetrick/RecurrenceRanger/blob/master/docs/agentic-view.html).

[![Key findings: 58% of prompts change software, "get all done" is the most repeated instruction](docs/images/key-findings.png)](docs/agentic-view.html)

[![Every theme ranked by matching prompts, sessions and project paths](docs/images/theme-ranking.png)](docs/agentic-view.html)

## How it works

```mermaid
flowchart TD
    logs["Claude and Codex JSONL logs<br/>four local profiles"]
    raw[("conversations.sqlite3<br/>original bytes, checkpoints")]
    snap[("backup at a fixed<br/>raw-record watermark")]
    corpus[("corpus.sqlite3<br/>likely human prompts")]
    labels["relevance label<br/>per prompt"]
    recall["recall candidates<br/>keyword safety net"]
    themes["theme tags<br/>per instruction prompt"]
    audit["phrase counts<br/>deterministic search"]
    docs["docs/: guidelines, evidence,<br/>summary page"]

    logs -->|"capture: backfill, then poll every 10 s"| raw
    raw -->|backup| snap
    snap -->|"corpus: authorship, duplicates"| corpus
    corpus -->|"classify: local model"| labels
    labels -->|recall| recall
    labels -->|"extract: local model"| themes
    recall --> themes
    corpus -->|evidence_audit| audit
    themes -->|report| docs
    audit --> docs
```

Capture runs continuously and never changes the analysis input: every later
stage reads a backup frozen at one raw-record watermark. That fixes the input,
not the result: the model can label a prompt differently in another run, and
later code versions can count differently. The limits are in
[EVIDENCE.md](docs/EVIDENCE.md#reproducing-this). The two model stages use a
local Ollama model on loopback only, and both resume where they stopped. The
documents in `docs/`, including the summary page, were written from the `report`
and `evidence_audit` output; no stage generates them.

### How long a run takes

Measured on the real history (about 2.5 GB, 400,000 raw records, 7,882 likely
human prompts) on a 20-core laptop with one GPU holding `qwen3.5:4b`:

| Stage | Command | Time |
| --- | --- | ---: |
| First capture of all four profiles | `recurrence-ranger backfill` | 35 s for 412,255 records, file cache warm |
| Keeping capture current | `recurrence-ranger run` (systemd service) | under 1% of one core, new records within 6 s median |
| Consistent online backup | `recurrence-ranger backup` | 5 s |
| Prompt corpus from the backup | `recurrence-ranger-corpus` | about 1 s |
| Relevance triage of 6,769 prompts (6,420 distinct texts) | `recurrence-ranger-classify` | 45–60 min (0.42–0.56 s per text) |
| Recall safety net | `recurrence-ranger-recall` | under 1 s |
| Theme extraction of 5,013 prompts (4,818 distinct texts) | `recurrence-ranger-extract` | about 68 min (0.85 s per text) |
| Report and evidence audit | `recurrence-ranger-report`, `recurrence-ranger-evidence-audit` | under 1 s |
| Summary page | open `docs/agentic-view.html` | instant, static HTML |

A complete analysis from nothing therefore takes about two hours, almost all
of it local model time. The other 1,113 prompts are exact short inputs such as
`/exit` or `continue`, labelled without the model, and a repeated text is sent
to the model only once. With `recurrence-ranger-corpus --carry-labels`, a later
run sends only new or changed prompts to the model, unless the prompt or extractor
version has changed. The model rates and the first
capture come from [PERFORMANCE_REVIEW.md](docs/PERFORMANCE_REVIEW.md), which also
lists the earlier capture runs. The first real run took
longer, 2 h 5 min for triage and 1 h 21 min for extraction by the recorded
timestamps, because the fixes behind those rates landed during it.

## Sources and privacy

The checked-in [sources.json](sources.json) names the four requested profiles:
Claude, Claude DMO, Codex, and Codex DMO. Discovery also checks relevant
environment variables, shell launchers, default homes, and `~/.claude*` /
`~/.codex*` directories. Run `inventory` to inspect what is available on the
current machine. Claude `projects/**/*.jsonl`, Codex rollout files under
`sessions/` and `archived_sessions/`, and each profile's `history.jsonl` are
included. The latter is supplemental and may duplicate transcript prompts.

The default database is
`~/.local/share/recurrence-ranger/conversations.sqlite3` in a private directory.
Its contents, SQLite sidecars, backups, and exports must never be committed or
pushed. Diagnostic commands print paths, counts, and errors, not prompt text.
The raw data may still contain secrets; protect backups to the same standard.
Measured capture coverage and its limits are in
[CAPTURE_ACCEPTANCE.md](docs/project/CAPTURE_ACCEPTANCE.md).

## Setup and first run

Requires Python 3.15 or newer; development uses Python 3.15.3. From this repository:

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/recurrence-ranger --manifest sources.json inventory
.venv/bin/recurrence-ranger --manifest sources.json backfill
.venv/bin/recurrence-ranger status
.venv/bin/recurrence-ranger verify
```

`backfill` resumes from durable checkpoints and repeatedly scans bounded
batches until no complete retained records remain. It reads active files
between older batches. With `--max-files 1`, active files go first, and a file
that failed waits until every other waiting file had its turn. `scan` performs
one bounded cycle; `run` polls continuously. For a manual continuous run:

```sh
.venv/bin/recurrence-ranger --manifest sources.json run --poll-seconds 10
```

`Ctrl+C` stops cleanly. The command uses one writer lock per database, so a
second collector cannot run against the same file. The lock file is the resolved
database path with `.lock` appended to the full file name, for example
`conversations.sqlite3.lock`, so a symlink to the database shares the lock.
Releases up to 0.0.140 used another lock name, such as `conversations.lock`, and
do not notice the new one: stop a running collector before upgrading from such a
version, and start it again afterwards.

`status` shows source availability, observed and captured bytes, raw record counts, pending
fragments, open errors, missing files, and an ingestion watermark. Use
`--db /private/path/name.sqlite3` before the subcommand to select another
database. `status`, `verify` and `backup` need an existing database and report an
error when the path does not exist. `--max-files` and `--file-budget-mib` bound
work per scan. With the 10-second interval, the measured median delay from event
to capture was 5.7 seconds; see
[CAPTURE_ACCEPTANCE.md](docs/project/CAPTURE_ACCEPTANCE.md).

For automatic startup, a sample systemd user unit is in
[deploy/recurrence-ranger.service](deploy/recurrence-ranger.service). Inspect
its paths, then link and start it:

```sh
systemctl --user link "$PWD/deploy/recurrence-ranger.service"
systemctl --user enable --now recurrence-ranger.service
systemctl --user status recurrence-ranger.service
```

To keep a user service running after logout, the host may need user lingering
enabled. Check the service status and collection lag after startup.

## Checks, backup, and restore

Run the same pipeline that hosted CI runs. It checks the pinned tool versions,
formatting, lint, static analysis, every test, a measured coverage report, the
coverage gate and the version history:

```sh
./localpipeline.sh
```

The gate fails unless line coverage and branch coverage each reach 99%.
`COVERAGE_MINIMUM` and `COVERAGE_REPORT` override the threshold and the report
path. `PYTHON` selects the interpreter, so the same gate can run in a second
virtual environment that has the `dev` extra installed:

```sh
PYTHON=~/venvs/recurrence-ranger-check/bin/python ./localpipeline.sh
```

The coverage report itself is not committed.

Mutation testing is a separate script:

```sh
./mutationpipeline.sh
```

It takes minutes and fails below a mutation score of 80%; `MUTATION_MINIMUM`
overrides the threshold. Only a failing test counts as a kill, so timeouts and
untested mutants count against the score.

There are four GitHub workflows. A push of several commits starts one run, which
checks the newest of them; only the version history check covers the others.

- **Local Pipeline** runs `./localpipeline.sh` and `./mutationpipeline.sh` on
  pushes and pull requests to `master`, on the current stable Python 3.15 series,
  and keeps the coverage and mutation reports as artifacts. After a push to `master` it
  publishes the measured coverage and mutation score as badge data on the
  `badges` branch, also when a gate fails. A run that stops before both reports
  are written leaves the badges as they are.
- **Quality** runs the pinned tool check, ruff formatting and lint, and mypy
  on the same pushes and pull requests, for fast feedback without the test suite.
- **Dependency Drift** compares the pinned Python packages with their latest
  stable releases every week. Red means that a pinned package has a newer
  release, not that the project has a defect.
- **Manual Release** is started by hand for a chosen version. It refuses any ref
  other than `master` and any commit without a successful Local Pipeline run for
  its push, which includes the mutation gate. It only publishes after the version
  matches every version field, `./localpipeline.sh` passes again, and the built
  wheel installs and runs. The release is a draft to publish by hand, unless the
  `draft` option is turned off.

`verify` runs SQLite integrity checking and confirms that captured byte ranges
are contiguous up to each generation's committed checkpoint. For a consistent
backup while collection is active:

```sh
.venv/bin/recurrence-ranger backup ~/private-backups/conversations.sqlite3
.venv/bin/recurrence-ranger restore-check ~/private-backups/conversations.sqlite3
```

The backup command uses SQLite's online backup API. It refuses the
live database itself and any target that is neither empty nor a capture database,
so a mistyped path cannot overwrite an unrelated file. An older backup at the
target is replaced. Do not copy only the live database file while WAL mode is
active. `restore-check` opens the backup
read-only, checks integrity, and confirms raw rows can be queried.

To restore a backup that passed `restore-check`, stop the collector and move all
files of the old database away together:

```sh
systemctl --user stop recurrence-ranger.service
mkdir ~/.local/share/recurrence-ranger/before-restore &&
  mv ~/.local/share/recurrence-ranger/conversations.sqlite3* \
    ~/.local/share/recurrence-ranger/before-restore/ &&
  cp ~/private-backups/conversations.sqlite3 ~/.local/share/recurrence-ranger/ &&
  .venv/bin/recurrence-ranger verify
```

A killed collector leaves files ending in `-wal` and `-shm` beside the database.
If they stay there, SQLite mixes their old records into the restored database,
and `verify` can still pass. If `before-restore` already exists, nothing is moved;
choose another name.

If the data directory is gone, for example on a new machine or after a disk loss,
there is nothing to move:

```sh
mkdir -p -m 700 ~/.local/share/recurrence-ranger &&
  cp ~/private-backups/conversations.sqlite3 ~/.local/share/recurrence-ranger/ &&
  .venv/bin/recurrence-ranger verify
```

Start the service again when `verify` shows no problem. Keep the old files for a
while, because they can hold records that the backup lacks. To go back, stop the
service, move the restored `conversations.sqlite3*` files to another new
directory, and move everything in `before-restore` back.

## How capture works and what it cannot recover

Every complete JSONL line of up to 256 MiB is stored with its source, file
generation, byte range, hash, parse status, and parser version. The record insert and checkpoint
move commit together. Incomplete tails remain pending until appended; a tail
left by a replaced, shortened or deleted file is recorded as abandoned. Only one
incomplete tail is kept per generation, so a different incomplete tail that follows
replaces a cut-off one. Unknown records
and malformed JSON are retained as raw bytes. Normalized sessions, messages,
and content blocks are query aids; raw rows remain authoritative.

The collector detects replacement and truncation, and samples the committed
prefix, at most three windows of 256 bytes, for common in-place rewrites. A
rewrite that leaves the sampled bytes unchanged may escape detection, even when
the file's mtime changes or it grows. The collector cannot reconstruct a
record deleted before the collector observed it or data lost during an outage.
A line over 256 MiB blocks its file: neither that line nor anything after it is
stored, and `status` counts it under `open_errors`.
[SOURCE_INVENTORY.md](docs/project/SOURCE_INVENTORY.md) gives the initial
observed coverage. Codex's `thread_history_1.sqlite` is a derived projection
whose rows are not yet ingested separately; rollout JSONL is the primary Codex
source. [CAPTURE_ACCEPTANCE.md](docs/project/CAPTURE_ACCEPTANCE.md) reports the
profiles, files, errors, and gaps at the accepted watermark.

## Development

Implementation details and work packages are in
[IMPLEMENTATION_PLAN.md](docs/project/IMPLEMENTATION_PLAN.md). The code uses
Python's standard library at runtime. Test fixtures are synthetic; no real
transcript belongs in this repository. Commit implementation steps locally with
conventional messages. Do not push private data.

Every commit advances the patch version by one, beginning at `0.0.1` in the
root commit. `VERSION` is the history marker; `pyproject.toml` and the package
`__version__` match it whenever they exist. Before each new commit, run
`python3 scripts/versioning.py bump` and stage all three version files with the
work. After committing, `./localpipeline.sh` verifies the complete linear history
and the package version fields. CI fetches full history for the same check.

## Fixed corpus and local relevance triage

Derive an auditable prompt corpus from a consistent private backup, then run
optional local model triage. The example reads the backup written by the `backup`
command above. The output SQLite file stays outside this repo.
The corpus records a raw-record watermark and parser version, keeps each source
occurrence and its exclusion reason, and links near-time transcript/history
representations of one prompt. Records stored again because a transcript was
moved, rewritten, forked or copied to another profile are counted once when the
copy keeps its original time; see
[the limits](docs/EVIDENCE.md#reproducing-this). Repeated turns remain separate.
The command refuses an output that is neither empty nor a derived corpus, and a
`--watermark` beyond the last record of the backup.

```sh
.venv/bin/recurrence-ranger-corpus \
  ~/private-backups/conversations.sqlite3 \
  ~/.local/share/recurrence-ranger/corpus.sqlite3
.venv/bin/recurrence-ranger-classify \
  ~/.local/share/recurrence-ranger/corpus.sqlite3
.venv/bin/recurrence-ranger-recall \
  ~/.local/share/recurrence-ranger/corpus.sqlite3
.venv/bin/recurrence-ranger-extract \
  ~/.local/share/recurrence-ranger/corpus.sqlite3
.venv/bin/recurrence-ranger-report \
  ~/.local/share/recurrence-ranger/corpus.sqlite3
.venv/bin/recurrence-ranger-evidence-audit \
  ~/.local/share/recurrence-ranger/corpus.sqlite3
```

The classifier uses an installed `qwen3.5:4b` model through local Ollama on
`127.0.0.1`. `--model` selects another local model and `--endpoint` another port.
The endpoint must start with `http://127.0.0.1:`; anything else is rejected, even
`localhost`. `--concurrency` sets how many requests the
model answers at once; four was about twice as fast as one on a single local GPU,
and eight was slower again. If the endpoint stops answering, both stages retry,
then stop with an error and leave those prompts unlabelled for the next run
instead of recording the silence as a decision. Labels are provisional and
resumable. No prompt text goes to a remote endpoint. Review uncertain authorship, model decisions, and source
evidence before writing reusable guidance. The extraction pass tags each
instruction prompt with zero or more atomic project-expectation themes, and
records empty decisions as well. The recall pass flags prompts where a model
non-instruction label conflicts with an explicit software term, so extraction
can inspect them too. It never questions a label made by hand. A classify run that adds, removes or changes a label deletes
the recall result, because it rests on the labels, and
`recurrence-ranger-extract` refuses to start until `recurrence-ranger-recall` has
run on the current labels. It also refuses while a label is outdated after an
upgrade, even if an old recall result exists. A classify run that changes no label
keeps the result.
The extracted tags also need evidence review.

Model answers from an outdated prompt or extractor version are asked again by the
next `classify` or `extract` run; decisions made by an exact rule or by hand are
kept. A decision made by hand has `manual` as its model. Neither command replaces
it, not even by the exact rule for a short input such as `continue`.
Re-deriving the corpus clears old model decisions because prompt IDs and the
watermark may change. `--carry-labels` keeps them for every prompt whose profile,
session and text are unchanged, except failed and outdated answers, so a new
watermark does not cost another full model run. Labels and extraction reviews are
carried independently, so a review made by hand stays when the label beside it is
outdated.

A decision made by hand stays with its own prompt. To find it, the old and new prompts
with the same profile, session and text are paired one to one. Prompts with the same
time go first, in the order of the corpus if several share it. The others are paired
by the closest times, up to 60 seconds apart, and keep their order. The form in which
a time is written does not matter, but a missing or unreadable time pairs only with
the same one.

A prompt without a decision by hand of its own takes the earliest one made by hand for
the same text in that session, or else the earliest model answer. Beside a label made
by hand other than `software_instruction`, a prompt keeps only its own review and takes
none from a repeat.

`manual_decisions_left_out` in the output counts the decisions made by hand whose own
prompt was not found, because it is gone, edited or moved by more than 60 seconds. A
repeat of the text can still take such a decision. The old corpus is replaced, so copy
it first if you may need them.

Prompts that are new, edited or only partly processed stay open for the next resumable run. A new derivation always
clears the recall flags, so run classify, recall and extract again in this order.

Once classify has run, the report shows how far the model stages are:

- `relevance_remaining`: prompts without a current label. A failed model answer
  counts as done here.
- `relevance_model_errors`: prompts whose model answer failed in classify.
- `recall_ran`: whether recall has run on the current labels. It is `false` while any
  model label is outdated.
- `extraction_remaining`: prompts that extraction still has to read, including
  those with an outdated answer. While `recall_ran` is `false`, recall candidates
  are missing from this number. A failed model answer counts as done here too.
- `extraction_model_errors`: prompts whose model answer failed in extract. Shown
  once extract has run.

`extraction_reviewed`, `extraction_model_errors` and the theme counts cover the
prompts that extraction reads now: those with an instruction label or a recall
flag, outside this project. The review of a prompt that lost its label stays stored
but is not counted. A review made by hand counts whatever the label says.

The theme counts are complete only when `recall_ran` is `true` and all four
numbers are 0. To ask the model again about failed prompts, run classify, recall
and extract again.

The active planning conversations for this investigation remain in the private
corpus but are excluded from guideline evidence, so the seed examples in the
request cannot prove themselves by repetition.

Derived results live in [docs/](docs/): the ranked guideline catalog
([GUIDELINES.md](docs/GUIDELINES.md)), the evidence and its limits
([EVIDENCE.md](docs/EVIDENCE.md)), the performance and robustness review
([PERFORMANCE_REVIEW.md](docs/PERFORMANCE_REVIEW.md)) and a summary page
([agentic-view.html](docs/agentic-view.html)) with the counter-analysis.

The evidence audit independently searches the opening 750 characters of likely
human prompts for explicit theme phrases. It reports matched prompt, session,
project-path, and profile counts plus a few raw-record IDs, without printing
prompt text. It excludes this project and the original wishlist project. A
match can be a question, quote, or one-off request, while a differently worded
instruction may not match. Review the linked source records before treating
these counts as support for a reusable guideline.
