"""The schema at head: what the migrations create, that models and migrations agree, and that 0001 upgrades to head."""

import json
import re
import resource
import shutil
import signal
import sqlite3
import threading
import time
from contextlib import closing
from json import dumps, loads
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from covalence import Cid
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from piloop.actor import System
from piloop.db import session
from piloop.db.models import Campaign
from piloop.db.schema import CORE
from piloop.db.session import (
    CAS_ATTRIBUTE,
    MIGRATIONS,
    RELEASES,
    BackupFailed,
    Database,
    MigrationRevision,
    Release,
    SchemaAhead,
    SchemaTooOld,
    alembic_config,
    backups,
    fingerprints,
    heads,
    history,
    migrate,
    revision,
    schema_mismatch,
    scripts,
    stamps,
)
from piloop.db.triggers import PERSISTENT
from piloop.ids import CampaignId
from piloop.plugins.campaign_type.kit.backlog.tables import Idea
from piloop.plugins.campaign_type.kit.pool.judging import judge
from piloop.plugins.campaign_type.kit.pool.pool import Pool
from piloop.version import Version, installed
from scripts.release_triggers import PATH as RELEASE_TRIGGERS, ReleaseTriggers
from tests.conftest import bare_config, disk
from tests.test_deprecated import piloop_version

INBOX = 'ix_comments_inbox'


INBOX_WHERE = 'priority IS NOT NULL AND acked_at IS NULL'


def alembic(path: Path) -> AlembicConfig:
    """The Alembic config of the database at ``path``, with the CAS of its home, as ``migrate`` makes it."""
    cfg = AlembicConfig()
    cfg.set_main_option('script_location', str(MIGRATIONS))
    cfg.set_main_option('sqlalchemy.url', f'sqlite:///{path}')
    cfg.attributes[CAS_ATTRIBUTE] = disk(path.parent)
    return cfg


def test_head_has_every_table_and_trigger_and_matches_the_models(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, 'head')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        tables = [t for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        assert tables == [
            'acks',
            'agent_sessions',
            'alembic_version',
            'archives',
            'campaigns',
            'candidates',
            'comment_kinds',
            'comments',
            'comments_fts',
            'comments_fts_config',
            'comments_fts_data',
            'comments_fts_docsize',
            'comments_fts_idx',
            'evaluations',
            'evaluators',
            'events',
            'first_transfers',
            'idea_links',
            'ideas',
            'ideas_fts',
            'ideas_fts_config',
            'ideas_fts_data',
            'ideas_fts_docsize',
            'ideas_fts_idx',
            'job_files',
            'lease_workers',
            'leases',
            'limits',
            'measurements',
            'migrations',
            'repo_transfers',
            'runs',
            'secrets',
            'sqlite_sequence',
            'target_kinds',
            'techniques',
            'terms',
            'tokens',
            'worker_instances',
            'workspace_snapshots',
        ], 'an external-content FTS5 index has no _content shadow: the text stays in the base table only'
        triggers = [t for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' ORDER BY name")]
        assert triggers == sorted(t.name for t in PERSISTENT if t.requires is None or t.requires in tables), (
            'a core-only upgrade installs each trigger whose tables exist'
        )
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('p', '/p', '{}')")
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 't', 'c')")
        with pytest.raises(
            sqlite3.IntegrityError, match='UNIQUE constraint failed: candidates.campaign_id, candidates.tree_sha'
        ):
            con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 't', 'other commit')")
        with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
            con.execute("UPDATE candidates SET verdict = 'maybe' WHERE id = 1")
        assert con.execute('SELECT status, stopped_reason FROM campaigns').fetchall() == [('active', None)]
        with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
            con.execute("UPDATE campaigns SET status = 'paused' WHERE id = 1")
    command.check(cfg)
    command.downgrade(cfg, 'base')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('PRAGMA user_version').fetchone() == (0,)
        assert (
            con.execute(  # SQLite keeps sqlite_sequence, which AUTOINCREMENT made, and never drops it
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT IN ('alembic_version', 'sqlite_sequence')"
            ).fetchall()
            == []
        )


def test_each_chain_at_head_matches_its_tables(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    engine = create_engine(f'sqlite:///{path}')
    migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    engine.dispose()
    for name in heads():
        command.check(alembic_config(f'sqlite:///{path}', name, disk(tmp_path)))
    with closing(sqlite3.connect(path)) as con:
        assert dict(con.execute('SELECT name, package FROM migrations')) == dict.fromkeys(heads(), 'piloop')


def schema(path: Path) -> list[tuple[str, ...]]:
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as con:
        return con.execute('SELECT type, name, sql FROM sqlite_master ORDER BY name').fetchall()


def test_a_database_of_the_last_release_upgrades_to_every_persistent_trigger_as_the_code_renders_it(
    tmp_path: Path,
) -> None:
    """A database keeps the triggers of the release that created them until a migration creates them again, so a
    change to a trigger's SQL (to an event model that one renders, for example) needs a migration that recreates it."""
    released = ReleaseTriggers.model_validate_json(RELEASE_TRIGGERS.read_text())
    assert released.version == str(piloop_version()), (
        'a release records its triggers: uv run -m scripts.release_triggers'
    )
    path = tmp_path / 'piloop.db'
    for chain, head in released.heads.items():
        if chain in heads():  # a chain that this piloop dropped, such as memory/local, has nothing to run
            command.upgrade(alembic_config(f'sqlite:///{path}', chain, disk(tmp_path)), head)
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
            con.execute(f'DROP TRIGGER {name}')
        for sql in released.triggers.values():
            con.execute(sql)
    engine = create_engine(f'sqlite:///{path}')
    migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    engine.dispose()
    with closing(sqlite3.connect(path)) as con:
        installed = dict(con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"))
    assert installed == {t.name: t.sql().removesuffix(';') for t in PERSISTENT}, (
        'a persistent trigger changed: add a migration that recreates it (recreate or install)'
    )


def test_a_database_at_a_revision_this_build_does_not_have_is_refused_and_left_as_it_was(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    engine = create_engine(f'sqlite:///{path}')
    migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    head = ScriptDirectory.from_config(alembic(path)).get_current_head()
    with closing(sqlite3.connect(path)) as con:
        con.execute("UPDATE alembic_version SET version_num = '0006_role_keys'")
        con.commit()
    before = path.read_bytes()
    this = re.escape(installed())
    with pytest.raises(
        SchemaAhead,
        match=rf'^{re.escape(str(path))} was migrated by a different piloop build \(core revision 0006_role_keys is not in '
        rf'the history of this {this}, which knows up to {head}\): install the piloop that migrated it \(`piloop '
        r'upgrade` for a newer release\), or set PILOOP_HOME to another directory$',
    ):
        migrate(engine, cas=disk(tmp_path), backups=2, daemon=None)
    assert schema_mismatch(path, None, System.HUMAN) is not None
    assert path.read_bytes() == before and list(tmp_path.glob('piloop.db.bak-*')) == []
    engine.dispose()


TOO_OLD = tuple(
    Release(Version(0, minor, 0), {CORE: MigrationRevision(head)})
    for minor, head in ((1, '0067'), (2, '0068'), (3, '0069'))
)
"""Releases for a piloop 0.4 that migrates from 0.3.0's head, 0069: a database at 0067 is two releases behind it."""


@pytest.mark.parametrize(
    ('stamp', 'origin', 'stops'),
    [
        ('0067', 'piloop 0.1', ('0.2', '0.3')),
        ('0068', 'piloop 0.2', ('0.3',)),
    ],
)
def test_a_database_older_than_the_previous_release_is_refused_and_left_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stamp: str, origin: str, stops: tuple[str, ...]
) -> None:
    """Each release migrates only from the head of the one before it, so a database upgrades one release at a time."""
    monkeypatch.setattr(session, 'RELEASES', TOO_OLD)
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), stamp)
    before = path.read_bytes()
    engine = create_engine(f'sqlite:///{path}')
    this = re.escape(installed())
    steps = ', then '.join(
        rf"install piloop {m} \(`uv tool install 'piloop=={m}\.\*'`\) and run `piloop upgrade`" for m in stops
    )
    with pytest.raises(
        SchemaTooOld,
        match=rf'^{re.escape(str(path))} is from {origin} \(schema revision core {stamp}\), and this {this} migrates from'
        rf' piloop 0\.3 \(schema revision core 0069\) or newer: upgrade one release at a time: {steps}, then install this'
        r' piloop again and run `piloop upgrade`$',
    ):
        migrate(engine, cas=disk(tmp_path), backups=3, daemon=None)
    engine.dispose()
    assert path.read_bytes() == before, 'not migrated'
    assert sorted(p.name for p in tmp_path.iterdir()) == ['piloop.db', 'piloop.db.migrate.lock'], 'no backup, no WAL'


def test_a_database_at_the_previous_release_or_newer_migrates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, 'RELEASES', TOO_OLD)
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), '0069')
    engine = create_engine(f'sqlite:///{path}')
    migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    engine.dispose()
    assert stamps(path) == heads()


def test_a_database_that_migrate_creates_or_migrates_is_in_wal_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the first connections of its clients switch it, and that switch fails while another one reads."""
    monkeypatch.setattr(session, 'RELEASES', TOO_OLD)
    fresh, old = tmp_path / 'fresh.db', tmp_path / 'old.db'
    command.upgrade(alembic(old), '0069')
    for path in (fresh, old):
        engine = create_engine(f'sqlite:///{path}')
        migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
        engine.dispose()
        with closing(sqlite3.connect(path)) as con:
            assert con.execute('PRAGMA journal_mode').fetchone() == ('wal',), path.name


def test_a_database_from_before_the_first_recorded_release_names_every_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, 'RELEASES', TOO_OLD[1:])
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), '0067')
    engine = create_engine(f'sqlite:///{path}')
    with pytest.raises(
        SchemaTooOld,
        match=r' is from a piloop before 0\.2 \(schema revision core 0067\), .*: install piloop 0\.2 .*,'
        r' then install piloop 0\.3 ',
    ):
        migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    engine.dispose()


LOCAL_ARCHIVE = 'archive/local'
"""The schema of the built-in archive provider, a plugin's chain."""


def test_a_plugin_chain_older_than_its_head_at_the_previous_release_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floor holds for every chain that the previous release had, not for core's alone."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    command.upgrade(alembic_config(f'sqlite:///{path}', LOCAL_ARCHIVE, disk(tmp_path)), '0002')
    engine = create_engine(f'sqlite:///{path}')
    floor = Release(
        Version(0, 4, 0), {CORE: MigrationRevision(heads()[CORE]), LOCAL_ARCHIVE: MigrationRevision('0003')}
    )
    monkeypatch.setattr(session, 'RELEASES', (*TOO_OLD, floor))
    with pytest.raises(
        SchemaTooOld,
        match=rf' is from piloop 0\.3 \(schema revision core {heads()[CORE]}, archive/local 0002\), and this .* migrates'
        rf' from piloop 0\.4 \(schema revision core {heads()[CORE]}, archive/local 0003\) or newer: .*install piloop 0\.4 ',
    ):
        migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    engine.dispose()


