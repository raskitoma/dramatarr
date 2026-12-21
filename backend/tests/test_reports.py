"""Exercise report privacy, moderation and the complete report lifecycle."""

from collections.abc import AsyncGenerator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_optional
from app.main import create_app
from app.models import AuditLog
from app.models.reports import Report
from app.utils.time import utcnow

pytestmark = pytest.mark.anyio


async def test_reports_are_private_and_moderated(db, admin_user, viewer_user):
    app = create_app()
    current = None
    app.dependency_overrides[get_current_user_optional] = lambda: current
    payload = {
        "category": "error",
        "section": "/admin/queue",
        "message": "Shared context",
        "errors": [
            {
                "message": f"Source error {index}",
                "section": "/admin/queue",
                "timestamp": utcnow().isoformat().replace("+00:00", "Z"),
                "comment": f"Context {index}",
            }
            for index in range(2)
        ],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/reports", json=payload)).status_code == 401
        current = viewer_user
        assert (await client.get("/api/admin/reports")).status_code == 403
        assert (await client.post("/api/reports", json=payload)).status_code == 204

        current = admin_user
        response = await client.get("/api/admin/reports")
        assert response.status_code == 200
        report = response.json()[0]
        assert report["reporter"] == viewer_user.email
        assert report["errors"] == payload["errors"]
        path = f"/api/admin/reports/{report['id']}"
        response = await client.patch(path, json={"priority": "critical", "note": "Investigating"})
        assert response.status_code == 200
        assert response.json()["priority"] == "critical"
        response = await client.patch(path, json={"closed": True, "note": "Resolved"})
        assert response.json()["closed"] is True
        assert [note["message"] for note in response.json()["notes"]] == [
            "Investigating",
            "Resolved",
        ]
        block_path = f"/api/admin/reports/blocks/{viewer_user.id}"
        assert (await client.put(block_path)).status_code == 204
        assert (await client.get("/api/admin/reports/blocks")).json()[0]["id"] == viewer_user.id

        current = viewer_user
        assert (await client.post("/api/reports", json=payload)).status_code == 403
        assert (await client.delete(block_path)).status_code == 403
        current = admin_user
        assert (await client.delete(block_path)).status_code == 204
        current = viewer_user
        empty = {"category": "feature", "section": "/"}
        assert (await client.post("/api/reports", json=empty)).status_code == 422
        assert (
            await client.post("/api/reports", json={**empty, "message": "Add an option"})
        ).status_code == 204


# --- Deleting and clearing closed reports -----------------------------------------------


def _report(reporter: str, *, closed: bool, category: str = "feature") -> Report:
    state = "closed" if closed else "open"
    return Report(
        reporter=reporter,
        category=category,
        section="/admin/reports",
        message=f"{category} {state}",
        errors=[],
        closed=closed,
        notes=[],
    )


async def _ids(db: AsyncSession) -> set[str]:
    """Always a round trip: the identity map must not be allowed to answer these."""
    return set((await db.execute(select(Report.id))).scalars())


async def _audit(db: AsyncSession, action: str) -> list[AuditLog]:
    return list((await db.execute(select(AuditLog).where(AuditLog.action == action))).scalars())


@pytest.fixture
async def admin_client(db, admin_user) -> AsyncGenerator[AsyncClient]:
    app = create_app()
    app.dependency_overrides[get_current_user_optional] = lambda: admin_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_deleting_a_closed_report_removes_it_and_is_audited(db, admin_user, admin_client):
    closed, other = _report("a@x", closed=True), _report("b@x", closed=True)
    db.add_all([closed, other])
    await db.commit()
    closed_id, other_id = closed.id, other.id

    response = await admin_client.delete(f"/api/admin/reports/{closed_id}")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert await _ids(db) == {other_id}
    [row] = await _audit(db, "report.delete")
    assert row.user_id == admin_user.id
    assert row.entity_type == "report"
    assert row.entity_id == closed_id
    assert row.detail == {"category": "feature", "reporter": "a@x"}


async def test_an_open_report_cannot_be_deleted(db, admin_client):
    report = _report("a@x", closed=False)
    db.add(report)
    await db.commit()
    report_id = report.id

    response = await admin_client.delete(f"/api/admin/reports/{report_id}")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "REPORT_NOT_CLOSED"
    assert await _ids(db) == {report_id}
    assert await _audit(db, "report.delete") == []


async def test_deleting_a_missing_report_is_404(db, admin_client):
    response = await admin_client.delete("/api/admin/reports/does-not-exist")
    assert response.status_code == 404
    assert await _audit(db, "report.delete") == []


async def test_clearing_closed_reports_leaves_open_ones(db, admin_user, admin_client):
    keep = [_report("a@x", closed=False), _report("b@x", closed=False, category="error")]
    db.add_all([*keep, *(_report(f"{n}@x", closed=True) for n in range(3))])
    await db.commit()
    keep_ids = {report.id for report in keep}

    response = await admin_client.delete("/api/admin/reports/closed")

    assert response.status_code == 200
    assert response.json() == {"deleted": 3}
    assert await _ids(db) == keep_ids
    [row] = await _audit(db, "report.clear_closed")
    assert row.user_id == admin_user.id
    assert row.entity_type == "report"
    assert row.entity_id is None
    assert row.detail["deleted"] == 3

    again = await admin_client.delete("/api/admin/reports/closed")
    assert again.status_code == 200
    assert again.json() == {"deleted": 0}
    assert await _ids(db) == keep_ids


async def test_clearing_closed_reports_by_category(db, admin_client):
    closed_error = _report("a@x", closed=True, category="error")
    closed_feature = _report("b@x", closed=True, category="feature")
    open_error = _report("c@x", closed=False, category="error")
    db.add_all([closed_error, closed_feature, open_error])
    await db.commit()
    expected = {closed_feature.id, open_error.id}

    response = await admin_client.delete("/api/admin/reports/closed", params={"category": "error"})

    assert response.json() == {"deleted": 1}
    assert await _ids(db) == expected
    [row] = await _audit(db, "report.clear_closed")
    assert row.detail == {"deleted": 1, "category": "error"}
    bogus = await admin_client.delete("/api/admin/reports/closed", params={"category": "nope"})
    assert bogus.status_code == 422
    assert await _ids(db) == expected


async def test_summary_counts_open_and_closed(db, admin_client):
    empty = await admin_client.get("/api/admin/reports/summary")
    assert empty.status_code == 200
    assert empty.json() == {"total": 0, "open": 0, "closed": 0}

    db.add_all(
        [_report("a@x", closed=False), *(_report(f"{n}@x", closed=True) for n in range(2))]
    )
    await db.commit()

    response = await admin_client.get("/api/admin/reports/summary")
    assert response.json() == {"total": 3, "open": 1, "closed": 2}
    # The list endpoint keeps its original shape alongside the new static routes.
    listed = (await admin_client.get("/api/admin/reports")).json()
    assert isinstance(listed, list)
    assert len(listed) == 3


async def test_new_report_endpoints_are_admin_only(db, viewer_user):
    report = _report("a@x", closed=True)
    db.add(report)
    await db.commit()
    report_id = report.id
    app = create_app()
    app.dependency_overrides[get_current_user_optional] = lambda: viewer_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/admin/reports/summary")).status_code == 403
        assert (await client.delete("/api/admin/reports/closed")).status_code == 403
        assert (await client.delete(f"/api/admin/reports/{report_id}")).status_code == 403
    assert await _ids(db) == {report_id}
    assert await _audit(db, "report.clear_closed") == []
