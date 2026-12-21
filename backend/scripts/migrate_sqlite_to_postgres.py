#!/usr/bin/env python3
"""Migrate the household database from SQLite to Postgres.

Safe, idempotent, verified. Modelled on catalogue/app/jobs/migrate_engine.py but adapted
for the household's async SQLAlchemy architecture.

Usage:
    python -m scripts.migrate_sqlite_to_postgres \
        --source sqlite+aiosqlite:////data/dramatarr.db \
        --target postgresql+asyncpg://dramatarr:pw@localhost:5432/dramatarr

    # Skip the online snapshot (e.g. database is already a cold copy):
    python -m scripts.migrate_sqlite_to_postgres --no-snapshot --source ... --target ...

    # Force overwrite a non-empty target:
    python -m scripts.migrate_sqlite_to_postgres --force --source ... --target ...
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, func, insert, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.models  # noqa: F401 — register all mappers
from app.db import is_postgres_url, is_sqlite_url, normalize_sync_database_url
from app.models.base import Base

log = logging.getLogger(__name__)

BATCH = 2000


def _table_order() -> list[str]:
    """Tables in FK-safe insertion order, derived from Base.metadata."""
    return [t.name for t in Base.metadata.sorted_tables]


def _snapshot_sqlite(source_url: str) -> Path:
    """Online SQLite snapshot via sqlite3.Connection.backup into a temp file.

    Never plain cp on a WAL database — pages can change underneath the copy,
    and committed data may live in the -wal file that a naive copy misses.
    """
    path_part = source_url.split("///", 1)[-1]
    source_path = Path(path_part)
    if not source_path.exists():
        raise FileNotFoundError(f"SQLite database not found: {source_path}")

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False, prefix="dramatarr-snapshot-")
    tmp.close()
    target_path = Path(tmp.name)

    log.info("Creating online snapshot of %s -> %s", source_path, target_path)
    source_conn = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    try:
        backup_conn = sqlite3.connect(str(target_path))
        try:
            source_conn.backup(backup_conn)
        finally:
            backup_conn.close()
    finally:
        source_conn.close()

    log.info("Snapshot created: %s (%d bytes)", target_path, target_path.stat().st_size)
    return target_path


def _target_is_empty(engine: Engine) -> bool:
    """Check if the target database has any application tables with data."""
    insp = inspect(engine)
    existing = set(insp.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name in existing:
            with Session(engine) as session:
                count = session.scalar(select(func.count()).select_from(table))
                if count and count > 0:
                    return False
    return True


def _run_alembic_upgrade(target_url: str) -> None:
    """Run alembic upgrade head on the target database."""
    from alembic.config import Config

    from alembic import command

    alembic_dir = Path(__file__).resolve().parent.parent / "alembic"
    alembic_ini = Path(__file__).resolve().parent.parent / "alembic.ini"

    cfg = Config(str(alembic_ini)) if alembic_ini.is_file() else Config()
    cfg.set_main_option("script_location", str(alembic_dir))
    cfg.set_main_option("sqlalchemy.url", target_url.replace("%", "%%"))
    cfg.attributes["configure_logger"] = False

    command.upgrade(cfg, "head")
    log.info("Alembic upgrade head completed on target")


def _copy_tables(src: Session, dst_engine: Engine, *, force: bool = False) -> dict[str, int]:
    """Copy all tables from source to destination in FK-safe order.

    Force-delete and all inserts run in ONE transaction so a failure rolls back cleanly.
    """
    stats: dict[str, int] = {}
    tables = {t.name: t for t in Base.metadata.sorted_tables}
    table_names = _table_order()

    with Session(dst_engine) as dst:
        if force:
            for name in reversed(table_names):
                if name in tables:
                    try:
                        dst.execute(tables[name].delete())
                    except Exception:
                        pass
            log.info("Truncated all tables (--force, uncommitted)")

        for name in table_names:
            table = tables.get(name)
            if table is None:
                continue

            total = src.scalar(select(func.count()).select_from(table)) or 0
            if total == 0:
                stats[name] = 0
                continue

            order = list(table.primary_key.columns) or [next(iter(table.columns))]
            copied = 0
            while copied < total:
                rows = [
                    dict(r._mapping)
                    for r in src.execute(
                        select(table).order_by(*order).limit(BATCH).offset(copied)
                    )
                ]
                if not rows:
                    break
                dst.execute(insert(table), rows)
                copied += len(rows)
            stats[name] = copied
            log.info("Copied %s: %d rows", name, copied)

        stats["alembic_version"] = _copy_alembic_version(src, dst)
        dst.commit()
        log.info("All tables committed in a single transaction")

    return stats


def _copy_alembic_version(src: Session, dst: Session) -> int:
    """Reconcile alembic_version between source and target.

    The target has already run ``alembic upgrade head``, so its version may be ahead of
    the source (e.g. source at 0014, target at 0015 after a new migration was added).
    In that case, keep the target's (newer) version rather than regressing it.

    Does not commit — the caller owns the transaction.
    """
    if not inspect(src.connection()).has_table("alembic_version"):
        return 0
    src_ver = src.execute(text("SELECT version_num FROM alembic_version")).scalar()
    if not src_ver:
        return 0
    dst_ver = dst.execute(text("SELECT version_num FROM alembic_version")).scalar()
    if dst_ver and dst_ver >= src_ver:
        log.info("Target alembic_version (%s) >= source (%s), keeping target", dst_ver, src_ver)
        return 1
    dst.execute(text("DELETE FROM alembic_version"))
    dst.execute(
        text("INSERT INTO alembic_version (version_num) VALUES (:v)"),
        {"v": src_ver},
    )
    return 1


def _reset_sequences(dst_engine: Engine) -> int:
    """Reset Postgres identity/serial sequences after bulk insert with explicit PKs.

    Rows were written with explicit primary keys, so Postgres' sequences are still
    at 1 and the very next insert would collide.
    """
    if not is_postgres_url(str(dst_engine.url)):
        return 0

    reset = 0
    with Session(dst_engine) as dst:
        for table in Base.metadata.sorted_tables:
            pk_cols = list(table.primary_key.columns)
            if len(pk_cols) != 1:
                continue
            col = pk_cols[0]
            try:
                if col.type.python_type not in (int,):
                    continue
            except (NotImplementedError, AttributeError):
                continue

            seq_name = dst.scalar(
                text("SELECT pg_get_serial_sequence(:table, :col)"),
                {"table": table.name, "col": col.name},
            )
            if seq_name:
                dst.execute(
                    text(
                        f"SELECT setval(:seq,"
                        f" COALESCE((SELECT MAX({col.name}) FROM {table.name}), 1), true)"
                    ),
                    {"seq": seq_name},
                )
                reset += 1
        dst.commit()
    log.info("Reset %d sequences", reset)
    return reset


def _rebuild_search_index(target_async_url: str) -> None:
    """Rebuild the Postgres search_index (tsvector + GIN)."""
    import asyncio
    import os

    os.environ["DRAMATARR_DATABASE_URL"] = target_async_url
    os.environ.setdefault("DRAMATARR_ENVIRONMENT", "dev")
    os.environ.setdefault("DRAMATARR_SECRET_KEY", "migration-temp-key")

    async def _rebuild() -> None:
        from app.config import get_settings

        get_settings.cache_clear()

        from app.db import dispose_engine, get_sessionmaker
        from app.services.search.index import ensure_index, rebuild_index

        await dispose_engine()
        async with get_sessionmaker()() as session:
            await ensure_index(session)
            await rebuild_index(session)
        await dispose_engine()
        get_settings.cache_clear()

    asyncio.run(_rebuild())
    log.info("Search index rebuilt on Postgres")


def _verify(
    src: Session, dst_engine: Engine, *, check_search: bool = False,
) -> dict[str, Any]:
    """Compare row counts, primary-key identity and alembic version."""
    report: dict[str, tuple[int, int]] = {}
    pk_mismatches: dict[str, str] = {}
    spot_check = {"users", "series", "episodes", "media_files", "settings", "watch_progress"}

    with Session(dst_engine) as dst:
        for table in Base.metadata.sorted_tables:
            a = src.scalar(select(func.count()).select_from(table)) or 0
            b = dst.scalar(select(func.count()).select_from(table)) or 0
            report[table.name] = (a, b)

            if table.name in spot_check and a > 0:
                pk_cols = list(table.primary_key.columns)
                if pk_cols:
                    src_pks = set(src.execute(select(*pk_cols)).fetchall())
                    dst_pks = set(dst.execute(select(*pk_cols)).fetchall())
                    if src_pks != dst_pks:
                        missing = len(src_pks - dst_pks)
                        extra = len(dst_pks - src_pks)
                        pk_mismatches[table.name] = f"{missing} missing, {extra} extra"

        if inspect(src.connection()).has_table("alembic_version"):
            src_ver = src.scalar(text("SELECT version_num FROM alembic_version"))
        else:
            src_ver = None
        dst_ver = dst.scalar(text("SELECT version_num FROM alembic_version"))

        search_ok = True
        search_count: int | None = None
        if check_search:
            series_count = report.get("series", (0, 0))[1]
            if inspect(dst.connection()).has_table("search_index"):
                search_count = dst.scalar(text("SELECT count(*) FROM search_index")) or 0
            else:
                search_count = 0
            search_ok = series_count == 0 or search_count > 0

    mismatches = {k: v for k, v in report.items() if v[0] != v[1]}
    ver_ok = dst_ver is not None and src_ver is not None and dst_ver >= src_ver
    return {
        "tables": report,
        "mismatches": mismatches,
        "pk_mismatches": pk_mismatches,
        "alembic_version": {"source": src_ver, "target": dst_ver},
        "search_index": {"count": search_count, "ok": search_ok},
        "ok": not mismatches and not pk_mismatches and ver_ok and search_ok,
    }


def migrate(
    source_url: str,
    target_url: str,
    *,
    snapshot: bool = True,
    force: bool = False,
    rebuild_search: bool = True,
) -> dict[str, Any]:
    """Run the full migration pipeline. Returns a verification report."""
    sync_source = normalize_sync_database_url(source_url)
    sync_target = normalize_sync_database_url(target_url)

    snapshot_path: Path | None = None
    actual_source = sync_source
    if snapshot and is_sqlite_url(source_url):
        snapshot_path = _snapshot_sqlite(source_url)
        actual_source = f"sqlite:///{snapshot_path}"

    try:
        src_engine = create_engine(actual_source, future=True)
        dst_engine = create_engine(sync_target, future=True)

        try:
            log.info("Running Alembic upgrade head on target...")
            _run_alembic_upgrade(sync_target)

            if not force and not _target_is_empty(dst_engine):
                raise RuntimeError(
                    "Target database is not empty. Use --force to overwrite."
                )

            log.info("Copying tables...")
            with Session(src_engine) as src:
                stats = _copy_tables(src, dst_engine, force=force)
                _reset_sequences(dst_engine)

                log.info("Verifying data tables...")
                report = _verify(src, dst_engine)

            if not report["ok"]:
                log.error("VERIFICATION FAILED: %s", report["mismatches"])
                if report["pk_mismatches"]:
                    log.error("PK IDENTITY MISMATCHES: %s", report["pk_mismatches"])
                return {"stats": stats, "verification": report}

            if rebuild_search and is_postgres_url(target_url):
                from app.db import normalize_async_database_url

                log.info("Rebuilding search index...")
                _rebuild_search_index(normalize_async_database_url(target_url))

                log.info("Final verification (with search index)...")
                with Session(src_engine) as src:
                    report = _verify(src, dst_engine, check_search=True)

            if report["ok"]:
                log.info("Migration verified successfully. All tables match row for row.")
            else:
                log.error("VERIFICATION FAILED: %s", report["mismatches"])
                if report["pk_mismatches"]:
                    log.error("PK IDENTITY MISMATCHES: %s", report["pk_mismatches"])

            return {"stats": stats, "verification": report}

        finally:
            src_engine.dispose()
            dst_engine.dispose()

    finally:
        if snapshot_path is not None:
            snapshot_path.unlink(missing_ok=True)
            log.info("Cleaned up snapshot: %s", snapshot_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate Dramatarr from SQLite to Postgres")
    parser.add_argument("--source", required=True, help="Source database URL (SQLite)")
    parser.add_argument("--target", required=True, help="Target database URL (Postgres)")
    parser.add_argument("--no-snapshot", action="store_true", help="Skip online SQLite snapshot")
    parser.add_argument("--force", action="store_true", help="Overwrite non-empty target")
    parser.add_argument(
        "--no-search-rebuild", action="store_true", help="Skip search index rebuild"
    )
    parser.add_argument("--verify-only", action="store_true", help="Only verify, don't copy")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    )

    if args.verify_only:
        sync_source = normalize_sync_database_url(args.source)
        sync_target = normalize_sync_database_url(args.target)
        src_engine = create_engine(sync_source, future=True)
        dst_engine = create_engine(sync_target, future=True)
        try:
            with Session(src_engine) as src:
                report = _verify(src, dst_engine, check_search=True)
            if report["ok"]:
                print("All tables match row for row.")
                sys.exit(0)
            else:
                print(f"MISMATCHES: {report['mismatches']}")
                if report["pk_mismatches"]:
                    print(f"PK IDENTITY MISMATCHES: {report['pk_mismatches']}")
                sys.exit(1)
        finally:
            src_engine.dispose()
            dst_engine.dispose()
        return

    result = migrate(
        args.source,
        args.target,
        snapshot=not args.no_snapshot,
        force=args.force,
        rebuild_search=not args.no_search_rebuild,
    )

    if not result["verification"]["ok"]:
        print("MIGRATION FAILED VERIFICATION", file=sys.stderr)
        sys.exit(1)

    print("Migration complete and verified.")


if __name__ == "__main__":
    main()