def test_a_database_at_a_revision_that_a_baseline_squashed_is_refused_with_the_releases_to_install_first(
    tmp_path: Path,
) -> None:
    """A 0.3 home's core is at 0053, which core's baseline squashed: not another build's, but older than the floor."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), '0067')
    with closing(sqlite3.connect(path)) as con:
        con.execute("UPDATE alembic_version SET version_num = '0053'")
        con.commit()
    before = path.read_bytes()
    engine = create_engine(f'sqlite:///{path}')
    with pytest.raises(
        SchemaTooOld,
        match=r' is from piloop 0\.3 \(schema revision core 0053\), and this .* migrates from piloop 0\.8 .*: upgrade one'
        r" release at a time: install piloop 0\.4 \(`uv tool install 'piloop==0\.4\.\*'`\) and run `piloop upgrade`, then"
        r" install piloop 0\.5 \(`uv tool install 'piloop==0\.5\.\*'`\) and run `piloop upgrade`, then"
        r" install piloop 0\.6 \(`uv tool install 'piloop==0\.6\.\*'`\) and run `piloop upgrade`, then"
        r" install piloop 0\.7 \(`uv tool install 'piloop==0\.7\.\*'`\) and run `piloop upgrade`, then"
        r" install piloop 0\.8 \(`uv tool install 'piloop==0\.8\.\*'`\) and run `piloop upgrade`, then",
    ):
        migrate(engine, cas=disk(tmp_path), backups=1, daemon=None)
    engine.dispose()
    assert path.read_bytes() == before and list(tmp_path.glob('piloop.db.bak-*')) == []


def test_the_floor_is_the_head_of_the_previous_minor_release() -> None:
    """``RELEASES`` records each minor release and the head of each of its chains, oldest first; the newest is the floor.

    The release of ``X.Y.0`` records ``X.(Y-1).0`` (CONTRIBUTING.md, Release): at the version bump, this fails until it
    does. Until the next bump, the newest may be the version in ``pyproject.toml``, which is then released.
    """
    this = piloop_version()
    versions = [r.version for r in RELEASES]
    assert versions == sorted(versions) and all(v.patch == 0 for v in versions), 'X.Y.0 releases, oldest first'
    assert all(CORE in r.heads for r in RELEASES), "every release has core's head"
    for name, script in scripts().items():
        chain = history(script)
        recorded = [r.heads[name] for r in RELEASES if name in r.heads]
        assert all(head in chain for head in recorded), f'every head of {name} is a revision of its chain'
        positions = [chain.index(head) for head in recorded]
        assert positions == sorted(positions), f'each head of {name} is after the head of the release before it'
    previous = Version(this.major, this.minor - 1, 0)
    assert previous <= versions[-1] <= this, (
        f'piloop {this} migrates from the heads of piloop {previous}: add {previous} and the head of each chain to'
        ' RELEASES'
    )


def branch(tmp_path: Path) -> AlembicConfig:
    """The migrations of a branch cut at 0069 that adds its own, different 0070."""
    copy = tmp_path / 'branch'

    def after_0069(_dir: str, names: list[str]) -> list[str]:
        return [n for n in names if n == '__pycache__' or (n[:4].isdigit() and n[:4] > '0069')]

    shutil.copytree(MIGRATIONS, copy, ignore=after_0069)
    (copy / 'versions' / '0070_role_keys.py').write_text(
        'from alembic import op\n\n'
        "revision = '0070'\ndown_revision = '0069'\nbranch_labels = None\ndepends_on = None\n\n\n"
        'def upgrade() -> None:\n    op.execute("UPDATE campaigns SET config = \'{}\'")\n\n\n'
        'def downgrade() -> None:\n    pass\n'
    )
    cfg = alembic(tmp_path / 'piloop.db')
    cfg.set_main_option('script_location', str(copy))
    return cfg


def test_a_database_that_another_branch_migrated_to_a_revision_of_the_same_id_is_refused_and_left_as_it_was(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'piloop.db'
    cfg = branch(tmp_path)
    command.upgrade(cfg, 'head')
    with closing(sqlite3.connect(path)) as con:  # what the branch's migrate records
        mark = fingerprints(ScriptDirectory.from_config(cfg))['0070']
        con.execute("INSERT INTO migrations (name, package, fingerprint) VALUES ('core', 'piloop', ?)", (mark,))
        con.commit()
    engine = create_engine(f'sqlite:///{path}')
    before, tables = path.read_bytes(), schema(path)
    assert revision(path) == '0070'
    refused = r'core revision 0070 is not in the history of this .*: this build has a different 0070 or one before it\)'
    with pytest.raises(SchemaAhead, match=refused):
        migrate(engine, cas=disk(tmp_path), backups=2, daemon=None)
    assert re.search(refused, str(schema_mismatch(path, None, System.HUMAN)))
    assert path.read_bytes() == before and schema(path) == tables and list(tmp_path.glob('piloop.db.bak-*')) == []
    engine.dispose()


def test_the_fingerprint_of_each_revision_after_a_baseline_is_what_the_squashed_chain_gave_it() -> None:
    """A database records the fingerprint of its revision, a hash of the names of the revisions up to it. A baseline
    counts the names of the revisions that it squashed, so a database migrated before the squash is not refused."""
    assert fingerprints(ScriptDirectory(str(MIGRATIONS))).items() >= {('0067', 1855909650), ('0073', 235322692)}
    marks = {name: fingerprints(script) for name, script in scripts().items()}
    assert (marks['archive/local']['0002'], marks['optimization']['0004']) == (746290332, 468026487)


FLOOR_CHAIN = 'optimization'
FLOOR_HEAD = RELEASES[-1].heads[FLOOR_CHAIN]
"""A chain that moved since the floor, 0.8, and its head there. Core's head is still 0.8's, so a database behind this
piloop and not under the floor is behind on a plugin's chain."""


def at_floor(path: Path, chain: str = FLOOR_CHAIN, head: str = FLOOR_HEAD) -> None:
    """Take ``chain`` of the database at ``path`` back to ``head``, 0.8's optimization by default, with its fingerprint."""
    command.downgrade(alembic_config(f'sqlite:///{path}', chain, disk(path.parent)), head)
    mark = fingerprints(scripts()[chain])[head]
    with closing(sqlite3.connect(path)) as con:
        con.execute('UPDATE migrations SET fingerprint = ? WHERE name = ?', (mark, chain))
        con.commit()


def test_a_migration_first_backs_up_the_database_and_keeps_the_newest_backups(tmp_path: Path) -> None:
    """Before it applies a pending revision, ``migrate`` copies the database next to it, named after the revision it
    is at, and removes the oldest copies beyond ``backups``. Nothing pending, a new database or ``backups=0``: none."""
    path = tmp_path / 'piloop.db'
    engine = create_engine(f'sqlite:///{path}')
    assert migrate(engine, cas=disk(tmp_path), backups=2, daemon=None) is None, 'a new database has nothing to lose'
    at_floor(path)
    with closing(sqlite3.connect(path)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('kept', '/p', '{}')")
        con.commit()
    for old in ('0001-20250101T000000Z', '0002-20250102T000000Z'):
        (tmp_path / f'piloop.db.bak-{old}').write_bytes(b'an older backup')
    backup = migrate(engine, cas=disk(tmp_path), backups=2, daemon=None)
    core = heads()[CORE]
    assert backup is not None and re.fullmatch(rf'piloop\.db\.bak-{core}-\d{{8}}T\d{{6}}Z', backup.name), backup
    assert stamps(backup)[FLOOR_CHAIN] == FLOOR_HEAD
    with closing(sqlite3.connect(f'file:{backup}?mode=ro', uri=True)) as con:
        assert con.execute('SELECT name FROM campaigns').fetchall() == [('kept',)]
        assert con.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    assert sorted(p.name for p in tmp_path.glob('piloop.db.bak-*')) == [
        'piloop.db.bak-0002-20250102T000000Z',
        backup.name,
    ]
    assert migrate(engine, cas=disk(tmp_path), backups=2, daemon=None) is None, 'at head: nothing to back up'
    at_floor(path)
    assert (
        migrate(engine, cas=disk(tmp_path), backups=0, daemon=None) is None
        and len(list(tmp_path.glob('piloop.db.bak-*'))) == 2
    )
    assert stamps(path) == heads()
    engine.dispose()


def test_a_migration_prunes_only_the_backups_that_piloop_wrote_oldest_by_their_time(tmp_path: Path) -> None:
    """SQLite's ``-shm`` and ``-wal`` next to a copy that something opened, a copy that a person named and a name whose
    digits are no time stay. The oldest by the time in its name goes, not the first by name: here a copy of 0067 is older
    than the copy of 0017."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), heads()[CORE])  # the plugins' chains are pending
    engine = create_engine(f'sqlite:///{path}')
    ours = [
        'piloop.db.bak-0067-20250101T000000Z',
        'piloop.db.bak-0017-20250102T000000Z',
        'piloop.db.bak-0067-20250103T000000Z',
        'piloop.db.bak-0067-20250104T000000Z',
    ]
    others = [
        'piloop.db.bak-mine',
        'piloop.db.bak-0067-20251399T000000Z',
        'piloop.db.bak-0067-20250104T000000Z-shm',
        'piloop.db.bak-0067-20250104T000000Z-wal',
    ]
    for name in (*ours, *others):
        (tmp_path / name).write_bytes(b'a copy')
    backup = migrate(engine, cas=disk(tmp_path), backups=4, daemon=None)
    assert backup is not None
    assert sorted(p.name for p in tmp_path.glob('piloop.db.bak-*')) == sorted([*ours[1:], backup.name, *others])
    assert backups(path) == [tmp_path / name for name in ours[1:]] + [backup]
    engine.dispose()


def test_a_backup_that_fails_leaves_the_database_unmigrated_and_no_partial_copy(tmp_path: Path) -> None:
    """A full disk, as a limit on the size of the files this process writes: the copy fails, nothing is migrated."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), heads()[CORE])  # the plugins' chains are pending
    engine = create_engine(f'sqlite:///{path}')
    limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    previous = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # a write past the limit fails instead of killing
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024, limit[1]))
    try:
        with pytest.raises(BackupFailed, match=r'could not back up .*, so it was not migrated: free some space'):
            migrate(engine, cas=disk(tmp_path), backups=3, daemon=None)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limit)
        signal.signal(signal.SIGXFSZ, previous)
    assert stamps(path) == {CORE: heads()[CORE]} and list(tmp_path.glob('piloop.db.bak-*')) == []
    engine.dispose()


def test_idea_links_stay_inside_the_campaign_never_point_at_the_idea_itself_and_go_with_either_idea(
    tmp_path: Path,
) -> None:
    """CHECKs refuse a self-link and an unknown kind, the trigger a link into another campaign (or to no idea)."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    link = 'INSERT INTO idea_links (idea_id, target_id, kind) VALUES '
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute('PRAGMA foreign_keys=ON')
        con.executescript(
            "INSERT INTO campaigns (name, path, config) VALUES ('p', '/p', '{}'), ('q', '/q', '{}');"
            'INSERT INTO ideas (campaign_id, title, hypothesis, created_by, track)'
            " VALUES (1, 'first', 'h', 't', 'a'), (2, 'other', 'h', 't', 'a'), (1, 'then', 'h', 't', 'a');"
        )
        refused = {
            "(1, 1, 'after')": 'CHECK constraint failed: idea_links_not_self',
            "(1, 3, 'blocks')": 'CHECK constraint failed: linkkind',
            "(1, 2, 'after')": 'idea_links: idea_id and target_id must be ideas of the same campaign',
            "(1, 99, 'supersedes')": 'idea_links: idea_id and target_id must be ideas of the same campaign',
        }
        for values, error in refused.items():
            with pytest.raises(sqlite3.IntegrityError, match=error):
                con.execute(link + values)
        con.execute(link + "(3, 1, 'after'), (3, 1, 'supersedes')")  # one pair may carry both kinds
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE constraint failed: idea_links.idea_id'):
            con.execute(link + "(3, 1, 'after')")
        con.execute('DELETE FROM ideas WHERE id = 1')
        assert con.execute('SELECT count(*) FROM idea_links').fetchone() == (0,), 'links go with the target'
        con.execute(
            "INSERT INTO ideas (campaign_id, title, hypothesis, created_by, track) VALUES (1, 'again', 'h', 't', 'a')"
        )
        con.execute(link + "(4, 3, 'after')")
        con.execute('DELETE FROM ideas WHERE id = 4')
        assert con.execute('SELECT count(*) FROM idea_links').fetchone() == (0,), 'and with the idea'


def test_idea_titles_are_unique_per_campaign(db: Database) -> None:
    """Concurrent research sweeps that land on the same title collide at insert; another campaign may reuse it."""
    with db.session() as s:
        s.add(Campaign(name='a', path='/a', config=bare_config('a')))
        s.add(Campaign(name='b', path='/b', config=bare_config('b')))
        s.commit()
        s.add(Idea(track='score', campaign_id=1, title='target encoding', hypothesis='x', created_by='research#1'))
        s.add(Idea(track='score', campaign_id=2, title='target encoding', hypothesis='x', created_by='research#2'))
        s.commit()
        s.add(Idea(track='score', campaign_id=1, title='target encoding', hypothesis='y', created_by='research#3'))
        with pytest.raises(IntegrityError, match='UNIQUE constraint failed: ideas.campaign_id, ideas.title'):
            s.commit()


def test_concurrent_migrations_of_a_fresh_database_run_one_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two daemons starting on a fresh home both call ``migrate``: unserialised, both read "no revision" and the second
    dies on ``CREATE TABLE comments`` (the ``piloop serve --detach`` race). A second ``migrate`` must wait until the
    first is out of Alembic, then find the database at head and do nothing.
    """
    path = tmp_path / 'piloop.db'
    real = command.upgrade
    inside = threading.Event()  # the first upgrade has started and is parked ...
    release = threading.Event()  # ... until the test lets it finish
    entered: list[str] = []

    def gated(cfg: AlembicConfig, rev: str) -> None:
        entered.append(threading.current_thread().name)
        if threading.current_thread().name == 'first':
            inside.set()
            assert release.wait(5)
        real(cfg, rev)

    monkeypatch.setattr(command, 'upgrade', gated)
    engines = [create_engine(f'sqlite:///{path}') for _ in range(2)]
    first = threading.Thread(
        target=migrate, args=(engines[0],), kwargs={'cas': disk(tmp_path), 'backups': 0, 'daemon': None}, name='first'
    )
    second = threading.Thread(
        target=migrate, args=(engines[1],), kwargs={'cas': disk(tmp_path), 'backups': 0, 'daemon': None}, name='second'
    )
    first.start()
    assert inside.wait(5)
    second.start()
    time.sleep(0.3)
    assert entered == ['first'], 'the second migrate entered Alembic while the first was still upgrading'
    release.set()
    first.join(5)
    second.join(5)
    assert set(entered) == {'first'}, 'the second found the database at head'
    assert stamps(path) == heads()
    for engine in engines:
        engine.dispose()


TAKES_0015 = 'project_id IN (SELECT "Project_Id" FROM evaluators) AND title NOT LIKE \'%projects%\' -- projects: kept'
"""A role's ``takes`` at revision 0015: identifiers to rename (one quoted, in another case), a literal and a comment."""
WHEN_0015 = "SELECT 1 FROM projects WHERE id = :project AND json_extract(config, '$.evaluator_id') IS NULL"


TAKES_0017 = 'id IN (SELECT run_id FROM "Workers" WHERE kind = \'worker\') -- workers: kept'
"""A role's ``takes`` at revision 0017: the table to rename (quoted, in another case), a literal and a comment."""


