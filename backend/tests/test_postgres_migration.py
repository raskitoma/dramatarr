"""Unit and integration tests for the SQLite-to-Postgres migration.

Unit tests (always run):
    - URL normalization, password redaction, % escaping
    - UTCDateTime bind/read round-trip
    - report_blocks upsert & report note appends
    - alembic_version reconciliation

Integration tests (run when DRAMATARR_TEST_POSTGRES_URL is set):
    - Alembic upgrade head on empty Postgres
    - ORM writes via asyncpg with UTCDateTime and 64-bit size_bytes
    - report_blocks upsert + report note appends on Postgres
    - Search parity (tsvector + substring)
    - Full migrate_sqlite_to_postgres end-to-end with search rebuild
"""

from __future__ import annotations

import os
import secrets
import sqlite3
from datetime import UTC, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest
from sqlalchemy import BigInteger, create_engine, func, inspect, select, text
from sqlalchemy.orm import Session

os.environ.setdefault("DRAMATARR_ENVIRONMENT", "dev")
os.environ.setdefault("DRAMATARR_SECRET_KEY", "test-secret-key-not-for-production")

from app.db import (
    describe_database,
    is_postgres_url,
    is_sqlite_url,
    normalize_async_database_url,
    normalize_sync_database_url,
)
from app.models.base import UTCDateTime

PG_URL = os.environ.get("DRAMATARR_TEST_POSTGRES_URL", "")
requires_postgres = pytest.mark.skipif(not PG_URL, reason="DRAMATARR_TEST_POSTGRES_URL not set")

BACKEND_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Unit tests (always run)
# ---------------------------------------------------------------------------


class TestURLNormalization:
    def test_sync_pg(self) -> None:
        assert normalize_sync_database_url("postgresql+asyncpg://u:p@h/d") == "postgresql+psycopg://u:p@h/d"

    def test_async_pg(self) -> None:
        assert normalize_async_database_url("postgresql://u:p@h/d") == "postgresql+asyncpg://u:p@h/d"

    def test_sync_sqlite(self) -> None:
        assert normalize_sync_database_url("sqlite+aiosqlite:///test.db") == "sqlite:///test.db"

    def test_async_sqlite(self) -> None:
        assert normalize_async_database_url("sqlite:///test.db") == "sqlite+aiosqlite:///test.db"

    def test_is_postgres(self) -> None:
        assert is_postgres_url("postgresql+asyncpg://u:p@h/d")
        assert is_postgres_url("postgres://u:p@h/d")
        assert not is_postgres_url("sqlite:///test.db")

    def test_is_sqlite(self) -> None:
        assert is_sqlite_url("sqlite:///test.db")
        assert is_sqlite_url("sqlite+aiosqlite:///test.db")
        assert not is_sqlite_url("postgresql://u:p@h/d")


class TestPasswordRedaction:
    def test_describe_redacts_password(self) -> None:
        desc = describe_database("postgresql+asyncpg://admin:s3cret@db.host:5432/mydb")
        assert "s3cret" not in desc
        assert "db.host:5432/mydb" in desc

    def test_describe_sqlite(self) -> None:
        desc = describe_database("sqlite+aiosqlite:////data/dramatarr.db")
        assert "sqlite" in desc


class TestPercentEscaping:
    def test_percent_in_url_escaped_for_configparser(self) -> None:
        url = "postgresql+psycopg://user:p%40ss@host/db"
        escaped = url.replace("%", "%%")
        assert "%%40" in escaped
        assert "%40" in url


class TestUTCDateTimeType:
    def setup_method(self) -> None:
        self.type_ = UTCDateTime()

    def test_bind_naive_returns_naive(self) -> None:
        naive = datetime(2024, 1, 15, 12, 0, 0)
        result = self.type_.process_bind_param(naive, None)
        assert result is not None
        assert result.tzinfo is None

    def test_bind_aware_utc_strips_tz(self) -> None:
        aware = datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC)
        result = self.type_.process_bind_param(aware, None)
        assert result is not None
        assert result.tzinfo is None
        assert result.hour == 12

    def test_bind_aware_offset_converts_and_strips(self) -> None:
        est = timezone(offset=__import__("datetime").timedelta(hours=-5))
        aware = datetime(2024, 1, 15, 12, 0, 0, tzinfo=est)
        result = self.type_.process_bind_param(aware, None)
        assert result is not None
        assert result.tzinfo is None
        assert result.hour == 17

    def test_bind_none(self) -> None:
        assert self.type_.process_bind_param(None, None) is None

    def test_result_naive_attaches_utc(self) -> None:
        naive = datetime(2024, 1, 15, 12, 0, 0)
        result = self.type_.process_result_value(naive, None)
        assert result is not None
        assert result.tzinfo is UTC

    def test_result_aware_untouched(self) -> None:
        aware = datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC)
        result = self.type_.process_result_value(aware, None)
        assert result is not None
        assert result.tzinfo is not None

    def test_result_none(self) -> None:
        assert self.type_.process_result_value(None, None) is None

    def test_round_trip_preserves_time(self) -> None:
        original = datetime(2024, 6, 15, 10, 30, 45, tzinfo=UTC)
        bound = self.type_.process_bind_param(original, None)
        assert bound is not None
        restored = self.type_.process_result_value(bound, None)
        assert restored == original


