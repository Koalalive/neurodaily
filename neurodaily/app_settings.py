"""Portable application settings (not the research/search profile).

This covers local app behavior: output, schedule, email recipients/language,
webhooks and AI connection defaults. Research identity, disciplines, sources,
journals and search queries stay in the profile export.

Secrets are omitted by default. `include_secrets=True` is only for an explicit
local backup, never for a shared settings file.
"""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from .config import Config, ConfigurationChanged, config_lock_path
from .file_lock import file_lock
from .schema import validate
from . import ai_summary, mailer, webhooks

FORMAT = "neurodaily.app-settings"
VERSION = 1
OUTPUT_KEYS = {"dir", "filename_format", "open_on_finish", "keep_reports", "extra_formats", "topic_map", "topic_ai_labels", "topic_concurrency", "report_language"}
SCHEDULE_KEYS = {"enabled", "hour", "minute"}
AI_KEYS = {"enabled", "base_url", "model", "max_papers", "max_other", "max_input_chars", "max_tokens"}
EMAIL_KEYS = {"enabled", "to", "recipients", "language", "smtp_host", "smtp_port", "use_ssl",
              "username", "from", "from_name", "subject_template", "attach_report",
              "attach_max_mb", "summary_papers", "summary_chars", "body_mode", "max_papers", "max_other",
              "public_url"}
SECRET_KEYS = {"password", "api_key", "password_env", "api_key_env", "password_file", "api_key_file"}