def at_0017(con: sqlite3.Connection) -> None:
    """Fill a database at revision 0017 with a row of every kind that names the worker role or the ``workers`` table."""
    roles = {
        'worker': {'takes': TAKES_0017},
        'research': {'triggers': [{'kind': 'sql', 'when': 'SELECT 1 FROM workers'}]},
    }
    con.execute("INSERT INTO campaigns (name, path, config) VALUES ('p', '/p', ?)", (json.dumps({'roles': roles}),))
    con.execute(
        "INSERT INTO ideas (campaign_id, title, hypothesis, track, created_by) VALUES (1, 't', 'h', 'main', 'worker#1')"
    )
    con.execute("INSERT INTO candidates (campaign_id, tree_sha, commit_sha) VALUES (1, 't', 'c')")
    con.execute(
        'INSERT INTO runs (idea_id, attempt, base_candidate_id, harness, model, role, updated_by) VALUES'
        " (1, 1, 1, 'claude', 'm', 'worker', 'worker#1'), (1, 2, 1, 'claude', 'm', 'critic', 'critic#2')"
    )
    con.execute(
        "INSERT INTO workers (kind, campaign_id, run_id, updated_by) VALUES ('worker', 1, 1, NULL), ('research', 1, NULL, NULL)"
    )
    con.execute(
        "INSERT INTO comments (target_kind, target_id, author, body) VALUES ('worker', 1, 'worker#1', 'a worker')"
    )
    con.execute(
        'INSERT INTO events (kind, actor, target_kind, target_id, payload) VALUES'
        " ('worker.wrap_up', 'daemon', 'worker', 1, '{}'),"
        " ('worker.started', 'daemon', 'worker', 1, '{\"reason\": \"worker\"}'),"
        " ('research.finished', 'daemon', 'worker', 2, '{}'),"
        " ('candidate.verdict', 'worker#1', 'candidate', 1, '{\"verdict_by\": \"worker#1\"}'),"
        " ('run.relaunched', 'daemon', 'run', 1, '{\"worker\": 1, \"launches\": 1}')"
    )


def test_an_upgrade_that_fails_halfway_leaves_the_database_as_it_was(tmp_path: Path) -> None:
    """The whole upgrade is one transaction: 0068 adds a column, then 0070 fails, and all of it goes back."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), '0067')
    before = path.read_bytes()
    copy = tmp_path / 'failing'
    shutil.copytree(MIGRATIONS, copy, ignore=lambda _dir, names: [n for n in names if n == '__pycache__'])
    (failing := next((copy / 'versions').glob('0070_*.py'))).write_text(
        "revision = '0070'\ndown_revision = '0069'\nbranch_labels = None\ndepends_on = None\n\n\n"
        "def upgrade() -> None:\n    raise RuntimeError('halfway')\n\n\ndef downgrade() -> None:\n    pass\n"
    )
    assert failing.name.startswith('0070_')
    cfg = alembic(path)
    cfg.set_main_option('script_location', str(copy))
    with pytest.raises(RuntimeError, match='halfway'):
        command.upgrade(cfg, 'head')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT version_num FROM alembic_version').fetchall() == [('0067',)]
        assert 'form' not in [c[1] for c in con.execute('PRAGMA table_info(comments)')], '0068 went back too'
    assert path.read_bytes() == before


HERDR_HARNESS = {
    'executable': 'claude',
    'headless': ['{prompt}'],
    'interactive': ['--session-id', '{session_id}'],
    'startup_dialogs': [['trust this folder', ['down', 'enter']]],
    'busy_screens': ['Retrying in'],
    'failed_turn_screens': None,
    'queue_key': {'key': 'tab', 'pending': 'tab to queue message'},
    'composer': '❯',
}
"""A stored harness table of 0.2, with every key that only the herdr runtime read."""


WRAPPER_0056 = ['sh', '-c', 'out=$("$@") && printf "METRIC spend=%s\\n" "$out"', 'sh']
"""The wrapper that revision 0056 stored for a ``[spend] command``."""


def spend_wrapper(fact: str) -> list[str]:
    """The wrapper of a ``[spend] command`` that reports its number as ``fact`` on the result line."""
    printed = f'out=$("$@") && printf \'{{"metrics": {{"{fact}": %s}}}}\\n\' "$out" >> "$PILOOP_RESULT_FILE"'
    return ['sh', '-c', printed, 'sh']


def test_0069_keeps_every_event_and_comment_points_them_at_target_kinds_and_downgrades(tmp_path: Path) -> None:
    """The kinds are rows; a kind that no piloop declared is refused; the downgrade drops what 0068 cannot hold."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0068')
    on_idea = (
        "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('human', 'idea', 4, '{\"kind\": \"x.y\"}')"
    )
    on_run = "INSERT INTO comments (target_kind, target_id, author, body) VALUES ('run', 2, 'human', 'hm')"
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute(on_idea)
        con.execute(on_run)
    command.upgrade(cfg, '0069')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute('PRAGMA foreign_keys=ON')
        assert dict(con.execute('SELECT id, owner FROM target_kinds')) == {
            **dict.fromkeys(('campaign', 'agent_session', 'comment', 'instance', 'home'), 'core'),
            **dict.fromkeys(('idea', 'run', 'candidate', 'measurement'), 'optimization'),
        }
        assert con.execute('SELECT id, target_kind, target_id FROM events').fetchall() == [(1, 'idea', 4)]
        assert con.execute('SELECT id, target_kind, target_id FROM comments').fetchall() == [(1, 'run', 2)]
        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
            con.execute(on_idea.replace("'idea'", "'notion'"))
        con.execute("INSERT INTO target_kinds (id, owner) VALUES ('notion', 'notes')")
        con.execute(on_idea.replace("'idea'", "'notion'"))
    command.downgrade(cfg, '0068')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, target_kind FROM events').fetchall() == [(1, 'idea')], 'notion is not of 0068'
        assert con.execute('SELECT id, target_kind FROM comments').fetchall() == [(1, 'run')]
        with pytest.raises(sqlite3.IntegrityError, match='targetkind'):
            con.execute(on_idea.replace("'idea'", "'notion'"))


def test_0070_turns_run_id_into_the_subject_rewrites_the_events_and_downgrades(tmp_path: Path) -> None:
    """Each run becomes a subject, the events name it with the new keys, and the downgrade gives back both."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0069')
    proposer = {'actor': 'research#1', 'harness': 'claude', 'executable': 'claude', 'session_id': 's'}
    identified = {'kind': 'agent_session.identified', 'session_id': 'x', 'harness': 'claude', 'executable': None}
    identified |= {'role': 'implementer', 'model': None, 'campaign': 'c'}
    old = [
        identified | {'run': 7, 'idea': 4, 'proposed_by': proposer},
        identified | {'role': 'research', 'run': None, 'idea': None, 'proposed_by': None},
        {'kind': 'anomaly.startup', 'role': 'implementer', 'harness': None, 'run': 7, 'seconds': 1.0, 'error': 'x'},
    ]
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        roles = '{"plugins": {"role": {"implementer": {}, "research": {}}}}'
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('c', '/c', ?)", (roles,))
        con.execute("INSERT INTO agent_sessions (kind, campaign_id, run_id) VALUES ('implementer', 1, 7)")
        con.execute("INSERT INTO agent_sessions (kind, campaign_id) VALUES ('research', 1)")
        for payload in old:
            con.execute(
                "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('daemon', 'agent_session', 1, ?)",
                (dumps(payload),),
            )
    command.upgrade(cfg, '0070')
    payloads = 'SELECT payload FROM events ORDER BY id'
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, subject_kind, subject_id FROM agent_sessions ORDER BY id').fetchall() == [
            (1, 'run', 7),
            (2, None, None),
        ]
        assert 'run_id' not in [c for _, c, *_ in con.execute('PRAGMA table_info(agent_sessions)')]
        assert [loads(p) for (p,) in con.execute(payloads)] == [
            identified | {'subject': 'run#7', 'groups': ['idea#4'], 'parent': proposer},
            identified | {'role': 'research', 'subject': None, 'groups': [], 'parent': None},
            {
                'kind': 'anomaly.startup',
                'role': 'implementer',
                'harness': None,
                'seconds': 1.0,
                'error': 'x',
                'subject': 'run#7',
            },
        ]
        with pytest.raises(sqlite3.IntegrityError, match='agent_sessions_subject'):
            con.execute("INSERT INTO agent_sessions (kind, campaign_id, subject_kind) VALUES ('research', 1, 'run')")
        con.execute(
            "INSERT INTO agent_sessions (kind, campaign_id, subject_kind, subject_id) VALUES ('research', 1, 'idea', 3)"
        )
    command.downgrade(cfg, '0069')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, run_id FROM agent_sessions ORDER BY id').fetchall() == [
            (1, 7),
            (2, None),
            (3, None),
        ]
        assert [loads(p) for (p,) in con.execute(payloads)] == old


def test_0071_points_each_comment_at_comment_kinds_and_downgrades(tmp_path: Path) -> None:
    """The kinds are rows; a kind that no piloop declared is refused; the downgrade drops what 0070 cannot hold."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0070')
    comment = (
        "INSERT INTO comments (target_kind, target_id, author, kind, body) VALUES ('run', 2, 'human', 'finding', 'hm')"
    )
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute(comment)
    command.upgrade(cfg, '0071')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute('PRAGMA foreign_keys=ON')
        assert {k for (k,) in con.execute('SELECT id FROM comment_kinds')} == {
            'note',
            'decision',
            'escalation',
            'message',
            'finding',
        }
        assert con.execute('SELECT id, kind FROM comments').fetchall() == [(1, 'finding')]
        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
            con.execute(comment.replace("'finding'", "'praise'"))
        con.execute("INSERT INTO comment_kinds (id) VALUES ('praise')")
        con.execute(comment.replace("'finding'", "'praise'"))
        escalation = comment.replace("'finding', 'hm')", "'escalation', 'help')").replace('body)', 'body, priority)')
        con.execute(escalation.replace("'help')", "'help', 1)"))
        assert con.execute("SELECT kind FROM events WHERE target_kind = 'comment'").fetchall() == [
            ('comment.escalation',)
        ], "the rebuild keeps the table's persistent trigger"
    command.downgrade(cfg, '0070')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, kind FROM comments').fetchall() == [(1, 'finding'), (3, 'escalation')], (
            'praise is not of 0070'
        )
        with pytest.raises(sqlite3.IntegrityError, match='commentkind'):
            con.execute(comment.replace("'finding'", "'praise'"))