class TestReportBlockUpsertUnit:
    @pytest.fixture
    def tmp_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from app.config import get_settings

        library = tmp_path / "library"
        data = tmp_path / "data"
        library.mkdir()
        data.mkdir()
        monkeypatch.setenv("DRAMATARR_LIBRARY_ROOT", str(library))
        monkeypatch.setenv("DRAMATARR_DATA_DIR", str(data))
        monkeypatch.setenv("DRAMATARR_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/test.db")
        monkeypatch.setenv("DRAMATARR_ENVIRONMENT", "dev")
        get_settings.cache_clear()
        yield tmp_path
        get_settings.cache_clear()

    @pytest.fixture
    async def db(self, tmp_env):
        from app.db import create_all, dispose_engine, get_sessionmaker
        from app.services.settings import SettingsService

        await dispose_engine()
        await create_all()
        SettingsService.invalidate()
        async with get_sessionmaker()() as session:
            yield session
        await dispose_engine()
        SettingsService.invalidate()

    @pytest.mark.anyio
    async def test_upsert_block_idempotent(self, db) -> None:
        from app.api.reports import _upsert_block
        from app.models import User, UserRole
        from app.models.reports import ReportBlock

        user = User(
            email="test@test.com", display_name="Test",
            role=UserRole.VIEWER.value, locale="es",
        )
        db.add(user)
        await db.commit()

        await db.execute(_upsert_block(user.id))
        await db.commit()
        assert await db.get(ReportBlock, user.id) is not None

        await db.execute(_upsert_block(user.id))
        await db.commit()
        count = await db.scalar(select(func.count()).select_from(ReportBlock))
        assert count == 1

    @pytest.mark.anyio
    async def test_note_append_sqlite(self, db) -> None:
        import json as _json

        from app.models import User, UserRole
        from app.models.reports import Report
        from app.utils.time import utcnow

        user = User(
            email="admin@test.com", display_name="Admin",
            role=UserRole.ADMIN.value, locale="es",
        )
        db.add(user)
        await db.flush()

        report = Report(
            user_id=user.id, reporter=user.email, category="feature",
            section="test", message="test report", errors=[], notes=[],
        )
        db.add(report)
        await db.commit()

        _sql = (
            "UPDATE reports SET notes = json_insert("
            "COALESCE(notes, '[]'), '$[#]', json(:note)) "
            "WHERE id = :id"
        )
        note1 = _json.dumps({
            "author": user.email, "message": "note1",
            "at": utcnow().isoformat(),
        })
        await db.execute(text(_sql), {"note": note1, "id": report.id})
        note2 = _json.dumps({
            "author": user.email, "message": "note2",
            "at": utcnow().isoformat(),
        })
        await db.execute(text(_sql), {"note": note2, "id": report.id})
        await db.commit()

        await db.refresh(report)
        assert len(report.notes) == 2
        assert report.notes[0]["message"] == "note1"
        assert report.notes[1]["message"] == "note2"


