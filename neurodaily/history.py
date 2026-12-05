"""Search history store (SQLite) + query-fingerprint dedup.

Every digest run is recorded so the web UI can list and re-open past searches.
A query *fingerprint* (derived from disciplines + keywords + source config) lets
us detect "duplicate" searches: the same query configuration run recently is
skipped, so an identical search isn't re-run on every manual click.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import hashlib
from contextlib import closing, contextmanager
from datetime import datetime
from html import escape
from urllib.parse import quote
from uuid import uuid4

from .records import record_details, record_ids
from .search import QUERY_VERSION
from .workspace_state import runtime_output_dir

_LOCK = threading.Lock()
_RUN_COLUMNS = ("id, fingerprint, profile, started_at, finished_at, status, skipped_reason, "
                "item_count, source_counts, report_path, summary, task, report_revision, report_enriching, stage_seconds")


def db_path() -> str:
    return str(runtime_output_dir() / "search_history.db")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def optimization_revision(profile: str) -> tuple:
    """Fingerprint the displayed report list without loading history snapshots."""
    if not os.path.isfile(db_path()):
        return ()
    with closing(_connect()) as conn:
        try:
            rows = conn.execute("""SELECT id, item_count, status, finished_at FROM search_history
                WHERE profile=? AND snapshot IS NOT NULL ORDER BY id DESC LIMIT 20""", (profile,)).fetchall()
        except sqlite3.OperationalError as error:
            if "no such" in str(error):  # Pre-upgrade or uninitialized database.
                return ()
            raise
    return tuple(map(tuple, rows))


def desktop_schedule_result(profile: str, due: datetime | None = None) -> dict | None:
    """Read one slot, or the latest completed/failed slot for the profile."""
    init_db()
    with _LOCK, closing(_connect()) as conn, conn:
        if due is None:
            row = conn.execute("SELECT * FROM desktop_schedule_runs WHERE profile=? "
                               "ORDER BY finished_at DESC LIMIT 1", (profile,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM desktop_schedule_runs WHERE profile=? AND due=?",
                               (profile, due.isoformat())).fetchone()
            if row is None:
                # A launchd/CLI daily run does not write desktop_schedule_runs.
                # Treat a completed daily run on the same local date as the same
                # slot so starting the desktop workspace cannot send a second
                # copy after the scheduled run already finished.
                for candidate in conn.execute(
                    "SELECT id, finished_at, snapshot FROM search_history "
                    "WHERE profile=? AND task IS NULL AND status='completed' AND finished_at LIKE ? "
                    "AND report_path<>'' AND report_enriching=0 "
                    "ORDER BY finished_at DESC", (profile, due.date().isoformat() + '%')
                ):
                    try:
                        snapshot = json.loads(candidate["snapshot"] or '{}')
                    except (TypeError, ValueError):
                        continue
                    if snapshot.get("mode") == "daily":
                        row = {
                            "profile": profile, "due": due.isoformat(), "status": "completed",
                            "finished_at": candidate["finished_at"], "error": None,
                        }
                        break
    return dict(row) if row else None


def save_desktop_schedule_result(profile: str, due: datetime, status: str, error=None) -> None:
    init_db()
    with _LOCK, closing(_connect()) as conn, conn:
        conn.execute("INSERT INTO desktop_schedule_runs VALUES (?, ?, ?, ?, ?) "
                     "ON CONFLICT(profile, due) DO UPDATE SET status=excluded.status, "
                     "finished_at=excluded.finished_at, error=excluded.error",
                     (profile, due.isoformat(), status, datetime.now().isoformat(), error))


def init_db() -> None:
    os.makedirs(os.path.dirname(db_path()), exist_ok=True)
    with _LOCK, closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS search_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL,
                profile TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,           -- 'completed' | 'skipped' | 'failed'
                skipped_reason TEXT,            -- e.g. 'duplicate'
                item_count INTEGER DEFAULT 0,
                source_counts TEXT,             -- JSON dict source->count
                report_path TEXT,               -- relative to output dir
                summary TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS delivery_leases (
                profile TEXT NOT NULL,
                destination TEXT NOT NULL,
                token TEXT NOT NULL,
                expires_at REAL NOT NULL,
                PRIMARY KEY (profile, destination)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS desktop_schedule_runs (
                profile TEXT NOT NULL,
                due TEXT NOT NULL,
                status TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                error TEXT,
                PRIMARY KEY (profile, due)
            )
        """)
        columns = {column["name"] for column in conn.execute("PRAGMA table_info(search_history)")}
        for column in ("snapshot", "task", "checkpoint"):
            if column not in columns:
                conn.execute(f"ALTER TABLE search_history ADD COLUMN {column} TEXT")
        for column, definition in (("report_revision", "INTEGER NOT NULL DEFAULT 0"),
                                   ("report_enriching", "INTEGER NOT NULL DEFAULT 0"),
                                   ("stage_seconds", "TEXT")):
            if column not in columns:
                conn.execute(f"ALTER TABLE search_history ADD COLUMN {column} {definition}")
        conn.execute("CREATE INDEX IF NOT EXISTS history_task_status "
                     "ON search_history(status, id) WHERE task IS NOT NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS history_profile_id ON search_history(profile, id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS delivered_records (
                profile TEXT NOT NULL,
                destination TEXT NOT NULL,
                record_id TEXT NOT NULL,
                delivered_at TEXT NOT NULL,
                PRIMARY KEY (profile, destination, record_id)
            )
        """)


def compute_fingerprint(config, mode: str = "manual") -> str:
    """Fingerprint the profile and the inputs that determine search results."""
    query = {
        "profile": config.profile,
        "mode": mode,
        "disciplines": [d.to_dict() for d in config.disciplines],
        "global_keywords": config.global_keywords,
        "sources": config.sources,
        "windows": config.windows,
        "policy_feeds": config.policy_feeds,
        "journals": [(j.name, j.rss, j.aliases, j.issns) for j in config.journals],
        "query_version": QUERY_VERSION,
        "search": config.search,
    }
    raw = json.dumps(query, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def record_run(fingerprint: str, profile: str, status: str, started_at: str,
               finished_at: str, item_count: int = 0, source_counts: dict | None = None,
               report_path: str = "", skipped_reason: str = "", summary: str = "",
               snapshot: dict | None = None) -> int:
    init_db()
    with _LOCK, closing(_connect()) as conn, conn:
        cur = conn.execute(
            """INSERT INTO search_history
               (fingerprint, profile, started_at, finished_at, status, skipped_reason,
                item_count, source_counts, report_path, summary, snapshot)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (fingerprint, profile, started_at, finished_at, status, skipped_reason,
             item_count, json.dumps(source_counts or {}), report_path, summary,
             json.dumps(snapshot, ensure_ascii=False) if snapshot is not None else None),
        )
        return cur.lastrowid


