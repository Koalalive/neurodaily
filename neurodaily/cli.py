"""NeuroDaily CLI — standalone script mode + launchd scheduler + config editing.

Usage:
    neurodaily run [--output PATH]          # generate today's HTML report
    neurodaily serve [--port PORT]          # start the FastAPI web app
    neurodaily web [--port PORT] [--no-open] # run the localhost workspace
    neurodaily config show                  # print the structured prompt
    neurodaily config init [--force]        # write default config + prompt file
    neurodaily launchd install [--dry-run]  # register 08:00 launchd job
    neurodaily launchd uninstall
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .config import Config, DEFAULT_CONFIG, DEFAULT_DIRS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _ensure_imports():
    """Add the package root to sys.path so `python -m neurodaily` works."""
    if __package__ in (None, ""):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------
def _measure_stage(timings, name, operation, *args, **kwargs):
    started = time.monotonic()
    try:
        return operation(*args, **kwargs)
    finally:
        timings[name] = round(time.monotonic() - started, 3)


def _enrich_report(result, timings):
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from . import ai_summary, research_activity, topic_map

    def summarize(report):
        settings = ai_summary.load_cfg()
        summaries = ai_summary.generate_all(report, settings)
        if summaries:
            report.ai_summary_meta = {"model": settings.get("model", ""), "languages": sorted(summaries)}

    stages = {"ai": summarize, "geolocation": research_activity.enrich_geography, "topics": topic_map.enrich_topics}
    with ThreadPoolExecutor(max_workers=len(stages), thread_name_prefix="nd-enrich") as pool:
        futures = {pool.submit(_measure_stage, timings, stage, action, result): stage for stage, action in stages.items()}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                print(f"[neurodaily] ! {futures[future]} unavailable ({type(exc).__name__})", file=sys.stderr)


def cmd_run(args) -> int:
    if getattr(args, "demo", False):
        return _run_once(args, demo=True)
    from .task_runs import acquire

    guard = acquire()
    if guard is None:
        print("[neurodaily] a search is already running in this workspace", file=sys.stderr)
        return 1
    with guard:
        return _run_once(args, demo=False)


def _run_once(args, *, demo: bool) -> int:
    from datetime import datetime

    from . import history
    from .digest import index_saved_report, run, save_report
    from .config import Config as C
    cfg = C.load(args.config)
    timings = {}
    print(f"[neurodaily] loading config: profile={cfg.profile}")
    if getattr(args, "lang", None):
        cfg.scheduled.setdefault("on_this_day", {})["lang"] = args.lang
    if not demo and os.environ.get("NEURODAILY_NO_METRICS") != "1":
        try:
            from .journal_metrics import ensure_fresh
            _mr = _measure_stage(timings, "metrics", ensure_fresh, [j.name for j in cfg.journals])
            if _mr:
                print(f"[neurodaily] journal metrics refreshed: {_mr}")
        except Exception as e:
            print(f"[neurodaily] ! metrics skipped: {e}")
    if demo:
        from .demo import build_result
        print("[neurodaily] demo mode: offline sample data (no network)")
        result = build_result(cfg)
    else:
        _mode = getattr(args, "mode", "auto")
        if _mode == "auto":
            _mode = os.environ.get("NEURODAILY_MODE", "manual")
        result = _measure_stage(timings, "search", run, cfg, check_duplicate=True, record=True,
                                force=not args.dedupe, mode=_mode, published_duplicate=True)
        if result.skipped:
            print(f"[neurodaily] ⏭ skipped (duplicate) — no report overwritten. Reason: {result.skipped_reason}")
            print("    omit --dedupe to run the search again")
            return 0
        if failure := result.search_failure():
            if result.history_id:
                history.save_stage_seconds(result.history_id, timings)
            print(f"[neurodaily] {failure}", file=sys.stderr)
            for error in result.errors:
                print(f"    - {error}", file=sys.stderr)
            return 1

    result.report_locale = cfg.output.get("report_language") or "zh"
    fmt = cfg.output.get("filename_format") or "neurodaily_%Y-%m-%d.html"
    default_name = datetime.now().strftime(fmt)
    if demo:
        folder, name = os.path.split(default_name)
        default_name = os.path.join(folder, f"neurodaily_demo_{name.removeprefix('neurodaily_')}")
    outdir = cfg.output_dir()
    out_path = args.output or os.path.join(outdir, default_name)
    if demo:
        path = save_report(result, out_path)
    else:
        from .delivery import _read_queue

        if os.path.exists(out_path) and (not args.output or any(
            Path(entry["report_path"]).resolve() == Path(out_path).resolve() for entry in _read_queue()
        )):
            stem, suffix = os.path.splitext(out_path)
            out_path = f"{stem}-{result.history_id}{suffix}"
        published = False
        try:
            if _mode == "daily":
                _measure_stage(timings, "first_report", save_report, result, out_path, interim=True)
                if result.history_id:
                    history.save_stage_seconds(result.history_id, timings)
                print(f"[neurodaily] first report ready → {out_path}", flush=True)
                result.report_revision += 1
            _enrich_report(result, timings)
            path = _measure_stage(timings, "final_report", save_report, result, out_path, pending_delivery=True)
            published = True
        except OSError as error:
            print(f"[neurodaily] could not write the report: {error}", file=sys.stderr)
            return 1
        finally:
            if result.history_id:
                if not published:
                    history.end_report_enrichment(result.history_id, failed=True)
                history.save_stage_seconds(result.history_id, timings)
        _measure_stage(timings, "index", index_saved_report, result)
    print(f"[neurodaily] ✓ wrote {len(result.items)} items → {path}")
    for h in result.health:
        status = h.get("status", "ok" if h["ok"] else "failed")
        print(f"    {h['source']:<16} {status:<8} {h['count']:>3} items  {h['ms']}ms")
    if result.errors:
        print("[neurodaily] ! source errors:")
        for e in result.errors:
            print(f"    - {e}")
    if not demo:
        prepared_delivery = False
        try:
            from .delivery import deliver_report
            from .task_runs import save_cli_result

            if result.history_id:
                save_cli_result(result)
            task_id = str(result.history_id) if result.history_id else None
            outcomes = _measure_stage(timings, "delivery", deliver_report, result, path, task_id=task_id)
            prepared_delivery = True
            if outcomes:
                print(f"[neurodaily] delivery: {outcomes}")
        except Exception as e:
            print(f"[neurodaily] ! delivery failed: {e}", file=sys.stderr)
        finally:
            if result.history_id:
                history.end_report_enrichment(result.history_id, failed=not prepared_delivery,
                                              error="Could not prepare or send the report delivery.")
                history.save_stage_seconds(result.history_id, timings)
        if not prepared_delivery:
            return 1
        print("[neurodaily] stage seconds: " + json.dumps(timings, sort_keys=True))
        try:
            from .onthisday import should_notify, is_enabled, day_label
            from .notify import notify_on_this_day
            if is_enabled(cfg) and should_notify(cfg) and result.on_this_day:
                evs = result.on_this_day
                notify_on_this_day(evs, day_label(evs))
        except Exception:
            pass
    if cfg.output.get("open_on_finish", True) and args.no_open is False:
        try:
            subprocess.run(["open", path], check=False)
        except Exception:
            pass
    return 0


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------
def _serve_workspace(args, run_server) -> int:
    from .file_lock import file_lock
    from .workspace_service import ListenerUnavailable, reserve_listeners
    from .workspace_state import workspace_lock_path, workspace_state

    config_path = Path(args.config or Config.default_path()).expanduser().resolve()
    host = getattr(args, "host", "127.0.0.1")
    try:
        with reserve_listeners(host, args.port) as listeners:
            with file_lock(workspace_lock_path(config_path), blocking=False) as acquired:
                if not acquired:
                    print("[neurodaily] this configuration is already open in another workspace", file=sys.stderr)
                    return 1
                with workspace_state(config_path):
                    return run_server(args, config_path, listeners)
    except ListenerUnavailable as exc:
        print(f"[neurodaily] {exc}", file=sys.stderr)
        return 1


def cmd_serve(args) -> int:
    return _serve_workspace(args, _run_serve)


def cmd_campus(args) -> int:
    from .campus import serve_campus

    return serve_campus(args)


def _run_serve(args, config_path: Path, listeners) -> int:
    from urllib.parse import urlsplit

    import uvicorn
    from .web_security import LOCAL_HOSTS
    from .webapp import create_app

    host = getattr(args, "host", "127.0.0.1")
    password = os.environ.get("NEURODAILY_WEB_PASSWORD", "")
    if (host not in LOCAL_HOSTS or password) and (
        not 24 <= len(password) <= 128 or not all(33 <= ord(char) <= 126 for char in password)
    ):
        print("[neurodaily] set NEURODAILY_WEB_PASSWORD to 24–128 printable ASCII characters "
              "to protect this listener", file=sys.stderr)
        return 1
    public_origin = os.environ.get("NEURODAILY_WEB_ORIGIN", "").strip().lower() or None
    allowed_hosts = LOCAL_HOSTS | {host}
    if public_origin:
        try:
            origin = urlsplit(public_origin)
            _ = origin.port
            if (not password or origin.scheme != "https" or not origin.hostname
                    or origin.username is not None or origin.path or origin.query or origin.fragment):
                raise ValueError
        except ValueError:
            print("[neurodaily] NEURODAILY_WEB_ORIGIN must be an HTTPS origin with password protection",
                  file=sys.stderr)
            return 1
        allowed_hosts |= {origin.hostname}
    tls = {name: getattr(args, name, None) for name in ("ssl_certfile", "ssl_keyfile")}
    if bool(tls["ssl_certfile"]) != bool(tls["ssl_keyfile"]):
        print("[neurodaily] provide both --ssl-certfile and --ssl-keyfile", file=sys.stderr)
        return 1
    if (host not in LOCAL_HOSTS and not tls["ssl_certfile"] and not public_origin
            and os.environ.get("NEURODAILY_WEB_LOCAL_PROXY") != "1"):
        print("[neurodaily] use HTTPS or configure an HTTPS reverse proxy for a non-loopback listener",
              file=sys.stderr)
        return 1

    if getattr(args, "demo", False):
        os.environ["NEURODAILY_DEMO"] = "1"
    app = create_app(str(config_path), web_password=password, allowed_hosts=allowed_hosts, public_origin=public_origin)
    base_host = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    if ":" in base_host:
        base_host = f"[{base_host}]"
    port = listeners[0].getsockname()[1]
    scheme = "https" if tls["ssl_certfile"] else "http"
    app.state.base_url = public_origin or f"{scheme}://{base_host}:{port}"
    print(f"[neurodaily] web app → {app.state.base_url}", flush=True)
    if getattr(args, "open", False):
        import threading, webbrowser
        threading.Timer(2.0, lambda: webbrowser.open(f"{app.state.base_url}/settings")).start()
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info",
                                          proxy_headers=False, **tls))
    server.run(sockets=listeners)
    return 0 if server.started else 1


def _valid_web_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("port must be an integer from 1 to 65535") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be an integer from 1 to 65535")
    return port


def cmd_web(args) -> int:
    return _serve_workspace(args, _run_web)


def _run_web(args, config_path: Path, listeners) -> int:
    from hmac import compare_digest
    from threading import Thread
    import webbrowser

    from starlette.background import BackgroundTask
    from starlette.responses import JSONResponse
    import uvicorn

    from .web_security import LOCAL_HOSTS
    from .webapp import create_app
    from .workspace_service import SERVICE_HEADER, register_workspace

    host = "127.0.0.1"
    base_url = f"http://{host}:{args.port}"
    workspace_url = f"{base_url}/desktop"
    app = create_app(str(config_path), desktop=True, open_report_browser=False, allowed_hosts=LOCAL_HOSTS)

    @app.middleware("http")
    async def local_origin(request, call_next):
        credential = request.headers.get(SERVICE_HEADER)
        private_route = request.url.path in {"/api/service/identity", "/api/service/shutdown"}
        if (private_route or credential is not None) and not compare_digest(
            (credential or "").encode(), workspace.token.encode()
        ):
            return JSONResponse({"error": "This request does not match the running workspace."}, status_code=403)
        return await call_next(request)

    app.state.base_url = base_url

    @app.get("/api/service/identity")
    def service_identity():
        return JSONResponse({"pid": workspace.pid}, headers={"Cache-Control": "no-store"})

    @app.post("/api/service/shutdown")
    def service_shutdown():
        def stop():
            server.should_exit = True

        return JSONResponse({"ok": True}, background=BackgroundTask(stop))

    def open_workspace() -> None:
        try:
            if webbrowser.open(workspace_url):
                return
        except (OSError, webbrowser.Error):
            pass
        print(f"[neurodaily] Open {workspace_url} in your browser.", file=sys.stderr)

    class WorkspaceServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                print(f"[neurodaily] Workspace ready at {workspace_url}", flush=True)
                if not args.no_open:
                    Thread(target=open_workspace, name="neurodaily-browser", daemon=True).start()

    server_config = uvicorn.Config(app, host=host, port=args.port, log_level="info",
                                   access_log=False, proxy_headers=False)
    if not config_path.exists():
        cfg = DEFAULT_CONFIG()
        cfg.scheduled["enabled"] = False
        try:
            cfg.save(str(config_path))
        except OSError as exc:
            print(f"[neurodaily] Could not initialise {config_path}: {exc}", file=sys.stderr)
            return 1
    with register_workspace(args.port, config_path) as workspace:
        server = WorkspaceServer(server_config)
        server.run(sockets=listeners)
    return 0 if server.started else 1


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
def cmd_config(args) -> int:
    cfg = Config.load(args.config)
    if args.config_action == "show":
        print(cfg.to_prompt())
        return 0
    if args.config_action == "schema":
        import json as _json
        from .config_ops import schema_json
        js = _json.dumps(schema_json(), ensure_ascii=False, indent=2)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(js)
            print(f"[neurodaily] wrote JSON Schema → {args.out}")
        else:
            print(js)
        return 0
    if args.config_action == "describe":
        import json as _json
        from .config_ops import describe
        print(_json.dumps(describe(), ensure_ascii=False, indent=2))
        return 0
    if args.config_action == "apply":
        import json as _json
        from .config_ops import apply_patch
        path = args.config or Config.default_path()
        try:
            with open(args.patch, encoding="utf-8") as f:
                patch = _json.load(f)
        except Exception as e:
            print(f"[neurodaily] ✖ cannot read patch: {e}")
            return 1
        ok, errs, diff = apply_patch(path, patch, dry_run=args.dry_run)
        if diff:
            print(diff)
        if not ok:
            print(f"[neurodaily] ✖ patch rejected ({len(errs)} error(s)):")
            for e in errs:
                print("   -", e)
            return 1
        if args.dry_run:
            print("[neurodaily] ✔ dry-run OK (nothing written)")
        else:
            print(f"[neurodaily] ✔ applied → {path}")
        return 0
    if args.config_action == "validate":
        from .schema import validate_file
        target = args.config or Config.default_path()
        errs = validate_file(target)
        if errs:
            print(f"[neurodaily] ✖ config invalid ({len(errs)} error(s)): {target}")
            for e in errs:
                print("   -", e)
            return 1
        print(f"[neurodaily] ✔ config OK: {target}")
        return 0
    if args.config_action == "init":
        target = args.config or DEFAULT_CONFIG().default_path()
        if os.path.exists(target) and not args.force:
            print(f"[neurodaily] config exists at {target}, use --force to overwrite")
            return 1
        c = DEFAULT_CONFIG()
        path = c.save(target)
        print(f"[neurodaily] wrote default config → {path}")
        print("\n--- structured prompt ---\n")
        print(c.to_prompt())
        return 0
    return 0


# ---------------------------------------------------------------------------
# launchd
# ---------------------------------------------------------------------------
def _launchd_labels(cfg: Config) -> tuple[str, str]:
    from .security import validate_label

    label = validate_label(cfg.scheduled.get("launchd", {}).get("label", "com.neurodaily.daily"))
    return label, validate_label(f"{label}.mail")


def _plist_content(cfg: Config, script_path: str, config_path: str | None = None, *, queue: bool = False) -> str:
    import plistlib

    search_label, mail_label = _launchd_labels(cfg)
    cmd = [sys.executable, "-m", "neurodaily"]
    if config_path:
        cmd.extend(["--config", str(Path(config_path).expanduser().resolve())])
    cmd.extend(["mail", "--flush-queue"] if queue else ["run", "--mode", "daily", "--dedupe"])
    stem = "launchd_mail" if queue else "launchd"
    document = {
        "Label": mail_label if queue else search_label,
        "ProgramArguments": cmd,
        "WorkingDirectory": script_path,
        "StandardOutPath": os.path.join(cfg.output_dir(), f"{stem}_stdout.log"),
        "StandardErrorPath": os.path.join(cfg.output_dir(), f"{stem}_stderr.log"),
        "RunAtLoad": queue,
    }
    if home := os.environ.get("NEURODAILY_HOME"):
        document["EnvironmentVariables"] = {"NEURODAILY_HOME": str(Path(home).expanduser().resolve())}
    if queue:
        document["StartInterval"] = 60
    else:
        document["StartCalendarInterval"] = {"Hour": int(cfg.scheduled.get("hour", 8)),
                                             "Minute": int(cfg.scheduled.get("minute", 0))}
    return plistlib.dumps(document).decode("utf-8")


def _launchd_destination(label: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _install_launchd(cfg: Config, config_path: str | None) -> None:
    from tempfile import NamedTemporaryFile

    search_label, mail_label = _launchd_labels(cfg)
    os.makedirs(cfg.output_dir(), exist_ok=True)
    for label, queue in ((mail_label, True), (search_label, False)):
        dest = _launchd_destination(label)
        dest.parent.mkdir(parents=True, exist_ok=True)
        content = _plist_content(cfg, ROOT, config_path, queue=queue)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=dest.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        try:
            if dest.is_file():
                subprocess.run(["launchctl", "unload", str(dest)], check=False)
            temporary.replace(dest)
            subprocess.run(["launchctl", "load", "-w", str(dest)], check=True)
        finally:
            temporary.unlink(missing_ok=True)


def _uninstall_launchd(cfg: Config) -> None:
    for label in _launchd_labels(cfg):
        dest = _launchd_destination(label)
        if dest.is_file():
            subprocess.run(["launchctl", "unload", str(dest)], check=False)
            dest.unlink()


def cmd_launchd(args) -> int:
    cfg = Config.load(args.config)
    try:
        label, mail_label = _launchd_labels(cfg)
        action = args.launchd_action
        if args.dry_run:
            print(f"[neurodaily] DRY RUN. {action} — {label}, {mail_label}")
            if action != "uninstall":
                print(_plist_content(cfg, ROOT, args.config, queue=getattr(args, "queue", False)))
        elif action == "show":
            print(_plist_content(cfg, ROOT, args.config, queue=args.queue))
        elif action == "install":
            _install_launchd(cfg, args.config)
            print(f"[neurodaily] ✓ installed LaunchAgents {label} and {mail_label}")
        else:
            _uninstall_launchd(cfg)
            print(f"[neurodaily] ✓ removed LaunchAgents {label} and {mail_label}")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"[neurodaily] {exc}", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def cmd_deepen(args) -> int:
    from . import deepen
    if args.status:
        import json
        print(json.dumps(deepen.status(), ensure_ascii=False, indent=2))
        return 0
    if args.backend == "template":
        deepen.expand_template(limit=args.limit)
    else:
        deepen.expand_llm(limit=args.limit, model=args.model, base_url=args.base_url,
                          api_key=args.api_key, concurrency=args.concurrency)
    return 0


def cmd_mail(args) -> int:
    if args.flush_queue:
        from .delivery import run_email_queue

        if not Config.load(args.config).scheduled.get("paused"):
            outcomes = run_email_queue()
            print(f"[neurodaily] processed {len(outcomes)} queued email deliveries")
            return int("failed" in outcomes.values())
        return 0

    from . import mail_tui
    if args.tui or args.list_recipients or args.add or args.remove:
        argv = []
        if args.tui:
            argv.append("--tui")
        if args.list_recipients:
            argv.append("--list")
        if args.add:
            argv += ["--add", args.add]
        if args.remove:
            argv += ["--remove", args.remove]
        return mail_tui.main(argv)
    from .mailer import (load_last, render_email, report_attachment, save_last, saved_attachment,
                         send_test, send_with_retry)
    if getattr(args, "send_latest", False):
        last = load_last()
        if not last:
            print("[neurodaily] no cached email yet; run 'mail --send' first")
            return 1
        attachment = saved_attachment(last)
        send_with_retry(last["subject"], last["html"], last["text"],
                        attachments=[attachment] if attachment else None)
        print(f"[neurodaily] 📧 resent: {last['subject']}")
        return 0
    if args.test:
        send_test()
        print("[neurodaily] 📧 test email sent")
        return 0
    from .digest import run as run_digest
    cfg = Config.load(args.config)
    print("[neurodaily] running digest to build the email ...")
    result = run_digest(cfg, check_duplicate=False, record=False, force=True)
    subject, html, text = render_email(result)
    if args.preview:
        with open(args.preview, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"[neurodaily] preview written → {args.preview} ({len(html)} bytes)")
    if args.send:
        from .digest import save_report
        from datetime import datetime
        fmt = cfg.output.get("filename_format") or "neurodaily_%Y-%m-%d.html"
        report_path = os.path.join(cfg.output_dir(), datetime.now().strftime(fmt))
        save_report(result, report_path)
        attachment = report_attachment(result, report_path)
        send_with_retry(subject, html, text, attachments=[attachment])
        save_last(subject, html, text, attachment)
        print(f"[neurodaily] 📧 sent: {subject}")
    if not args.preview and not args.send and not args.test:
        print("[neurodaily] nothing to do: use --test, --preview PATH, or --send")
    return 0


def cmd_ai_summary(args) -> int:
    from datetime import datetime
    from . import ai_summary
    from .config import Config as C
    from .demo import build_result
    from .digest import run as run_digest, save_report
    cfg = C.load(args.config)
    result = build_result(cfg) if getattr(args, "demo", False) else run_digest(
        cfg, check_duplicate=False, record=False, force=True)
    txt = ai_summary.generate(result, force=getattr(args, "force", False),
                              api_key_override=args.api_key,
                              base_url=args.base_url, model=args.model)
    if not txt:
        print("[neurodaily] AI summary disabled or empty")
        return 1
    if getattr(args, "save", False):
        result.ai_summary = txt
        result.ai_summary_meta = {"model": args.model or ai_summary.load_cfg().get("model", "")}
        fmt = cfg.output.get("filename_format") or "neurodaily_%Y-%m-%d.html"
        out = os.path.join(cfg.output_dir(), datetime.now().strftime(fmt))
        save_report(result, out)
        print(f"[neurodaily] report with AI summary → {out}")
    print(txt)
    return 0


def cmd_metrics(args) -> int:
    import json as _json
    from . import journal_metrics as jm
    act = args.action
    if act == "refresh":
        print(_json.dumps(jm.refresh(args.journal or None, force=args.force),
                          ensure_ascii=False))
        return 0
    if act == "import":
        print(_json.dumps(jm.import_csv(args.path), ensure_ascii=False))
        return 0
    if act == "status":
        print(_json.dumps(jm.status(), ensure_ascii=False, indent=2))
        return 0
    if act == "show":
        from .config import Config as C
        cfg = C.load(args.config)
        for j in cfg.journals:
            print(f"{j.name}: {jm.lookup(j.name)}")
        return 0
    return 0


def cmd_export(args) -> int:
    from datetime import datetime
    from .config import Config as C
    from .demo import build_result
    from .digest import run as run_digest
    from .exporters import write_bibtex, write_json
    cfg = C.load(args.config)
    result = build_result(cfg) if getattr(args, "demo", False) else run_digest(
        cfg, check_duplicate=False, record=False, force=True)
    outdir = cfg.output_dir()
    os.makedirs(outdir, exist_ok=True)
    stem = os.path.join(outdir, "neurodaily_" + datetime.now().strftime("%Y-%m-%d_%H%M%S"))
    paths = []
    if args.format in ("json", "both"):
        paths.append(write_json(result, stem + ".json"))
    if args.format in ("bibtex", "both"):
        paths.append(write_bibtex(result, stem + ".bib"))
    for pth in paths:
        print(f"[neurodaily] wrote {pth}")
    return 0


def cmd_webhook(args) -> int:
    from .webhooks import send_all, send_test
    if args.test:
        print("[neurodaily] webhook:", send_test())
        return 0
    from .config import Config as C
    from .demo import build_result
    from .digest import run as run_digest
    cfg = C.load(args.config)
    result = build_result(cfg) if getattr(args, "demo", False) else run_digest(
        cfg, check_duplicate=False, record=False, force=True)
    print("[neurodaily] webhook:", send_all(result))
    return 0


def cmd_demo(args) -> int:
    args.demo = True
    args.dedupe = False
    args.output = None
    args.no_open = getattr(args, "no_open", False)
    return cmd_run(args)


def cmd_profile(args) -> int:
    import json as _json
    from .config_ops import list_profiles, new_profile, profile_path
    from .config import Config, DEFAULT_CONFIG
    from .profile_exchange import export_profile, import_profile
    act = args.profile_action
    if act == "list":
        names = list_profiles()
        print("\n".join(names) if names else "(no profiles yet)")
        return 0
    if act == "new":
        try:
            path = new_profile(args.name, args.from_path)
        except FileExistsError:
            print(f"[neurodaily] profile already exists: {args.name}", file=sys.stderr)
            return 1
        print(f"[neurodaily] created profile → {path}")
        return 0
    if act == "path":
        print(profile_path(args.name))
        return 0
    if act == "show":
        path = profile_path(args.name)
        try:
            with open(path, encoding="utf-8") as f:
                print(_json.dumps(_json.load(f), ensure_ascii=False, indent=2))
        except FileNotFoundError:
            print(f"[neurodaily] profile not found: {args.name}")
            return 1
        return 0
    def _read_doc(path):
        import os as _os
        if not _os.path.exists(path):
            raise FileNotFoundError(path)
        with open(path, encoding="utf-8") as f:
            return _json.load(f)

    def _load_cfg(path):
        doc = _read_doc(path)
        if isinstance(doc, dict) and doc.get("format"):
            cfg, _ = import_profile(doc, DEFAULT_CONFIG())
            return cfg
        return Config.load(path)

    if act == "export":
        import os as _os
        if args.name and _os.path.exists(args.name):
            src = args.name
        elif args.name:
            src = profile_path(args.name)
        else:
            src = Config.default_path()
        try:
            cfg = _load_cfg(src)
            if args.profile_id:
                cfg.profile = args.profile_id
            text = _json.dumps(export_profile(cfg), ensure_ascii=False, indent=2)
        except Exception as exc:
            print(f"[neurodaily] export failed: {exc}", file=sys.stderr)
            return 1
        if args.output:
            import os as _os2
            _os2.makedirs(_os2.path.dirname(args.output) or ".", exist_ok=True)
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(text + "\n")
            print(args.output)
        else:
            print(text)
        return 0

    if act == "import":
        import os as _os
        try:
            doc = _read_doc(args.path)
            name = args.name
            target = profile_path(name or (doc.get("config", {}) or {}).get("profile") or "profile")
            current = Config.load(target) if (_os.path.exists(target) and args.mode == "merge") else DEFAULT_CONFIG()
            cfg, summary = import_profile(doc, current)
            if name:
                cfg.profile = name
            target = profile_path(cfg.profile)
            summary = {**summary, "target": target, "mode": args.mode, "dry_run": args.dry_run}
            if not args.dry_run:
                cfg.save(target)
        except Exception as exc:
            print(f"[neurodaily] import failed: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(_json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(f"[neurodaily] imported {summary.get('profile', cfg.profile)} → {target}"
                  + (" (dry-run)" if args.dry_run else ""))
        return 0

    if act == "validate":
        try:
            doc = _read_doc(args.path)
            cfg, summary = import_profile(doc, DEFAULT_CONFIG())
            result = {"ok": True, "profile": cfg.profile, **summary}
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        if args.json:
            print(_json.dumps(result, ensure_ascii=False, indent=2))
        elif result["ok"]:
            print(f"[neurodaily] profile OK: {result['profile']}")
        else:
            print(f"[neurodaily] profile invalid: {result['error']}", file=sys.stderr)
        return 0 if result["ok"] else 1

    if act == "doctor":
        import os as _os
        path = args.name if _os.path.exists(args.name) else profile_path(args.name)
        try:
            cfg = _load_cfg(path)
        except Exception as exc:
            print(f"[neurodaily] doctor failed: {exc}", file=sys.stderr)
            return 1
        checks = []
        try:
            from .schema import validate
            errs = validate(cfg.to_dict())
            checks.append({"name": "schema", "ok": not errs, "detail": errs or "ok"})
        except Exception as exc:
            checks.append({"name": "schema", "ok": False, "detail": str(exc)})
        from .sources import BUILTIN
        bad = []
        for name, opts in (cfg.sources or {}).items():
            if not isinstance(opts, dict):
                bad.append(f"{name}: not an object")
                continue
            t = opts.get("type")
            if name not in BUILTIN and not t:
                bad.append(f"{name}: custom source requires type (rss/json_api)")
            if t in ("rss", "json_api", "json") and not opts.get("url"):
                bad.append(f"{name}: type={t} requires url")
        checks.append({"name": "sources", "ok": not bad, "detail": bad or "ok"})
        checks.append({"name": "journals", "ok": bool(cfg.journals),
                       "detail": f"{len(cfg.journals)} journals"})
        try:
            from .search import compile_search, compile_scoped_search
            compile_search(cfg.search, cfg.journals)
            compile_scoped_search(cfg.search)
            checks.append({"name": "search", "ok": True, "detail": "ok"})
        except Exception as exc:
            checks.append({"name": "search", "ok": False, "detail": str(exc)})
        result = {"ok": all(c["ok"] for c in checks), "profile": cfg.profile, "checks": checks}
        if args.json:
            print(_json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"[neurodaily] profile doctor: {cfg.profile} — {'OK' if result['ok'] else 'ISSUES'}")
            for c in checks:
                mark = "✓" if c["ok"] else "✗"
                detail = c["detail"]
                if isinstance(detail, list):
                    detail = "; ".join(detail) if detail else "ok"
                print(f"  {mark} {c['name']}: {detail}")
        return 0 if result["ok"] else 1
    return 0


def cmd_history(args) -> int:
    from . import history as hist
    runs = hist.list_runs(limit=args.limit)
    if not runs:
        print("[neurodaily] no searches recorded yet.")
        return 0
    print(f"[neurodaily] search history ({len(runs)} runs):")
    for r in runs:
        status = r["status"]
        items = r["item_count"]
        fin = (r.get("finished_at") or "")[:19].replace("T", " ")
        note = f" ({r['skipped_reason']})" if r.get("skipped_reason") else ""
        print(f"  #{r['id']:<3} {status:<10} {items:>3} items  {fin}  {note}")
    return 0


def cmd_search_quality(args) -> int:
    import json
    from pathlib import Path

    from .search_quality import evaluate_corpus, load_corpus

    def config(path):
        if path is None:
            return None
        if not Path(path).is_file():
            raise ValueError(f"config not found: {path}")
        return Config.load(path)

    try:
        result = evaluate_corpus(load_corpus(args.corpus), config(args.config),
                                 baseline=config(args.baseline), top=args.top)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"[neurodaily] {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_mcp(args) -> int:
    from .optimization_mcp import make_server

    try:
        server = make_server(args.config)
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        print("[neurodaily] Install NeuroDaily with its MCP extra (neurodaily[mcp]).", file=sys.stderr)
        return 2
    server.run(transport="stdio")
    return 0


def _service_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def _service_stop(port, workspace) -> bool:
    from .workspace_service import load_workspace, port_open, request

    response = request(port, workspace, "/api/service/shutdown", method="POST")
    if not response or response.get("ok") is not True:
        return False
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if load_workspace(port) != workspace:
            return True
        time.sleep(0.2)
    return not port_open(port)


def _service_start(port: int, config_path: str) -> int:
    from .workspace_service import active_workspace

    output = Path(DEFAULT_DIRS["output"])
    output.mkdir(parents=True, exist_ok=True)
    log_path = output / f"webapp-{port}.log"
    command = [sys.executable, "-m", "neurodaily", "web", "--port", str(port),
               "--no-open", "--config", config_path]
    with log_path.open("ab") as log:
        process = subprocess.Popen(command, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    ready = False
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                print(f"[neurodaily] service exited during startup; see {log_path}")
                return 1
            workspace = active_workspace(port)
            if workspace and workspace.pid == process.pid and workspace.config == config_path:
                ready = True
                print(f"[neurodaily] service started at {_service_url(port)} (pid {process.pid})")
                print(f"[neurodaily] log: {log_path}")
                return 0
            time.sleep(0.3)
        print(f"[neurodaily] service did not become ready; see {log_path}")
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        if not ready and process.poll() is None:
            try:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            except ProcessLookupError:
                process.wait()
            except (OSError, subprocess.TimeoutExpired) as exc:
                print(f"[neurodaily] could not stop startup process {process.pid}: {exc}", file=sys.stderr)


def cmd_service(args) -> int:
    from .workspace_service import active_workspace, port_open, request

    action = args.service_action
    port = args.port
    workspace = active_workspace(port)
    supplied = getattr(args, "config", None)
    selected = str(Path(supplied or Config.default_path()).expanduser().resolve())
    if workspace and (supplied or action == "start") and selected != workspace.config:
        print(f"[neurodaily] port {port} is running a different configuration", file=sys.stderr)
        return 1
    if not workspace and port_open(port):
        print(f"[neurodaily] port {port} is occupied by a service this CLI cannot manage", file=sys.stderr)
        return 1
    if action == "start":
        if workspace is None:
            return _service_start(port, selected)
        print(f"[neurodaily] service already running at {_service_url(port)}")
        return 0
    if action in {"stop", "restart"}:
        if workspace and not _service_stop(port, workspace):
            print("[neurodaily] the workspace did not confirm shutdown", file=sys.stderr)
            return 1
        if action == "restart":
            if not workspace and not supplied and port != 8031:
                print("[neurodaily] specify --config to restart an offline workspace on a custom port", file=sys.stderr)
                return 1
            return _service_start(port, workspace.config if workspace else selected)
        print("[neurodaily] service stopped")
        return 0
    if action in {"pause", "resume"}:
        if workspace:
            response = request(port, workspace, f"/api/service/{action}", method="POST")
            if not response or response.get("ok") is not True:
                print("[neurodaily] the workspace did not confirm the scheduler change", file=sys.stderr)
                return 1
        else:
            if not supplied and port != 8031:
                print("[neurodaily] specify --config for an offline workspace on a custom port", file=sys.stderr)
                return 1
            try:
                cfg = Config.load(selected)
                version = cfg.version()
                cfg.scheduled["paused"] = action == "pause"
                cfg.save(selected, expected_version=version)
            except (OSError, ValueError) as exc:
                print(f"[neurodaily] could not update the scheduler: {exc}", file=sys.stderr)
                return 1
        print(f"[neurodaily] scheduled search and email {'paused' if action == 'pause' else 'resumed'}")
        return 0
    if not workspace:
        print(f"[neurodaily] service: stopped ({_service_url(port)})")
        return 1
    diagnosis = request(port, workspace, "/api/service/diagnose")
    if diagnosis is None:
        print("[neurodaily] workspace diagnostics unavailable", file=sys.stderr)
        return 1
    print(f"[neurodaily] service: running ({_service_url(port)}, pid {workspace.pid})")
    scheduler = diagnosis.get("scheduler") or {}
    print(f"[neurodaily] scheduler: {scheduler.get('backend', '—')} / {scheduler.get('state', '—')} / "
          f"{scheduler.get('schedule') or '—'}")
    if scheduler.get("next_run"):
        print(f"[neurodaily] next run: {scheduler['next_run']}")
    search = (diagnosis.get("task") or {})
    print(f"[neurodaily] current task: #{search.get('id', '—')} / "
          f"{search.get('status', '—')} / {search.get('phase', '—')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="neurodaily",
                                description="Daily neuroscience/psychiatry digest → HTML.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--config", help="path to config.json (default: ~/neurodaily/config/config.json)")
    sub = p.add_subparsers(dest="cmd", required=True)

    run_p = sub.add_parser("run", help="generate today's HTML report")
    run_p.add_argument("--output", help="output HTML path")
    run_p.add_argument("--no-open", action="store_true", help="do not auto-open the report")
    run_p.add_argument("--dedupe", action="store_true",
                       help="skip if an identical query already ran today (dedup)")
    run_p.add_argument("--demo", action="store_true", help="offline demo data (no network)")
    run_p.add_argument("--mode", choices=["auto", "daily", "manual"], default="auto",
                       help="time window: daily / manual (default: auto)")
    run_p.add_argument("--lang", choices=["zh", "en", "ru"], default=None,
                       help="on-this-day language (default: from config)")
    run_p.set_defaults(func=cmd_run)

    serve_p = sub.add_parser("serve", help="start the web app")
    serve_p.add_argument("--port", type=int, default=8031)
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--ssl-certfile", help="PEM certificate for HTTPS")
    serve_p.add_argument("--ssl-keyfile", help="PEM private key for HTTPS")
    serve_p.add_argument("--demo", action="store_true", help="dashboard uses offline demo data")
    serve_p.add_argument("--open", action="store_true", help="open the settings page in a browser")
    serve_p.add_argument("--config", default=argparse.SUPPRESS,
                         help="config path for this instance (can be used after the subcommand)")
    serve_p.set_defaults(func=cmd_serve)

    web_p = sub.add_parser("web", help="run the scheduled workspace on localhost")
    web_p.add_argument("--port", type=_valid_web_port, default=8031, help="local port (default: 8031)")
    web_p.add_argument("--no-open", action="store_true", help="do not open the workspace in a browser")
    web_p.add_argument("--config", default=argparse.SUPPRESS,
                       help="config path for this instance (can be used after the subcommand)")
    web_p.set_defaults(func=cmd_web)

    campus_p = sub.add_parser("campus", help="serve personal jAccount dashboards behind an HTTPS proxy")
    campus_p.add_argument("--port", type=_valid_web_port, default=8041)
    campus_p.add_argument("--data-dir", default="~/neurodaily-campus")
    campus_p.set_defaults(func=cmd_campus)

    cfg_p = sub.add_parser("config", help="view or init config")
    cfg_sub = cfg_p.add_subparsers(dest="config_action", required=True)
    cfg_sub.add_parser("show", help="print structured prompt")
    cfg_sub.add_parser("init", help="write default config file")
    cfg_sub.add_parser("validate", help="validate config.json against the schema")
    cfg_sub.add_parser("schema", help="print the JSON Schema").add_argument("--out")
    cfg_sub.add_parser("describe", help="print an agent-readable capability map")
    apply_p = cfg_sub.add_parser("apply", help="merge a JSON patch into the config")
    apply_p.add_argument("patch")
    apply_p.add_argument("--dry-run", action="store_true")
    cfg_p.add_argument("--force", action="store_true")
    cfg_p.set_defaults(func=cmd_config)

    ld_p = sub.add_parser("launchd", help="scheduler install/uninstall")
    ld_sub = ld_p.add_subparsers(dest="launchd_action", required=True)
    ld_sub.add_parser("install")
    ld_sub.add_parser("uninstall")
    ld_sub.add_parser("show").add_argument("--queue", action="store_true", help="show the email queue LaunchAgent")
    ld_p.add_argument("--dry-run", action="store_true")
    ld_p.set_defaults(func=cmd_launchd)

    deepen_p = sub.add_parser("deepen", help="bulk-generate long-form on-this-day bodies")
    deepen_p.add_argument("--status", action="store_true")
    deepen_p.add_argument("--backend", choices=["llm", "template"], default="llm")
    deepen_p.add_argument("--limit", type=int, default=None)
    deepen_p.add_argument("--model", default=None)
    deepen_p.add_argument("--base-url", default=None)
    deepen_p.add_argument("--api-key", default=None)
    deepen_p.add_argument("--concurrency", type=int, default=4)
    deepen_p.set_defaults(func=cmd_deepen)

    met_p = sub.add_parser("metrics", help="journal metrics (OpenAlex auto + official import)")
    met_sub = met_p.add_subparsers(dest="action", required=True)
    met_r = met_sub.add_parser("refresh")
    met_r.add_argument("--force", action="store_true")
    met_r.add_argument("--journal", action="append")
    met_i = met_sub.add_parser("import")
    met_i.add_argument("path")
    met_sub.add_parser("status")
    met_sub.add_parser("show")
    met_p.set_defaults(func=cmd_metrics)

    ai_p = sub.add_parser("ai-summary", help="generate the AI daily overview")
    ai_p.add_argument("--demo", action="store_true")
    ai_p.add_argument("--force", action="store_true")
    ai_p.add_argument("--save", action="store_true", help="also write a report embedding it")
    ai_p.add_argument("--api-key", default=None)
    ai_p.add_argument("--base-url", default=None)
    ai_p.add_argument("--model", default=None)
    ai_p.set_defaults(func=cmd_ai_summary)

    export_p = sub.add_parser("export", help="export the digest as JSON / BibTeX")
    export_p.add_argument("--format", choices=["json", "bibtex", "both"], default="both")
    export_p.add_argument("--demo", action="store_true")
    export_p.set_defaults(func=cmd_export)

    demo_p = sub.add_parser("demo", help="generate an offline demo report")
    demo_p.add_argument("--no-open", action="store_true")
    demo_p.set_defaults(func=cmd_demo)

    hook_p = sub.add_parser("webhook", help="push to Feishu / WeCom")
    hook_p.add_argument("--test", action="store_true")
    hook_p.add_argument("--demo", action="store_true")
    hook_p.set_defaults(func=cmd_webhook)

    prof_p = sub.add_parser("profile", help="manage config profiles")
    prof_sub = prof_p.add_subparsers(dest="profile_action", required=True)
    prof_sub.add_parser("list")
    new_p = prof_sub.add_parser("new")
    new_p.add_argument("name")
    new_p.add_argument("--from", dest="from_path", default=None)
    for act in ("path", "show"):
        sp = prof_sub.add_parser(act)
        sp.add_argument("name")
    exp_p = prof_sub.add_parser("export", help="export a profile as one portable JSON")
    exp_p.add_argument("name", nargs="?")
    exp_p.add_argument("-o", "--output", default=None)
    exp_p.add_argument("--id", dest="profile_id", default=None)
    imp_p = prof_sub.add_parser("import", help="import a single-JSON profile")
    imp_p.add_argument("path")
    imp_p.add_argument("--name", default=None)
    imp_p.add_argument("--mode", choices=("merge", "replace"), default="merge")
    imp_p.add_argument("--dry-run", action="store_true")
    imp_p.add_argument("--json", action="store_true")
    val_p = prof_sub.add_parser("validate", help="validate a profile JSON")
    val_p.add_argument("path")
    val_p.add_argument("--json", action="store_true")
    doc_p = prof_sub.add_parser("doctor", help="offline profile health check")
    doc_p.add_argument("name")
    doc_p.add_argument("--json", action="store_true")
    prof_p.set_defaults(func=cmd_profile)

    mail_p = sub.add_parser("mail", help="send / preview today's digest as email")
    mail_p.add_argument("--test", action="store_true", help="send a tiny test email")
    mail_p.add_argument("--flush-queue", action="store_true", help="send queued email that is due")
    mail_p.add_argument("--preview", metavar="PATH", help="write the email HTML to PATH")
    mail_p.add_argument("--send", action="store_true", help="send today's digest")
    mail_p.add_argument("--send-latest", dest="send_latest", action="store_true",
                        help="resend the last rendered email (no new digest run)")
    mail_p.add_argument("--tui", action="store_true", help="interactive recipients manager")
    mail_p.add_argument("--list", dest="list_recipients", action="store_true",
                        help="print current recipients")
    mail_p.add_argument("--add", metavar="EMAIL", help="add a recipient")
    mail_p.add_argument("--remove", metavar="EMAIL", help="remove a recipient")
    mail_p.set_defaults(func=cmd_mail)

    hist_p = sub.add_parser("history", help="list past search runs")
    hist_p.add_argument("--limit", type=int, default=100)
    hist_p.set_defaults(func=cmd_history)

    quality_p = sub.add_parser("search-quality", help="evaluate retrieval rules on a frozen paper corpus")
    quality_p.add_argument("--corpus", help="path to a labelled corpus JSON (default: bundled synthetic sample)")
    quality_p.add_argument("--baseline", help="path to a baseline config JSON for comparison")
    quality_p.add_argument("--top", type=int, default=20, help="size of the ranking cutoff (default: 20)")
    quality_p.set_defaults(func=cmd_search_quality)

    svc_p = sub.add_parser("service", help="manage the background web/scheduler/email service")
    svc_p.add_argument("--port", type=_valid_web_port, default=8031)
    svc_p.add_argument("--config", default=argparse.SUPPRESS,
                       help="config path for this instance")
    svc_sub = svc_p.add_subparsers(dest="service_action", required=True)
    for action in ("start", "stop", "restart", "pause", "resume", "status"):
        action_parser = svc_sub.add_parser(action)
        action_parser.add_argument("--port", type=_valid_web_port, default=argparse.SUPPRESS)
        action_parser.add_argument("--config", default=argparse.SUPPRESS)
    svc_p.set_defaults(func=cmd_service)

    mcp_p = sub.add_parser("mcp", help="serve local read-only search evidence over MCP stdio")
    mcp_p.set_defaults(func=cmd_mcp)

    return p


def main(argv: list[str] | None = None) -> int:
    _ensure_imports()
    argv = list(sys.argv[1:] if argv is None else argv)
    profile = None
    if "--profile" in argv:
        i = argv.index("--profile")
        if i + 1 < len(argv):
            profile = argv[i + 1]
            del argv[i:i + 2]
    parser = build_parser()
    args = parser.parse_args(argv)
    if profile:
        from .config_ops import profile_path
        args.config = profile_path(profile)
        if not os.path.isfile(args.config):
            parser.error(f"profile not found: {profile}")
    if args.config and args.cmd in {"run", "demo", "history", "mcp", "mail", "export", "launchd"}:
        from .workspace_state import workspace_state

        args.config = str(Path(args.config).expanduser().resolve())
        with workspace_state(Path(args.config)):
            return args.func(args)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