def test_0072_moves_a_campaign_s_finding_grace_to_its_implementer_drops_0_4_s_nulls_and_downgrades(
    tmp_path: Path,
) -> None:
    """A copy that 0.4 stored has every key of ``agents``, null where the file set none, which no longer validates."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0071')
    unset = {'agents': {'brief_words': None, 'finding_grace': None, 'wrap_up_grace': None}}
    grace = {'agents': {'finding_grace': 'PT2M', 'brief_words': None}, 'plugins': {'role': {'implementer': {}}}}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for name, config in (('p', unset), ('q', grace)):
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)', (name, f'/{name}', dumps(config))
            )
    stored = 'SELECT config FROM campaigns ORDER BY id'
    command.upgrade(cfg, '0072')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == [
            {'agents': {}},
            {'plugins': {'role': {'implementer': {'finding_grace': 'PT2M'}}}},
        ]
    command.downgrade(cfg, '0071')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == [
            {'agents': {}},
            {'agents': {'finding_grace': 'PT2M'}},
        ], 'the nulls held nothing: 0.4 reads their keys as unset'


def test_0073_names_a_lease_s_job_by_kind_and_row_with_its_runner_moves_the_pool_limits_and_downgrades(
    tmp_path: Path,
) -> None:
    """An evaluation's lease keeps its row as ``job_id`` and gets its evaluator's runner, while its queue row is there.

    A lease of another kind than 0.4's can be queued, and it blocks the downgrade until it is gone.
    """
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0072')
    lease = "INSERT INTO leases (kind, agent_session_id, evaluation_id, job_cid) VALUES (?, ?, ?, 'cid')"
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        roles = '{"plugins": {"role": {"implementer": {}}}}'
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('c', '/c', ?)", (roles,))
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 't', 'r')")
        con.execute("INSERT INTO evaluators (campaign_id, key, definition, runner) VALUES (1, 'k', '{}', 'gpu')")
        con.execute('INSERT INTO evaluations (candidate_id, evaluator_id) VALUES (1, 1)')
        con.execute("INSERT INTO agent_sessions (kind, campaign_id) VALUES ('implementer', 1)")
        con.execute(lease, ('agent', 1, None))
        con.execute(lease, ('evaluation', None, 1))
        con.execute(lease, ('evaluation', None, 99))  # measured: its queue row is gone
        for key in ('executor.pools.serve.evaluations', 'executor.pools.serve.agents'):
            con.execute("INSERT INTO limits (key, value, reason, actor) VALUES (?, '1', 'r', 'human')", (key,))
    command.upgrade(cfg, '0073')
    leases = 'SELECT id, kind, agent_session_id, job_id, runner FROM leases ORDER BY id'
    keys = 'SELECT key FROM limits ORDER BY key'
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute(leases).fetchall() == [
            (1, 'agent', 1, None, None),
            (2, 'evaluation', None, 1, 'gpu'),
            (3, 'evaluation', None, 99, None),
        ]
        assert con.execute(keys).fetchall() == [
            ('executor.pools.serve.agents',),
            ('executor.pools.serve.slots.evaluation',),
        ]
        with pytest.raises(sqlite3.IntegrityError, match='a lease has the job of its kind'):
            con.execute("INSERT INTO leases (kind, job_cid) VALUES ('probe', 'cid')")
        con.execute("INSERT INTO leases (kind, job_id, runner, job_cid) VALUES ('probe', 5, 'gpu', 'cid')")
    with pytest.raises(RuntimeError, match="a lease of the job kind 'probe'"):
        command.downgrade(cfg, '0072')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("DELETE FROM leases WHERE kind = 'probe'")
    command.downgrade(cfg, '0072')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, kind, agent_session_id, evaluation_id FROM leases ORDER BY id').fetchall() == [
            (1, 'agent', 1, None),
            (2, 'evaluation', None, 1),
            (3, 'evaluation', None, 99),
        ]
        assert con.execute(keys).fetchall() == [
            ('executor.pools.serve.agents',),
            ('executor.pools.serve.evaluations',),
        ]
        with pytest.raises(sqlite3.IntegrityError, match='leasekind'):
            con.execute("INSERT INTO leases (kind, evaluation_id, job_cid) VALUES ('probe', 5, 'cid')")


def test_0074_drops_the_keys_of_the_removed_features_from_each_stored_config(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0073')
    roles = {
        'scout': {'interval': 60.0, 'seeds': 2},
        'research': {'max_ideas': 2, 'files': 'ideas', 'plan_words': 90},
        'orchestrator': {'triggers': ['run_failed', 'leaking_funnel', 'leaks', 'cron']},
        'implementer': {'files': 'nothing', 'timeout': 60.0},
        'quick': {'runs': True, 'plan_words': 80},
    }
    triggers = {'leaks': {'provider': 'leaking_funnel', 'window': 5}, 'cron': {'max_interval': 60.0}}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for name, config in (('p', {'plugins': {'role': roles, 'trigger': triggers}}), ('q', {'name': 'q'})):
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)', (name, f'/{name}', dumps(config))
            )
    stored = 'SELECT config FROM campaigns ORDER BY id'
    command.upgrade(cfg, '0074')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == [
            {
                'plugins': {
                    'role': {
                        'research': {'max_ideas': 2, 'files': 'ideas', 'plan_words': 90},
                        'orchestrator': {'triggers': ['run_failed', 'cron']},
                        'implementer': {'timeout': 60.0},
                        'quick': {'runs': True},
                    },
                    'trigger': {'cron': {'max_interval': 60.0}},
                }
            },
            {'name': 'q'},
        ]
    command.downgrade(cfg, '0073')


def test_0078_pins_each_campaign_that_0_5_stored_to_0_5_s_scoring_and_downgrades(tmp_path: Path) -> None:
    """0.5 had no ``[evaluator]`` and judged with ``bootstrap``. A campaign that it stored scores as it did, until its
    ``piloop.toml`` is read again: at run end, with ``bootstrap``, and with one evaluation of its baseline."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0077')
    old = bare_config('p').model_dump(mode='json')
    del old['evaluator']
    chosen = {**old, 'name': 'q', 'evaluator': {'noise_runs': 5}, 'plugins': {'verdict_rule': {'provider': 'own'}}}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for config in (old, chosen):
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)',
                (config['name'], f'/{config["name"]}', dumps(config)),
            )
    stored = 'SELECT config FROM campaigns ORDER BY id'
    command.upgrade(cfg, '0078')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        pinned, kept = [loads(c) for (c,) in con.execute(stored)]
    assert pinned['evaluator'] == {'scoring': 'run_end', 'noise_runs': 1}
    assert pinned['plugins']['verdict_rule'] == {'provider': 'bootstrap'}
    assert kept['evaluator'] == {'noise_runs': 5, 'scoring': 'run_end'}, 'what the file chose stays'
    assert kept['plugins']['verdict_rule'] == {'provider': 'own'}
    command.downgrade(cfg, '0077')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == [old, chosen]


def test_optimization_0005_maps_the_idea_states_onto_the_board_drops_supersedes_and_families_and_downgrades(
    tmp_path: Path,
) -> None:
    """Seven states become four, in the rows and in the events, and the links and the column that v0 drops go."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0004')
    old = ('seed', 'proposed', 'ready', 'scheduled', 'done', 'parked', 'rejected')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('c', '/c', '{}')")
        for i, status in enumerate(old, start=1):
            con.execute(
                'INSERT INTO ideas (campaign_id, title, hypothesis, track, status, created_by, family)'
                " VALUES (1, ?, 'h', 'main', ?, 'human', 'ensembling')",
                (f'idea {i}', status),
            )
        con.execute("INSERT INTO idea_links (idea_id, target_id, kind) VALUES (2, 1, 'after'), (3, 1, 'supersedes')")
        changes = [('seed', 'ready'), ('ready', 'scheduled'), ('scheduled', 'parked'), ('parked', 'rejected')]
        for was, now in changes:
            payload = {'kind': 'idea.status', 'old': was, 'new': now}
            con.execute(
                "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('daemon', 'idea', 1, ?)",
                (dumps(payload),),
            )
        deleted = {'kind': 'idea.deleted', 'title': 't', 'status': 'proposed', 'hypothesis': 'h'}
        con.execute(
            "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('human', 'idea', 8, ?)",
            (dumps(deleted),),
        )
        for kind, link_kind in (
            ('idea.linked', 'after'),
            ('idea.linked', 'supersedes'),
            ('idea.unlinked', 'supersedes'),
        ):
            linked = {'kind': kind, 'target': 1, 'link_kind': link_kind}
            con.execute(
                "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('human', 'idea', 3, ?)",
                (dumps(linked),),
            )
    command.upgrade(chain, '0005')
    statuses = 'SELECT status FROM ideas ORDER BY id'
    payloads = 'SELECT payload FROM events ORDER BY id'
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [s for (s,) in con.execute(statuses)] == [
            'open',
            'open',
            'open',
            'claimed',
            'done',
            'dropped',
            'dropped',
        ]
        assert con.execute('SELECT idea_id, target_id, kind FROM idea_links').fetchall() == [(2, 1, 'after')]
        assert 'family' not in [c for _, c, *_ in con.execute('PRAGMA table_info(ideas)')]
        assert [loads(p) for (p,) in con.execute(payloads)] == [
            {'kind': 'idea.status', 'old': 'open', 'new': 'open'},
            {'kind': 'idea.status', 'old': 'open', 'new': 'claimed'},
            {'kind': 'idea.status', 'old': 'claimed', 'new': 'dropped'},
            {'kind': 'idea.status', 'old': 'dropped', 'new': 'dropped'},
            deleted | {'status': 'open'},
            {'kind': 'idea.linked', 'target': 1, 'link_kind': 'after'},
        ], 'an event of a supersedes link goes with the link: it could not load'

        with pytest.raises(sqlite3.IntegrityError, match='ideastatus'):
            con.execute("UPDATE ideas SET status = 'ready' WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError, match='linkkind'):
            con.execute("INSERT INTO idea_links (idea_id, target_id, kind) VALUES (3, 1, 'supersedes')")
        con.execute("INSERT INTO ideas_fts (ideas_fts) VALUES ('integrity-check')")
    command.downgrade(chain, '0004')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [s for (s,) in con.execute(statuses)] == [
            'ready',
            'ready',
            'ready',
            'scheduled',
            'done',
            'parked',
            'parked',
        ]
        assert [loads(p).get('new') for (p,) in con.execute(payloads)][:4] == ['ready', 'scheduled', 'parked', 'parked']
        assert con.execute('SELECT count(family) FROM ideas').fetchone() == (0,)


def test_0075_drops_the_keys_of_seeds_and_reviews_from_each_stored_config(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0074')
    roles = {
        'research': {'triggers': ['low_water', 'seed', 'stalled', 'fresh'], 'files': 'ideas'},
        'orchestrator': {'files': 'seeds', 'triggers': ['cron']},
        'implementer': {'idle_alert': 'PT30M', 'timeout': 60.0},
    }
    triggers = {'seed': {}, 'fresh': {'provider': 'seed'}, 'cron': {'max_interval': 60.0}}
    sections = {'pack': {'seeds': 20, 'ideas': 60}}
    config = {'plugins': {'role': roles, 'trigger': triggers, 'section': sections}}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for name, stored in (('p', config), ('q', {'name': 'q'})):
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)', (name, f'/{name}', dumps(stored))
            )
    stored = 'SELECT config FROM campaigns ORDER BY id'
    command.upgrade(cfg, '0075')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == [
            {
                'plugins': {
                    'role': {
                        'research': {'triggers': ['low_water', 'stalled'], 'files': 'ideas'},
                        'orchestrator': {'files': 'nothing', 'triggers': ['cron']},
                        'implementer': {'timeout': 60.0},
                    },
                    'trigger': {'cron': {'max_interval': 60.0}},
                    'section': {'pack': {'ideas': 60}},
                }
            },
            {'name': 'q'},
        ]
    command.downgrade(cfg, '0074')


def test_optimization_0006_gives_each_run_its_campaign_lets_a_run_wait_for_its_claim_and_downgrades(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0005')
    queued = {'kind': 'run.queued', 'idea': 1, 'attempt': 1, 'harness': 'claude', 'track': 'main', 'pinned_base': 2}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('c', '/c', '{}')")
        con.execute(
            'INSERT INTO ideas (campaign_id, title, hypothesis, track, created_by, harness, base_candidate_id)'
            " VALUES (1, 'i', 'h', 'main', 'human', 'codex', 2)"
        )
        con.execute(
            "INSERT INTO runs (idea_id, attempt, base_candidate_id, harness, model) VALUES (1, 1, 1, 'claude', 'm')"
        )
        con.execute(
            "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('daemon', 'run', 1, ?)",
            (dumps(queued),),
        )
    command.upgrade(chain, '0006')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT campaign_id, idea_id, attempt FROM runs').fetchall() == [(1, 1, 1)]
        assert {'harness', 'base_candidate_id', 'max_runs'}.isdisjoint(
            c for _, c, *_ in con.execute('PRAGMA table_info(ideas)')
        )
        assert loads(con.execute('SELECT payload FROM events').fetchone()[0]) == {
            'kind': 'run.queued',
            'harness': 'claude',
        }
        con.execute("INSERT INTO runs (campaign_id, base_candidate_id, harness, model) VALUES (1, 1, 'codex', 'm')")
        with pytest.raises(sqlite3.IntegrityError, match='NOT NULL constraint failed: runs.campaign_id'):
            con.execute("INSERT INTO runs (base_candidate_id, harness, model) VALUES (1, 'codex', 'm')")
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO candidates (campaign_id, run_id, tree_sha, revision) VALUES (1, 2, 't', 'r')")
    with pytest.raises(RuntimeError, match='cannot downgrade: run#2 claimed no idea and made candidates'):
        command.downgrade(chain, '0005')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute('DELETE FROM candidates WHERE run_id = 2')
    command.downgrade(chain, '0005')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, idea_id FROM runs').fetchall() == [(1, 1)], 'the run that claimed nothing goes'
        assert con.execute('SELECT harness, base_candidate_id, max_runs FROM ideas').fetchall() == [(None, None, 2)]
        assert loads(con.execute('SELECT payload FROM events').fetchone()[0]) == {
            'kind': 'run.queued',
            'harness': 'claude',
            'idea': 1,
            'attempt': 1,
            'track': 'main',
        }


def test_0076_drops_the_keys_that_assigned_ideas_from_each_stored_config(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0075')
    roles = {
        'implementer': {'takes': 'priority < 3', 'explore_every': 4, 'recovery_requeues': 2, 'timeout': 60.0},
        'research': {'max_ideas': 2},
    }
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        tracks = {'score': {'share': 0.5}, 'size': {'share': 0.5, 'addendum': 'size.md'}}
        for name, stored in (('p', {'plugins': {'role': roles}, 'tracks': tracks}), ('q', {'name': 'q'})):
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)', (name, f'/{name}', dumps(stored))
            )
    command.upgrade(cfg, '0076')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute('SELECT config FROM campaigns ORDER BY id')] == [
            {
                'plugins': {'role': {'implementer': {'timeout': 60.0}, 'research': {'max_ideas': 2}}},
                'tracks': {'size': {'addendum': 'size.md'}},
            },
            {'name': 'q'},
        ]
    command.downgrade(cfg, '0075')


def test_0077_and_optimization_0007_give_comment_kinds_no_behaviour_end_no_run_awaiting_an_answer_and_downgrade(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'piloop.db'
    core = alembic(path)
    command.upgrade(core, '0076')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0006')
    roles = {'implementer': {'finding_grace': 'PT90S'}, 'research': {}}
    finished = {'kind': 'run.finished', 'end': 'awaiting_answer', 'error': 'comment#3'}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute(
            "INSERT INTO campaigns (name, path, config) VALUES ('c', '/c', ?)", (dumps({'plugins': {'role': roles}}),)
        )
        con.execute(
            'INSERT INTO runs (campaign_id, base_candidate_id, harness, model, status, "end", error)'
            " VALUES (1, 1, 'h', 'm', 'failed', 'awaiting_answer', 'comment#3')"
        )
        con.execute(
            "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('daemon', 'run', 1, ?)",
            (dumps(finished),),
        )
    command.upgrade(core, '0077')
    command.upgrade(chain, '0007')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert loads(con.execute('SELECT config FROM campaigns').fetchone()[0]) == {
            'plugins': {'role': {'implementer': {'end_grace': 'PT90S'}, 'research': {}}}
        }
        assert 'after_end' not in [c for _, c, *_ in con.execute('PRAGMA table_info(comment_kinds)')]
        assert con.execute('SELECT "end", error FROM runs').fetchall() == [('failed', 'comment#3')]
        assert loads(con.execute('SELECT payload FROM events').fetchone()[0]) == finished | {'end': 'failed'}
        con.execute('UPDATE runs SET "end" = \'gave_up\' WHERE id = 1')
    command.downgrade(chain, '0006')
    command.downgrade(core, '0076')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT "end" FROM runs').fetchall() == [('failed',)]
        assert loads(con.execute('SELECT config FROM campaigns').fetchone()[0])['plugins']['role']['implementer'] == {
            'finding_grace': 'PT90S'
        }
        assert con.execute("SELECT after_end FROM comment_kinds WHERE id = 'finding'").fetchone() == ('refused',)


def test_optimization_0008_makes_each_branch_keep_interesting_so_the_head_stays_and_downgrades(tmp_path: Path) -> None:
    """A 0.5 branch keep never moved the head: without ``runs.branch`` it would be a trunk keep, newer than the head."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0007')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('c', '/c', '{}')")
        for branch in (0, 1):
            con.execute(
                'INSERT INTO runs (campaign_id, base_candidate_id, harness, model, branch) VALUES (1, 1, ?, ?, ?)',
                ('h', 'm', branch),
            )
        rows = (
            ('base', None, 'keep', None),
            ('trunk', 1, 'keep', 'against candidate#1: +1'),
            ('branch', 2, 'keep', 'against candidate#1: +2'),
            ('lead', 2, 'discard', 'against candidate#3: -1'),
        )
        for tree, run, verdict, reason in rows:
            con.execute(
                'INSERT INTO candidates (campaign_id, run_id, tree_sha, revision, origin, verdict, verdict_reason)'
                " VALUES (1, ?, ?, ?, 'run', ?, ?)",
                (run, tree, tree, verdict, reason),
            )
    command.upgrade(chain, '0008')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT tree_sha, verdict, verdict_reason FROM candidates ORDER BY id').fetchall() == [
            ('base', 'keep', None),
            ('trunk', 'keep', 'against candidate#1: +1'),
            (
                'branch',
                'interesting',
                'against candidate#1: +2; a branch keep of 0.5, which never moved the head: interesting since 0.6',
            ),
            ('lead', 'discard', 'against candidate#3: -1'),
        ], "the latest keep is the trunk run's still: the head stays"
        assert 'branch' not in [c for _, c, *_ in con.execute('PRAGMA table_info(runs)')]
    command.downgrade(chain, '0007')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, branch FROM runs ORDER BY id').fetchall() == [(1, 0), (2, 1)]
        assert con.execute("SELECT verdict, verdict_reason FROM candidates WHERE tree_sha = 'branch'").fetchone() == (
            'keep',
            'against candidate#1: +2',
        )


