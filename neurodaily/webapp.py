"""FastAPI web app for NeuroDaily.

Routes:
    GET  /            -> dashboard: run + view latest report inline
    GET  /run         -> one-range "run now" page (does not write config)
    POST /api/run     -> run now (background; ?force=1, ?hours=N overrides this run only)
    GET  /api/status  -> recent runs / health
    GET  /api/prompt  -> structured focus prompt JSON + text
    GET  /reports     -> list generated HTML reports
    GET  /reports/{file} -> serve a report
    GET  /history     -> list all past search runs (web page)
    GET  /history/{run_id} -> view a past run (saved report or summary page)
    GET  /api/history -> JSON list of past runs
"""
from __future__ import annotations

import logging
import json
import os
import re
import subprocess
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from html import escape, unescape
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread

from fastapi import FastAPI, BackgroundTasks, Query, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .config import Config, ConfigurationChanged, DEFAULT_CONFIG, DEFAULT_DIRS, revision_for
from .desktop_schedule import RETRY_DELAY, run_schedule, scheduled_time
from .desktop_page import render_workspace
from .digest import preview_search, run as run_digest, render_html_for
from .presets import research_presets
from .security import validate_label, within
from .settings_page import SETTINGS_HTML, DASHBOARD_SETTINGS_LINK
from .run_page import RUN_HTML
from .ui_translations import UI_LANGUAGES, localize_document
from .ui_theme import inject_ui_theme
from . import __version__, history as hist, task_runs


def _saved_report_date(path: Path, html: str = "") -> str:
    try:
        if not html:
            with path.open(encoding="utf-8", errors="replace") as handle:
                html = handle.read(65536)
        meta = re.search(r'<meta name="nd-report-date" content="(\d{4}-\d{2}-\d{2})"', html)
        if meta:
            return meta[1]
        filename = re.search(r"\d{4}-\d{2}-\d{2}", path.name)
        return filename[0] if filename else datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()
    except OSError:
        return ""


def _cfg_with_hours(cfg: Config, hours: int) -> Config:
    import copy
    import math
    c = copy.deepcopy(cfg)
    w = dict(c.windows or {})
    # A manual run override applies to every category: papers, trials,
    # funding, industry and news all use the entered window.
    for key in ("daily_paper_hours", "manual_paper_hours", "daily_trials_hours", "trials_hours",
                "funding_hours", "news_hours"):
        w[key] = hours
    w["other_lookback_days"] = max(1, math.ceil(hours / 24))
    c.windows = w
    return c


def _config_headers(config: Config) -> dict:
    return {"ETag": f'"{config.version()}"', "Cache-Control": "no-store",
            "X-Profile-Revision": revision_for(config)}


def _expected_config_version(request: Request) -> str | None:
    header = request.headers.get("if-match")
    if header is None:
        return None
    match = re.fullmatch(r'"([0-9a-f]{64})"', header.strip())
    if not match:
        raise ValueError("Invalid configuration version")
    return match[1]


def _config_conflict() -> JSONResponse:
    return JSONResponse({"ok": False, "code": "configuration_changed",
                         "error": "Configuration changed. Reload settings and review your edits."}, status_code=412)


