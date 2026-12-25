import json
from types import SimpleNamespace

import pytest

from quant_core import db, tracker


class CappedHistoryClient:
    def __init__(self, rows, *, row_cap=247, fail_on_page=None):
        self.rows = rows
        self.row_cap = row_cap
        self.fail_on_page = fail_on_page
        self.cursors = []

    def table(self, name):
        assert name == "recommendation_history"
        return CappedHistoryQuery(self)


class CappedHistoryQuery:
    def __init__(self, client):
        self.client = client
        self.cursor = None
        self.page_size = None

    def select(self, columns):
        assert columns == "*"
        return self

    def order(self, column, *, desc):
        assert (column, desc) == ("id", True)
        return self

    def limit(self, size):
        self.page_size = size
        return self

    def lt(self, column, value):
        assert column == "id"
        self.cursor = value
        return self

    def execute(self):
        self.client.cursors.append(self.cursor)
        if len(self.client.cursors) == self.client.fail_on_page:
            raise ConnectionError("history read interrupted")
        rows = [r for r in self.client.rows if self.cursor is None or r["id"] < self.cursor]
        rows.sort(key=lambda r: r["id"], reverse=True)
        return SimpleNamespace(data=rows[:min(self.client.row_cap, self.page_size)])


def test_supabase_history_reads_every_page_with_server_cap(monkeypatch):
    rows = [
        {"id": i, "date": f"2026-11-{1 + i % 2:02}", "quant_score": 72}
        for i in range(1, 1_104)
    ]
    client = CappedHistoryClient(rows)
    monkeypatch.setattr(db, "get_supabase_client", lambda: client)

    history = db.db_load_history()

    assert [row["id"] for row in history] == [
        row["id"] for row in sorted(rows, key=lambda r: (r["date"], r["id"]), reverse=True)
    ]
    assert all(row["ai_score"] == 72 for row in history)
    assert client.cursors == [None, 857, 610, 363, 116, 1]


def test_supabase_history_returns_failure_instead_of_partial_records(monkeypatch):
    client = CappedHistoryClient(
        [{"id": 2, "date": "2026-11-02"}, {"id": 1, "date": "2026-11-01"}],
        row_cap=1,
        fail_on_page=2,
    )
    monkeypatch.setattr(db, "get_supabase_client", lambda: client)

    assert db.db_load_history() is None


@pytest.fixture
def history_file(tmp_path, monkeypatch):
    path = tmp_path / "history.json"
    monkeypatch.setattr(tracker, "HISTORY_FILE", path)
    return path


def test_history_merges_sources_without_reopening_completed_items(history_file, monkeypatch):
    local = [
        {"date": "2026-11-03", "ticker": "NEW", "strategy_version": "v1.0.0"},
        {"date": "2026-11-02", "ticker": "DONE_LOCAL", "is_completed": True},
        {"date": "2026-11-02", "ticker": "DONE_REMOTE", "is_completed": False},
        {"date": "2026-11-01", "ticker": "BOTH", "exit_kind": "TARGET", "is_completed": True},
    ]
    history_file.write_text(json.dumps(local), encoding="utf-8")
    cloud = [
        {"date": "2026-11-02", "ticker": "DONE_LOCAL", "is_completed": False},
        {"date": "2026-11-02", "ticker": "DONE_REMOTE", "is_completed": True},
        {"date": "2026-11-02", "ticker": "DONE_REMOTE", "strategy_version": "v1.0.0"},
        {"date": "2026-11-01", "ticker": "BOTH", "is_completed": True},
        {"date": "2026-11-01", "ticker": "REMOTE"},
    ]
    monkeypatch.setattr(tracker, "db_load_history", lambda: cloud)
    writes = []
    monkeypatch.setattr(tracker, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(tracker, "db_upsert_history_items", lambda *a, **kw: writes.append(a))

    history = tracker.load_history()
    items = {(item["ticker"], item["strategy_version"]): item for item in history}

    assert history[0]["ticker"] == "NEW"
    assert len(history) == len(items) == 6
    assert ("REMOTE", "legacy") in items
    assert items[("DONE_LOCAL", "legacy")]["is_completed"] is True
    assert items[("DONE_REMOTE", "legacy")]["is_completed"] is True
    assert items[("BOTH", "legacy")]["exit_kind"] == "TARGET"
    assert writes == []


@pytest.mark.parametrize("db_items", [None, []])
def test_empty_or_failed_cloud_read_uses_snapshot_without_writing(
    history_file, monkeypatch, db_items
):
    history_file.write_text('[{"date":"2026-11-01","ticker":"TEST"}]', encoding="utf-8")
    monkeypatch.setattr(tracker, "db_load_history", lambda: db_items)
    writes = []
    monkeypatch.setattr(tracker, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(tracker, "db_upsert_history_items", lambda *a, **kw: writes.append(a))

    assert tracker.load_history()[0]["ticker"] == "TEST"
    assert writes == []


def test_failed_local_write_keeps_previous_snapshot(history_file, monkeypatch):
    previous = '[{"date":"2026-11-01","ticker":"TEST"}]'
    history_file.write_text(previous, encoding="utf-8")
    monkeypatch.setattr(tracker, "is_supabase_enabled", lambda: False)

    def fail_partway(data, file, **kwargs):
        file.write("[")
        raise OSError("disk write interrupted")

    monkeypatch.setattr(tracker.json, "dump", fail_partway)
    with pytest.raises(OSError, match="disk write interrupted"):
        tracker.save_history([{"date": "2026-11-02", "ticker": "OTHER"}])

    assert history_file.read_text(encoding="utf-8") == previous
    assert list(history_file.parent.iterdir()) == [history_file]


def test_broken_history_is_never_treated_as_empty(history_file, monkeypatch):
    broken = '[{"date":"2026-11-01","ticker":"KEEP"},{"da'
    history_file.write_text(broken, encoding="utf-8")
    monkeypatch.setattr(tracker, "db_load_history", lambda: [])
    recommendation = {"ticker": "NEW", "name": "New", "current_price": 100.0, "market_date": "2026-11-30"}

    for read in (tracker.load_history, lambda: tracker.record_daily_recommendations([recommendation])):
        with pytest.raises(RuntimeError, match="깨져"):
            read()
    assert history_file.read_text(encoding="utf-8") == broken


def test_registration_inserts_only_new_rows_using_the_market_session(history_file, monkeypatch):
    monkeypatch.setattr(tracker, "db_load_history", lambda: [])
    monkeypatch.setattr(tracker, "is_supabase_enabled", lambda: True)
    writes = []

    def record_upsert(items, *, ignore_duplicates=False):
        writes.append((items, ignore_duplicates))
        return True

    monkeypatch.setattr(tracker, "db_upsert_history_items", record_upsert)
    history_file.write_text('[{"date":"2026-11-29","ticker":"PREV"}]', encoding="utf-8")
    recommendation = {
        "ticker": "NEW",
        "name": "New",
        "current_price": 100.0,
        "date": "2026-12-01",
        "market_date": "2026-11-30",
    }

    history = tracker.record_daily_recommendations([recommendation, recommendation])

    assert [item["ticker"] for item in history] == ["PREV", "NEW"]
    assert history[-1]["date"] == "2026-11-30"
    assert writes == [([history[-1]], True)]
    assert json.loads(history_file.read_text(encoding="utf-8")) == history
