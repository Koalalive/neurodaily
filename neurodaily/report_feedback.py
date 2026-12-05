"""Bind report votes to saved search evidence and the active profile."""
from __future__ import annotations

from datetime import date
from hashlib import sha256
from pathlib import Path
import re

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.responses import HTMLResponse, JSONResponse

from . import history
from .records import record_ids
from .report_pages import PAGE_SIZE, SECTIONS, read_report

ASSET_URL = "/static/report/feedback.js?v=3"
_RUN_META = re.compile(r'<meta name="nd-report-run-id" content="([1-9][0-9]{0,17})">')
_KINDS = {"paper", "trial", "news", "policy", "funding", "drug", "device", "conference"}


def report_run_id(html: str) -> int | None:
    match = _RUN_META.search(html)
    return int(match[1]) if match else None


def record_key(record: dict) -> str:
    kind = record.get("kind", "")
    aliases = sorted(_aliases(record))
    if not aliases or kind not in _KINDS:
        return ""
    return sha256(("\0".join([kind, *aliases])).encode("utf-8")).hexdigest()


def item_key(item) -> str:
    return record_key({"kind": item.kind, "ids": item.extra.get("record_ids") or record_ids(item)})


def workbench_record(record: dict, run_id: int) -> dict:
    return {**record, "report_run_id": run_id, "report_record_key": record_key(record)}


def _aliases(record: dict) -> list[str]:
    return list(dict.fromkeys(alias for alias in (record.get("ids") or ())
                              if isinstance(alias, str) and 0 < len(alias) <= 500
                              and all(ord(char) >= 32 for char in alias)))[:12]


def _formal_report(run_id: int, profile: str) -> dict | None:
    if not 0 < run_id <= 2**63 - 1:
        return None
    row = history.get_run(run_id)
    if not row or row["profile"] != profile or not row.get("report_path"):
        return None
    snapshot = row.get("snapshot") or {}
    if snapshot.get("mode") not in {"manual", "daily"} or not isinstance(snapshot.get("records"), list):
        return None
    task = row.get("task")
    if (task and not task.get("report_ready")) or (not task and row["status"] != "completed"):
        return None
    return row


def attach_controls(html: str, path: Path, profile: str, *, compact=None) -> tuple[str, bool]:
    """Add local application code only when the file matches formal history."""
    run_id = report_run_id(html)
    if run_id is None or not (row := _formal_report(run_id, profile)):
        return html, False
    task_path = (row.get("task") or {}).get("report_file")
    if path.name != row["report_path"] or (task_path and Path(task_path).resolve() != path.resolve()):
        return html, False
    if compact is not None:
        html = compact(run_id)
    revision = row["report_revision"] or 1
    enriching = ' data-enriching="true"' if row["report_enriching"] and not row.get("task") else ""
    controls = (f'<div id="nd-report-feedback" data-run-id="{run_id}" data-revision="{revision}"{enriching} hidden></div>'
                f'<script src="{ASSET_URL}" defer></script>')
    if "</body>" not in html:
        return html, False
    return html.replace("</body>", controls + "</body>", 1), True


def agent_context(profile: str, run_id: int, *, source=None, record=None, include_entry=False) -> dict:
    """Resolve an Agent workbench link against the same profile's saved report."""
    row = _formal_report(run_id, profile)
    if row is None and source and not record and 0 < run_id <= 2**63 - 1:
        candidate = history.get_run(run_id) or {}
        if candidate.get("profile") == profile and (candidate.get("task") or {}).get("mode") in {"manual", "daily"}:
            row = candidate
    if row is None:
        raise LookupError("Report evidence not found")
    snapshot = row.get("snapshot") or {}
    sources = {item.get("source"): item for item in snapshot.get("sources") or []
               if isinstance(item, dict) and isinstance(item.get("source"), str)}
    if source and source not in sources:
        observed = ((row.get("task") or {}).get("sources") or {}).get(source)
        if isinstance(observed, dict):
            sources[source] = observed
    if source and source not in sources:
        raise LookupError("Source evidence not found")
    result = {"history_run_id": run_id}
    if record:
        selected = next((item for item in snapshot.get("records") or []
                         if isinstance(item, dict) and record_key(item) == record), None)
        if selected is None:
            raise LookupError("Record evidence not found")
        result.update(record=record, record_title=str(selected.get("title") or "")[:500],
                      kind=str(selected.get("kind") or ""), record_date=_record_date(selected))
        if include_entry:
            result["entry"] = workbench_record(selected, run_id)
        if not source:
            available = [selected.get("source"), *(selected.get("source_names") or [])]
            source = next((name for name in available if isinstance(name, str) and name in sources), None)
    if source:
        result.update(source=source, source_status=str(sources[source].get("status") or "")[:40])
    return result


