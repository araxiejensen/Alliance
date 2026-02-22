from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app


def test_buffered_overlap_respects_buffer_minutes():
    a_start = datetime(2026, 2, 19, 10, 0)
    a_end = datetime(2026, 2, 19, 11, 0)
    b_start = datetime(2026, 2, 19, 11, 5)
    b_end = datetime(2026, 2, 19, 12, 0)

    assert app._buffered_overlap(a_start, a_end, b_start, b_end, 10)
    assert not app._buffered_overlap(a_start, a_end, b_start, b_end, 0)


def test_is_event_contained_in_blocks_boundary_and_mismatch():
    blocks = [{"start_time": "09:00", "end_time": "17:00"}]
    assert app._is_event_contained_in_blocks(9 * 60, 17 * 60, blocks)
    assert not app._is_event_contained_in_blocks(8 * 60 + 59, 17 * 60, blocks)


def test_is_clinician_scheduled_in_office_location_mismatch(monkeypatch):
    class FakeConn:
        def close(self):
            return None

    class FakeResult:
        def fetchall(self):
            return []

    monkeypatch.setattr(app, "db_conn", lambda: FakeConn())
    monkeypatch.setattr(app, "db_execute", lambda conn, q, p=(): FakeResult())

    covered, reason = app.is_clinician_scheduled_in_office(
        clinician_id="c1",
        location_id="loc-A",
        start_at_utc=datetime(2026, 2, 19, 16, 0),
        end_at_utc=datetime(2026, 2, 19, 17, 0),
    )
    assert not covered
    assert "no in-office block" in reason.lower()


def test_auto_assign_avoids_conflicts_for_overlapping_events(monkeypatch):
    monkeypatch.setattr(app, "_get_staff_settings", lambda: {"room_buffer_minutes": 10})
    monkeypatch.setattr(
        app,
        "_list_offices_for_location",
        lambda location_id: [{"id": "office-1", "name": "Office 1", "is_active": True}],
    )

    events = [
        {
            "id": "e1",
            "status": "scheduled",
            "event_type": "session",
            "session_format": "in_person",
            "location_id": "loc-1",
            "office_id": None,
            "start_at_utc": "2026-02-23T16:00:00",
            "end_at_utc": "2026-02-23T17:00:00",
        },
        {
            "id": "e2",
            "status": "scheduled",
            "event_type": "session",
            "session_format": "in_person",
            "location_id": "loc-1",
            "office_id": None,
            "start_at_utc": "2026-02-23T16:30:00",
            "end_at_utc": "2026-02-23T17:30:00",
        },
    ]
    monkeypatch.setattr(app, "_list_schedule_events", lambda start_at=None, end_at=None: events)
    monkeypatch.setattr(app, "_find_office_conflicts", lambda office_id, start_at, end_at, exclude_event_id=None: [])

    result = app._auto_assign_rooms(
        location_id="loc-1",
        range_start_utc=datetime(2026, 2, 23, 0, 0),
        range_end_utc=datetime(2026, 2, 24, 0, 0),
        dry_run=True,
    )

    assert result["stats"]["considered"] == 2
    assert result["stats"]["assignedCount"] == 1
    assert result["stats"]["unassignedCount"] == 1
    assert result["unassigned"][0]["reason"].lower().startswith("no rooms available")