def search_snapshot(config, mode, health, items, windows, *, search_window=None, profile_revision=None) -> dict:
    def record(item):
        trial = item.extra.get("trial_dates") or {}
        return {"ids": item.extra.get("record_ids") or record_ids(item), "details": record_details(item),
                "title": item.title, "url": item.url, "kind": item.kind, "source": item.source,
                "journal": item.extra.get("journal", ""), "tags": item.tags, "date": item.date,
                "seen_at": item.extra.get("source_discovered_at", ""),
                "matched_rules": item.extra.get("matched_rules", []),
                "missing_fields": item.extra.get("missing_fields", []),
                "source_names": sorted({item.source, *(row["source"] for row in item.extra.get("provenance", [])
                                                        if isinstance(row, dict) and row.get("source"))}),
                "trial_status": item.extra.get("status", "") if item.kind == "trial" else "",
                "trial_update": trial.get("last_update_posted", "") if item.kind == "trial" else "",
                "publication_types": item.extra.get("publication_types", []),
                "publication_updates": item.extra.get("publication_updates", [])}

    return {
        "query_version": QUERY_VERSION,
        "mode": mode,
        "profile_revision": profile_revision,
        "search": config.search,
        "disciplines": [item.to_dict() for item in config.active_disciplines()],
        "global_keywords": config.global_keywords,
        "windows": windows,
        "search_window": search_window or {},
        "seen_dedup": bool(config.output.get("seen_dedup")),
        "sources": health,
        "journals": [{"name": j.name, "aliases": j.aliases, "issns": j.issns}
                     for j in config.journals],
        "records": [record(item) for item in items],
    }