def test_optimization_0009_keeps_every_verdict_in_an_event_drops_the_columns_and_the_best_is_the_old_head(
    tmp_path: Path,
) -> None:
    """The trunk keeps 1 → 2 → 4 and a discard of 3: the head of 0.5 was the keep of 4, the best of 0.6 is it too.

    The keep of 2 has its ``candidate.verdict`` event; the others never had one, as 0008's update wrote none: the
    upgrade writes them first. A pair goes with ``pair_id``. The downgrade gives each verdict back from its event.
    """
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0008')
    config = bare_config('c').model_copy(
        update={'evaluator': bare_config('c').evaluator.model_copy(update={'noise_runs': 1})}
    )
    rows = (
        ('base', None, 'keep', 1.0),
        ('two', 1, 'keep', 2.0),
        ('four', 2, 'keep', 4.0),
        ('three', 2, 'discard', 3.0),
    )
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('c', '/c', ?)", (config.model_dump_json(),))
        con.execute("INSERT INTO evaluators (campaign_id, key, definition) VALUES (1, 'e', '{}')")
        con.execute('UPDATE campaigns SET evaluator_id = 1')
        for i, (tree, parent, verdict, score) in enumerate(rows, start=1):
            origin = 'baseline' if parent is None else 'run'
            con.execute(
                'INSERT INTO candidates (campaign_id, parent_id, tree_sha, revision, origin, verdict, verdict_by,'
                " verdict_reason) VALUES (1, ?, ?, ?, ?, ?, 'daemon', ?)",
                (parent, tree, tree, origin, verdict, f'reason {i}'),
            )
            con.execute(
                'INSERT INTO measurements (candidate_id, evaluator_id, metrics, pair_id) VALUES (?, 1, ?, ?)',
                (i, dumps({'score': score}), 1 if i > 1 else None),
            )
        payload = {
            'kind': 'candidate.verdict',
            'old': None,
            'new': 'keep',
            'verdict_by': 'daemon',
            'verdict_reason': 'r',
        }
        con.execute(
            "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('daemon', 'candidate', 2, ?)",
            (dumps(payload),),
        )
    command.upgrade(chain, '0009')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        columns = [c for _, c, *_ in con.execute('PRAGMA table_info(candidates)')]
        assert {'verdict', 'cause', 'verdict_by', 'verdict_reason', 'track'}.isdisjoint(columns)
        assert {'excluded_reason', 'excluded_by'} <= set(columns)
        assert 'pair_id' not in [c for _, c, *_ in con.execute('PRAGMA table_info(measurements)')]
        events = con.execute(
            "SELECT target_id, json_extract(payload, '$.new'), json_extract(payload, '$.verdict_reason') FROM events"
            " WHERE kind = 'candidate.verdict' ORDER BY id"
        ).fetchall()
    assert events == [(2, 'keep', 'r'), (1, 'keep', 'reason 1'), (3, 'keep', 'reason 3'), (4, 'discard', 'reason 4')]
    command.upgrade(chain, 'head')  # today's pool reads today's tables
    database = session.Database(f'sqlite:///{path}', actor=System.DAEMON)
    try:
        judge(database, disk(tmp_path), CampaignId(1))  # the daemon's first pass: nothing backfills the answers
        with database.session() as s:
            campaign = s.get_one(Campaign, 1)
            assert Pool.of(s, campaign, campaign.config.all_tracks[0]).best() == 3, 'the old head'
    finally:
        database.close()
    command.downgrade(chain, '0008')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT verdict FROM candidates ORDER BY id').fetchall() == [
            ('keep',),
            ('keep',),
            ('keep',),
            ('discard',),
        ]


def test_0080_repairs_the_leases_that_raw_writes_broke_keeps_the_fencing_counter_and_checks_them(
    tmp_path: Path,
) -> None:
    """Each broken row is repaired by the rule that the revision states; the next lease id stays past every old one."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0079')
    lease = 'INSERT INTO leases (id, kind, job_id, job_cid, state, worker, acquired_at, started_at, ended_at) VALUES '
    rows = [
        "(1, 'evaluation', 1, 'c', 'queued', 'w', '2026-01-01', NULL, NULL)",
        "(2, 'evaluation', 2, 'c', 'acquired', NULL, NULL, NULL, NULL)",
        "(3, 'evaluation', 3, 'c', 'running', 'w', NULL, NULL, NULL)",
        "(4, 'evaluation', 4, 'c', 'reported', 'w', '2026-01-01', '2026-01-01', NULL)",
        "(5, 'evaluation', 5, 'c', 'queued', NULL, NULL, NULL, '2026-01-01')",
        "(6, 'evaluation', 6, 'c', 'running', 'w', '2026-01-01', '2026-01-02', NULL)",
        "(9, 'evaluation', 9, 'c', 'queued', NULL, NULL, NULL, NULL)",
    ]
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for row in rows:
            con.execute(lease + row)
        con.execute('DELETE FROM leases WHERE id = 9')  # its campaign was deleted: id 9 is spent all the same
    command.upgrade(cfg, '0080')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        got = con.execute(
            'SELECT id, state, worker, acquired_at IS NOT NULL, started_at IS NOT NULL, ended_at IS NOT NULL, receipt'
            ' FROM leases ORDER BY id'
        ).fetchall()
        assert got == [
            (1, 'queued', None, 0, 0, 0, '{}'),
            (2, 'cancelled', None, 0, 0, 1, '{"cancelled":"it had no worker (migration 0080)"}'),
            (3, 'running', 'w', 1, 1, 0, '{}'),
            (4, 'reported', 'w', 1, 1, 1, '{}'),
            (5, 'queued', None, 0, 0, 0, '{}'),
            (6, 'running', 'w', 1, 1, 0, '{}'),
        ]
        con.execute("INSERT INTO leases (kind, job_id, job_cid) VALUES ('evaluation', 10, 'c')")
        assert con.execute('SELECT max(id) FROM leases').fetchone() == (10,), 'a fencing token never goes back'
        with pytest.raises(sqlite3.IntegrityError, match='leases.an ended lease has its end'):
            con.execute("UPDATE leases SET state = 'expired' WHERE id = 6")
        with pytest.raises(sqlite3.IntegrityError, match='leases.only a queued lease has no worker'):
            con.execute("UPDATE leases SET worker = 'w', acquired_at = '2026-01-01' WHERE id = 1")
    command.downgrade(cfg, '0079')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("UPDATE leases SET state = 'expired' WHERE id = 6")  # 0079 had no such CHECK


def test_0081_gives_each_pause_its_owner_repairs_the_campaigns_that_raw_writes_broke_and_checks_them(
    tmp_path: Path,
) -> None:
    """Each broken row is repaired by the rule that the revision states; a paused campaign's owner is the actor of its
    latest pause, else ``human``. Its children keep their foreign keys through the rebuild."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0080')
    campaign = 'INSERT INTO campaigns (id, name, path, config, status, stopped_reason, paused, paused_reason) VALUES '
    rows = [
        "(1, 'a', '/a', '{}', 'active', 'max_runs: 2 runs', NULL, NULL)",
        "(2, 'b', '/b', '{}', 'stopped', NULL, 'launches', 'a review')",
        "(3, 'c', '/c', '{}', 'retired', 'tried it all', 'all', 'night')",
        "(4, 'd', '/d', '{}', 'active', NULL, 'all', 'held')",
        "(5, 'e', '/e', '{}', 'stopped', 'target', NULL, NULL)",
    ]
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for row in rows:
            con.execute(campaign + row)
        pause = "INSERT INTO events (target_kind, target_id, actor, payload) VALUES ('campaign', 4, ?, ?)"
        for actor, new in (('human', 'launches'), ('daemon', 'all')):  # the latest is the daemon's hold
            con.execute(pause, (actor, json.dumps({'kind': 'campaign.paused', 'new': new})))
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (5, 't', 'c')")
    command.upgrade(cfg, '0081')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        got = con.execute(
            'SELECT id, status, stopped_reason, paused, paused_reason, paused_by FROM campaigns ORDER BY id'
        ).fetchall()
        assert got == [
            (1, 'active', None, None, None, None),
            (2, 'stopped', 'stopped by hand', 'launches', 'a review', 'human'),
            (3, 'retired', 'tried it all', None, None, None),
            (4, 'active', None, 'all', 'held', 'daemon'),
            (5, 'stopped', 'target', None, None, None),
        ]
        con.execute('PRAGMA foreign_keys = ON')
        assert con.execute('PRAGMA foreign_key_check').fetchall() == []
        con.execute('DELETE FROM campaigns WHERE id = 5')
        assert con.execute('SELECT count(*) FROM candidates').fetchone() == (0,), 'the foreign key still cascades'
        with pytest.raises(
            sqlite3.IntegrityError, match='campaigns.a stopped or retired campaign has its stopped_reason'
        ):
            con.execute("UPDATE campaigns SET status = 'stopped' WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError, match='campaigns.a pause has its owner'):
            con.execute("UPDATE campaigns SET paused = 'all', paused_reason = 'r' WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError, match='campaigns.a retired campaign is not paused'):
            con.execute("UPDATE campaigns SET paused = 'all', paused_reason = 'r', paused_by = 'human' WHERE id = 3")
    command.downgrade(cfg, '0080')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("UPDATE campaigns SET status = 'stopped' WHERE id = 1")  # 0080 had no such CHECK
        assert 'paused_by' not in [c for (_, c, *_) in con.execute('PRAGMA table_info(campaigns)')]


def test_0082_repairs_the_agent_sessions_that_raw_writes_broke_never_reuses_an_id_and_checks_them(
    tmp_path: Path,
) -> None:
    """Each broken row is repaired by the rule that the revision states. The next id goes past every id that a row, a
    token, a lease or an event names: a deleted agent's token never names a later agent."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0081')
    agent = 'INSERT INTO agent_sessions (id, kind, state, ended_at, error, updated_at) VALUES '
    rows = [
        "(1, 'implementer', 'exited', NULL, NULL, '2026-01-02')",
        "(2, 'implementer', 'running', '2026-01-01', NULL, '2026-01-02')",
        "(3, 'implementer', 'never_worked', '2026-01-01', NULL, '2026-01-02')",
        "(4, 'implementer', 'killed', '2026-01-01', 'cancelled', '2026-01-02')",
        "(9, 'implementer', 'running', NULL, NULL, '2026-01-02')",
    ]
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for row in rows:
            con.execute(agent + row)
        con.execute(
            "INSERT INTO tokens (name, access, sha256, agent_session_id) VALUES ('implementer#9', 'act', 'x', 9)"
        )
        con.execute('DELETE FROM agent_sessions WHERE id = 9')  # by piloop sql: its token still names id 9
    command.upgrade(cfg, '0082')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        got = con.execute('SELECT id, state, ended_at, error FROM agent_sessions ORDER BY id').fetchall()
        assert got == [
            (1, 'exited', '2026-01-02', None),
            (2, 'running', None, None),
            (3, 'never_worked', '2026-01-01', 'it did not start to work (migration 0082)'),
            (4, 'killed', '2026-01-01', 'cancelled'),
        ]
        con.execute("INSERT INTO agent_sessions (kind) VALUES ('implementer')")
        assert con.execute('SELECT max(id) FROM agent_sessions').fetchone() == (10,), 'id 9 is spent'
        with pytest.raises(sqlite3.IntegrityError, match='agent_sessions.an ended agent has its end'):
            con.execute("UPDATE agent_sessions SET state = 'killed' WHERE id = 2")
        with pytest.raises(sqlite3.IntegrityError, match='agent_sessions.a never-worked agent says why'):
            con.execute('UPDATE agent_sessions SET error = NULL WHERE id = 3')
    command.downgrade(cfg, '0081')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("UPDATE agent_sessions SET state = 'killed' WHERE id = 2")  # 0081 had no such CHECK
        sql = con.execute("SELECT sql FROM sqlite_master WHERE name = 'agent_sessions'").fetchone()[0]
        assert 'AUTOINCREMENT' not in sql and 'PRIMARY KEY (id)' in sql


def test_0083_gives_agent_sessions_a_deadline_deletes_the_tokens_of_agents_that_ended_and_downgrades(
    tmp_path: Path,
) -> None:
    """A token stays only while its agent is live; a person's token has no agent and stays."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0082')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO agent_sessions (id, kind, state) VALUES (1, 'implementer', 'running')")
        con.execute(
            "INSERT INTO agent_sessions (id, kind, state, ended_at) VALUES (2, 'implementer', 'exited', '2026')"
        )
        token = 'INSERT INTO tokens (name, access, sha256, agent_session_id) VALUES (?, ?, ?, ?)'
        for row in (('implementer#1', 'act', 'a', 1), ('implementer#2', 'act', 'b', 2), ('gpu1', 'worker', 'c', None)):
            con.execute(token, row)
    command.upgrade(cfg, '0083')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT name FROM tokens ORDER BY name').fetchall() == [('gpu1',), ('implementer#1',)]
        assert con.execute('SELECT deadline FROM agent_sessions').fetchall() == [(None,), (None,)]
    command.downgrade(cfg, '0082')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert 'deadline' not in [c for (_, c, *_) in con.execute('PRAGMA table_info(agent_sessions)')]


def test_optimization_0010_deletes_each_cancelled_evaluation_that_waited_again_keeps_the_counter_and_checks_them(
    tmp_path: Path,
) -> None:
    """0.6's lost job cleared a cancelled row's ``started_at``: the row waited again, cancelled. The cancel stands."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0009')
    evaluation = 'INSERT INTO evaluations (id, candidate_id, evaluator_id, started_at, cancelled_by) VALUES '
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('p', '/p', '{}')")
        con.execute("INSERT INTO evaluators (campaign_id, key, definition) VALUES (1, 'k', '{}')")
        for n in range(1, 5):
            con.execute(f"INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 't{n}', 'c{n}')")
        con.execute(evaluation + "(1, 1, 1, NULL, 'human')")
        con.execute(evaluation + "(2, 2, 1, '2026-10-01', 'human')")
        con.execute(evaluation + '(3, 3, 1, NULL, NULL)')
        con.execute(evaluation + '(9, 4, 1, NULL, NULL)')
        con.execute('DELETE FROM evaluations WHERE id = 9')
    command.upgrade(chain, '0010')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute(
            'SELECT id, started_at IS NOT NULL, cancelled_by FROM evaluations ORDER BY id'
        ).fetchall() == [
            (2, 1, 'human'),
            (3, 0, None),
        ]
        with pytest.raises(sqlite3.IntegrityError, match='evaluations.only a running evaluation is cancelled'):
            con.execute('UPDATE evaluations SET started_at = NULL WHERE id = 2')
        con.execute('INSERT INTO evaluations (candidate_id, evaluator_id) VALUES (4, 1)')
        assert con.execute('SELECT max(id) FROM evaluations').fetchone() == (10,), 'an id is never used again'
    command.downgrade(chain, '0009')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute('UPDATE evaluations SET started_at = NULL WHERE id = 2')  # 0009 had no such CHECK


def test_optimization_0011_gives_a_cancelled_candidate_its_origin_back_with_a_cancel_and_downgrades(
    tmp_path: Path,
) -> None:
    """0.6's cancel made a run's candidate ``skipped``. One that an ``evaluation.cancelled`` event names is ``run``
    again, with a cancel under the current evaluator; a skip with no such event stays. The downgrade skips it again."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0010')
    cancelled = {'kind': 'evaluation.cancelled', 'evaluation': 1, 'by': 'human:ana'}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('p', '/p', '{}')")
        con.execute("INSERT INTO evaluators (campaign_id, key, definition) VALUES (1, 'k', '{}')")
        con.execute('UPDATE campaigns SET evaluator_id = 1')
        for tree in ('cancelled', 'marked'):
            con.execute(
                "INSERT INTO candidates (campaign_id, tree_sha, revision, origin) VALUES (1, ?, ?, 'skipped')",
                (tree, tree),
            )
        con.execute(
            "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('human:ana', 'candidate', 1, ?)",
            (dumps(cancelled),),
        )
    command.upgrade(chain, '0011')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, origin FROM candidates ORDER BY id').fetchall() == [(1, 'run'), (2, 'skipped')]
        assert con.execute('SELECT candidate_id, evaluator_id, cancelled_by FROM cancels').fetchall() == [
            (1, 1, 'human:ana')
        ]
    command.downgrade(chain, '0010')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, origin FROM candidates ORDER BY id').fetchall() == [
            (1, 'skipped'),
            (2, 'skipped'),
        ]
        assert con.execute("SELECT name FROM sqlite_master WHERE name = 'cancels'").fetchall() == []


