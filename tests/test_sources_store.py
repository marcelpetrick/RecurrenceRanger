import json
import os
import sqlite3
from pathlib import Path

import pytest

from recurrence_ranger.sources import Source, conversation_files, discover, load_manifest
from recurrence_ranger.store import Store, connect_read_only


def test_discovery_keeps_explicit_missing_and_deduplicates_alias(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    (home / ".claude-copy").symlink_to(home / ".claude")
    (home / ".claude.lock").mkdir()
    manifest = tmp_path / "sources.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sources": [
                    {"tool": "claude", "label": "Primary", "home": str(home / ".claude-copy")},
                    {"tool": "codex", "label": "Missing", "home": str(home / ".codex-dmo")},
                ],
            }
        )
    )
    monkeypatch.setenv("HOME", str(home))
    sources = discover(manifest, home=home)
    assert len([s for s in sources if s.tool == "claude"]) == 1
    assert next(s for s in sources if s.label == "Missing").exists is False


def test_file_walk_does_not_follow_directory_symlinks(tmp_path):
    root = tmp_path / "claude"
    project = root / "projects" / "one"
    project.mkdir(parents=True)
    (project / "a.jsonl").write_text("{}\n")
    (root / "projects" / "loop").symlink_to(root / "projects")
    assert conversation_files(Source("claude", "test", root, "test")) == [project / "a.jsonl"]