def previous_comparable(run: dict, current: dict) -> dict | None:
    """Find the nearest saved successful report with the same retrieval setup."""
    from .report_delta import comparable

    init_db()
    with _LOCK, closing(_connect()) as conn:
        rows = conn.execute("""
            SELECT id, started_at, snapshot FROM search_history WHERE profile=? AND fingerprint=?
              AND status='completed' AND coalesce(report_path, '') <> '' AND snapshot IS NOT NULL
              AND id < ? AND finished_at <= ? ORDER BY id DESC
        """, (run["profile"], run["fingerprint"], run["id"], run["started_at"]))
        for row in rows:
            try:
                previous = json.loads(row["snapshot"])
            except (TypeError, ValueError):
                continue
            if comparable(previous, current):
                return {**dict(row), "snapshot": previous}
    return None


def compare_runs(before: dict, after: dict) -> dict:
    old = before.get("snapshot")
    new = after.get("snapshot")
    if old is None or new is None:
        raise ValueError("所选历史记录缺少检索快照")
    old_items, new_items = old["records"], new["records"]
    old_ids = {key for item in old_items for key in item["ids"]}
    new_ids = {key for item in new_items for key in item["ids"]}
    added = [item for item in new_items if old_ids.isdisjoint(item["ids"])]
    removed = [item for item in old_items if new_ids.isdisjoint(item["ids"])]
    return {"before": before["id"], "after": after["id"], "added": added, "removed": removed,
            "in_both": len(new_items) - len(added), "before_rules": old["search"],
            "after_rules": new["search"], "before_sources": old["sources"],
            "after_sources": new["sources"]}


def delivered_ids(profile: str, destination: str) -> set[str]:
    init_db()
    with _LOCK, closing(_connect()) as conn:
        return {row[0] for row in conn.execute(
            "SELECT record_id FROM delivered_records WHERE profile=? AND destination=?",
            (profile, destination),
        )}


@contextmanager
def delivery_lease(profile: str, destination: str, seconds: int = 900):
    """Serialize delivery for a profile/destination across desktop and CLI processes."""
    init_db()
    token = uuid4().hex
    now = time.time()
    with _LOCK, closing(_connect()) as conn, conn:
        conn.execute("DELETE FROM delivery_leases WHERE profile=? AND destination=? AND expires_at<=?",
                     (profile, destination, now))
        acquired = conn.execute("INSERT OR IGNORE INTO delivery_leases VALUES (?, ?, ?, ?)",
                                (profile, destination, token, now + seconds)).rowcount == 1
    try:
        yield acquired
    finally:
        if acquired:
            with _LOCK, closing(_connect()) as conn, conn:
                conn.execute("DELETE FROM delivery_leases WHERE profile=? AND destination=? AND token=?",
                             (profile, destination, token))


def mark_delivered(profile: str, destination: str, ids, *,
                   connection: sqlite3.Connection | None = None) -> None:
    if connection is not None:
        now = datetime.now().isoformat()
        connection.executemany("INSERT OR IGNORE INTO delivered_records VALUES (?, ?, ?, ?)",
                               ((profile, destination, key, now) for key in ids))
        return
    init_db()
    with _LOCK, closing(_connect()) as conn, conn:
        mark_delivered(profile, destination, ids, connection=conn)