def test_0084_gives_each_acknowledged_item_an_ack_of_each_party_that_reads_the_inbox_and_downgrades(
    tmp_path: Path,
) -> None:
    """An ack of 0.6 took the item out of every inbox, so each item keeps that: an ack of the people's and of the
    orchestrator's, signed and timed as it was. The downgrade puts each item's earliest ack back on its row."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0083')
    comment = 'INSERT INTO comments (target_kind, target_id, author, kind, body, priority, acked_at, acked_by) VALUES '
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('p', '/p', '{}')")
        con.execute(comment + "('campaign', 1, 'implementer#2', 'note', 'seen', 1, '2026-10-01 12:00:00', 'human')")
        con.execute(comment + "('campaign', 1, 'implementer#2', 'note', 'waits', 1, NULL, NULL)")
    command.upgrade(cfg, '0084')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT comment_id, party, acked_by, acked_at FROM acks ORDER BY party').fetchall() == [
            (1, 'human', 'human', '2026-10-01 12:00:00'),
            (1, 'orchestrator', 'human', '2026-10-01 12:00:00'),
        ]
        assert 'acked_at' not in [c for (_, c, *_) in con.execute('PRAGMA table_info(comments)')]
        con.execute('PRAGMA foreign_keys = ON')
        con.execute('DELETE FROM comments WHERE id = 1')
        assert con.execute('SELECT count(*) FROM acks').fetchone() == (0,), 'an ack goes with its comment'
        con.execute(
            "INSERT INTO acks (comment_id, party, acked_by, acked_at) VALUES (2, 'orchestrator', 'o', '2026-10-02')"
        )
    command.downgrade(cfg, '0083')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, acked_at, acked_by FROM comments').fetchall() == [(2, '2026-10-02', 'o')]
        assert con.execute("SELECT name FROM sqlite_master WHERE name = 'acks'").fetchall() == []


def test_0085_drops_the_tables_of_research_memory_its_chain_and_its_keys_and_downgrades(tmp_path: Path) -> None:
    """The rows go with the tables: nothing archives them. A stored config loses ``[plugins.memory]`` and the lessons."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0084')
    plugins = {
        'memory': {'provider': 'local', 'documents': ['docs/*.md']},
        'section': {
            'use': ['headline', 'lessons', 'short'],
            'headline': {},
            'lessons': {},
            'short': {'provider': 'lessons', 'budget': 900},
        },
        'role': {'implementer': {'sections': ['context', 'lessons', 'history']}, 'quick': {'runs': True}},
    }
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for name, config in (('p', {'plugins': plugins}), ('q', {'name': 'q'})):
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)', (name, f'/{name}', dumps(config))
            )
        con.execute(
            "INSERT INTO lessons (campaign_id, family, status, body, created_by) VALUES (1, 'v', 'dead', 'b', 'w')"
        )
        con.execute("INSERT INTO journal (author, line, campaign_id) VALUES ('orchestrator', 'parked idea#4', 1)")
        con.execute(
            "INSERT INTO documents (campaign_id, path, hash, title, body, created_by) VALUES (1, 'r.md', ?, 'r', 'b', 'w')",
            ('0' * 64,),
        )
        con.execute('CREATE TABLE alembic_version_memory__local (version_num VARCHAR(32) NOT NULL PRIMARY KEY)')
        con.execute("INSERT INTO alembic_version_memory__local VALUES ('0002')")
        con.execute("INSERT INTO migrations (name, package, fingerprint) VALUES ('memory/local', 'piloop', 1)")
    command.upgrade(cfg, '0085')
    names = (
        "SELECT name FROM sqlite_master WHERE name GLOB '*lesson*' OR name GLOB '*journal*' OR name GLOB '*document*'"
    )
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute(names).fetchall() == []
        assert (
            con.execute("SELECT name FROM sqlite_master WHERE name = 'alembic_version_memory__local'").fetchall() == []
        )
        assert con.execute("SELECT name FROM migrations WHERE name = 'memory/local'").fetchall() == []
        assert [loads(c) for (c,) in con.execute('SELECT config FROM campaigns ORDER BY id')] == [
            {
                'plugins': {
                    'section': {'use': ['headline'], 'headline': {}},
                    'role': {'implementer': {'sections': ['context', 'history']}, 'quick': {'runs': True}},
                }
            },
            {'name': 'q'},
        ]
    command.downgrade(cfg, '0084')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for table in ('lessons', 'documents', 'documents_fts', 'journal'):
            assert con.execute(f'SELECT count(*) FROM {table}').fetchone() == (0,), 'back, and empty'


def test_0086_drops_the_keys_that_0_6_removed_from_each_stored_config_and_counts_them(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """What the validators of 0.6 take out of a stored config, so that 0.7 loads it without them. A config without
    such a key is left as it is, and not counted."""
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0085')
    sections = ['goal', 'yields', 'judging', 'runs']
    old = {
        'metrics': [{'name': 'score', 'repeats': None}, {'name': 'size', 'repeats': 3}],
        'plugins': {
            'role': {
                'implementer': {'timeout': 60.0, 'follow_head': True, 'interval': 0.0, 'sections': sections},
                'orchestrator': {'runs': False, 'triggers': ['cron']},
                'research': {'runs': True, 'max_ideas': 2},
                'watchdog': {'interval': 1800.0},
                'nightly': {'routine_prompt': 'sweep'},
                'quick': {'runs': True, 'incident_prompt': 'look', 'sections': ['judging']},
            },
            'section': {'use': ['goal', 'idle_queue', 'reported', 'runs'], 'judging': {}, 'yields': {}, 'goal': {}},
            'trigger': {'cron': {}, 'nightly': {'provider': 'sql', 'query': 'SELECT 1'}},
            'verdict_rule': {'provider': 'bootstrap'},
            'stop_rule': {'provider': 'limits', 'max_runs': 20, 'while_held': 'run'},
            'escalation': {'grace': 'PT10M'},
        },
    }
    clean = {'name': 'q', 'plugins': {'role': {'implementer': {'timeout': 60.0}}}}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for name, config in (('p', old), ('q', clean)):
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)', (name, f'/{name}', dumps(config))
            )
    stored = 'SELECT config FROM campaigns ORDER BY id'
    with caplog.at_level('INFO'):
        command.upgrade(cfg, '0086')
    assert 'migration 0086 took the keys of the features that are gone out of 1 stored configs' in caplog.messages
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == [
            {
                'metrics': [{'name': 'score'}, {'name': 'size'}],
                'plugins': {
                    'role': {
                        'implementer': {'timeout': 60.0, 'sections': ['goal', 'scoring', 'runs']},
                        'quick': {'runs': True, 'sections': ['scoring']},
                    },
                    'section': {'use': ['goal', 'runs'], 'goal': {}},
                    'stop_rule': {'provider': 'limits', 'max_runs': 20},
                    'escalation': {},
                },
            },
            clean,
        ]
    command.downgrade(cfg, '0085')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert loads(con.execute(stored).fetchone()[0])['plugins']['role'].keys() == {'implementer', 'quick'}