def _temporary(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".settings-", suffix=".json", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        return temporary
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _encoded(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def _write(path: str, value: Any) -> None:
    with file_lock(config_lock_path(path)):
        temporary = _temporary(Path(path), _encoded(value))
        try:
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _install_settings(cfg: Config, config_path: str, version: str, writes: dict[str, Any]) -> None:
    """Stage the whole import and restore service settings if commit fails."""
    staged = []
    installed = []
    preserve = set()
    try:
        for name, value in writes.items():
            target = Path(name)
            replacement = _temporary(target, _encoded(value))
            staged.append((target, replacement, None))
            try:
                previous = target.read_bytes()
            except FileNotFoundError:
                pass
            else:
                staged[-1] = (target, replacement, _temporary(target, previous))
        for target, replacement, backup in staged:
            replacement.replace(target)
            installed.append((target, backup))
        cfg.save(config_path, expected_version=version)
    except BaseException:
        for target, backup in reversed(installed):
            try:
                if backup is None:
                    target.unlink(missing_ok=True)
                else:
                    backup.replace(target)
            except OSError:
                preserve.add(backup)
        if preserve:
            raise OSError("导入写入失败，部分应用设置未能回滚。请检查配置目录内的 .settings- 备份。") from None
        raise
    finally:
        for _target, replacement, backup in staged:
            replacement.unlink(missing_ok=True)
            if backup is not None and backup not in preserve:
                backup.unlink(missing_ok=True)


def _json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _ui_path(config_path: str | None) -> str:
    return os.path.join(os.path.dirname(config_path or Config.default_path()), "ui.json")


def _clean_email(cfg: dict, include_secrets: bool) -> dict:
    out = {key: cfg[key] for key in EMAIL_KEYS if key in cfg}
    out["to"] = list(cfg.get("to") or [])
    out["recipients"] = mailer.recipients(cfg)
    if not include_secrets:
        for key in SECRET_KEYS:
            out.pop(key, None)
        out["password_set"] = bool(mailer._password(cfg))
    return out


def _clean_ai(cfg: dict, include_secrets: bool) -> dict:
    out = {key: cfg[key] for key in AI_KEYS if key in cfg}
    if not include_secrets:
        for key in SECRET_KEYS:
            out.pop(key, None)
        out["api_key_set"] = bool(ai_summary.api_key(cfg))
    return out


def export_settings(config_path: str | None = None, *, include_secrets: bool = False) -> dict:
    cfg = Config.load(config_path)
    email = mailer.load_cfg()
    hooks = webhooks.load_cfg()
    ai = ai_summary.load_cfg()
    web = {key: hooks.get(key, "") for key in ("feishu", "wecom")}
    if not include_secrets:
        web = {key: "" for key in web}
    return {
        "format": FORMAT,
        "version": VERSION,
        "settings": {
            "output": {key: cfg.output.get(key) for key in OUTPUT_KEYS if key in cfg.output},
            "scheduled": {key: (cfg.scheduled or {}).get(key) for key in SCHEDULE_KEYS
                          if key in (cfg.scheduled or {})},
            "email": _clean_email(email, include_secrets),
            "webhooks": web,
            "ai": _clean_ai(ai, include_secrets),
            "ui": {"language": _read_ui(config_path)},
        },
    }


def _read_ui(config_path: str | None) -> str:
    value = _json(_ui_path(config_path)).get("language")
    return value if value in {"zh", "en", "ru"} else "zh"


def _merge(current: dict, incoming: Any, allowed: set[str]) -> dict:
    if not isinstance(incoming, dict):
        raise ValueError("settings section must be an object")
    result = dict(current)
    for key, value in incoming.items():
        if key in allowed:
            result[key] = value
    return result


def import_settings(document: Any, config_path: str | None = None, *, expected_version: str | None = None) -> dict:
    if not isinstance(document, dict) or document.get("format") != FORMAT or document.get("version") != VERSION:
        raise ValueError(f"settings must use format {FORMAT!r} and version {VERSION}")
    settings = document.get("settings")
    if not isinstance(settings, dict):
        raise ValueError("settings must be an object")

    config_path = config_path or Config.default_path()
    paths = {"email": mailer.CFG_PATH, "ai": ai_summary.CFG_PATH,
             "webhooks": webhooks.CFG_PATH, "ui": _ui_path(config_path)}
    selected = {config_lock_path(paths[key]) for key in settings.keys() & paths.keys()}
    if config_lock_path(config_path) in selected:
        raise ValueError("检索配置与应用设置不能使用同一个文件。")
    with ExitStack() as locks:
        for path in sorted(selected):
            locks.enter_context(file_lock(path))
        return _import_settings(settings, config_path, paths, expected_version)


def _import_settings(settings: dict, config_path: str, paths: dict[str, str], expected_version: str | None) -> dict:
    hooks = settings.get("webhooks")
    if "webhooks" in settings and not isinstance(hooks, dict):
        raise ValueError("settings.webhooks must be an object")
    hook_updates = webhooks.normalize_updates(hooks or {}, allow_clear=False)

    ai = settings.get("ai")
    if isinstance(ai, dict):
        current = ai_summary.load_cfg()
        incoming = {key: ai[key] for key in AI_KEYS if key in ai}
        ai, _ = ai_summary._settings_draft(incoming, current)
        ai.update({key: incoming[key] for key in incoming.keys() - {"base_url", "enabled", "model"}})

    email = settings.get("email")
    if isinstance(email, dict):
        saved = mailer.load_cfg()
        email = {**saved, **{key: value for key, value in email.items() if key in EMAIL_KEYS}}
        mailer.validate_smtp_change(saved, email)

    cfg = Config.load(config_path)
    baseline_version = cfg.version()
    if expected_version is not None and expected_version != baseline_version:
        raise ConfigurationChanged
    if "output" in settings:
        cfg.output = _merge(cfg.output, settings["output"], OUTPUT_KEYS)
    if "scheduled" in settings:
        cfg.scheduled = _merge(cfg.scheduled or {}, settings["scheduled"], SCHEDULE_KEYS)
    if errors := validate(cfg.to_dict()):
        raise ValueError(errors[0])

    writes = {}
    if isinstance(email, dict):
        if isinstance(email.get("recipients"), list):
            email["recipients"] = [
                {"address": str(row.get("address", "")).strip(),
                 "time": str(row.get("time", "")).strip(),
                 "language": str(row.get("language") or "zh")}
                for row in email["recipients"] if isinstance(row, dict) and row.get("address")
            ]
            email["to"] = [row["address"] for row in email["recipients"]]
        writes[paths["email"]] = email

    if hook_updates:
        current = webhooks.load_cfg()
        current.update(hook_updates)
        writes[paths["webhooks"]] = current

    if isinstance(ai, dict):
        writes[paths["ai"]] = ai

    ui = settings.get("ui")
    if isinstance(ui, dict) and ui.get("language") in {"zh", "en", "ru"}:
        writes[paths["ui"]] = {"language": ui["language"]}
    _install_settings(cfg, config_path, baseline_version, writes)
    return {"ok": True, "profile": cfg.profile}