class Vote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    relevant: StrictBool


def _record_date(record: dict) -> str | None:
    candidates = []
    for value in (record.get("date"), record.get("seen_at")):
        if isinstance(value, str):
            try:
                candidates.append(date.fromisoformat(value[:10]).isoformat())
            except ValueError:
                pass
    return max(candidates, default=None)


def router(optimizer):
    api = APIRouter(prefix="/api/history")

    def unavailable():
        return JSONResponse({"error": "Report evidence not found"}, status_code=404)

    def saved_report(run_id):
        _, config = optimizer.current()
        row = _formal_report(run_id, config.profile)
        if row is None:
            return None
        name = row["report_path"]
        if Path(name).name != name:
            return None
        task_path = (row.get("task") or {}).get("report_file")
        path = Path(task_path) if task_path else Path(config.output_dir(), name)
        if path.name != name:
            return None
        try:
            report = read_report(path)
        except OSError:
            return None
        return report if report_run_id(report.html) == run_id else None

    @api.get("/{run_id}/records")
    def report_record_page(run_id: int, section: str, offset: int = Query(0, ge=0, le=2**31-1)):
        from .report_security import protect_record_markup

        report = saved_report(run_id) if section in SECTIONS else None
        if report is None:
            return unavailable()
        cards = report.sections.get(section, [])
        page = cards[offset:offset + PAGE_SIZE]
        return JSONResponse({"html": protect_record_markup(report.render_cards(page)),
                             "next_offset": min(offset + len(page), len(cards)), "total": len(cards)},
                            headers={"Cache-Control": "no-store"})

    @api.get("/{run_id}/records/{key}")
    def report_record(run_id: int, key: str):
        from .report_security import protect_record_markup

        if re.fullmatch(r"[0-9a-f]{64}", key) and (report := saved_report(run_id)) and (card := report.records.get(key)):
            return HTMLResponse(protect_record_markup(report.render_cards([card])),
                                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                         "Content-Security-Policy": "default-src 'none'; base-uri 'none'; form-action 'none'"})
        return unavailable()

    @api.get("/{run_id}/agent-context")
    def fetch_agent_context(run_id: int, source: str | None = Query(None, min_length=1, max_length=160),
                            record: str | None = Query(None, pattern=r"^[0-9a-f]{64}$")):
        _, config = optimizer.current()
        try:
            context = agent_context(config.profile, run_id, source=source, record=record, include_entry=True)
        except LookupError:
            return unavailable()
        return JSONResponse(context, headers={"Cache-Control": "no-store"})

    @api.get("/{run_id}/feedback")
    def report_feedback(run_id: int):
        scope, config = optimizer.current()
        if not _formal_report(run_id, config.profile):
            return unavailable()
        return JSONResponse({"feedback": optimizer.store.report_feedback(scope, run_id)},
                            headers={"Cache-Control": "no-store"})

    @api.post("/{run_id}/feedback")
    def vote(run_id: int, payload: Vote, request: Request):
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            return JSONResponse({"error": "Cross-origin feedback is blocked"}, status_code=403)
        scope, config = optimizer.current()
        row = _formal_report(run_id, config.profile)
        if not row:
            return unavailable()
        record = next((item for item in row["snapshot"]["records"]
                       if record_key(item) == payload.record_key), None)
        if record is None:
            return unavailable()
        rules = [rule for rule in (record.get("matched_rules") or []) if isinstance(rule, str)]
        feedback_date = _record_date({"date": _record_date(record), "seen_at": row.get("started_at")})
        optimizer.store.record_feedback(scope, _aliases(record), payload.relevant, feedback_date,
                                        report_id=run_id, record_key=payload.record_key,
                                        title=str(record.get("title") or ""), source=str(record.get("source") or ""),
                                        journal=str(record.get("journal") or ""), rules=rules)
        return JSONResponse({"ok": True, "relevant": payload.relevant}, headers={"Cache-Control": "no-store"})

    return api