def test_0087_scores_what_is_submitted_where_a_stored_config_scored_at_run_end_and_counts_them(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0086')
    configs = {
        'p': {'evaluator': {'scoring': 'run_end', 'noise_runs': 1}},
        'q': {'evaluator': {'scoring': 'submit'}},
        'r': {'name': 'r'},
    }
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for name, config in configs.items():
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)', (name, f'/{name}', dumps(config))
            )
    stored = 'SELECT config FROM campaigns ORDER BY id'
    with caplog.at_level('INFO'):
        command.upgrade(cfg, '0087')
    assert 'migration 0087 set scoring = "submit" on 1 stored configs' in caplog.messages
    after = [{'evaluator': {'scoring': 'submit', 'noise_runs': 1}}, configs['q'], configs['r']]
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == after, 'the other pins stay'
    command.downgrade(cfg, '0086')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == after, '0.6 scores submit as 0.7 does'


def test_0088_takes_scoring_out_of_each_stored_config_and_counts_them(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0087')
    configs = {'p': {'evaluator': {'scoring': 'submit', 'noise_runs': 1}}, 'q': {'evaluator': {}}, 'r': {'name': 'r'}}
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for name, config in configs.items():
            con.execute(
                'INSERT INTO campaigns (name, path, config) VALUES (?, ?, ?)', (name, f'/{name}', dumps(config))
            )
    stored = 'SELECT config FROM campaigns ORDER BY id'
    with caplog.at_level('INFO'):
        command.upgrade(cfg, '0088')
    assert 'migration 0088 took scoring out of 1 stored configs' in caplog.messages
    after = [{'evaluator': {'noise_runs': 1}}, configs['q'], configs['r']]
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == after
    command.downgrade(cfg, '0087')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert [loads(c) for (c,) in con.execute(stored)] == after, '0.6 reads no scoring as submit'


def test_executor_0002_keeps_each_built_first_transfer_and_downgrades_to_the_built_ones(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'executor/workers', disk(tmp_path))
    command.upgrade(chain, '0001')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        for n in (1, 2):
            con.execute(f"INSERT INTO campaigns (name, path, config) VALUES ('p{n}', '/p{n}', '{{}}')")
        con.execute("INSERT INTO first_transfers (campaign_id, revision, blob) VALUES (1, 'r1', 'b1')")
    command.upgrade(chain, '0002')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT campaign_id, state, revision, blob, error FROM first_transfers').fetchall() == [
            (1, 'built', 'r1', 'b1', None)
        ]
        con.execute(
            "INSERT INTO first_transfers (campaign_id, state, started_at) VALUES (2, 'requested', '2026-11-10')"
        )
    command.downgrade(chain, '0001')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT campaign_id, revision, blob FROM first_transfers').fetchall() == [(1, 'r1', 'b1')]


def _schema_of(path: Path, table: str) -> tuple[str, list[str], list[str], int | None]:
    """The table's SQL, its indexes' and triggers' SQL, and its AUTOINCREMENT sequence."""
    with closing(sqlite3.connect(path)) as con:
        sql = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()[0]
        indexes = [
            r[0]
            for r in con.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL ORDER BY name",
                (table,),
            )
        ]
        triggers = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND sql LIKE '%' || ? || '%' ORDER BY name",
                (table,),
            )
        ]
        seq = con.execute('SELECT seq FROM sqlite_sequence WHERE name = ?', (table,)).fetchone()
    return sql, indexes, triggers, None if seq is None else seq[0]


def test_0090_counts_events_and_comments_with_autoincrement_keeps_rows_indexes_triggers_and_downgrades(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'piloop.db'
    cfg = alembic(path)
    command.upgrade(cfg, '0089')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute(
            "INSERT INTO events (actor, target_kind, target_id, payload) VALUES ('human', 'home', 0, '{\"kind\": \"x.y\"}')"
        )
        con.execute(
            "INSERT INTO comments (target_kind, target_id, author, body, priority) VALUES ('campaign', 1, 'human', 'hm', 1)"
        )
    before = {t: _schema_of(path, t) for t in ('events', 'comments')}
    command.upgrade(cfg, '0090')
    for table, (sql, indexes, triggers, seq) in {t: _schema_of(path, t) for t in ('events', 'comments')}.items():
        assert 'id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT' in sql and 'PRIMARY KEY (id)' not in sql, table
        assert (indexes, triggers, seq) == (before[table][1], before[table][2], 1), f'{table}: its indexes and triggers'
    assert any('WHERE priority IS NOT NULL' in i for i in before['comments'][1]), 'the partial index is kept'
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute('SELECT id, kind FROM events').fetchall() == [(1, 'x.y')], (
            'the generated kind still computes'
        )
        assert con.execute('SELECT id, body FROM comments').fetchall() == [(1, 'hm')]
        assert con.execute("SELECT rowid FROM comments_fts WHERE comments_fts MATCH 'hm'").fetchall() == [(1,)]
    command.downgrade(cfg, '0089')
    for table in ('events', 'comments'):
        sql, indexes, triggers, _ = _schema_of(path, table)
        assert 'AUTOINCREMENT' not in sql and 'PRIMARY KEY (id)' in sql
        assert (indexes, triggers) == (before[table][1], before[table][2]), table


def test_optimization_0013_counts_runs_candidates_ideas_and_measurements_with_autoincrement_and_downgrades(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0013')
    tables = ('runs', 'candidates', 'ideas', 'measurements')
    head = {t: _schema_of(path, t) for t in tables}
    command.downgrade(chain, '0012')
    for table in tables:
        sql, indexes, triggers, _ = _schema_of(path, table)
        assert 'AUTOINCREMENT' not in sql and (indexes, triggers) == head[table][1:3], table
    command.upgrade(chain, '0013')
    assert {t: _schema_of(path, t)[:3] for t in tables} == {t: v[:3] for t, v in head.items()}, (
        'as the models make them'
    )


def test_optimization_0014_preserves_candidates_and_scopes_task_failures_per_campaign(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0013')
    with closing(sqlite3.connect(path)) as con, con:
        for name in ('one', 'two'):
            con.execute("INSERT INTO campaigns (name, path, config) VALUES (?, ?, '{}')", (name, '/' + name))
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 'tree', 'commit')")
    command.upgrade(chain, '0014')
    with closing(sqlite3.connect(path)) as con, con:
        assert con.execute('SELECT revision, task_id FROM candidates').fetchall() == [('commit', None)]
        con.execute("UPDATE candidates SET task_id='shared'")
        con.executemany(
            'INSERT INTO evaluation_task_failures (campaign_id,task_key,failures,held) VALUES (?,?,?,?)',
            [(1, 'task:shared', 3, True), (2, 'task:shared', 1, False)],
        )
    command.downgrade(chain, '0013')
    with closing(sqlite3.connect(path)) as con:
        assert con.execute('SELECT revision FROM candidates').fetchall() == [('commit',)]
        assert 'task_id' not in {row[1] for row in con.execute('PRAGMA table_info(candidates)')}
        assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='evaluation_task_failures'").fetchall()


def test_executor_0003_moves_the_owner_id_from_its_file_into_the_database_and_downgrades(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'executor/workers', disk(tmp_path))
    command.upgrade(chain, '0002')
    (tmp_path / 'owner').write_text('abc123\n')
    command.upgrade(chain, '0003')
    with closing(sqlite3.connect(path)) as con:
        assert con.execute('SELECT id FROM owners').fetchall() == [('abc123',)]
    (tmp_path / 'owner').unlink()
    command.downgrade(chain, '0002')
    assert (tmp_path / 'owner').read_text() == 'abc123', 'the file again, for the code before'
    with closing(sqlite3.connect(path)) as con:
        assert con.execute("SELECT 1 FROM sqlite_master WHERE name = 'owners'").fetchone() is None


def test_optimization_0015_moves_per_unit_results_from_their_files_into_the_cas_and_downgrades(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0014')
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('c', '/c', '{}')")
        con.execute("INSERT INTO evaluators (campaign_id, key, definition) VALUES (1, 'k', '{}')")
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 't', 'r')")
        for _ in range(2):
            con.execute('INSERT INTO measurements (candidate_id, evaluator_id) VALUES (1, 1)')
    (tmp_path / 'units').mkdir()
    (tmp_path / 'units' / '1.json').write_text('{"score": {"a": 1.0}}')
    command.upgrade(chain, '0015')
    with closing(sqlite3.connect(path)) as con:
        [(_, blob), (_, none)] = con.execute('SELECT id, units FROM measurements ORDER BY id').fetchall()
    assert none is None and loads(disk(tmp_path).get(Cid(blob)) or b'null') == {'score': {'a': 1.0}}
    (tmp_path / 'units' / '1.json').unlink()
    command.downgrade(chain, '0014')
    assert loads((tmp_path / 'units' / '1.json').read_text()) == {'score': {'a': 1.0}}
    assert 'AUTOINCREMENT' in _schema_of(path, 'measurements')[0], 'the column goes in place'


def test_optimization_0016_takes_a_merge_origin_keeps_the_lifted_sequence_and_downgrades_a_merge_to_a_reference(
    tmp_path: Path,
) -> None:
    """The CHECK changes by a copy of ``candidates``, which would restart its AUTOINCREMENT after its largest id."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0015')
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('one', '/one', '{}')")
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 'tree', 'commit')")
        con.execute("UPDATE sqlite_sequence SET seq = 4294967296 WHERE name = 'candidates'")  # a term lifted it
        with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed: origin'):
            con.execute(
                "INSERT INTO candidates (campaign_id, tree_sha, revision, origin) VALUES (1, 't', 'c', 'merge')"
            )
    before = _schema_of(path, 'candidates')
    command.upgrade(chain, '0016')
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(
            "INSERT INTO candidates (campaign_id, tree_sha, revision, origin) VALUES (1, 'merged', 'm', 'merge')"
        )
        assert con.execute('SELECT id, origin FROM candidates ORDER BY id').fetchall() == [
            (1, 'run'),
            (4294967297, 'merge'),
        ], 'the copy keeps the lifted sequence'
    command.downgrade(chain, '0015')
    with closing(sqlite3.connect(path)) as con:
        assert con.execute('SELECT origin FROM candidates ORDER BY id').fetchall() == [('run',), ('reference',)]
    assert _schema_of(path, 'candidates')[:3] == before[:3], 'the table, its indexes and its triggers as they were'


def test_optimization_0017_takes_a_stalled_end_and_downgrades_it_to_failed(tmp_path: Path) -> None:
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0016')
    insert = (
        'INSERT INTO runs (campaign_id, base_candidate_id, harness, model, status, "end", error) VALUES'
        " (1, 1, 'pi', 'm', 'failed', 'stalled', 'no output for 0:20:00')"
    )
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('one', '/one', '{}')")
        with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed: runend'):
            con.execute(insert)
    before = _schema_of(path, 'runs')
    command.upgrade(chain, '0017')
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(insert)
        con.execute(
            'INSERT INTO events (target_kind, target_id, actor, payload)'
            ' VALUES (\'run\', 1, \'daemon\', \'{"kind": "run.finished", "end": "stalled"}\')'
        )
    command.downgrade(chain, '0016')
    with closing(sqlite3.connect(path)) as con:
        assert con.execute('SELECT "end", error FROM runs').fetchall() == [('failed', 'no output for 0:20:00')]
        payloads = con.execute("SELECT payload FROM events WHERE kind = 'run.finished'").fetchall()
        assert [loads(p)['end'] for (p,) in payloads] == ['failed']
    assert _schema_of(path, 'runs')[:3] == before[:3], 'the table, its indexes and its triggers as they were'


def test_optimization_0018_moves_each_run_s_claim_into_run_claims_names_each_candidate_s_idea_and_round_trips(
    tmp_path: Path,
) -> None:
    """A run of 0.8 claimed one idea at most: its claim moves to ``run_claims``, and each of its candidates names that
    idea. The downgrade gives each run its claim back, and refuses a run that claimed more than one idea. An upgrade
    after the downgrade moves the claims again."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0017')
    run = 'INSERT INTO runs (campaign_id, idea_id, attempt, base_candidate_id, harness, model, started_at) VALUES '
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('one', '/one', '{}')")
        for title in ('a', 'b'):
            con.execute(
                "INSERT INTO ideas (campaign_id, title, hypothesis, track, created_by) VALUES (1, ?, 'h', 's', 'test')",
                (title,),
            )
        con.execute(run + "(1, 1, 1, 1, 'h', 'm', '2026-11-01 10:00:00')")
        con.execute(run + "(1, 1, 2, 1, 'h', 'm', NULL)")
        con.execute(run + "(1, NULL, NULL, 1, 'h', 'm', NULL)")
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 'base', 'b')")
        con.execute("INSERT INTO candidates (campaign_id, run_id, tree_sha, revision) VALUES (1, 2, 'made', 'm')")
    before = {t: _schema_of(path, t)[:3] for t in ('runs', 'candidates')}
    command.upgrade(chain, '0018')
    with closing(sqlite3.connect(path)) as con, con:
        claims = con.execute('SELECT run_id, idea_id, attempt, claimed_at FROM run_claims ORDER BY run_id').fetchall()
        started = con.execute('SELECT created_at FROM runs WHERE id = 2').fetchone()[0]
        assert claims == [(1, 1, 1, '2026-11-01 10:00:00'), (2, 1, 2, started)], 'a claim at its run start'
        assert con.execute('SELECT id, idea_id FROM candidates ORDER BY id').fetchall() == [(1, None), (2, 1)]
        assert 'idea_id' not in {c[1] for c in con.execute('PRAGMA table_info(runs)')}
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE constraint failed: run_claims.idea_id'):
            con.execute('INSERT INTO run_claims (run_id, idea_id, attempt) VALUES (3, 1, 2)')
        con.execute('INSERT INTO run_claims (run_id, idea_id, attempt) VALUES (3, 2, 1)')
        con.execute('INSERT INTO run_claims (run_id, idea_id, attempt) VALUES (2, 2, 2)')
    with pytest.raises(RuntimeError, match=r'cannot downgrade: run#2 claimed more than one idea'):
        command.downgrade(chain, '0017')
    with closing(sqlite3.connect(path)) as con, con:
        con.execute('DELETE FROM run_claims WHERE run_id = 2 AND idea_id = 2')
    command.downgrade(chain, '0017')
    with closing(sqlite3.connect(path)) as con:
        assert con.execute('SELECT id, idea_id, attempt FROM runs ORDER BY id').fetchall() == [
            (1, 1, 1),
            (2, 1, 2),
            (3, 2, 1),
        ]
        assert con.execute("SELECT 1 FROM sqlite_master WHERE name = 'run_claims'").fetchall() == []
    assert {t: _schema_of(path, t)[1:3] for t in ('runs', 'candidates')} == {t: v[1:3] for t, v in before.items()}, (
        'the indexes and triggers as they were'
    )
    assert 'FOREIGN KEY(idea_id) REFERENCES ideas (id) ON DELETE CASCADE' in _schema_of(path, 'runs')[0], (
        'the table-level constraint, as 0018 finds it'
    )
    command.upgrade(chain, '0018')
    with closing(sqlite3.connect(path)) as con:
        claims = con.execute('SELECT run_id, idea_id, attempt FROM run_claims ORDER BY run_id').fetchall()
        assert claims == [(1, 1, 1), (2, 1, 2), (3, 2, 1)], 'upgraded again, each claim moves again'


def test_optimization_0018_names_each_submission_s_claim_and_a_submitted_candidate_s_idea_by_its_submitter(
    tmp_path: Path,
) -> None:
    """A run may submit a candidate that another run made, such as one that it left ``skipped``: the submission and the
    candidate name the idea of the run that submitted it. One that no run submitted names its own run's idea."""
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0017')
    run = 'INSERT INTO runs (campaign_id, idea_id, attempt, base_candidate_id, harness, model) VALUES '
    candidate = 'INSERT INTO candidates (campaign_id, run_id, tree_sha, revision, origin) VALUES '
    submit = (
        "INSERT INTO events (target_kind, target_id, actor, payload) VALUES ('run', ?, 'implementer#1',"
        " json_object('kind', 'run.submitted', 'candidate', ?, 'revision', 'r'))"
    )
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('one', '/one', '{}')")
        for title in ('a', 'b'):
            con.execute(
                "INSERT INTO ideas (campaign_id, title, hypothesis, track, created_by) VALUES (1, ?, 'h', 's', 'test')",
                (title,),
            )
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 'base', 'b')")
        con.execute(run + "(1, 1, 1, 1, 'h', 'm')")
        con.execute(run + "(1, 2, 1, 1, 'h', 'm')")
        con.execute(candidate + "(1, 1, 'left', 'l', 'skipped')")  # run 1 left it, and run 2 submitted it
        con.execute(candidate + "(1, 1, 'kept', 'k', 'skipped')")
        con.execute(submit, (2, 2))
    command.upgrade(chain, '0018')
    with closing(sqlite3.connect(path)) as con:
        assert con.execute('SELECT id, run_id, idea_id FROM candidates ORDER BY id').fetchall() == [
            (1, None, None),
            (2, 1, 2),
            (3, 1, 1),
        ], "the submitting run's idea, else its own run's"
        assert con.execute('SELECT run_id, candidate_id, idea_id FROM submissions').fetchall() == [(2, 2, 2)], (
            'the submission names the claim that it was for'
        )
    command.downgrade(chain, '0017')
    with closing(sqlite3.connect(path)) as con:
        assert con.execute("SELECT 1 FROM sqlite_master WHERE name = 'submissions'").fetchall() == []
        assert con.execute("SELECT count(*) FROM events WHERE kind = 'run.submitted'").fetchone() == (1,)