def create_app(config_path: str | None = None, *, desktop: bool = False,
               open_report_browser: bool = True) -> FastAPI:
    from .optimization import Optimizer
    from .optimization_api import router as optimization_router, worker as optimization_worker
    from .report_feedback import router as feedback_router

    optimizer = Optimizer(config_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = Event()
        guard = task_runs.acquire()
        if guard is not None:
            with guard:
                task_runs.recover()
        if desktop:
            Thread(target=run_schedule, args=(stop, lambda: Config.load(config_path),
                                                _start_scheduled_search),
                   name="neurodaily-schedule", daemon=True).start()
        from .delivery import run_email_queue_loop
        email_worker = Thread(target=run_email_queue_loop, args=(stop, config_path),
                              name="neurodaily-email-queue", daemon=True)
        email_worker.start()
        Thread(target=optimization_worker, args=(optimizer, stop),
               name="neurodaily-search-optimization", daemon=True).start()
        try:
            yield
        finally:
            stop.set()
            await run_in_threadpool(email_worker.join, 1)

    app = FastAPI(title="NeuroDaily", version=__version__, lifespan=lifespan)
    app.include_router(optimization_router(optimizer))
    app.include_router(feedback_router(optimizer))
    assets = Path(__file__).resolve().parent / "static" / "optimization"
    app.mount("/static/optimization", StaticFiles(directory=assets, check_dir=False), name="optimization_assets")
    app.mount("/static/report", StaticFiles(directory=assets.parent / "report", check_dir=False), name="report_assets")
    app.state.last_run = None
    app.state.search_attempt = None

    @app.middleware("http")
    async def origin_guard(request: Request, call_next):
        # State-changing APIs are same-origin only. This blocks a malicious
        # web page from posting to localhost while the app is open.
        if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            site = request.headers.get("sec-fetch-site")
            if site and site not in {"same-origin", "none"}:
                return JSONResponse({"error": "cross-site request blocked"}, status_code=403)
            if origin:
                from urllib.parse import urlsplit as _urlsplit
                origin_host = _urlsplit(origin).hostname or ""
                allowed = {request.url.hostname or "", "127.0.0.1", "localhost", "tauri.localhost"}
                if origin_host not in allowed:
                    return JSONResponse({"error": "cross-site request blocked"}, status_code=403)
        return await call_next(request)

    search_lock = Lock()
    preferences = (Path(config_path).parent if config_path else Path(DEFAULT_DIRS["config"])) / "ui.json"

    def _language():
        try:
            value = json.loads(preferences.read_text(encoding="utf-8")).get("language")
            if value in UI_LANGUAGES:
                return value
        except (OSError, ValueError, AttributeError):
            pass
        return "zh"

    def _page(html: str):
        return HTMLResponse(localize_document(inject_ui_theme(html), _language()),
                            headers={"Cache-Control": "no-store"})

    def _report_response(html, *, localize=True, feedback=False, language=None):
        from .report_security import protect_report

        language = language or _language()
        html = localize_document(html, language) if localize else html
        html, headers = protect_report(html, language, feedback=feedback)
        return HTMLResponse(html, headers=headers)

    def _report(path, ui, *, settings_link=False, full=False):
        from .render import refresh_saved_research_map
        from .report_feedback import attach_controls
        from .report_pages import read_report

        path = Path(path)
        cfg = _cfg()
        report_language = cfg.output.get("report_language") or "zh"
        if full:
            html = path.read_text(encoding="utf-8", errors="replace")
            html, feedback = attach_controls(html, path, cfg.profile)
        else:
            saved = read_report(path)
            html, feedback = attach_controls(saved.html, path, cfg.profile,
                                             compact=lambda run_id: saved.initial(run_id, report_language))
        if ui:
            if 'name="nd-report-date"' not in html:
                date = _saved_report_date(path, html)
                html = html.replace("</head>", f'<meta name="nd-report-date" content="{date}"></head>', 1)
            html = re.sub(r'<details id="bibliometrics"\b[^>]*>[\s\S]*?</details>', "", html, count=1)
            html = refresh_saved_research_map(html, report_language)
        if settings_link:
            html = html.replace("</body>", DASHBOARD_SETTINGS_LINK + "</body>", 1)
        return _report_response(html, localize=ui or settings_link, feedback=feedback,
                                language=report_language)

    def _cfg() -> Config:
        try:
            return Config.load(config_path)
        except Exception:
            return DEFAULT_CONFIG()

    @app.get("/api/ui/preferences")
    def api_ui_preferences():
        return {"language": _language()}

    @app.post("/api/ui/preferences")
    def api_ui_preferences_save(payload: dict):
        language = payload.get("language")
        if language not in UI_LANGUAGES:
            return JSONResponse({"error": "Unsupported UI language"}, status_code=400)
        preferences.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=preferences.parent, delete=False) as f:
            temp_path = Path(f.name)
            try:
                json.dump({"language": language}, f)
                f.close()
                temp_path.replace(preferences)
            finally:
                temp_path.unlink(missing_ok=True)
        return {"language": language}

    @app.get("/desktop", response_class=HTMLResponse)
    def desktop_workspace():
        cfg = _cfg()
        latest = next(iter(hist.list_runs(limit=1, profile=cfg.profile)), None)
        after = latest["id"] if latest else 0
        if latest and (task_runs.report_progress(latest)["status"] == "running"
                       or (latest["status"] == "completed" and not latest["report_path"])):
            after -= 1
        report = _latest_report(cfg, include_demo=False)
        date = _saved_report_date(report) if report else ""
        return HTMLResponse(render_workspace(_language(), after, date), headers={"Cache-Control": "no-store"})

    @app.get("/api/ui/reports")
    def api_workspace_reports(after: int = 0):
        cfg = _cfg()
        return JSONResponse({"reports": task_runs.reports_since(after, profile=cfg.profile, output=Path(cfg.output_dir()))},
                            headers={"Cache-Control": "no-store"})

    @app.get("/", response_class=HTMLResponse)
    def dashboard(ui: bool = False, full: bool = False):
        cfg = _cfg()
        previous = _latest_report(cfg, include_demo=False)
        if previous is not None:
            return _report(previous, ui, settings_link=True, full=full)
        result = app.state.last_run
        if result is not None and result.config_profile != cfg.profile:
            result = None
        if result is None:
            if os.environ.get("NEURODAILY_DEMO"):
                from .demo import build_result
                result = build_result(cfg)
            else:
                if ui:
                    return _page("<!doctype html><html><head><meta charset='utf-8'>"
                                 f"<title>最新日报</title>{_css()}</head><body><main class='wrap'>"
                                 "<h1>最新日报</h1><p>尚无已保存的日报。</p>"
                                 "<p><a href='/run'>开始检索</a> · <a href='/settings'>设置</a></p>"
                                 "</main></body></html>")
                from .digest import DigestResult
                result = DigestResult(items=[], sections={"papers": [], "industry": [],
                                                         "trials_conferences": [], "policy": []},
                                      health=[], generated_at=datetime.now().isoformat(),
                                      config_profile=cfg.profile, config=cfg)
        html = render_html_for(result)
        return _report_response(html.replace("</body>", DASHBOARD_SETTINGS_LINK + "</body>", 1))

    @app.get("/run", response_class=HTMLResponse)
    def run_now_page():
        return _page(RUN_HTML)

    def _begin_search(cfg: Config, mode: str, scheduled_for: datetime | None = None,
                      *, force: bool = False, hours: int | None = None, resume_id: int | None = None,
                      profile_revision: str | None = None):
        with search_lock:
            current = app.state.search_attempt
            if current and current["status"] == "running":
                return None
            guard = task_runs.acquire()
            if guard is None:
                return None
            try:
                task_runs.recover()
                if scheduled_for is not None:
                    previous = hist.desktop_schedule_result(cfg.profile, scheduled_for)
                    if previous and (previous["status"] in {"completed", "cancelled"} or datetime.now() <
                                     datetime.fromisoformat(previous["finished_at"]) + RETRY_DELAY):
                        guard.close()
                        return None
                attempt = None
                if scheduled_for is not None or resume_id is not None:
                    attempt = task_runs.resume(cfg, mode, run_id=resume_id, due=scheduled_for)
                if attempt is None:
                    if resume_id is not None:
                        raise task_runs.ResumeConflict("此任务当前无法继续。")
                    attempt = task_runs.begin(cfg, mode, scheduled_for, force=force, hours=hours,
                                              profile_revision=profile_revision)
            except BaseException:
                guard.close()
                raise
            app.state.search_attempt = attempt
            return attempt, guard

    def _search_and_deliver(cfg: Config, attempt: dict, force: bool, mode: str):
        from .digest import index_saved_report, save_report, snapshot

        def check_cancelled():
            task_runs.check_cancelled(attempt["id"])

        def complete(name):
            return attempt["stages"].get(name, {}).get("status") in {"completed", "skipped", "partial", "failed"}

        def sources(changes):
            attempt["sources"].update(changes)
            task_runs.save(attempt)

        stage_lock = Lock()

        def stage(name, status, error="", *, checkpoint=None, set_phase=True):
            # AI summary/geography/topics now run in parallel. Serialize task
            # writes so one stage cannot overwrite another stage's status.
            with stage_lock:
                previous_phase = attempt["phase"]
                task_runs.stage(attempt, name, status, error)
                if not set_phase:
                    attempt["phase"] = previous_phase
                task_runs.save(attempt, result=checkpoint)
                if status == "running":
                    check_cancelled()

        result = task_runs.load_result(attempt["id"]) if complete("search") else None
        if result is None:
            stage("search", "running")
            as_of = datetime.fromisoformat(attempt.get("retrieval_anchor") or attempt["started_at"])
            result = run_digest(cfg, check_duplicate=True, record=False, force=force,
                                mode=mode, progress=sources, cached=task_runs.load_sources(attempt["id"]),
                                checkpoint=lambda *entry: task_runs.save_source(attempt["id"], *entry),
                                check_cancelled=check_cancelled, as_of=as_of)
            if result.skipped:
                stage("search", "skipped")
                task_runs.finish(attempt, "skipped", result.skipped_reason)
                return

            sources({row["source"]: {"status": row.get("status", "ok" if row["ok"] else "failed"),
                                     **{key: row[key] for key in ("count", "fetched", "ms") if key in row}}
                     for row in result.health})
            attempt["item_count"] = len(result.items)
            if not any(row["ok"] for row in result.health):
                error = "All enabled sources failed." if result.health else "No sources are enabled."
                stage("search", "failed", error)
                task_runs.save(attempt, result=result, snapshot=snapshot(result, mode))
                task_runs.finish(attempt, "failed", error)
                return
            result.config = cfg
            result.profile_revision = attempt.get("profile_revision")
            # Layer 4: a failed optional source degrades the search to partial
            # instead of blocking the report when another source succeeded.
            search_status = "partial" if any(not row["ok"] for row in result.health) else "completed"
            task_runs.stage(attempt, "search", search_status)
            task_runs.save(attempt, result=result, snapshot=snapshot(result, mode))
        else:
            result.config = cfg
            result.profile_revision = attempt.get("profile_revision")
        check_cancelled()
        stored_path = attempt.get("report_file")
        if stored_path:
            path = Path(stored_path)
        else:
            fmt = cfg.output.get("filename_format") or "neurodaily_%Y-%m-%d_%H%M%S.html"
            path = Path(cfg.output_dir(), datetime.now().strftime(fmt)).absolute()
            if not within(cfg.output_dir(), path):
                raise ValueError("report output must stay inside the configured output directory")
            if path.exists():
                path = path.with_name(f"{path.stem}-{attempt['id']}{path.suffix}")
            attempt["report_file"] = str(path)
        result.history_id = attempt["id"]
        result.task_name = attempt.get("name") or task_runs.task_name(
            cfg.profile, attempt.get("started_at", ""))
        base = getattr(app.state, "base_url", "") or "http://127.0.0.1:8031"
        result.report_base_url = base
        result.report_locale = cfg.output.get("report_language") or "zh"

        def publish_report(revision):
            stage("report", "running")
            result.report_revision = revision
            save_report(result, str(path))
            attempt.update(report_ready=True, report_file=str(path), report_revision=revision)
            task_runs.stage(attempt, "report", "completed")
            task_runs.save(attempt, result=result, snapshot=snapshot(result, mode))
            app.state.last_run = result

        revision = attempt.get("report_revision", 0)
        if not attempt["report_ready"]:
            publish_report(max(1, revision))
        else:
            result.report_revision = revision or 1
            app.state.last_run = result
        if (revision == 0 and open_report_browser and cfg.output.get("open_on_finish", True)
                and os.environ.get("NEURODAILY_NO_OPEN") != "1"):
            try:
                from webbrowser import open as open_browser
                open_browser(base.rstrip("/") + f"/history/{attempt['id']}/report")
            except Exception:
                logging.getLogger(__name__).debug("Could not open saved report", exc_info=True)

        if not complete("metrics"):
            stage("metrics", "running")
            try:
                from .journal_metrics import ensure_fresh, for_item
                if ensure_fresh([j.name for j in cfg.journals]):
                    for item in result.items:
                        metrics = for_item(item, cfg)
                        if metrics:
                            item.extra["metrics"] = metrics
                stage("metrics", "completed")
            except Exception:
                stage("metrics", "failed", "期刊指标更新失败。")

        # These three post-processing stages are independent. Run them in a
        # bounded pool; metrics stays before this block because it mutates item
        # metadata used by the report.
        enrichment = []

        def add_enrichment(name, operation):
            if not complete(name):
                enrichment.append((name, operation))

        def required_summary_languages():
            languages = ["zh"]
            report_language = cfg.output.get("report_language") or "zh"
            if report_language in {"en", "ru"}:
                languages.append(report_language)
            try:
                from . import mailer
                for recipient in mailer.recipients(mailer.load_cfg()):
                    language = str(recipient.get("language") or "zh")
                    if language in {"en", "ru"} and language not in languages:
                        languages.append(language)
            except Exception:
                pass
            return tuple(languages)

        def run_ai_summary():
            from .ai_summary import generate_all, load_cfg
            summaries = generate_all(result, load_cfg(), languages=required_summary_languages())
            if summaries:
                result.ai_summary_meta = {"model": load_cfg().get("model", ""),
                                          "languages": sorted(summaries)}
            stage("ai", "completed" if summaries else "skipped", set_phase=False)

        def run_geography():
            from .research_activity import enrich_geography
            if enrich_geography(result):
                partial = bool((result.geography or {}).get("deferred"))
                stage("geolocation", "partial" if partial else "completed", set_phase=False)
            else:
                stage("geolocation", "skipped", "未启用或缺少大模型 API。", set_phase=False)

        def run_topics():
            from .topic_map import enrich_topics
            if enrich_topics(result):
                stage("topics", "completed", set_phase=False)
            else:
                stage("topics", "skipped", "LDA/scikit-learn 未启用或语料不足。", set_phase=False)

        add_enrichment("ai", run_ai_summary)
        add_enrichment("geolocation", run_geography)
        add_enrichment("topics", run_topics)
        if enrichment:
            # Mark all selected stages running before submitting so the UI has
            # an accurate snapshot even when one stage is much slower.
            phase_name = "ai" if any(name == "ai" for name, _ in enrichment) else enrichment[0][0]
            for name, _ in enrichment:
                stage(name, "running", set_phase=name == phase_name)
            try:
                with ThreadPoolExecutor(max_workers=len(enrichment),
                                        thread_name_prefix="nd-enrich") as pool:
                    futures = {pool.submit(operation): name for name, operation in enrichment}
                    for future in as_completed(futures):
                        try:
                            future.result()
                        except task_runs.Cancelled:
                            for pending in futures:
                                pending.cancel()
                            raise
                        except Exception:
                            name = futures[future]
                            message = {
                                "ai": "AI 摘要生成失败，请检查设置中的 AI 连通性。",
                                "geolocation": "AI 地理定位未完成。",
                                "topics": "主题图生成失败。",
                            }[name]
                            logging.getLogger(__name__).exception("Enrichment stage %s failed", name)
                            stage(name, "failed", message, set_phase=False)
            except task_runs.Cancelled:
                raise

        if attempt.get("report_revision", 0) < 2:
            publish_report(2)
        if not complete("index"):
            stage("index", "running")
            index_saved_report(result)
            stage("index", "completed")

        if not complete("delivery"):
            resumed_delivery = "delivery" in attempt["stages"]
            stage("delivery", "running")
            try:
                from .delivery import deliver_report, list_receipts
                attempt["delivery"] = deliver_report(result, str(path), task_id=str(attempt["id"]),
                                                     resuming=resumed_delivery, check_cancelled=check_cancelled)
                receipt_states = {row["status"] for row in list_receipts(str(attempt["id"]))}
                failures = bool({"failed", "unknown"} & receipt_states)
                stage("delivery", "partial" if failures else "completed",
                      "部分投递尚未确认，请查看任务详情。" if failures else "")
            except task_runs.Cancelled:
                raise
            except Exception:
                logging.getLogger(__name__).exception("Could not deliver report")
                stage("delivery", "failed", "投递未完成，请查看任务详情。")
        task_runs.finish(attempt, "completed")

    def _execute_search(cfg: Config, attempt: dict, guard, force: bool = False, mode: str = "manual"):
        with guard:
            try:
                _search_and_deliver(cfg, attempt, force, mode)
            except task_runs.Cancelled as exc:
                task_runs.stage(attempt, attempt["phase"], "cancelled", str(exc))
                task_runs.finish(attempt, "cancelled", str(exc))
            except Exception:
                logging.getLogger(__name__).exception("Search or report generation failed")
                error = "报告处理失败，请查看运行日志。"
                task_runs.stage(attempt, attempt["phase"], "failed", error)
                task_runs.finish(attempt, "completed" if attempt["report_ready"] else "failed", error)

    def _start_scheduled_search(cfg: Config, due: datetime) -> bool:
        started = _begin_search(cfg, "daily", due, force=True)
        if started is None:
            previous = hist.desktop_schedule_result(cfg.profile, due)
            return bool(previous and previous["status"] in {"completed", "cancelled"})
        _execute_search(cfg, *started, force=True, mode="daily")
        return started[0]["status"] in {"completed", "cancelled"}

    @app.post("/api/run")
    def api_run(background_tasks: BackgroundTasks, force: bool = False,
                hours: int | None = None):
        cfg = _cfg()
        if hours is not None and not (1 <= hours <= 8760):
            return JSONResponse({"error": "hours must be 1..8760"}, status_code=400)
        selected_revision = revision_for(cfg, config_path)
        cfg = _cfg_with_hours(cfg, hours) if hours else cfg
        started = _begin_search(cfg, "manual", force=force, hours=hours, profile_revision=selected_revision)
        if started is None:
            return JSONResponse({"error": "A search is already running"}, status_code=409)

        attempt, guard = started
        background_tasks.add_task(_execute_search, cfg, attempt, guard, force)
        return JSONResponse({"status": "started", "profile": cfg.profile, "task_id": attempt["id"],
                             "force": force, "started_at": attempt["started_at"]})

    @app.post("/api/run/{run_id}/resume")
    def api_resume_run(run_id: int, background_tasks: BackgroundTasks):
        cfg = _cfg()
        row = hist.get_run(run_id)
        task = row and row["task"]
        if not task or task["profile"] != cfg.profile:
            return JSONResponse({"error": "找不到当前配置下的此项任务。"}, status_code=404)
        hours = task.get("hours")
        if hours is not None:
            cfg = _cfg_with_hours(cfg, hours)
        due = datetime.fromisoformat(task["scheduled_for"]) if task["scheduled_for"] else None
        try:
            started = _begin_search(cfg, task["mode"], due, resume_id=run_id)
        except task_runs.ResumeConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        if started is None:
            return JSONResponse({"error": "当前已有检索正在运行，或定时段已处理。"}, status_code=409)
        attempt, guard = started
        background_tasks.add_task(_execute_search, cfg, attempt, guard, attempt.get("force", False), attempt["mode"])
        return JSONResponse({"status": "started", "task_id": run_id})

    @app.post("/api/run/{run_id}/cancel")
    def api_cancel_run(run_id: int):
        if not task_runs.request_cancel(run_id):
            return JSONResponse({"error": "此任务当前无法停止。"}, status_code=409)
        return JSONResponse({"status": "cancelling", "task_id": run_id}, status_code=202)

    @app.get("/api/status")
    def api_status():
        cfg = _cfg()
        lr = app.state.last_run
        if lr is None or lr.config_profile != cfg.profile:
            task = task_runs.latest(profile=cfg.profile, ready=True)
            lr = task_runs.load_result(task["id"]) if task else None
        return {
            "profile": cfg.profile,
            "last_run": (lr.generated_at if lr else None),
            "item_count": (len(lr.items) if lr else 0),
            "sections": (lr.section_counts() if lr else {}),
            "health": (lr.health if lr else ["not run yet"]),
            "prompt": cfg.to_prompt(),
            "search": task_runs.latest(),
        }

    @app.get("/api/search/status")
    def api_search_status():
        return JSONResponse({"search": task_runs.latest()}, headers={"Cache-Control": "no-store"})

    @app.get("/api/prompt")
    def api_prompt():
        cfg = _cfg()
        return JSONResponse({"profile": cfg.profile, "prompt": cfg.to_prompt()})

    @app.get("/reports")
    def reports():
        cfg = _cfg()
        outdir = cfg.output_dir()
        files = []
        if os.path.isdir(outdir):
            for f in sorted(os.listdir(outdir), reverse=True):
                if f.endswith(".html"):
                    files.append(f)
        return JSONResponse({"reports": files, "dir": outdir})

    @app.get("/reports/{filename}")
    def report_file(filename: str, ui: bool = False):
        cfg = _cfg()
        # sanitize
        base = os.path.basename(filename)
        path = os.path.join(cfg.output_dir(), base)
        if Path(base).suffix.lower() not in {".html", ".htm"} or not os.path.isfile(path):
            return HTMLResponse("<h3>report not found</h3>", status_code=404)
        return _report(path, ui, settings_link=True, full=True)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page():
        return _page(SETTINGS_HTML)

    @app.get("/agent", response_class=HTMLResponse)
    def agent_page():
        from .optimization_ui import OPTIMIZATION_HEAD, OPTIMIZATION_WORKBENCH

        return _page(f"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NeuroDaily · Agent 工作台</title>
{_css()}{OPTIMIZATION_HEAD}</head><body>
<main class="wrap optimization-page">
<p><a href="/settings">返回设置</a></p>
{OPTIMIZATION_WORKBENCH}
</main></body></html>""")

    @app.get("/archive", response_class=HTMLResponse)
    def archive_page():
        from .archive_search import opensearch_configured
        from .render import _stdlib_loader

        language = _language()
        template = _stdlib_loader().get_template("archive.html.j2")
        return _page(template.render(language=language, hybrid=opensearch_configured()))

    @app.get("/api/archive/search")
    def api_archive_search(q: str = Query(min_length=1, max_length=250), kind: str | None = None,
                           limit: int = Query(30, ge=1, le=100), backend: str = "local"):
        from .archive_search import ArchiveSearchError, search_archive

        try:
            result = search_archive(q, profile=_cfg().profile, kind=kind, limit=limit, backend=backend)
        except ValueError as error:
            return JSONResponse({"message": str(error)}, status_code=400)
        except ArchiveSearchError as error:
            return JSONResponse({"message": str(error)}, status_code=503)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/archive/import")
    async def api_archive_import(request: Request):
        from .archive_search import ArchiveSearchError, index_report

        if await _service_draft(request) is None:
            return JSONResponse({"message": "Invalid archive request."}, status_code=400)

        def import_reports(profile):
            imported = 0
            for run_id in task_runs.archived_run_ids(profile):
                if result := task_runs.load_result(run_id):
                    index_report(result)
                    imported += 1
            return imported

        try:
            return {"reports": await run_in_threadpool(import_reports, _cfg().profile)}
        except ArchiveSearchError as error:
            return JSONResponse({"message": str(error)}, status_code=503)

    @app.get("/billing", response_class=HTMLResponse)
    def billing_page():
        from .render import _stdlib_loader

        language = _language()
        template = _stdlib_loader().get_template("billing.html.j2")
        return _page(template.render(language=language))

    @app.get("/api/billing")
    def api_billing_report(
        days: int = Query(30, ge=1, le=3650),
        limit: int = Query(50, ge=1, le=250),
        offset: int = Query(0, ge=0),
        purpose: str | None = None,
        optimization_run_id: str | None = None,
    ):
        from .api_billing import billing_report

        try:
            return JSONResponse(billing_report(days, limit, offset, purpose, optimization_run_id=optimization_run_id),
                                headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            return JSONResponse({"message": str(exc)}, status_code=400)

    @app.get("/api/billing/settings")
    def api_billing_settings():
        from .api_billing import load_settings

        return JSONResponse(load_settings(), headers={"Cache-Control": "no-store"})

    @app.post("/api/billing/settings")
    async def api_billing_settings_save(request: Request):
        from .api_billing import save_settings

        draft = await _service_draft(request)
        if draft is None:
            return JSONResponse({"message": "Invalid billing settings."}, status_code=400)
        try:
            return JSONResponse(await run_in_threadpool(save_settings, draft),
                                headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            return JSONResponse({"message": str(exc)}, status_code=400)

    @app.get("/api/config")
    def api_config_get():
        from .config import OPTIONAL_SOURCES

        config = _cfg()
        data = config.to_dict()
        # Expose the public 0 ("unlimited") setting, not the internal fetch ceiling.
        data["sources"] = {**config.sources, **{name: {**OPTIONAL_SOURCES.get(name, {}), **config.sources.get(name, {})} for name in OPTIONAL_SOURCES}}
        return JSONResponse(data, headers=_config_headers(config))

    @app.get("/api/config/presets")
    def api_config_presets():
        return research_presets()

    @app.get("/api/config/revisions")
    def api_config_revisions(limit: int = Query(50, ge=1, le=100), before: int | None = Query(None, ge=1)):
        from .config_revisions import list_revisions

        current, rows = list_revisions(config_path, limit=limit, before=before)
        return JSONResponse({"current_revision": revision_for(current), "revisions": rows},
                            headers=_config_headers(current))

    @app.get("/api/config/revisions/{revision_id}")
    def api_config_revision(revision_id: int):
        from .config_ops import _diff
        from .config_revisions import get_revision
        from .profile_exchange import export_profile

        try:
            metadata, document = get_revision(config_path, revision_id)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        current = _cfg()
        revised = Config.from_dict(document)
        diff = _diff(export_profile(current)["config"], export_profile(revised)["config"])
        return JSONResponse({**metadata, "diff": diff, "current_revision": revision_for(current)},
                            headers=_config_headers(current))

    @app.post("/api/config/revisions/{revision_id}/restore")
    def api_config_restore(revision_id: int, request: Request):
        from .config_revisions import get_revision
        from .profile_exchange import restore_research_config
        from .schema import validate

        try:
            version = _expected_config_version(request)
            if version is None:
                return JSONResponse({"error": "Preview this revision before restoring it."}, status_code=428)
            metadata, document = get_revision(config_path, revision_id)
            current = _cfg()
            restored = restore_research_config(current, document)
            errors = validate(restored)
            if errors:
                return JSONResponse({"error": errors[0], "errors": errors}, status_code=400)
            config = Config.from_dict(restored)
            config.save(config_path, expected_version=version, origin="restore",
                        provenance={"restored_revision": metadata["id"]})
        except ConfigurationChanged:
            return _config_conflict()
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (OSError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "revision": revision_for(config)}, headers=_config_headers(config))

    @app.get("/api/config/export")
    def api_config_export():
        from .profile_exchange import export_profile
        cfg = _cfg()
        name = re.sub(r"[^a-zA-Z0-9_-]+", "-", cfg.profile).strip("-") or "research"
        return JSONResponse(export_profile(cfg), headers={
            **_config_headers(cfg),
            "Content-Disposition": f'attachment; filename="neurodaily-{name}.json"',
        })

    @app.get("/api/app-settings/export")
    def api_app_settings_export(request: Request, include_secrets: bool = False):
        if include_secrets and os.environ.get("NEURODAILY_ALLOW_SECRET_EXPORT") != "1":
            return JSONResponse({"ok": False, "error": "secret export is disabled"}, status_code=403)
        from .app_settings import export_settings
        payload = export_settings(config_path, include_secrets=include_secrets)
        suffix = "-with-secrets" if include_secrets else ""
        return JSONResponse(payload, headers={
            "Content-Disposition": f'attachment; filename="neurodaily-app-settings{suffix}.json"',
            "Cache-Control": "no-store",
        })

    @app.post("/api/app-settings/import")
    async def api_app_settings_import(request: Request):
        from .app_settings import import_settings
        try:
            data = await request.json()
            result = import_settings(data, config_path, expected_version=_expected_config_version(request))
        except ConfigurationChanged:
            return _config_conflict()
        except (ValueError, TypeError, OSError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse(result)

    @app.post("/api/config/import")
    async def api_config_import(request: Request, apply: bool = False):
        from .profile_exchange import MAX_BYTES, import_profile
        payload = bytearray()
        async for block in request.stream():
            payload.extend(block)
            if len(payload) > MAX_BYTES:
                return JSONResponse({"error": "配置文件不能超过 256 KB"}, status_code=413)
        try:
            data = json.loads(payload)
        except (ValueError, UnicodeError):
            return JSONResponse({"error": "无法读取 JSON 配置文件"}, status_code=400)
        try:
            current = _cfg()
            current_version = current.version()
            expected_version = _expected_config_version(request)
            if expected_version is not None and current_version != expected_version:
                raise ConfigurationChanged
            config, summary = import_profile(data, current)
            if apply:
                config.save(config_path, expected_version=current_version, origin="import")
        except ConfigurationChanged:
            return _config_conflict()
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "applied": apply, "summary": summary},
                            headers=_config_headers(config if apply else current))

    @app.post("/api/search/preview")
    async def api_search_preview(request: Request):
        from .schema import validate
        try:
            data = await request.json()
        except ValueError:
            return JSONResponse({"error": "无效 JSON"}, status_code=400)
        errors = validate(data)
        if errors:
            return JSONResponse({"error": errors[0], "errors": errors}, status_code=400)
        return await run_in_threadpool(preview_search, Config.from_dict(data))

    @app.post("/api/config/lint")
    async def api_config_lint(request: Request):
        from .schema import validate
        from .search_lint import lint_config

        try:
            data = await request.json()
        except ValueError:
            return JSONResponse({"errors": ["无效 JSON"]}, status_code=400)
        errors = validate(data)
        if errors:
            return JSONResponse({"errors": errors}, status_code=400)
        return JSONResponse(await run_in_threadpool(lint_config, Config.from_dict(data)),
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/config")
    async def api_config_post(request: Request):
        try:
            data = await request.json()
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"invalid json: {e}"}, status_code=400)
        if not isinstance(data, dict) or not data.get("disciplines"):
            return JSONResponse({"ok": False, "error": "disciplines 不能为空",
                                 "errors": ["disciplines: 至少需要一个学科"]}, status_code=400)
        from .schema import validate as _validate_cfg
        errs = _validate_cfg(data)
        if errs:
            return JSONResponse({"ok": False, "error": "; ".join(errs[:4]),
                                 "errors": errs}, status_code=400)
        try:
            cfg = Config.from_dict(data)
            path = cfg.save(config_path, expected_version=_expected_config_version(request), origin="settings")
        except ConfigurationChanged:
            return _config_conflict()
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return JSONResponse({"ok": True, "path": path}, headers=_config_headers(cfg))

    @app.post("/api/config/reset")
    def api_config_reset(request: Request):
        try:
            defaults = DEFAULT_CONFIG()
            if desktop:
                defaults.scheduled["enabled"] = False
            path = defaults.save(config_path, expected_version=_expected_config_version(request), origin="reset")
        except ConfigurationChanged:
            return _config_conflict()
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return JSONResponse({"ok": True, "path": path}, headers=_config_headers(defaults))

    def _launchd_label() -> str:
        cfg = _cfg()
        sched = cfg.scheduled or {}
        raw = ((sched.get("launchd") or {}).get("label")) or "com.neurodaily.daily"
        try:
            return validate_label(str(raw))
        except ValueError:
            return "com.neurodaily.daily"

    @app.get("/api/push")
    def api_push_get():
        from .mailer import load_cfg as _mail_cfg, _password as _mail_pw
        from .webhooks import load_cfg as _hook_cfg, public_settings
        e, w = _mail_cfg(), _hook_cfg()
        keys = ("enabled", "to", "recipients", "language", "smtp_host", "smtp_port",
                "use_ssl", "username", "from", "from_name", "subject_template",
                "attach_report", "attach_max_mb", "summary_papers", "summary_chars", "public_url")
        return JSONResponse({
            "email": {k: e.get(k) for k in keys},
            "webhooks": public_settings(w),
            "password_set": bool(_mail_pw(e)),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/push")
    async def api_push_post(request: Request):
        from .app_settings import _write, EMAIL_KEYS
        from .mailer import CFG_PATH as EMAIL_PATH, load_cfg as _mail_cfg, validate_smtp_change
        from .webhooks import CFG_PATH as HOOK_PATH, load_cfg as _hook_cfg, normalize_updates, public_settings
        try:
            data = await request.json()
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"invalid json: {exc}"}, status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"ok": False, "error": "invalid push settings"}, status_code=400)
        email = data.get("email") or {}
        hooks = data.get("webhooks") or {}
        password = data.get("smtp_password", "")
        if not isinstance(email, dict) or not isinstance(hooks, dict) or not isinstance(password, str):
            return JSONResponse({"ok": False, "error": "invalid push settings"}, status_code=400)
        try:
            hooks = await run_in_threadpool(normalize_updates, hooks)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        password = password.strip()
        if isinstance(email.get("recipients"), list):
            cleaned = []
            for row in email["recipients"]:
                if not isinstance(row, dict):
                    continue
                address = str(row.get("address") or "").strip()
                if not address:
                    continue
                time = str(row.get("time") or "").strip()
                if time and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time):
                    return JSONResponse({"ok": False, "error": "推送时间必须为 HH:MM"}, status_code=400)
                language = str(row.get("language") or "zh")
                if language not in UI_LANGUAGES:
                    return JSONResponse({"ok": False, "error": "不支持的邮件语言"}, status_code=400)
                cleaned.append({"address": address, "time": time, "language": language})
            email["recipients"] = cleaned
            email["to"] = [row["address"] for row in cleaned]
        if email.get("to") is not None:
            if isinstance(email["to"], str):
                email["to"] = [x.strip() for x in email["to"].replace("\n", ",").split(",") if x.strip()]
            if not email["to"] and email.get("enabled", True):
                return JSONResponse({"ok": False, "error": "收件人不能为空"}, status_code=400)

        if email or password:
            cfg_e = _mail_cfg()
            updated = {**cfg_e, **{key: value for key, value in email.items() if key in EMAIL_KEYS and value is not None}}
            try:
                validate_smtp_change(cfg_e, updated, password)
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
            if password:
                updated["password"] = password
            _write(EMAIL_PATH, updated)
        cfg_w = _hook_cfg()
        if hooks:
            cfg_w.update(hooks)
            _write(HOOK_PATH, cfg_w)
        return JSONResponse({"ok": True, "webhooks": public_settings(cfg_w)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/push/password")
    async def api_push_password(request: Request):
        from .app_settings import _write
        from .mailer import CFG_PATH, load_cfg as _mail_cfg
        try:
            data = await request.json()
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        pw = data.get("password") if isinstance(data, dict) else None
        pw = pw.strip() if isinstance(pw, str) else ""
        if not pw:
            return JSONResponse({"ok": False, "error": "密码不能为空"}, status_code=400)
        try:
            _write(CFG_PATH, {**_mail_cfg(), "password": pw})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True})

    async def _service_draft(request: Request) -> dict | None:
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return None
        try:
            draft = await request.json()
        except (ValueError, UnicodeError):
            return None
        return draft if isinstance(draft, dict) else None

    @app.post("/api/push/test")
    async def api_push_test(request: Request):
        from .mailer import test_connection

        draft = await _service_draft(request)
        if draft is None:
            return JSONResponse({"ok": False, "message": "邮件设置格式无效。"}, status_code=400)
        return await run_in_threadpool(test_connection, draft)

    @app.get("/api/ai/settings")
    def api_ai_settings():
        from .ai_summary import public_settings

        return JSONResponse(public_settings(), headers={"Cache-Control": "no-store"})

    @app.post("/api/ai/settings")
    async def api_ai_settings_save(request: Request):
        from .ai_summary import save_settings

        draft = await _service_draft(request)
        if draft is None:
            return JSONResponse({"ok": False, "message": "AI 设置格式无效。"}, status_code=400)
        try:
            return {"ok": True, **save_settings(draft)}
        except ValueError as exc:
            return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
        except OSError:
            return JSONResponse({"ok": False, "message": "无法写入本机 AI 设置。"}, status_code=500)

    @app.post("/api/ai/test")
    async def api_ai_test(request: Request):
        from .ai_summary import test_connection

        draft = await _service_draft(request)
        if draft is None:
            return JSONResponse({"ok": False, "message": "AI 设置格式无效。"}, status_code=400)
        return await run_in_threadpool(test_connection, draft)

    def _latest_report(cfg: Config, *, include_demo: bool = True) -> Path | None:
        def header(path) -> str:
            try:
                with open(path, encoding="utf-8", errors="replace") as handle:
                    return handle.read(65536).split("</head>", 1)[0]
            except OSError:
                return ""

        output = Path(cfg.output_dir())
        task = task_runs.latest(profile=cfg.profile, ready=True)
        task_path = Path(task["report_file"]).absolute() if task else None
        indexed = {task_path: task["started_at"]} if task_path else {}
        for run in reversed(hist.list_runs(profile=cfg.profile)):
            name = run.get("report_path")
            saved_task = run.get("task") or {}
            if saved_task.get("report_ready") and saved_task.get("report_file"):
                indexed[Path(saved_task["report_file"]).absolute()] = run["started_at"]
            elif not saved_task and name and Path(name).name == name:
                indexed[(output / name).absolute()] = run["started_at"]

        def report_time(path):
            try:
                return datetime.fromisoformat(indexed[path]).timestamp()
            except (KeyError, TypeError, ValueError):
                return path.stat().st_mtime

        candidates = indexed.keys() | {path.absolute() for path in output.glob("*.html")}
        files = sorted((f for f in candidates if f.is_file()
                        and f.name not in {"last_email_attachment.html", "history.html"}),
                       key=report_time, reverse=True)
        demo = None
        for file in files:
            text = header(file)
            profile = re.search(r'<meta name="nd-report-profile" content="([^"]*)"', text)
            if profile is None:
                profile = re.search(r'<title>NeuroDaily — (.*?) \|', text)
            owner = unescape(profile[1]) if profile else ""
            if owner and owner not in {cfg.profile, cfg.profile + " (demo)"}:
                continue
            if not owner and file not in indexed:
                continue
            if not owner.endswith(" (demo)") and "(demo)" not in text:
                return file
            demo = demo or file
        return demo if include_demo else None

    @app.get("/report/latest")
    def report_latest(ui: bool = False, full: bool = False):
        path = _latest_report(_cfg())
        if path is not None:
            return _report(path, ui, settings_link=True, full=full)
        return JSONResponse({"error": "no report yet"}, status_code=404)

    @app.get("/api/launchd/status")
    def api_launchd_status():
        cfg = _cfg()
        sched = cfg.scheduled or {}
        paused = bool(sched.get("paused"))
        if desktop:
            schedule = scheduled_time(sched)
            current = datetime.now()
            due = datetime.combine(current.date(), schedule) if schedule is not None else None
            slot = hist.desktop_schedule_result(cfg.profile, due) if due is not None else None
            slot_done = slot and slot["status"] in {"completed", "cancelled"}
            next_run = due
            if slot_done:
                next_run += timedelta(days=1)
            elif slot:
                next_run = max(current, datetime.fromisoformat(slot["finished_at"]) + RETRY_DELAY)
                if next_run.date() != current.date():
                    next_run = due + timedelta(days=1)
            attempt = app.state.search_attempt or {}
            state = "off" if due is None else "scheduled"
            if due is not None and due <= current:
                if attempt.get("status") == "running" and attempt.get("scheduled_for") == due.isoformat():
                    state = "running"
                elif slot and not slot_done:
                    state = "retrying"
                elif not slot:
                    state = "waiting"
            return JSONResponse({"backend": "desktop", "loaded": due is not None,
                                 "paused": paused,
                                 "schedule": schedule.strftime("%H:%M") if schedule is not None else "",
                                 "state": "paused" if paused else state,
                                 "next_run": next_run.isoformat() if next_run else None,
                                 "last_run": hist.desktop_schedule_result(cfg.profile)})
        label = _launchd_label()
        dest = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
        loaded = False
        try:
            out = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=10).stdout
            loaded = label in out
        except Exception:
            pass
        return JSONResponse({
            "installed": os.path.exists(dest),
            "loaded": loaded,
            "paused": paused,
            "label": label,
            "state": "paused" if paused else ("scheduled" if loaded else "off"),
            "schedule": f"{int(sched.get('hour', 8)):02d}:{int(sched.get('minute', 0)):02d}",
        })

    @app.get("/api/service/diagnose")
    def api_service_diagnose():
        """Return a fresh, read-only snapshot for the settings diagnostics button."""
        cfg = _cfg()
        task = task_runs.latest()
        try:
            scheduler = json.loads(api_launchd_status().body)
        except Exception:
            scheduler = {"backend": "unknown", "state": "unknown"}
        try:
            from .mailer import _password as mail_password, load_cfg as load_mail_cfg, recipients as mail_recipients
            email_cfg = load_mail_cfg()
            email = {
                "enabled": email_cfg.get("enabled", True) is not False,
                "recipients": len(mail_recipients(email_cfg)),
                "smtp_configured": bool(mail_password(email_cfg)),
            }
        except Exception:
            email = {"enabled": False, "recipients": 0, "smtp_configured": False}
        return JSONResponse({
            "checked_at": datetime.now().isoformat(),
            "service": {"online": True, "pid": os.getpid(), "version": __version__,
                        "profile": cfg.profile},
            "scheduler": scheduler,
            "task": task,
            "sources": (task or {}).get("sources", {}),
            "stages": (task or {}).get("stages", {}),
            "email": email,
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/service/pause")
    def api_service_pause():
        try:
            cfg = _cfg()
            version = cfg.version()
            cfg.scheduled["paused"] = True
            cfg.save(config_path, expected_version=version)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "paused": True})

    @app.post("/api/service/resume")
    def api_service_resume():
        try:
            cfg = _cfg()
            version = cfg.version()
            cfg.scheduled["paused"] = False
            cfg.save(config_path, expected_version=version)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "paused": False})

    @app.post("/api/launchd/install")
    def api_launchd_install():
        if desktop:
            return JSONResponse({"ok": False, "error": "Save desktop schedule settings instead."},
                                status_code=400)
        try:
            from .cli import _plist_content
            cfg = _cfg()
            pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            label = _launchd_label()
            content = _plist_content(cfg, pkg_root)
            plist_path = os.path.join(pkg_root, "scripts", f"{label}.plist")
            if not within(os.path.join(pkg_root, "scripts"), plist_path):
                raise ValueError("invalid schedule label")
            os.makedirs(os.path.dirname(plist_path), exist_ok=True)
            with open(plist_path, "w", encoding="utf-8") as f:
                f.write(content)
            dest = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
            subprocess.run(["cp", plist_path, dest], check=False)
            subprocess.run(["launchctl", "unload", dest], check=False)
            subprocess.run(["launchctl", "load", "-w", dest], check=False)
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return JSONResponse({"ok": True})

    @app.post("/api/launchd/uninstall")
    def api_launchd_uninstall():
        if desktop:
            return JSONResponse({"ok": False, "error": "Disable the schedule in desktop settings."},
                                status_code=400)
        try:
            label = _launchd_label()
            dest = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
            subprocess.run(["launchctl", "unload", dest], check=False)
            if os.path.exists(dest):
                os.remove(dest)
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------- history
    @app.get("/history", response_class=HTMLResponse)
    def history_page():
        runs = hist.list_runs(limit=200)
        rows = []
        for r in runs:
            status_cls = "ok" if r["status"] == "completed" else ("bad" if r["status"] == "failed" else "warn")
            src_summary = ", ".join(f"{escape(k)}:{v}" for k, v in
                                    sorted(r.get("source_counts", {}).items()))
            detail = f"/history/{r['id']}"
            rows.append(
                f"<tr data-id='{r['id']}'><td><a href='{detail}'>#{r['id']}</a></td>"
                f"<td>{(r.get('finished_at') or r.get('started_at') or '')[:19].replace('T',' ')}</td>"
                f"<td><span class='{status_cls}'>{r.get('status')}</span></td>"
                f"<td>{r.get('item_count')}</td>"
                f"<td class='hist-src'>{src_summary}</td>"
                f"<td><a href='{detail}'>view</a> · "
                f"<a href='#' class='del' data-id='{r['id']}'>delete</a></td></tr>")
        body = "<div class='wrap'><h2>Search History</h2><p><a href='/archive'>历史条目检索</a></p>"
        snapshots = [r for r in runs if r["has_snapshot"]]
        if len(snapshots) >= 2:
            before, after = snapshots[1]["id"], snapshots[0]["id"]
            def options(selected):
                return "".join(f"<option value='{r['id']}'{' selected' if r['id'] == selected else ''}>"
                               f"#{r['id']} · {escape(r['profile'])}</option>" for r in snapshots)
            body += (
                "<form action='/history/compare' method='get'>"
                f"<label>基准 <select name='before'>{options(before)}</select></label> "
                f"<label>比较 <select name='after'>{options(after)}</select></label> "
                "<button type='submit'>比较检索</button></form>"
            )
        if rows:
            body += ("<p><button id='clearAll' class='btn-danger'>Clear all history</button></p>"
                     "<table class='hist'><thead><tr><th>#</th><th>Time</th><th>Status</th>"
                     "<th>Items</th><th>Sources</th><th></th></tr></thead><tbody>"
                     + "".join(rows) + "</tbody></table>")
        else:
            body += "<div class='empty'>No searches recorded yet. Run one first.</div>"
        body += "<p><a href='/'>← back to dashboard</a></p></div>"
        body += """<script>
          document.querySelectorAll('a.del').forEach(function (a) {
            a.addEventListener('click', function (e) {
              e.preventDefault();
              var id = a.getAttribute('data-id');
              if (!confirm('Delete history record #' + id + '?')) return;
              fetch('/api/history/' + id, { method: 'DELETE' })
                .then(function (r) { if (!r.ok) throw new Error(); })
                .then(function () { a.closest('tr').remove(); })
                .catch(function () { alert('delete failed'); });
            });
          });
          var ca = document.getElementById('clearAll');
          if (ca) ca.addEventListener('click', function () {
            if (!confirm('Delete ALL history records?')) return;
            fetch('/api/history/clear', { method: 'POST' })
              .then(function (r) { if (!r.ok) throw new Error(); })
              .then(function () { location.reload(); })
              .catch(function () { alert('clear history failed'); });
          });
        </script>"""
        return _page(f"<!DOCTYPE html><html><head><meta charset='utf-8'>" \
               f"<title>NeuroDaily — History</title>{_css()}</head><body>" \
               f"<header class='mini'><h1>NeuroDaily History</h1></header><main>{body}</main></body></html>")

    @app.get("/api/history/compare")
    @app.get("/history/compare", response_class=HTMLResponse)
    def history_compare(request: Request, before: int, after: int):
        older, newer = hist.get_run(before), hist.get_run(after)
        if not older or not newer:
            return JSONResponse({"error": "所选历史记录不存在"}, status_code=404)
        try:
            result = hist.compare_runs(older, newer)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if request.url.path.startswith("/api/"):
            return JSONResponse(result)
        def run_summary(run):
            snapshot = run["snapshot"]
            query = snapshot["search"].get("query") or "按学科及全局关键词"
            sets = snapshot["search"].get("sets", {})
            sources = "".join(
                f"<li>{escape(row['source'])} · {escape(row['status'])} · "
                f"{escape(str(row.get('coverage') or ''))}<br>"
                f"<code>{escape('; '.join(row.get('queries') or [row.get('query') or '']) or '—')}</code></li>"
                for row in snapshot["sources"]
            )
            return (f"<h3>#{run['id']} · {escape(run['profile'])}</h3><pre>{escape(query)}</pre>"
                    + "".join(f"<div>#{escape(key.lstrip('#'))} · {escape(value)}</div>"
                              for key, value in sets.items())
                    + f"<ul>{sources}</ul>")
        def records(label, items):
            entries = "".join(f"<li>{escape(item['title'])}</li>" for item in items)
            return f"<h3>{label} {len(items)}</h3><ol>{entries}</ol>"
        return _page("<!doctype html><html lang='zh'><head><meta charset='utf-8'><title>比较检索</title>"
                f"{_css()}</head><body><main class='wrap'><h2>比较检索</h2>"
                f"<p>两次均命中 {result['in_both']} 条。来源状态和时间窗口见各次记录。</p>"
                f"{run_summary(older)}{run_summary(newer)}"
                f"{records('此次新增', result['added'])}{records('此次未出现', result['removed'])}"
                "<a href='/history'>返回历史</a></main></body></html>")

    @app.get("/api/history/{run_id}")
    def api_history_detail(run_id: int, summary: bool = False):
        row = hist.get_run(run_id, include_snapshot=not summary)
        if row and summary:
            return JSONResponse(task_runs.report_progress(row, row["task"]), headers={"Cache-Control": "no-store"})
        if row and row["task"]:
            from .delivery_receipts import list_receipts
            row["receipts"] = list_receipts(str(run_id))
        return JSONResponse(row) if row else JSONResponse({"error": "记录不存在"}, status_code=404)

    @app.get("/history/{run_id}/report")
    def history_task_report(run_id: int, ui: bool = False, full: bool = False):
        row = hist.get_run(run_id, include_snapshot=False)
        task = row and row["task"]
        if task and task["report_ready"] and Path(task["report_file"]).is_file():
            return _report(task["report_file"], ui, settings_link=True, full=full)
        if row and not task and row.get("report_path"):
            path = Path(_cfg().output_dir(), os.path.basename(row["report_path"]))
            if path.is_file():
                return _report(path, ui, settings_link=True, full=full)
        response = _page("<h3>日报未生成或已清理。</h3>")
        response.status_code = 404
        return response

    @app.post("/api/history/{run_id}/delivery/{destination}/retry")
    def api_delivery_retry(run_id: int, destination: str):
        from .delivery import retry_delivery
        guard = task_runs.acquire()
        if guard is None:
            return JSONResponse({"error": "任务正在运行，请结束后再重试。"}, status_code=409)
        with guard:
            task_runs.recover()
            row = hist.get_run(run_id)
            task = row and row["task"]
            if not task or not task["report_ready"] or not Path(task["report_file"]).is_file():
                return JSONResponse({"error": "找不到此任务的已保存日报。"}, status_code=404)
            result = task_runs.load_result(run_id)
            if result is None:
                return JSONResponse({"error": "找不到此任务的检索结果。"}, status_code=404)
            try:
                return JSONResponse(retry_delivery(result, task["report_file"], str(run_id), destination))
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)

    @app.get("/history/{run_id}", response_class=HTMLResponse)
    def history_detail(run_id: int, ui: bool = False):
        r = hist.get_run(run_id)
        if not r:
            return HTMLResponse("<h3>run not found</h3>", status_code=404)
        if r["task"]:
            from .delivery_receipts import list_receipts
            from .task_page import render_task
            return _page(render_task(r["task"], list_receipts(str(run_id)), _css()))
        # if a report was saved, serve/read it
        report_rel = r.get("report_path", "")
        if report_rel:
            path = os.path.join(_cfg().output_dir(), report_rel)
            if os.path.exists(path):
                return _report(path, ui)
        # otherwise render a summary page for skipped/failed runs
        src_summary = ", ".join(f"{k}: {v}" for k, v in sorted(r.get("source_counts", {}).items()))
        body = (
            f"<div class='wrap'><h2>Run #{r['id']}</h2>"
            f"<p><b>Profile:</b> {r.get('profile')}</p>"
            f"<p><b>Status:</b> <span class='{r.get('status')}'>{r.get('status')}</span>"
            f"{(' — ' + str(r.get('skipped_reason',''))) if r.get('skipped_reason') else ''}</p>"
            f"<p><b>Started:</b> {r.get('started_at','')[:19].replace('T',' ')}</p>"
            f"<p><b>Finished:</b> {(r.get('finished_at') or r.get('started_at') or '')[:19].replace('T',' ')}</p>"
            f"<p><b>Items:</b> {r.get('item_count')}</p>"
            f"<p><b>Sources:</b> {src_summary or '—'}</p>"
            f"<p><a href='/history'>← back to history</a> · <a href='/'>dashboard</a></p>"
            f"</div>")
        return _page(f"<!DOCTYPE html><html><head><meta charset='utf-8'>" \
               f"<title>NeuroDaily — Run #{r['id']}</title>{_css()}</head><body>" \
               f"<header class='mini'><h1>Run #{r['id']}</h1></header><main>{body}</main></body></html>")

    @app.get("/api/history")
    def api_history():
        runs = hist.list_runs(limit=100)
        return JSONResponse({"count": len(runs), "runs": runs})

    @app.delete("/api/history/{run_id}")
    def api_history_delete(run_id: int):
        guard = task_runs.acquire()
        if guard is None:
            return JSONResponse({"error": "任务正在运行。"}, status_code=409)
        with guard:
            removed = hist.delete_run(run_id)
            _refresh_static_history()
        return JSONResponse({"deleted": removed, "run_id": run_id})

    @app.post("/api/history/clear")
    def api_history_clear():
        guard = task_runs.acquire()
        if guard is None:
            return JSONResponse({"error": "任务正在运行。"}, status_code=409)
        with guard:
            removed = hist.clear_history()
            _refresh_static_history()
        return JSONResponse({"deleted": removed})

    return app


def _refresh_static_history() -> None:
    """Rewrite output/history.html so file:// browsing reflects deletions."""
    try:
        from .digest import _write_static_history
        outdir = DEFAULT_CONFIG().output_dir()
        _write_static_history(outdir)
    except Exception:
        pass


def _css() -> str:
    return ("<style>"
            "body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#000;color:#e8e8e8;margin:0}"
            ".wrap{max-width:1080px;margin:0 auto;padding:24px}"
            "header.mini{padding:20px 24px;border-bottom:1px solid #222;background:#000}"
            "header.mini h1{margin:0;font-size:1.3rem;color:#38bdf8}"
            "a{color:#38bdf8;text-decoration:none}a:hover{text-decoration:underline}"
            "table.hist{width:100%;border-collapse:collapse;font-size:.85rem;margin-top:12px}"
            "table.hist th,table.hist td{text-align:left;padding:8px;border-bottom:1px solid #222}"
            "table.hist th{color:#8a8a8a} .hist-src{color:#8a8a8a;font-size:.75rem}"
            ".ok{color:#34d399}.bad{color:#fbbf24}.warn{color:#fbbf24}"
            ".empty{color:#8a8a8a;padding:12px;border:1px dashed #222;border-radius:12px}"
            ".del{color:#f87171}.btn-danger{background:#1c0a0a;color:#fecaca;border:1px solid #b91c1c;"
            "border-radius:8px;padding:6px 14px;font-size:.8rem;cursor:pointer}"
            ".btn-danger:hover{background:#2a0f0f}"
            "</style>")


# For `uvicorn neurodaily.webapp:app`
app = create_app()