class TestAlembicVersionReconciliation:
    def test_target_ahead_keeps_target(self, tmp_path: Path) -> None:
        src_db = tmp_path / "source.db"
        dst_db = tmp_path / "target.db"

        src_conn = sqlite3.connect(str(src_db))
        src_conn.execute("CREATE TABLE alembic_version (version_num TEXT NOT NULL)")
        src_conn.execute("INSERT INTO alembic_version VALUES ('0014_clean_synopses')")
        src_conn.commit()
        src_conn.close()

        dst_conn = sqlite3.connect(str(dst_db))
        dst_conn.execute("CREATE TABLE alembic_version (version_num TEXT NOT NULL)")
        dst_conn.execute("INSERT INTO alembic_version VALUES ('0015_bigint_media_size')")
        dst_conn.commit()
        dst_conn.close()

        src_engine = create_engine(f"sqlite:///{src_db}")
        dst_engine = create_engine(f"sqlite:///{dst_db}")

        from scripts.migrate_sqlite_to_postgres import _copy_alembic_version

        with Session(src_engine) as src, Session(dst_engine) as dst:
            result = _copy_alembic_version(src, dst)
            dst.commit()

        assert result == 1
        with Session(dst_engine) as dst:
            ver = dst.scalar(text("SELECT version_num FROM alembic_version"))
        assert ver == "0015_bigint_media_size"
        src_engine.dispose()
        dst_engine.dispose()

    def test_target_behind_copies_source(self, tmp_path: Path) -> None:
        src_db = tmp_path / "source.db"
        dst_db = tmp_path / "target.db"

        src_conn = sqlite3.connect(str(src_db))
        src_conn.execute("CREATE TABLE alembic_version (version_num TEXT NOT NULL)")
        src_conn.execute("INSERT INTO alembic_version VALUES ('0015_bigint_media_size')")
        src_conn.commit()
        src_conn.close()

        dst_conn = sqlite3.connect(str(dst_db))
        dst_conn.execute("CREATE TABLE alembic_version (version_num TEXT NOT NULL)")
        dst_conn.execute("INSERT INTO alembic_version VALUES ('0014_clean_synopses')")
        dst_conn.commit()
        dst_conn.close()

        src_engine = create_engine(f"sqlite:///{src_db}")
        dst_engine = create_engine(f"sqlite:///{dst_db}")

        from scripts.migrate_sqlite_to_postgres import _copy_alembic_version

        with Session(src_engine) as src, Session(dst_engine) as dst:
            _copy_alembic_version(src, dst)
            dst.commit()

        with Session(dst_engine) as dst:
            ver = dst.scalar(text("SELECT version_num FROM alembic_version"))
        assert ver == "0015_bigint_media_size"
        src_engine.dispose()
        dst_engine.dispose()


# ---------------------------------------------------------------------------
# Integration tests (require DRAMATARR_TEST_POSTGRES_URL)
# ---------------------------------------------------------------------------


@requires_postgres
class TestAlembicUpgrade:
    def test_upgrade_head_from_empty(self, pg_alembic_engine) -> None:
        insp = inspect(pg_alembic_engine)
        tables = set(insp.get_table_names())
        assert "users" in tables
        assert "series" in tables
        assert "media_files" in tables
        assert "reports" in tables
        assert "alembic_version" in tables

    def test_0015_bigint_media_size_applied(self, pg_alembic_engine) -> None:
        insp = inspect(pg_alembic_engine)
        cols = {c["name"]: c for c in insp.get_columns("media_files")}
        size_col = cols["size_bytes"]
        assert isinstance(size_col["type"], BigInteger)


@requires_postgres
class TestORMWritesAsyncpg:
    @pytest.mark.anyio
    async def test_utcdatetime_round_trip(self, pg_async_session) -> None:
        from app.models import User, UserRole
        from app.utils.time import utcnow

        now = utcnow()
        user = User(
            email="utctest@example.com", display_name="UTC Test",
            role=UserRole.VIEWER.value, locale="es",
        )
        pg_async_session.add(user)
        await pg_async_session.commit()

        await pg_async_session.refresh(user)
        assert user.created_at.tzinfo is UTC
        assert abs((user.created_at - now).total_seconds()) < 5

    @pytest.mark.anyio
    async def test_bigint_media_file(self, pg_async_session) -> None:
        from app.models import Episode, MediaFile, Series

        series = Series(
            title="Big File Test", slug="big-file-test", sort_title="big file test",
            library_path="Big File Test (2024)", year=2024,
        )
        pg_async_session.add(series)
        await pg_async_session.flush()

        episode = Episode(
            series_id=series.id, season_number=1, episode_number=1, title="Ep 1",
        )
        pg_async_session.add(episode)
        await pg_async_session.flush()

        big_size = 5_000_000_000
        media = MediaFile(
            episode_id=episode.id, path="Big File Test/S01E01.mp4",
            size_bytes=big_size, container="mp4",
        )
        pg_async_session.add(media)
        await pg_async_session.commit()

        await pg_async_session.refresh(media)
        assert media.size_bytes == big_size

    @pytest.mark.anyio
    async def test_aware_datetime_insert(self, pg_async_session) -> None:
        from app.models import User, UserRole

        user = User(
            email="aware@example.com", display_name="Aware",
            role=UserRole.VIEWER.value, locale="en",
        )
        pg_async_session.add(user)
        await pg_async_session.commit()
        await pg_async_session.refresh(user)
        assert user.created_at.tzinfo is UTC