def test_optimization_0018_names_the_ideas_of_thousands_of_submitted_candidates_within_seconds(tmp_path: Path) -> None:
    """The backfill finds each candidate's last submitter once, not by a scan of the events for each candidate: a
    quadratic one took 49 s for 8,000 candidates, past the wait of ``piloop upgrade``."""
    n = 4000
    path = tmp_path / 'piloop.db'
    command.upgrade(alembic(path), 'head')
    chain = alembic_config(f'sqlite:///{path}', 'optimization', disk(tmp_path))
    command.upgrade(chain, '0017')
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('one', '/one', '{}')")
        con.execute(
            "INSERT INTO ideas (campaign_id, title, hypothesis, track, created_by) VALUES (1, 'a', 'h', 's', 'test')"
        )
        con.execute("INSERT INTO candidates (campaign_id, tree_sha, revision) VALUES (1, 'base', 'b')")
        con.execute(
            "INSERT INTO runs (campaign_id, idea_id, attempt, base_candidate_id, harness, model) VALUES (1, 1, 1, 1, 'h', 'm')"
        )
        con.executemany(
            "INSERT INTO candidates (campaign_id, run_id, tree_sha, revision) VALUES (1, 1, ?, 'r')",
            [(f't{i}',) for i in range(n)],
        )
        con.executemany(
            "INSERT INTO events (target_kind, target_id, actor, payload) VALUES ('run', 1, 'implementer#1',"
            " json_object('kind', 'run.submitted', 'candidate', ?, 'revision', 'r'))",
            [(i + 2,) for i in range(n)],
        )
    started = time.monotonic()
    command.upgrade(chain, '0018')
    took = time.monotonic() - started
    with closing(sqlite3.connect(path)) as con:
        assert con.execute('SELECT count(*) FROM candidates WHERE idea_id = 1').fetchone()[0] == n
    assert took < 5, f'{took:.1f} s for {n} candidates'


STAMP = 'candidates_updated_at'
CELLS = 'id, run_id, origin, summary, created_at, updated_at, updated_by'
"""The cells of a candidate at 0.8's floor that the backfill of ``candidates.idea_id`` keeps."""
IDEAS = [(1, None), (2, 1), (3, 2)]
"""``(id, idea_id)`` of the candidates of ``at_floor_with_stamped_candidates``: the submitter's idea, else its run's."""


def at_floor_with_stamped_candidates(path: Path) -> list[tuple[object, ...]]:
    """A database at 0.8's floor with a baseline, a candidate as its run made it and one that another run submitted
    after an edit, each with stamps of its own: their ``CELLS``."""
    engine = create_engine(f'sqlite:///{path}')
    migrate(engine, cas=disk(path.parent), backups=0, daemon=None)
    engine.dispose()
    at_floor(path)
    run = 'INSERT INTO runs (campaign_id, idea_id, attempt, base_candidate_id, harness, model) VALUES '
    candidate = (
        'INSERT INTO candidates (campaign_id, run_id, tree_sha, revision, origin, updated_at, updated_by) VALUES '
    )
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("INSERT INTO campaigns (name, path, config) VALUES ('one', '/one', '{}')")
        for title in ('a', 'b'):
            con.execute(
                "INSERT INTO ideas (campaign_id, title, hypothesis, track, created_by) VALUES (1, ?, 'h', 's', 'test')",
                (title,),
            )
        con.execute(candidate + "(1, NULL, 'base', 'b', 'baseline', '2026-11-01 09:00:00.000', NULL)")
        con.execute(run + "(1, 1, 1, 1, 'h', 'm')")
        con.execute(run + "(1, 2, 1, 1, 'h', 'm')")
        con.execute(candidate + "(1, 1, 'made', 'm', 'run', '2026-11-01 10:00:00.000', 'implementer#1')")
        con.execute(candidate + "(1, 1, 'left', 'l', 'skipped', '2026-11-01 11:00:00.000', 'implementer#1')")
        con.execute(
            "UPDATE candidates SET summary = 'an edit', updated_at = '2026-11-02 12:34:56.789',"
            " updated_by = 'orchestrator' WHERE id = 3"
        )
        con.execute(
            "INSERT INTO events (target_kind, target_id, actor, payload) VALUES ('run', 2, 'implementer#2',"
            " json_object('kind', 'run.submitted', 'candidate', 3, 'revision', 'l'))"
        )
        return con.execute(f'SELECT {CELLS} FROM candidates ORDER BY id').fetchall()


def definitions(path: Path) -> list[tuple[str, str, frozenset[str]]]:
    """``schema(path)`` but ``STAMP``, each SQL as the set of its lines: a round trip through the downgrades to the
    floor reorders the constraints of a table."""
    return [
        (t, n, frozenset(line.strip().rstrip(',') for line in (sql or '').splitlines()))
        for t, n, sql in schema(path)
        if n != STAMP
    ]


def trigger_sql(path: Path, name: str = STAMP) -> str | None:
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as con:
        row = con.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?", (name,)).fetchone()
    return None if row is None else row[0]


@pytest.mark.parametrize('variant', ['as created', 'another text', 'none'])
def test_optimization_0018_names_each_candidate_s_idea_and_keeps_its_stamps_and_its_stamp_trigger(
    tmp_path: Path, variant: str
) -> None:
    """The backfill of ``candidates.idea_id`` is no change of a candidate: from 0.8's floor, each keeps its
    ``updated_at`` and ``updated_by``, and ``candidates_updated_at`` comes back as the database had it, byte for byte,
    whatever its text, or stays absent. It stamps the next genuine change. Nothing else of the schema differs from a
    database that this piloop created."""
    fresh = tmp_path / 'fresh' / 'piloop.db'
    fresh.parent.mkdir()
    engine = create_engine(f'sqlite:///{fresh}')
    migrate(engine, cas=disk(fresh.parent), backups=0, daemon=None)
    engine.dispose()
    path = tmp_path / 'piloop.db'
    before = at_floor_with_stamped_candidates(path)
    created = trigger_sql(path)
    assert created is not None and created == trigger_sql(fresh)
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        if variant != 'as created':
            con.execute(f'DROP TRIGGER {STAMP}')
        if variant == 'another text':
            con.execute(created.replace('\nBEGIN\n  ', ' BEGIN ').replace(';\nEND', '; END'))
    floor = trigger_sql(path)
    assert (floor == created) == (variant == 'as created') and (floor is None) == (variant == 'none')
    engine = create_engine(f'sqlite:///{path}')
    migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    engine.dispose()
    assert stamps(path) == heads()
    with closing(sqlite3.connect(path)) as con:
        assert con.execute('SELECT id, idea_id FROM candidates ORDER BY id').fetchall() == IDEAS
        after = con.execute(f'SELECT {CELLS} FROM candidates ORDER BY id').fetchall()
    assert after == before, 'every candidate keeps its stamps and its cells'
    assert trigger_sql(path) == floor, 'the stamp trigger as the database had it'
    assert definitions(path) == definitions(fresh), 'the rest of the schema as this piloop makes it'
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("UPDATE candidates SET summary = 'a genuine change' WHERE id = 1")
        stamped = con.execute('SELECT updated_at, updated_by FROM candidates WHERE id = 1').fetchone()
    if variant == 'none':
        assert stamped == ('2026-11-01 09:00:00.000', None)
    else:
        assert stamped[0] > '2026-11-01 09:00:00.000' and stamped[1] is None, 'the trigger stamps a genuine change'


def test_optimization_0018_that_fails_in_its_backfill_leaves_the_database_and_its_stamp_trigger_as_they_were(
    tmp_path: Path,
) -> None:
    """The backfill runs while ``candidates_updated_at`` is set aside, in the migration's transaction: when it fails,
    the rollback gives the trigger back with its own SQL, and every chain, table and row is as it was. Once the cause is gone,
    the migration runs and keeps the stamps."""
    path = tmp_path / 'piloop.db'
    before = at_floor_with_stamped_candidates(path)
    fails = (
        'CREATE TRIGGER candidates_backfill_fails BEFORE UPDATE ON candidates BEGIN'
        " SELECT RAISE(ABORT, 'the backfill fails'); END"
    )
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        con.execute(fails)
    created, at, tables = trigger_sql(path), stamps(path), schema(path)
    engine = create_engine(f'sqlite:///{path}')
    with pytest.raises(IntegrityError, match='the backfill fails'):
        migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    engine.dispose()
    assert (stamps(path), schema(path), trigger_sql(path)) == (at, tables, created)
    with closing(sqlite3.connect(path, isolation_level=None)) as con:
        assert con.execute(f'SELECT {CELLS} FROM candidates ORDER BY id').fetchall() == before
        con.execute('DROP TRIGGER candidates_backfill_fails')
    engine = create_engine(f'sqlite:///{path}')
    migrate(engine, cas=disk(tmp_path), backups=0, daemon=None)
    engine.dispose()
    with closing(sqlite3.connect(path)) as con:
        assert con.execute(f'SELECT {CELLS} FROM candidates ORDER BY id').fetchall() == before
        assert con.execute('SELECT id, idea_id FROM candidates ORDER BY id').fetchall() == IDEAS
    assert trigger_sql(path) == created