def is_duplicate(fingerprint: str, max_age_hours: int | None = None,
                 *, published: bool = False) -> dict | None:
    """Find a recent equivalent run, optionally requiring a published final report."""
    init_db()
    cutoff = (datetime.fromtimestamp(time.time() - max_age_hours * 3600).isoformat()
              if max_age_hours is not None else datetime.now().strftime("%Y-%m-%dT00:00:00"))
    eligible = ("status='completed' AND report_path<>'' AND report_enriching=0"
                if published else "status IN ('completed','skipped')")
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute(
            f"""SELECT {_RUN_COLUMNS}, snapshot FROM search_history
                WHERE fingerprint=? AND {eligible} AND started_at>=?
                ORDER BY id DESC LIMIT 1""",
            (fingerprint, cutoff),
        ).fetchone()
    if not row:
        return None
    result = dict(row)
    result.pop("checkpoint", None)
    return result


def list_runs(limit: int = 100, profile: str | None = None) -> list[dict]:
    init_db()
    with _LOCK, closing(_connect()) as conn:
        if profile:
            rows = conn.execute(
                f"SELECT {_RUN_COLUMNS}, snapshot IS NOT NULL AS has_snapshot FROM search_history WHERE profile=? ORDER BY id DESC LIMIT ?",
                (profile, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_RUN_COLUMNS}, snapshot IS NOT NULL AS has_snapshot FROM search_history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["task"] = json.loads(d["task"]) if d["task"] else None
        d["source_counts"] = json.loads(d.get("source_counts") or "{}")
        d["stage_seconds"] = json.loads(d.get("stage_seconds") or "{}")
        d["has_snapshot"] = bool(d["has_snapshot"])
        out.append(d)
    return out


def get_run(run_id: int, *, include_snapshot: bool = True) -> dict | None:
    init_db()
    snapshot = "snapshot" if include_snapshot else "snapshot IS NOT NULL AS has_snapshot"
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute(
            f"SELECT {_RUN_COLUMNS}, {snapshot} FROM search_history WHERE id=?", (run_id,)
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["task"] = json.loads(d["task"]) if d["task"] else None
    d["source_counts"] = json.loads(d.get("source_counts") or "{}")
    d["stage_seconds"] = json.loads(d.get("stage_seconds") or "{}")
    if include_snapshot:
        d["snapshot"] = json.loads(d["snapshot"]) if d.get("snapshot") else None
    else:
        d["has_snapshot"] = bool(d["has_snapshot"])
    return d


def set_report_path(run_id: int, report_path: str, *, revision: int = 0, enriching: bool = False) -> None:
    init_db()
    with _LOCK, closing(_connect()) as conn, conn:
        conn.execute("UPDATE search_history SET report_path=?, report_revision=?, report_enriching=? WHERE id=?",
                     (report_path, revision, enriching, run_id))


def save_stage_seconds(run_id: int, values: dict) -> None:
    with _LOCK, closing(_connect()) as conn, conn:
        conn.execute("UPDATE search_history SET stage_seconds=? WHERE id=?", (json.dumps(values), run_id))


def end_report_enrichment(run_id: int, *, failed: bool = False, error: str | None = None) -> None:
    with _LOCK, closing(_connect()) as conn, conn:
        if failed:
            conn.execute("UPDATE search_history SET report_enriching=0, status='failed', summary=? WHERE id=?",
                         (error or "Could not publish the final report.", run_id))
        else:
            conn.execute("UPDATE search_history SET report_enriching=0 WHERE id=?", (run_id,))


class PendingDeliveries(ValueError):
    """Removing this history would cancel email already in the queue."""


def _delete_finished_runs(run_id: int | None) -> int:
    from .delivery import _read_queue

    _read_queue()  # Initialize the queue tables and import pre-upgrade pending email.
    where = " AND id=?" if run_id is not None else ""
    params = (run_id,) if run_id is not None else ()
    with _LOCK, closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        pending = conn.execute(
            """SELECT 1 FROM email_delivery_queue q
               JOIN delivery_receipts r USING (task_id, destination)
               WHERE r.status IN ('pending','checking','sending')
               AND q.task_id IN (SELECT id FROM search_history WHERE status!='running'"""
            + where + ") LIMIT 1", params,
        ).fetchone()
        if pending:
            raise PendingDeliveries("选中的历史包含待发送邮件。投递结束后可删除。")
        return conn.execute("DELETE FROM search_history WHERE status!='running'" + where, params).rowcount


def delete_run(run_id: int) -> bool:
    """Delete one history record whose delivery is settled."""
    return _delete_finished_runs(run_id) > 0


def clear_history() -> int:
    """Delete finished history once its queued deliveries have settled."""
    return _delete_finished_runs(None)


def count_runs(profile: str | None = None) -> int:
    init_db()
    with _LOCK, closing(_connect()) as conn:
        if profile:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM search_history WHERE profile=?", (profile,)
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS n FROM search_history").fetchone()
    return int(row["n"]) if row else 0


def render_history_page(limit: int = 200) -> str:
    """Self-contained HTML history page (works when opened via file://).

    Each row links to the saved report HTML file relative to the output dir, so
    the page is fully browsable without the FastAPI server running.
    """
    runs = list_runs(limit=limit)
    rows = []
    for r in runs:
        status = r.get("status", "")
        cls = "ok" if status == "completed" else ("warn" if status == "skipped" else "bad")
        src_summary = escape(", ".join(f"{k}:{v}" for k, v in sorted(r.get("source_counts", {}).items())))
        fin = escape((r.get("finished_at") or "")[:19].replace("T", " "))
        report = r.get("report_path", "")
        link = f"<a href='./{quote(report, safe='')}'>view report</a>" if report else "—"
        reason = escape(r.get("skipped_reason") or "")
        note = f" <span class='note'>({reason})</span>" if reason else ""
        rows.append(
            f"<tr><td>#{r['id']}</td><td>{fin}</td>"
            f"<td><span class='{cls}'>{escape(status)}</span>{note}</td>"
            f"<td>{r.get('item_count')}</td>"
            f"<td class='src'>{src_summary}</td><td>{link}</td></tr>"
        )
    body = "<div class='wrap'><h2>Search History</h2>"
    if rows:
        body += ("<table><thead><tr><th>#</th><th>Time</th><th>Status</th>"
                 "<th>Items</th><th>Sources</th><th>Report</th></tr></thead>"
                 f"<tbody>{''.join(rows)}</tbody></table>")
    else:
        body += "<div class='empty'>No searches recorded yet.</div>"
    body += "</div>"
    return f"""<!DOCTYPE html><html><head><meta charset='utf-8'>
<title>NeuroDaily — History</title>
<style>
 body{{font-family:-apple-system,'Segoe UI',Roboto,sans-serif;background:#000;color:#e8e8e8;margin:0}}
 .wrap{{max-width:1080px;margin:0 auto;padding:24px}}
 h2{{color:#38bdf8;margin:0 0 12px}}
 a{{color:#38bdf8;text-decoration:none}} a:hover{{text-decoration:underline}}
 table{{width:100%;border-collapse:collapse;font-size:.85rem}}
 th,td{{text-align:left;padding:8px;border-bottom:1px solid #222}}
 th{{color:#8a8a8a}} .src{{color:#8a8a8a;font-size:.75rem}}
 .ok{{color:#34d399}} .warn{{color:#fbbf24}} .bad{{color:#f87171}}
 .note{{color:#8a8a8a;font-size:.75rem}}
 .empty{{color:#8a8a8a;padding:12px;border:1px dashed #222;border-radius:12px}}
</style></head><body>{body}</body></html>"""