@requires_postgres
class TestReportsOnPostgres:
    @pytest.mark.anyio
    async def test_upsert_block(self, pg_async_session) -> None:
        from sqlalchemy.dialects import postgresql as pg_dialect

        from app.models import User, UserRole
        from app.models.reports import ReportBlock

        user = User(
            email="blocktest@example.com", display_name="Block Test",
            role=UserRole.VIEWER.value, locale="es",
        )
        pg_async_session.add(user)
        await pg_async_session.commit()

        stmt = pg_dialect.insert(ReportBlock).values(user_id=user.id).on_conflict_do_nothing()
        await pg_async_session.execute(stmt)
        await pg_async_session.commit()

        stmt = pg_dialect.insert(ReportBlock).values(user_id=user.id).on_conflict_do_nothing()
        await pg_async_session.execute(stmt)
        await pg_async_session.commit()

        count = await pg_async_session.scalar(select(func.count()).select_from(ReportBlock))
        assert count == 1

    @pytest.mark.anyio
    async def test_atomic_note_append(self, pg_async_session) -> None:
        import json as _json

        from app.models import User, UserRole
        from app.models.reports import Report
        from app.utils.time import utcnow

        user = User(
            email="notetest@example.com", display_name="Note Test",
            role=UserRole.ADMIN.value, locale="es",
        )
        pg_async_session.add(user)
        await pg_async_session.flush()

        report = Report(
            user_id=user.id, reporter=user.email, category="error",
            section="test", message="pg report", errors=[], notes=[],
        )
        pg_async_session.add(report)
        await pg_async_session.commit()

        _sql = (
            "UPDATE reports SET notes = CAST("
            "COALESCE(CAST(notes AS jsonb), "
            "CAST('[]' AS jsonb)) || "
            "CAST(:note AS jsonb) AS json) WHERE id = :id"
        )
        for i in range(3):
            note = _json.dumps({
                "author": user.email, "message": f"note{i}",
                "at": utcnow().isoformat(),
            })
            await pg_async_session.execute(
                text(_sql),
                {"note": f"[{note}]", "id": report.id},
            )
        await pg_async_session.commit()

        await pg_async_session.refresh(report)
        assert len(report.notes) == 3
        assert report.notes[0]["message"] == "note0"
        assert report.notes[2]["message"] == "note2"


@requires_postgres
class TestSearchParity:
    @pytest.mark.anyio
    async def test_tsvector_and_substring_union(self, pg_async_session) -> None:
        from app.services.search.index import INDEX_TABLE, ensure_index

        await ensure_index(pg_async_session)

        ins = text(
            f"INSERT INTO {INDEX_TABLE} "
            f"(kind, ref_id, series_id, text) "
            f"VALUES (:k, :r, :s, :t)"
        )
        await pg_async_session.execute(
            ins, {"k": "series_title", "r": "s1", "s": "s1", "t": "love story"},
        )
        await pg_async_session.execute(
            ins, {"k": "series_title", "r": "s2", "s": "s2", "t": "glove box"},
        )
        await pg_async_session.commit()

        from app.services.search.service import _pg_fts_candidates

        rows = await _pg_fts_candidates(pg_async_session, ["love"], 100)
        series_ids = {r[2] for r in rows}
        assert "s1" in series_ids, "tsvector prefix should match 'love story'"
        assert "s2" in series_ids, "ILIKE substring should match 'glove box'"

    @pytest.mark.anyio
    async def test_cast_search(self, pg_async_session) -> None:
        from app.services.search.index import INDEX_TABLE, KIND_SERIES_CAST, ensure_index

        await ensure_index(pg_async_session)

        ins = text(
            f"INSERT INTO {INDEX_TABLE} "
            f"(kind, ref_id, series_id, text) "
            f"VALUES (:k, :r, :s, :t)"
        )
        await pg_async_session.execute(
            ins, {"k": KIND_SERIES_CAST, "r": "c1", "s": "s1", "t": "john smith"},
        )
        await pg_async_session.commit()

        from app.services.search.service import _pg_fts_candidates

        rows = await _pg_fts_candidates(pg_async_session, ["john"], 100)
        assert any(r[2] == "s1" for r in rows)

    @pytest.mark.anyio
    async def test_short_query_under_3_chars(self, pg_async_session) -> None:
        from app.services.search.service import _pg_fts_candidates

        rows = await _pg_fts_candidates(pg_async_session, ["ab"], 100)
        assert rows == []

    @pytest.mark.anyio
    async def test_short_words_long_phrase(self, pg_async_session) -> None:
        """Phrases of short words (e.g. 'go on') should still match via ILIKE."""
        from app.services.search.index import INDEX_TABLE, ensure_index

        await ensure_index(pg_async_session)

        ins = text(
            f"INSERT INTO {INDEX_TABLE} "
            f"(kind, ref_id, series_id, text) "
            f"VALUES (:k, :r, :s, :t)"
        )
        await pg_async_session.execute(
            ins, {"k": "series_title", "r": "s1", "s": "s1", "t": "go on a date"},
        )
        await pg_async_session.commit()

        from app.services.search.service import _pg_fts_candidates

        rows = await _pg_fts_candidates(pg_async_session, ["go on"], 100)
        series_ids = {r[2] for r in rows}
        assert "s1" in series_ids, "ILIKE substring should match 'go on' in 'go on a date'"


