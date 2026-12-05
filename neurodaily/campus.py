"""jAccount sign-in and personal search workspaces for a campus deployment."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Literal
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import DEFAULT_CONFIG
from .presets import research_presets
from .search import compile_search
from .web_security import RequestPolicy

AUTHORITY = "https://jaccount.sjtu.edu.cn/oauth2/"
PROFILE_URL = "https://api.sjtu.edu.cn/v1/me/profile"
SESSION_COOKIE = "__Host-neurodaily-campus"
STATE_COOKIE = "__Host-neurodaily-login"
REPORT_NAME = re.compile(r"neurodaily_campus_\d{8}T\d{6}Z-[0-9a-f]{16}(?:-demo)?\.html")
ACCOUNT_NAME = re.compile(r"[A-Za-z0-9_.@-]{1,128}")
TEMPLATES = Environment(loader=PackageLoader("neurodaily", "templates"),
                        autoescape=select_autoescape(default=True))
LOG = logging.getLogger(__name__)


class CampusSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset: Literal["neuroscience", "oncology", "critical-care"] = "neuroscience"
    keywords: list[str] = Field(default_factory=list, max_length=30)
    query: str = Field(default="", max_length=2400)
    language: Literal["zh", "en", "ru"] = "zh"

    @field_validator("keywords")
    @classmethod
    def normalize_keywords(cls, value):
        if any(len(term) > 100 for term in value):
            raise ValueError("每个关键词最多 100 个字符")
        return list(dict.fromkeys(term.strip() for term in value if term.strip()))

    @field_validator("query")
    @classmethod
    def validate_query(cls, value):
        compile_search({"query": value})
        return value.strip()


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    demo: bool = False


def _save_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _settings(workspace: Path) -> CampusSettings:
    path = workspace / "settings.json"
    if path.is_file():
        return CampusSettings.model_validate_json(path.read_bytes())
    return CampusSettings()


async def _exchange_code(code: str, callback: str, client_id: str, client_secret: str) -> dict:
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        response = await client.post(AUTHORITY + "token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": callback,
            "client_id": client_id, "client_secret": client_secret,
        })
        response.raise_for_status()
        token = response.json()["access_token"]
        response = await client.get(PROFILE_URL, headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        data = response.json()
        if data["errno"] != 0 or len(data["entities"]) != 1:
            raise ValueError("invalid jAccount profile response")
        return data["entities"][0]


class _ExpiringTokens:
    def __init__(self, ttl: int, capacity: int):
        self.ttl = ttl
        self.capacity = capacity
        self.items: dict[str, tuple[float, str]] = {}

    def issue(self, value: str) -> str:
        now = monotonic()
        self.items = {token: entry for token, entry in self.items.items() if entry[0] > now}
        if len(self.items) >= self.capacity:
            raise HTTPException(429, "请稍后再试")
        token = secrets.token_urlsafe(32)
        self.items[token] = (now + self.ttl, value)
        return token

    def read(self, token: str, *, consume: bool = False) -> str | None:
        deadline, value = (self.items.pop if consume else self.items.get)(token, (0, ""))
        return value if monotonic() < deadline else None


async def _generate_report(workspace: Path, settings: CampusSettings, preset: dict,
                           filename: str, *, demo: bool) -> None:
    config = DEFAULT_CONFIG().to_dict()
    config.update(deepcopy(preset))
    if settings.keywords:
        config["global_keywords"] = settings.keywords
    if settings.query:
        config["search"]["query"] = settings.query
    outputs = workspace / "output"
    outputs.mkdir(exist_ok=True, mode=0o700)
    config["output"] = {"dir": str(outputs), "open_on_finish": False,
                        "report_language": settings.language, "campus_report": "demo" if demo else "live"}
    config["scheduled"] = {"enabled": False, "paused": True}
    config_dir = workspace / "config"
    config_dir.mkdir(exist_ok=True, mode=0o700)
    config_path = config_dir / "config.json"
    _save_json(config_path, config)
    _save_json(config_dir / "email.json", {"enabled": False})
    _save_json(config_dir / "webhooks.json", {"enabled": False})
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TZ") if key in os.environ}
    env.update(HOME=str(workspace), USERPROFILE=str(workspace), NEURODAILY_HOME=str(workspace),
               NEURODAILY_NO_OPEN="1", NEURODAILY_NO_METRICS="1", PYTHONUTF8="1")
    report_path = outputs / filename
    args = [sys.executable, "-m", "neurodaily", "--config", str(config_path), "run", "--no-open",
            "--mode", "manual", "--output", str(report_path), "--lang", settings.language]
    if demo:
        args.append("--demo")
    process = await asyncio.create_subprocess_exec(*args, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                   stdout=asyncio.subprocess.DEVNULL,
                                                   stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(process.wait(), timeout=600)
        if process.returncode != 0 or not report_path.is_file():
            raise RuntimeError("report process failed")
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


def create_campus_app(data_dir: Path, origin: str, client_id: str, client_secret: str,
                      *, allowed_accounts: frozenset[str] | None = None) -> FastAPI:
    parsed = urlsplit(origin)
    port = parsed.port
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.path or parsed.query or parsed.fragment or not client_id or not client_secret):
        raise ValueError("配置 HTTPS 站点地址及 jAccount 客户端标识和密钥")
    if port == 443 or origin != f"https://{parsed.netloc.lower()}":
        raise ValueError("请使用浏览器地址栏中的 HTTPS origin")
    data_dir = data_dir.expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if data_dir.stat().st_mode & 0o077:
        raise ValueError("校园数据目录只应对服务账号开放（chmod 700）")
    callback = origin + "/auth/callback"
    sessions = _ExpiringTokens(8 * 3600, 4096)
    states = _ExpiringTokens(300, 256)
    jobs: dict[Path, asyncio.Task] = {}
    presets = dict(zip(("neuroscience", "oncology", "critical-care"), research_presets()))

    @asynccontextmanager
    async def lifespan(_app):
        yield
        tasks = list(jobs.values())
        for job in tasks:
            job.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(RequestPolicy, allowed_hosts={parsed.hostname}, public_origin=origin)

    @app.middleware("http")
    async def secure_responses(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") != origin:
            return HTMLResponse("请求来源无效", status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        if "Content-Security-Policy" not in response.headers:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            )
        return response

    def workspace_for(request: Request) -> Path | None:
        key = sessions.read(request.cookies.get(SESSION_COOKIE, ""))
        return data_dir / key if key else None

    async def require_workspace(request: Request) -> Path:
        workspace = workspace_for(request)
        if workspace is None:
            raise HTTPException(401, "请先登录 jAccount")
        return workspace

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        return TEMPLATES.get_template("campus.html.j2").render(
            signed_in=workspace_for(request) is not None, presets=presets)

    @app.get("/campus.js")
    async def dashboard_script():
        return FileResponse(Path(__file__).parent / "static" / "campus" / "dashboard.js",
                            media_type="text/javascript")

    @app.get("/auth/login")
    async def login():
        state = states.issue("login")
        response = RedirectResponse(AUTHORITY + "authorize?" + urlencode({
            "response_type": "code", "scope": "basic", "client_id": client_id,
            "redirect_uri": callback, "state": state,
        }), status_code=303)
        response.set_cookie(STATE_COOKIE, state, max_age=states.ttl, secure=True, httponly=True, samesite="lax")
        return response

    @app.get("/auth/callback")
    async def finish_login(request: Request, code: str = "", state: str = ""):
        browser_state = request.cookies.get(STATE_COOKIE, "")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{43}", state) or not state == browser_state
                or not states.read(state, consume=True) or not 0 < len(code) <= 2048):
            raise HTTPException(400, "登录请求已失效，请返回首页重试")
        try:
            profile = await _exchange_code(code, callback, client_id, client_secret)
            account = profile["account"]
            identifier = profile["id"]
            if (not isinstance(account, str) or not ACCOUNT_NAME.fullmatch(account)
                    or not isinstance(identifier, str) or not 0 < len(identifier) <= 128
                    or profile["kind"] != "canvas.profile"):
                raise ValueError("invalid profile")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(502, "jAccount 验证失败，请重新登录") from exc
        account = account.casefold()
        if allowed_accounts is not None and account not in allowed_accounts:
            raise HTTPException(403, "此账号尚未加入试点")
        key = hashlib.sha256(json.dumps([AUTHORITY, identifier.casefold(), account]).encode()).hexdigest()
        (data_dir / key).mkdir(exist_ok=True, mode=0o700)
        sessions.read(request.cookies.get(SESSION_COOKIE, ""), consume=True)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(SESSION_COOKIE, sessions.issue(key), max_age=sessions.ttl,
                            secure=True, httponly=True, samesite="lax")
        response.delete_cookie(STATE_COOKIE, secure=True, httponly=True, samesite="lax")
        return response

    @app.post("/auth/logout")
    async def logout(request: Request):
        sessions.read(request.cookies.get(SESSION_COOKIE, ""), consume=True)
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(SESSION_COOKIE, secure=True, httponly=True, samesite="lax")
        return response

    @app.get("/api/settings")
    async def get_settings(workspace: Path = Depends(require_workspace)):
        return _settings(workspace)

    @app.put("/api/settings")
    async def save_settings(settings: CampusSettings, workspace: Path = Depends(require_workspace)):
        _save_json(workspace / "settings.json", settings.model_dump())
        return settings

    @app.get("/api/reports")
    async def reports(workspace: Path = Depends(require_workspace)):
        names = sorted((p.name for p in (workspace / "output").glob("*.html")
                        if REPORT_NAME.fullmatch(p.name)), reverse=True)[:50]
        status = workspace / "run-status.json"
        result = json.loads(status.read_bytes()) if status.is_file() else {}
        return {"running": workspace in jobs, "status": result.get("status"), "reports": names}

    @app.post("/api/run", status_code=202)
    async def run_search(run: RunRequest, workspace: Path = Depends(require_workspace)):
        if workspace in jobs:
            raise HTTPException(409, "你的检索正在运行")
        if len(jobs) >= 2:
            raise HTTPException(429, "当前检索较多，请稍后再试")
        settings = _settings(workspace)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        suffix = "-demo" if run.demo else ""
        filename = f"neurodaily_campus_{stamp}-{secrets.token_hex(8)}{suffix}.html"

        async def generate():
            state = "failed"
            try:
                await _generate_report(workspace, settings, presets[settings.preset]["config"], filename,
                                       demo=run.demo)
                state = "completed"
            except (OSError, RuntimeError, asyncio.TimeoutError) as exc:
                LOG.warning("Campus report failed (%s)", type(exc).__name__)
            finally:
                jobs.pop(workspace, None)
                try:
                    _save_json(workspace / "run-status.json", {"status": state})
                except OSError:
                    LOG.warning("Could not persist campus run status")

        jobs[workspace] = asyncio.create_task(generate())
        return {"status": "running"}

    @app.get("/reports/{filename}")
    async def report(filename: str, workspace: Path = Depends(require_workspace)):
        path = workspace / "output" / filename
        if not REPORT_NAME.fullmatch(filename) or not path.is_file():
            raise HTTPException(404, "未找到日报")
        return FileResponse(path, media_type="text/html", headers={
            "Content-Security-Policy": "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; "
                                       "default-src 'none'; script-src 'unsafe-inline'; "
                                       "style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'",
        })

    return app


def serve_campus(args) -> int:
    import uvicorn

    from .file_lock import file_lock
    from .workspace_service import ListenerUnavailable, reserve_listeners

    invited = os.environ.get("NEURODAILY_JACCOUNT_ALLOWED_ACCOUNTS")
    allowed = None if invited is None else frozenset(account.strip().casefold() for account in invited.split(","))
    root = Path(args.data_dir)
    try:
        app = create_campus_app(root, os.environ.get("NEURODAILY_CAMPUS_ORIGIN", ""),
                                os.environ.get("NEURODAILY_JACCOUNT_CLIENT_ID", ""),
                                os.environ.get("NEURODAILY_JACCOUNT_CLIENT_SECRET", ""),
                                allowed_accounts=allowed)
        with (reserve_listeners("127.0.0.1", args.port) as listeners,
              file_lock(root.expanduser().resolve() / ".campus.lock", blocking=False) as acquired):
            if not acquired:
                raise ValueError("已有校园版服务在使用这个数据目录")
            server = uvicorn.Server(uvicorn.Config(app, access_log=False, proxy_headers=False))
            server.run(sockets=listeners)
            return 0 if server.started else 1
    except (ValueError, OSError, ListenerUnavailable) as exc:
        print(f"[neurodaily] {exc}", file=sys.stderr)
        return 1