def test_store_schema_backup_and_newer_version_guard(tmp_path):
    path = tmp_path / "private" / "db.sqlite3"
    store = Store(path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert store.db.execute("PRAGMA user_version").fetchone()[0] == 2
    with store.db:
        store.db.execute(
            "INSERT INTO sources VALUES (?,?,?,?,?,?,?)",
            ("claude:one", "claude", "One", "/one", "test", 1, "now"),
        )
    backup = tmp_path / "backup.sqlite3"
    store.backup(backup)
    assert sqlite3.connect(backup).execute("SELECT label FROM sources").fetchone() == ("One",)
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=999")
    with pytest.raises(RuntimeError, match="newer"):
        Store(path)


def test_manifest_rejects_unknown_schema_and_tools(tmp_path):
    path = tmp_path / "sources.json"
    path.write_text(json.dumps({"schema_version": 2, "sources": []}))
    with pytest.raises(ValueError, match="unsupported source manifest"):
        load_manifest(path)
    path.write_text(json.dumps({"schema_version": 1, "sources": {}}))
    with pytest.raises(ValueError, match="unsupported source manifest"):
        load_manifest(path)
    path.write_text(
        json.dumps(
            {"schema_version": 1, "sources": [{"tool": "gemini", "label": "G", "home": "~/.g"}]}
        )
    )
    with pytest.raises(ValueError, match="unsupported tool: gemini"):
        load_manifest(path)


def test_discovery_reads_environment_and_launcher_homes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude-env" / "projects").mkdir(parents=True)
    (home / ".codex-launcher" / "sessions").mkdir(parents=True)
    (home / ".zshrc").write_text(
        "# export CODEX_HOME=$HOME/.codex-commented\n"
        'export CODEX_HOME="$HOME/.codex-launcher"\n'
        "alias c='env CLAUDE_CONFIG_DIR=~/.claude-alias claude'\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude-env"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    sources = discover(home=home)
    homes = {str(source.home) for source in sources}
    origins = {source.origin for source in sources}
    assert next(s for s in sources if s.origin == "environment").home == home / ".claude-env"
    assert str(home / ".codex-launcher") in homes
    assert str(home / ".claude-alias") in homes
    assert str(home / ".codex-commented") not in homes
    assert origins >= {"environment", "launcher:.zshrc", "default"}


def test_discovery_survives_unreadable_shell_configuration(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config" / "fish").mkdir(parents=True)
    (home / ".zshrc").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert [source.origin for source in discover(home=home)] == ["default", "default"]


def test_codex_files_include_archives_and_skip_other_names(tmp_path):
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    (home / "archived_sessions").mkdir()
    rollout = home / "sessions" / "rollout-1.jsonl"
    archived = home / "archived_sessions" / "rollout-0.jsonl"
    for path in (rollout, archived):
        path.write_text("{}\n")
    (home / "sessions" / "notes.jsonl").write_text("{}\n")
    (home / "history.jsonl").write_text("{}\n")
    found = conversation_files(Source("codex", "Codex", home, "test"))
    assert set(found) == {rollout, archived, home / "history.jsonl"}


def test_store_migrates_a_first_generation_database(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
          CREATE TABLE sources (id TEXT PRIMARY KEY, tool TEXT NOT NULL, label TEXT NOT NULL,
            home TEXT NOT NULL, origin TEXT NOT NULL, available INTEGER NOT NULL,
            last_seen TEXT NOT NULL);
          CREATE TABLE files (id INTEGER PRIMARY KEY, source_id TEXT NOT NULL,
            path TEXT NOT NULL UNIQUE, last_seen TEXT, missing INTEGER NOT NULL DEFAULT 0,
            current_generation INTEGER);
          CREATE TABLE generations (id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL,
            number INTEGER NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
            reason TEXT NOT NULL, created_at TEXT NOT NULL, checkpoint INTEGER NOT NULL DEFAULT 0,
            fingerprint TEXT NOT NULL DEFAULT '', last_size INTEGER NOT NULL DEFAULT 0,
            last_mtime_ns INTEGER NOT NULL DEFAULT 0, UNIQUE(file_id,number));
          CREATE TABLE raw_records (id INTEGER PRIMARY KEY, generation_id INTEGER NOT NULL,
            start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL, data BLOB NOT NULL,
            digest TEXT NOT NULL, captured_at TEXT NOT NULL, parse_status TEXT NOT NULL,
            parse_error TEXT, UNIQUE(generation_id,start_offset,end_offset));
          INSERT INTO raw_records VALUES (1,1,0,3,'{}\n','d','now','parsed',NULL);
          PRAGMA user_version=1;
        """)
    store = Store(path)
    try:
        assert store.db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert store.db.execute("SELECT parser_version FROM raw_records").fetchone() == (1,)
        tables = {
            row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"file_aliases", "ingestion_runs"} <= tables
    finally:
        store.close()


@pytest.mark.parametrize("name", ["a#b", "a?b", "a%20b", "a b"])
def test_a_read_only_database_opens_the_named_file(tmp_path, name):
    path = tmp_path / name / "db.sqlite3"
    store = Store(path)
    with store.db:
        store.db.execute(
            "INSERT INTO sources VALUES (?,?,?,?,?,?,?)",
            ("claude:one", "claude", "One", "/one", "test", 1, "now"),
        )
    store.close()
    db = connect_read_only(path)
    try:
        assert db.execute("SELECT label FROM sources").fetchall() == [("One",)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM sources")
    finally:
        db.close()


def test_a_backup_closes_its_target_connection(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite3")
    opened = []
    connect = sqlite3.connect

    class Tracked(sqlite3.Connection):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def tracking(path, *args, **kwargs):
        connection = connect(path, *args, factory=Tracked, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr("recurrence_ranger.store.sqlite3.connect", tracking)
    store.backup(tmp_path / "backup.sqlite3")
    monkeypatch.undo()
    store.close()
    assert [connection.closed for connection in opened] == [True]


def _labels(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT label FROM sources ORDER BY label").fetchall()
    finally:
        db.close()


def _add_source(store, label):
    with store.db:
        store.db.execute(
            "INSERT INTO sources VALUES (?,?,?,?,?,?,?)",
            (f"claude:{label}", "claude", label, f"/{label}", "test", 1, "now"),
        )


def test_a_backup_does_not_replace_another_database(tmp_path):
    corpus = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(corpus) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO prompts VALUES (7)")
    db.close()
    before = corpus.read_bytes()
    store = Store(tmp_path / "db.sqlite3")
    with pytest.raises(RuntimeError) as refused:
        store.backup(corpus)
    store.close()
    assert str(refused.value) == f"{corpus} holds another database"
    assert corpus.read_bytes() == before


def test_a_backup_onto_the_live_database_is_refused(tmp_path):
    path = tmp_path / "db.sqlite3"
    link = tmp_path / "link.sqlite3"
    link.symlink_to(path)
    store = Store(path)
    _add_source(store, "One")
    for target in (path, link):
        with pytest.raises(RuntimeError) as refused:
            store.backup(target)
        assert str(refused.value) == f"{target} is the live database"
    store.close()
    assert _labels(path) == [("One",)]


def test_a_backup_replaces_an_older_backup_or_an_empty_file(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    older, empty = tmp_path / "older.sqlite3", tmp_path / "empty.sqlite3"
    empty.touch()
    _add_source(store, "One")
    store.backup(older)
    assert _labels(older) == [("One",)]
    _add_source(store, "Two")
    store.backup(older)
    store.backup(empty)
    store.close()
    assert _labels(older) == _labels(empty) == [("One",), ("Two",)]


@pytest.mark.parametrize(
    ("rc", "text"),
    [
        (".zshrc", "alias work='CODEX_HOME={path} codex'"),
        (".zshrc", 'alias work="CODEX_HOME={path} codex"'),
        (".zshrc", "export CODEX_HOME='{path}'"),
        (".zshrc", "CODEX_HOME={path} codex"),
        (".config/fish/config.fish", "set -gx CODEX_HOME {path}"),
        (".config/fish/config.fish", 'set --global --export CODEX_HOME "{path}"'),
    ],
)
def test_launcher_forms_that_name_a_home_are_discovered(tmp_path, monkeypatch, rc, text):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    path = tmp_path / rc
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.format(path="/data/work") + "\n")
    found = [source for source in discover(home=tmp_path) if source.origin == f"launcher:{rc}"]
    assert [(source.tool, str(source.home)) for source in found] == [("codex", "/data/work")]


@pytest.mark.parametrize(
    ("line", "homes"),
    [
        ('export CODEX_HOME="$HOME"/.codex-work', ["{home}/.codex-work"]),
        ('CODEX_HOME="/data/my codex" codex', ["/data/my codex"]),
        ("CODEX_HOME=/data/my\\ codex codex", ["/data/my codex"]),
        ("alias a='CODEX_HOME=/x' b='codex'", ["/x"]),
        ("alias a='CODEX_HOME=/x codex' b='env CODEX_HOME=/y codex'", ["/x", "/y"]),
        ("alias a 'env CODEX_HOME=/x codex'", ["/x"]),
        ("alias a='codex'; CODEX_HOME='/x y' codex", ["/x y"]),
        ("bash -c 'CODEX_HOME=/x codex'", ["/x"]),
        ('work() { CODEX_HOME=/x codex "$@"; }', ["/x"]),
        ("set -gx CODEX_HOME /x; codex", ["/x"]),
        ("CODEX_HOME=/x codex # don't change", ["/x"]),
        ("echo 'open quote; export CODEX_HOME=/x", ["/x"]),
        # Only an unquoted "#" at the start of a word begins a comment.
        (
            'work() { [ $# -eq 0 ] && set -- resume; CODEX_HOME=/data/work codex "$@"; }',
            ["/data/work"],
        ),
        ('work() { echo "${1#--}" ${1#--}; CODEX_HOME=/x codex; }', ["/x"]),
        ("CODEX_HOME=/data/a#b codex", ["/data/a#b"]),
        ("CODEX_HOME='/data/a'#b codex", ["/data/a#b"]),
        ("CODEX_HOME=/data/a\\ #b codex", ["/data/a #b"]),
        ('CODEX_HOME="/data/a #b" codex', ["/data/a #b"]),
        ("CODEX_HOME='/data/a #b' codex", ["/data/a #b"]),
        ("CODEX_HOME=/x codex # don't use CODEX_HOME=/old", ["/x"]),
        ("CODEX_HOME=/x codex;# CODEX_HOME=/old", ["/x"]),
        ("alias a='CODEX_HOME=/x codex # CODEX_HOME=/old'", ["/x"]),
        # None of these names a home that holds transcripts.
        ('export CODEX_HOME="$HOME"', []),
        ("export CODEX_HOME=~no-such-user-here/codex", []),
        ("CODEX_HOME= codex", []),
        ("CODEX_HOME=$(pwd)/x codex", []),
        ('CODEX_HOME="$NO_SUCH_VARIABLE/x" codex', []),
        ('work() { CODEX_HOME="$HOME/.codex-$1" codex; }', []),
        ("CODEX_HOME=/data/$(hostname)/x codex", []),
        ("CODEX_HOME=/data/`hostname`/x codex", []),
        ("set -e CODEX_HOME", []),
        ("echo set; echo CODEX_HOME /x", []),
        ("echo NOT_CODEX_HOME=/x", []),
    ],
)
def test_a_launcher_line_is_read_like_the_shell_reads_it(tmp_path, monkeypatch, line, homes):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / ".zshrc").write_text(line + "\n")
    found = [str(s.home) for s in discover(home=tmp_path) if s.origin == "launcher:.zshrc"]
    assert found == [home.format(home=tmp_path) for home in homes]


def test_an_environment_home_of_an_unknown_user_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "~no-such-user-here/codex")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert [source.origin for source in discover(home=tmp_path)] == ["default", "default"]


def test_a_home_that_is_not_valid_text_gets_an_escaped_name_and_id(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/data/me\udcff")
    monkeypatch.setenv("CODEX_HOME", "/data/work\udcff")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / ".zshrc").write_text("CLAUDE_CONFIG_DIR=$HOME-rc claude\n")
    found = [(s.label, s.id, s.home, s.origin) for s in discover(home=tmp_path)]
    assert found == [
        ("work\\xff", "codex:/data/work\\xff", Path("/data/work\udcff"), "environment"),
        ("me\\xff-rc", "claude:/data/me\\xff-rc", Path("/data/me\udcff-rc"), "launcher:.zshrc"),
        ("claude", f"claude:{tmp_path}/.claude", tmp_path / ".claude", "default"),
        ("codex", f"codex:{tmp_path}/.codex", tmp_path / ".codex", "default"),
    ]


def test_an_unreadable_directory_is_reported(tmp_path):
    source = Source("codex", "Codex", tmp_path, "test")
    closed = tmp_path / "sessions" / "closed"
    closed.mkdir(parents=True)
    (tmp_path / "sessions" / "rollout-1.jsonl").touch()
    closed.chmod(0)
    failures = []
    try:
        found = conversation_files(source, failures.append)
        assert conversation_files(source) == found
    finally:
        closed.chmod(0o700)
    assert [path.name for path in found] == ["rollout-1.jsonl"]
    # The missing archive directory is normal and no failure.
    assert [failure.filename for failure in failures] == [str(closed)]


def test_a_mention_of_the_variable_is_not_an_assignment(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / ".zshrc").write_text('echo "CODEX_HOME is /data/x"\nMY_CODEX_HOME=/data/y\n')
    assert {source.origin for source in discover(home=tmp_path)} == {"default"}


def _version_1(path):
    Store(path).close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE raw_records DROP COLUMN parser_version")
        db.execute("DROP TABLE file_aliases")
        db.execute("DROP TABLE ingestion_runs")
        db.execute("PRAGMA user_version=1")
    db.close()


def test_an_interrupted_migration_leaves_the_old_schema_and_can_be_repeated(tmp_path):
    path = tmp_path / "db.sqlite3"
    _version_1(path)
    with sqlite3.connect(path) as db:
        # An index with the name of the last new table makes the migration fail half-way.
        db.execute("CREATE INDEX ingestion_runs ON errors(stage)")
    db.close()
    with pytest.raises(sqlite3.OperationalError):
        Store(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        columns = [row[1] for row in db.execute("PRAGMA table_info(raw_records)")]
        assert "parser_version" not in columns
        db.execute("DROP INDEX ingestion_runs")
    db.close()
    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (2,)
    store.close()


def test_a_migration_finished_by_another_process_is_not_repeated(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    store._migrate_from_1()
    assert store.db.execute("PRAGMA user_version").fetchone() == (2,)
    assert not store.db.in_transaction
    store.close()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ([], "unsupported source manifest"),
        ({"schema_version": 1, "sources": ["x"]}, "source 1 in the manifest needs a text tool"),
        (
            {
                "schema_version": 1,
                "sources": [
                    {"tool": "claude", "label": "A", "home": "~/.a"},
                    {"tool": "claude", "home": "~/.b"},
                ],
            },
            "source 2 in the manifest needs a text label",
        ),
        (
            {"schema_version": 1, "sources": [{"tool": "claude", "label": "A", "home": 1}]},
            "source 1 in the manifest needs a text home",
        ),
    ],
)
def test_a_malformed_manifest_names_the_problem(tmp_path, content, message):
    path = tmp_path / "sources.json"
    path.write_text(json.dumps(content))
    with pytest.raises(ValueError, match=message):
        load_manifest(path)


@pytest.mark.parametrize("create", [True, False])
def test_another_database_is_refused_and_left_unchanged(tmp_path, create):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY)")
    db.close()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="is not a capture database"):
        Store(path, create=create)
    assert path.read_bytes() == before


def test_an_empty_file_is_only_accepted_by_a_collector(tmp_path):
    path = tmp_path / "db.sqlite3"
    path.touch()
    with pytest.raises(RuntimeError, match="is not a capture database"):
        Store(path, create=False)
    assert path.stat().st_size == 0
    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (2,)
    assert store.db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    store.close()
    Store(path, create=False).close()


def _columns(db):
    tables = [
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    ]
    # Column order differs after ALTER TABLE; name, type, NOT NULL, default and key must not.
    return {
        table: sorted(row[1:] for row in db.execute(f"PRAGMA table_info({table})"))
        for table in tables
    }


def test_a_migrated_database_has_the_columns_of_a_new_one(tmp_path):
    new = Store(tmp_path / "new.sqlite3")
    expected = _columns(new.db)
    old = Store(tmp_path / "old.sqlite3")
    old.db.executescript("""
      DROP TABLE file_aliases;
      DROP TABLE ingestion_runs;
      ALTER TABLE raw_records DROP COLUMN parser_version;
      PRAGMA user_version=1;
    """)
    old.close()
    migrated = Store(tmp_path / "old.sqlite3")
    for name, columns in _columns(migrated.db).items():
        if name == "raw_records":
            # The default marks the records that were parsed before the version was kept.
            columns = [column for column in columns if column[0] != "parser_version"]
            assert set(columns) < set(expected[name])
        else:
            assert columns == expected[name], name
    assert set(_columns(migrated.db)) == set(expected)
    migrated.close()
    new.close()


def test_new_directories_and_files_are_private(tmp_path):
    before = os.umask(0)
    try:
        store = Store(tmp_path / "data" / "deep" / "db.sqlite3")
        store.backup(tmp_path / "copies" / "deep" / "backup.sqlite3")
        # Neither step minds a directory that exists.
        store.backup(tmp_path / "copies" / "deep" / "second.sqlite3")
        store.close()
        Store(tmp_path / "data" / "deep" / "db.sqlite3").close()
    finally:
        os.umask(before)
    for path in ("data/deep", "copies/deep"):
        assert (tmp_path / path).stat().st_mode & 0o777 == 0o700
    for path in ("data/deep/db.sqlite3", "copies/deep/backup.sqlite3"):
        assert (tmp_path / path).stat().st_mode & 0o777 == 0o600


def test_the_status_of_a_source_reports_each_measurement(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    store.db.executescript("""
      INSERT INTO sources VALUES ('c','codex','Second','/c','test',0,'now');
      INSERT INTO sources VALUES ('a','claude','First','/a','test',1,'now');
      INSERT INTO files(id,source_id,path) VALUES (1,'a','/1'),(2,'a','/2'),(3,'a','/3');
      INSERT INTO generations(id,file_id,number,device,inode,reason,created_at,checkpoint,last_size)
        VALUES (1,1,1,1,1,'r','now',10,1000),(2,1,2,1,1,'r','now',20,25),(3,2,1,1,1,'r','now',5,6);
      UPDATE files SET current_generation=2 WHERE id=1;
      UPDATE files SET current_generation=3 WHERE id=2;
      INSERT INTO raw_records(generation_id,start_offset,end_offset,data,digest,captured_at,
                              parse_status,parser_version)
        VALUES (1,0,1,'x','d','now','parsed',1),(2,0,1,'x','d','now','parsed',1),
               (2,1,2,'x','d','now','parsed',1),(3,0,1,'x','d','now','parsed',1);
      INSERT INTO pending_fragments VALUES (1,1,'x','abandoned','now'),(2,2,'x','pending','now');
      INSERT INTO errors(source_id,path,stage,detail,created_at,resolved_at)
        VALUES ('a','/1','capture','d','now',NULL),('a','/2','stat','d','now',NULL),
               ('a','/3','stat','d','now',NULL),('a','/3','walk','d','now',NULL),
               ('a','/3','walk','d','now',NULL),('a','/1','capture','d','now','later');
    """)
    assert store.status() == [
        {
            "label": "First",
            "tool": "claude",
            "available": True,
            "files": 3,
            "records": 4,
            "checkpoint_bytes": 25,
            "observed_bytes": 31,
            "pending_fragments": 1,
            "open_errors": 5,
        },
        {
            "label": "Second",
            "tool": "codex",
            "available": False,
            "files": 0,
            "records": 0,
            "checkpoint_bytes": 0,
            "observed_bytes": 0,
            "pending_fragments": 0,
            "open_errors": 0,
        },
    ]
    store.close()


def test_every_discovered_home_carries_its_tool_name_and_origin(tmp_path, monkeypatch):
    for folder in (
        ".claude/projects",
        ".claude-two/projects",
        ".claude-empty/sessions",
        ".codex-three/sessions",
        ".codex-four/archived_sessions",
        ".codex-empty/projects",
        "env-claude",
        "env-codex",
    ):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / ".profile").write_text(
        f"CLAUDE_CONFIG_DIR={tmp_path}/rc-claude\nCODEX_HOME={tmp_path}/.codex-three\n"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "env-claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "env-codex"))
    found = {
        (source.tool, source.label, str(source.home.relative_to(tmp_path)), source.origin)
        for source in discover(home=tmp_path)
    }
    assert found == {
        ("claude", "env-claude", "env-claude", "environment"),
        ("codex", "env-codex", "env-codex", "environment"),
        ("claude", "rc-claude", "rc-claude", "launcher:.profile"),
        ("codex", ".codex-three", ".codex-three", "launcher:.profile"),
        ("claude", "claude", ".claude", "default"),
        ("codex", "codex", ".codex", "default"),
        ("claude", "claude-two", ".claude-two", "home scan"),
        ("codex", "codex-four", ".codex-four", "home scan"),
    }


@pytest.mark.parametrize("rc", [".zshrc", ".zshenv", ".bashrc", ".profile"])
def test_every_shell_configuration_is_read_to_its_end(tmp_path, monkeypatch, rc):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    (tmp_path / rc).write_bytes(b"# CODEX_HOME=/no\nx=\xff\nCODEX_HOME=/one\nCODEX_HOME=/two\n")
    homes = [str(s.home) for s in discover(home=tmp_path) if s.origin == f"launcher:{rc}"]
    assert homes == ["/one", "/two"]


def test_a_home_found_twice_keeps_the_first_name_and_lists_the_other_path(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    (tmp_path / ".claude" / "projects").mkdir(parents=True)
    (tmp_path / ".claude-link").symlink_to(tmp_path / ".claude")
    [source] = [s for s in discover(home=tmp_path) if s.tool == "claude"]
    assert (source.label, source.origin, source.home) == ("claude", "default", tmp_path / ".claude")
    assert set(source.aliases) == {str(tmp_path / ".claude"), str(tmp_path / ".claude-link")}