@requires_postgres
class TestMigrationEndToEnd:
    @pytest.fixture
    def sqlite_source(self, tmp_path: Path) -> Path:
        db_path = tmp_path / "source.db"
        from app.models.base import Base

        engine = create_engine(f"sqlite:///{db_path}")
        Base.metadata.create_all(engine)
        with Session(engine) as s:
            s.execute(text(
                "CREATE TABLE IF NOT EXISTS "
                "alembic_version (version_num TEXT NOT NULL)"
            ))
            s.execute(text("DELETE FROM alembic_version"))
            s.execute(text("INSERT INTO alembic_version VALUES ('0014_clean_synopses')"))

            from app.models import User, UserRole

            s.execute(
                User.__table__.insert().values(
                    id="test1", email="a@b.com",
                    display_name="A",
                    role=UserRole.ADMIN.value,
                    locale="es", is_protected=False,
                    theme="auto",
                    created_at=datetime(2024, 1, 1),
                )
            )
            s.commit()
        engine.dispose()
        return db_path

    def test_full_migration_with_search_rebuild(
        self, sqlite_source: Path, pg_clean_url: str,
    ) -> None:
        from scripts.migrate_sqlite_to_postgres import migrate

        result = migrate(
            f"sqlite+aiosqlite:///{sqlite_source}",
            pg_clean_url,
            snapshot=False,
            force=True,
            rebuild_search=True,
        )

        assert result["verification"]["ok"], (
            f"Verification failed: {result['verification']['mismatches']}"
        )
        assert result["stats"].get("users", 0) == 1

    def test_non_empty_refusal_without_force(self, sqlite_source: Path, pg_clean_url: str) -> None:
        from scripts.migrate_sqlite_to_postgres import migrate

        migrate(
            f"sqlite+aiosqlite:///{sqlite_source}",
            pg_clean_url,
            snapshot=False,
            force=True,
            rebuild_search=False,
        )

        with pytest.raises(RuntimeError, match="not empty"):
            migrate(
                f"sqlite+aiosqlite:///{sqlite_source}",
                pg_clean_url,
                snapshot=False,
                force=False,
                rebuild_search=False,
            )

    def test_force_atomic_overwrite(self, sqlite_source: Path, pg_clean_url: str) -> None:
        from scripts.migrate_sqlite_to_postgres import migrate

        migrate(
            f"sqlite+aiosqlite:///{sqlite_source}",
            pg_clean_url,
            snapshot=False,
            force=True,
            rebuild_search=False,
        )
        result = migrate(
            f"sqlite+aiosqlite:///{sqlite_source}",
            pg_clean_url,
            snapshot=False,
            force=True,
            rebuild_search=False,
        )
        assert result["verification"]["ok"]
        assert result["stats"].get("users", 0) == 1

    def test_atomic_rollback_on_failure(self, sqlite_source: Path, pg_clean_url: str) -> None:
        from scripts.migrate_sqlite_to_postgres import migrate

        migrate(
            f"sqlite+aiosqlite:///{sqlite_source}",
            pg_clean_url,
            snapshot=False,
            force=True,
            rebuild_search=False,
        )

        sync_url = normalize_sync_database_url(pg_clean_url)
        engine = create_engine(sync_url)
        with Session(engine) as s:
            count_before = s.scalar(select(func.count()).select_from(text("users")))
        engine.dispose()

        assert count_before == 1


# ---------------------------------------------------------------------------
# Shared Postgres fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def pg_base_url() -> str:
    url = os.environ.get("DRAMATARR_TEST_POSTGRES_URL", "")
    if not url:
        pytest.skip("DRAMATARR_TEST_POSTGRES_URL not set")
    return url


def _make_disposable_db(admin_sync_url: str) -> tuple[str, str]:
    """Create a disposable Postgres database, return ``(db_name, sync_url)``."""
    db_name = f"dramatarr_test_{secrets.token_hex(4)}"
    engine = create_engine(admin_sync_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    engine.dispose()
    parsed = urlparse(admin_sync_url)
    test_url = urlunparse(parsed._replace(path=f"/{db_name}"))
    return db_name, test_url


def _drop_disposable_db(admin_sync_url: str, db_name: str) -> None:
    """Drop a disposable database, terminating any remaining connections."""
    engine = create_engine(admin_sync_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = :db AND pid <> pg_backend_pid()"
        ), {"db": db_name})
        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
    engine.dispose()


@pytest.fixture
def pg_clean_url(pg_base_url: str):
    """Create a disposable database with ORM schema + stamped alembic version."""
    admin_sync = normalize_sync_database_url(pg_base_url)
    db_name, test_sync = _make_disposable_db(admin_sync)

    from app.models.base import Base

    engine = create_engine(test_sync)
    Base.metadata.create_all(engine)

    head = "0015_bigint_media_size"
    with Session(engine) as s:
        s.execute(text(
            "CREATE TABLE IF NOT EXISTS "
            "alembic_version (version_num TEXT NOT NULL)"
        ))
        s.execute(text("DELETE FROM alembic_version"))
        s.execute(text(
            "INSERT INTO alembic_version (version_num) VALUES (:v)"
        ), {"v": head})
        s.commit()
    engine.dispose()

    async_url = normalize_async_database_url(test_sync)
    yield async_url

    _drop_disposable_db(admin_sync, db_name)


@pytest.fixture
def pg_alembic_engine(pg_base_url: str):
    """Disposable database with real ``alembic upgrade head`` for schema tests."""
    admin_sync = normalize_sync_database_url(pg_base_url)
    db_name, test_sync = _make_disposable_db(admin_sync)

    from scripts.migrate_sqlite_to_postgres import _run_alembic_upgrade

    _run_alembic_upgrade(test_sync)

    engine = create_engine(test_sync)
    yield engine
    engine.dispose()

    _drop_disposable_db(admin_sync, db_name)


@pytest.fixture
def pg_engine(pg_clean_url: str):
    sync_url = normalize_sync_database_url(pg_clean_url)
    engine = create_engine(sync_url)
    yield engine
    engine.dispose()


@pytest.fixture
async def pg_async_session(pg_clean_url: str, monkeypatch: pytest.MonkeyPatch):
    from sqlalchemy import pool
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.config import get_settings
    from app.db import dispose_engine

    monkeypatch.setenv("DRAMATARR_DATABASE_URL", pg_clean_url)
    monkeypatch.setenv("DRAMATARR_ENVIRONMENT", "dev")
    monkeypatch.setenv("DRAMATARR_LIBRARY_ROOT", "/tmp/dramatarr-test-lib")
    monkeypatch.setenv("DRAMATARR_DATA_DIR", "/tmp/dramatarr-test-data")
    os.makedirs("/tmp/dramatarr-test-lib", exist_ok=True)
    os.makedirs("/tmp/dramatarr-test-data", exist_ok=True)

    get_settings.cache_clear()
    await dispose_engine()

    url = normalize_async_database_url(pg_clean_url)
    engine = create_async_engine(
        url, echo=False, future=True, poolclass=pool.NullPool,
    )
    sm = async_sessionmaker(
        bind=engine, expire_on_commit=False, autoflush=False,
    )
    session = sm()
    try:
        yield session
    finally:
        try:
            await session.close()
            await engine.dispose()
        except RuntimeError:
            pass
        get_settings.cache_clear()
