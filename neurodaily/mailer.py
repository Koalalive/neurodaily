"""Render the daily digest as an email (summary body + full HTML attachment).

Subject template default: 神经病专家的厕所读物-{date} {weekday}
Config: config/email.json (password from ~/.neurodaily_smtp or env).
"""
from __future__ import annotations

import html as _html
import json
import os
import re
import smtplib
import socket
import ssl
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from html.parser import HTMLParser

from .security import external_url, read_private_text, service_addresses

ROOT = os.environ.get("NEURODAILY_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_PATH = os.path.join(ROOT, "config", "email.json")
LAST_PATH = os.path.join(ROOT, "output", "last_email.json")

_WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
_WEEKDAYS_BY_LANG = {
    "zh": _WEEKDAYS,
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    "ru": ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"],
}
_LABELS = {
    "zh": {"latest": "▤ 最新论文", "industry": "◇ 商业与监管",
           "trials": "◉ 临床试验", "policy": "⌂ 政策与新闻",
           "items": "条", "papers": "篇论文", "summary": "✦ 今日 AI 摘要",
           "otd": "◷ 历史上的今天", "conferences": "▦ 学术会议", "footer": "本邮件由 NeuroDaily 自动生成。",
           "attach": "完整交互式报告见附件 HTML（若附件缺失则因体积超限）。",
           "subject": "神经病专家的厕所读物-{date} {weekday}"},
    "en": {"latest": "▤ Latest papers", "industry": "◇ Industry & regulatory",
           "trials": "◉ Clinical trials", "policy": "⌂ Policy & news",
           "items": "items", "papers": "papers", "summary": "✦ AI daily overview",
           "otd": "◷ On this day", "conferences": "▦ Academic conferences", "footer": "Generated automatically by NeuroDaily.",
           "attach": "The complete interactive report is attached as HTML.",
           "subject": "NeuroDaily Digest-{date} {weekday}"},
    "ru": {"latest": "▤ Новые публикации", "industry": "◇ Индустрия и регулирование",
           "trials": "◉ Клинические испытания", "policy": "⌂ Политика и новости",
           "items": "записей", "papers": "публикаций", "summary": "✦ ИИ-обзор дня",
           "otd": "◷ В этот день", "conferences": "▦ Академические конференции", "footer": "Письмо сформировано автоматически NeuroDaily.",
           "attach": "Полный интерактивный отчёт приложен в HTML.",
           "subject": "NeuroDaily — {date} {weekday}"},
}
_ATTACHMENT_NOTICES = {
    "zh": {
        "attached": "完整日报见 HTML 附件。",
        "disabled": "已关闭 HTML 日报附件。",
        "too_large": "HTML 日报超过附件大小限制，本邮件仅含摘要。",
        "unavailable": "无法准备 HTML 日报附件，本邮件仅含摘要。",
    },
    "en": {
        "attached": "The full digest is attached as HTML.",
        "disabled": "HTML digest attachments are disabled.",
        "too_large": "The HTML digest exceeds the attachment size limit. This email contains the summary.",
        "unavailable": "The HTML digest attachment could not be prepared. This email contains the summary.",
    },
    "ru": {
        "attached": "Полный дайджест приложен в формате HTML.",
        "disabled": "HTML-вложения дайджеста отключены.",
        "too_large": "HTML-дайджест превышает допустимый размер вложения. В письме только краткое содержание.",
        "unavailable": "Не удалось подготовить HTML-вложение. В письме только краткое содержание.",
    },
}
_ATTACHMENT_PLACEHOLDER = "<!--nd-report-attachment:{}-->"
_ATTACHMENT_NOTICE_HTML = '<div style="margin-top:14px;color:#888;font-size:12px">{}</div>'


@dataclass(frozen=True)
class ReportAttachment:
    source: str
    filename: str


def report_attachment(result, report_path: str) -> ReportAttachment:
    try:
        stamp = datetime.fromisoformat(result.generated_at).strftime("%Y-%m-%d_%H%M%S")
    except (AttributeError, TypeError, ValueError):
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    profile = str(getattr(result, "config_profile", "") or
                  getattr(getattr(result, "config", None), "profile", "") or "default")
    profile = re.sub(r"[^\w.\-]+", "-", profile).strip("-_") or "default"
    return ReportAttachment(report_path, f"{stamp}_NeuroDaily_{profile}.html")


def recipients(cfg: dict) -> list[dict]:
    """Return normalised per-recipient settings while keeping legacy `to`."""
    result = []
    rows = cfg.get("recipients")
    if isinstance(rows, list) and rows:
        for row in rows:
            if isinstance(row, str):
                row = {"address": row}
            if not isinstance(row, dict):
                continue
            address = str(row.get("address") or "").strip()
            if not address:
                continue
            result.append({"address": address,
                           "time": str(row.get("time") or "").strip(),
                           "language": str(row.get("language") or cfg.get("language") or "zh")})
    if result:
        return result
    to = cfg.get("to") or []
    if isinstance(to, str):
        to = [to]
    return [{"address": str(address).strip(), "time": "",
             "language": str(cfg.get("language") or "zh")}
            for address in dict.fromkeys(to) if str(address).strip()]

DEFAULT_CFG = {
    "enabled": True,
    "smtp_host": "smtp.sjtu.edu.cn",
    "smtp_port": 587,
    "use_ssl": False,
    "smtp_timeout": 120,
    "username": "you@sjtu.edu.cn",
    "from": "you@sjtu.edu.cn",
    "from_name": "NeuroDaily",
    "to": [],
    "password_env": "NEURODAILY_SMTP_PASSWORD",
    "password_file": "~/.neurodaily_smtp",
    "subject_template": "神经病专家的厕所读物-{date} {weekday}",
    "body_mode": "summary",
    "attach_report": True,
    "max_papers": 40,
    "max_other": 15,
    "summary_papers": 12,
    "summary_chars": 420,
    "attach_max_mb": 8,
    "language": "zh",
    "recipients": [],
    "public_url": "",
}


def load_cfg() -> dict:
    cfg = dict(DEFAULT_CFG)
    try:
        cfg.update(json.loads(read_private_text(CFG_PATH)))
    except Exception:
        pass
    return cfg


def _password(cfg: dict) -> str:
    if isinstance(password := cfg.get("password"), str) and password:
        return password
    pw = os.environ.get(cfg.get("password_env", ""), "")
    if pw:
        return pw
    try:
        return read_private_text(os.path.expanduser(cfg.get("password_file", ""))).strip()
    except Exception:
        return ""


def _smtp_identity(cfg: dict) -> tuple:
    return (str(cfg.get("smtp_host", "")).strip().rstrip(".").casefold(),
            cfg.get("smtp_port"), cfg.get("use_ssl"), cfg.get("username"))


def validate_smtp_change(saved: dict, updated: dict, new_password: str = "") -> None:
    if _smtp_identity(saved) == _smtp_identity(updated):
        return
    host, port, use_ssl, username = _smtp_identity(updated)
    if (not host or any(c.isspace() or c in "/@\\" for c in host)
            or type(port) is not int or not 1 <= port <= 65535 or type(use_ssl) is not bool
            or not isinstance(username, str) or not username.strip()):
        raise ValueError("请填写有效的 SMTP 主机、端口、加密方式和登录账号。")
    if not new_password and _password(saved):
        raise ValueError("更改 SMTP 服务器、端口、加密方式或账号后，请在设置中填写对应的 SMTP 授权码。")


def _esc(s) -> str:
    return _html.escape(str(s or ""))


def _truncate(s: str, n: int) -> str:
    s = (s or "").strip().replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def _date_parts(result, language: str = "zh") -> tuple[str, str]:
    raw = str(getattr(result, "generated_at", "") or "")[:10]
    try:
        d = datetime.strptime(raw, "%Y-%m-%d")
    except Exception:
        d = datetime.now()
    weekdays = _WEEKDAYS_BY_LANG.get(language, _WEEKDAYS)
    return d.strftime("%Y-%m-%d"), weekdays[d.weekday()]


def subject_for(result, cfg: dict, language: str = "zh") -> str:
    date, weekday = _date_parts(result, language)
    labels = _LABELS.get(language, _LABELS["zh"])
    tpl = cfg.get(f"subject_template_{language}") or (
        cfg.get("subject_template") if language == "zh" else labels["subject"])
    try:
        return tpl.format(date=date, weekday=weekday)
    except Exception:
        return f"神经病专家的厕所读物-{date} {weekday}"


def _item_html(it, accent: str, summary_len: int = 320) -> str:
    title = _esc(it.title)
    url = external_url(it.url)
    link = f'<a href="{_esc(url)}" style="color:{accent};text-decoration:none">{title}</a>' if url else title
    _m = (it.extra or {}).get("metrics") or {}
    _bits = []
    if _m.get("if"):
        _bits.append(f"IF {_m['if']}")
    if _m.get("jcr"):
        _bits.append(f"JCR {_m['jcr']}")
    if _m.get("cas"):
        _bits.append(f"中科院 {_m['cas']}")
    if not _m.get("if") and _m.get("oa_2yr"):
        _bits.append(f"OA 2yr {_m['oa_2yr']}")
    _metric = " · ".join(_bits)
    tags = " · ".join(x for x in [it.kind_label, it.source, it.date_display, _metric] if x)
    summary = _truncate(it.summary, summary_len)
    return (
        '<div style="padding:9px 0;border-bottom:1px solid #eeeeee">'
        f'<div style="font-weight:600;font-size:15px;line-height:1.4">{link}</div>'
        f'<div style="color:#888;font-size:12px;margin:3px 0 4px">{_esc(tags)}</div>'
        f'<div style="color:#444;font-size:13px;line-height:1.55">{_esc(summary)}</div>'
        '</div>'
    )


def render_email(result, cfg: dict | None = None, language: str | None = None) -> tuple[str, str, str]:
    cfg = cfg or load_cfg()
    language = language or cfg.get("language") or "zh"
    labels = _LABELS.get(language, _LABELS["zh"])
    accent = "#0369a1"
    sections = result.sections or {}
    papers_all = sections.get("papers", [])
    industry = sections.get("industry", [])
    trial_items = [item for item in sections.get("trials_conferences", []) if item.kind == "trial"]
    conferences = [item for item in sections.get("trials_conferences", []) if item.kind == "conference"]
    policy = sections.get("policy", [])
    summary_mode = (cfg.get("body_mode") or "summary") == "summary"
    n_papers = int(cfg.get("summary_papers", 12)) if summary_mode else int(cfg.get("max_papers", 40))
    papers = papers_all[:n_papers]
    date, weekday = _date_parts(result, language)

    parts = [
        '<div style="max-width:680px;margin:0 auto;font-family:-apple-system,Segoe UI,Roboto,'
        'Helvetica,Arial,sans-serif;background:#ffffff;color:#111">'
        '<div style="background:#0b1220;color:#fff;padding:18px 20px;border-radius:8px 8px 0 0">'
        f'<div style="font-size:20px;font-weight:700">NeuroDaily</div>'
        f'<div style="font-size:13px;color:#9fb3c8;margin-top:4px">{date} {weekday} · '
        f'{len(result.items)} 条 · {len(papers_all)} 篇论文</div></div>'
        '<div style="padding:18px 20px;border:1px solid #eeeeee;border-top:none;border-radius:0 0 8px 8px">'
    ]

    _lang = language
    _ai_title = labels["summary"]
    _otd_title = labels["otd"]
    summaries = getattr(result, "ai_summaries", {}) or {}
    ai = (summaries.get(language) or getattr(result, "ai_summary", "") or "").strip()
    if ai:
        try:
            from .ai_summary import _clean_summary
            ai = _clean_summary(ai, getattr(result, 'ai_summary_refs', {}) or {})
        except Exception:
            pass
        from .render import render_ai_inline
        _allowed = {it.url for it in (getattr(result, "items", None) or []) if getattr(it, "url", None)}
        _refs = getattr(result, "ai_summary_refs", {}) or {}
        _allowed |= {(v or {}).get("url") for v in _refs.values() if (v or {}).get("url")}
        parts.append(f'<h2 style="font-size:16px;color:{accent};margin:6px 0 10px">{_ai_title}</h2>')
        for p_ in ai.split("\n"):
            if p_.strip():
                parts.append(f'<p style="margin:0 0 8px;color:#333;font-size:13px;line-height:1.7">'
                             f'{render_ai_inline(p_.strip(), _allowed, _refs)}</p>')

    otd = getattr(result, "on_this_day", None) or []
    if otd:
        parts.append(f'<h2 style="font-size:16px;color:{accent};margin:6px 0 10px">{_otd_title}</h2>')
        for e in otd:
            body = (e.get("body") or e.get("text") or "").strip()
            if summary_mode:
                body = _truncate(body.split("\n\n")[0], int(cfg.get("summary_chars", 420)))
            paras = "".join(
                f'<p style="margin:0 0 8px;color:#333;font-size:13px;line-height:1.7">{_esc(p)}</p>'
                for p in body.split("\n\n") if p.strip()
            )
            parts.append(
                '<div style="padding:10px 0;border-bottom:1px solid #eeeeee">'
                f'<div style="font-weight:700;font-size:15px">{_esc(e.get("title"))}'
                f' <span style="color:#888;font-weight:400;font-size:12px">（{_esc(e.get("year"))}）</span></div>'
                f'<div style="color:#888;font-size:12px;margin:2px 0 6px">{_esc(e.get("kind_label"))} · '
                f'{_esc(e.get("category_label"))}</div>{paras}</div>'
            )

    if public_url := external_url(cfg.get("public_url")):
        safe_url = _esc(public_url)
        label = {"zh": "在浏览器打开完整交互式日报（地图与主题图）",
                 "en": "Open the full interactive digest in a browser (map and topics)",
                 "ru": "Открыть полный интерактивный дайджест в браузере"}.get(language, "打开完整日报")
        parts.append(f'<p style="margin:12px 0"><a href="{safe_url}" style="color:{accent};font-weight:700">{_esc(label)}</a></p>')

    if papers:
        hint = (f"显示前 {len(papers)} 篇" if language == "zh" else f"Showing {len(papers)} papers") + (
            f"（共 {len(papers_all)} 篇）" if language == "zh" and summary_mode else
            (f" (of {len(papers_all)})" if language != "zh" and summary_mode else ""))
        parts.append(f'<h2 style="font-size:16px;color:{accent};margin:20px 0 6px">{labels["latest"]}</h2>'
                     f'<div style="color:#888;font-size:12px;margin-bottom:6px">{hint}</div>')
        parts.extend(_item_html(it, accent) for it in papers)

    if summary_mode:
        counts = [(labels["industry"], len(industry)), (labels["trials"], len(trial_items)),
                  (labels["conferences"], len(conferences)), (labels["policy"], len(policy))]
        line = " · ".join(f"{name} {n} 条" for name, n in counts if n)
        if line:
            parts.append(f'<div style="margin:16px 0;color:#555;font-size:13px">{line}</div>')
        max_other = int(cfg.get("max_other", 15))
        for item in industry[:max_other] + trial_items[:max_other] + conferences[:max_other] + policy[:max_other]:
            parts.append(_item_html(item, accent, summary_len=120))
    else:
        for title, items in [(labels["industry"], industry), (labels["trials"], trial_items),
                             (labels["conferences"], conferences), (labels["policy"], policy)]:
            if items:
                parts.append(f'<h2 style="font-size:16px;color:{accent};margin:22px 0 6px">{title}</h2>')
                parts.extend(_item_html(it, accent) for it in items[: int(cfg.get("max_other", 15))])

    if result.errors:
        parts.append('<div style="margin-top:16px;color:#b45309;font-size:12px">'
                     + "<br>".join(_esc(e) for e in result.errors[:5]) + "</div>")

    parts.append(_ATTACHMENT_PLACEHOLDER.format(language if language in _LABELS else "zh"))
    parts.append(
        '<div style="margin-top:18px;padding-top:12px;border-top:1px solid #eeeeee;color:#999;font-size:11px">'
        + labels["footer"] + "</div></div></div>"
    )
    html = "".join(parts)

    lines = [f"NeuroDaily {date} {weekday} — {len(result.items)} {labels['items']}", ""]
    if ai:
        lines += [f"== {_ai_title.replace('✦ ','')} ==", ai, ""]
    if otd:
        lines.append("== 历史上的今天 ==")
        for e in otd:
            body = (e.get("body") or e.get("text") or "")
            if summary_mode:
                body = _truncate(body.split("\n\n")[0], int(cfg.get("summary_chars", 420)))
            lines += [f"{e.get('year')} {e.get('title')}", body, ""]
    if papers:
        lines.append(f"== {labels['latest']} ==")
        for it in papers:
            lines.append(f"- {it.title} ({it.source})")
            if it.url:
                lines.append(f"  {it.url}")
        lines.append("")
    lines.append(f"{labels['industry']} {len(industry)} · {labels['trials']} {len(trial_items)} · {labels['conferences']} {len(conferences)} · {labels['policy']} {len(policy)}")
    limit = int(cfg.get("max_other", 15))
    for item in industry[:limit] + trial_items[:limit] + conferences[:limit] + policy[:limit]:
        lines.append(f"- {item.title}" + (f"  {item.url}" if item.url else ""))
    text = "\n".join(lines)
    return subject_for(result, cfg, language), html, text


_TOC_LINKS = (
    ("top", "↑ 顶部"), ("ai-summary", "AI 摘要"), ("on-this-day", "历史上的今天"),
    ("papers", "最新论文"), ("industry", "产业与融资"), ("trials", "临床试验"),
    ("conferences", "学术会议"), ("policy", "政策与新闻"), ("journals", "期刊"),
    ("source-health", "来源状态"),
)
_LEGACY_TOC_STYLE = "<style>body{padding-bottom:86px!important}</style>"
_TOC_STYLE = '<style id="nd-email-toc-style">body{padding-bottom:86px!important}</style>'


class _ReportAnchors(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        if anchor := dict(attrs).get("id"):
            self.ids.add(anchor)


def email_safe_html(html: str) -> str:
    """Prepare a saved report for email by stripping interactive controls."""
    html = re.sub(r"<script\b[^>]*>[\s\S]*?(?:</script\s*>|\Z)", "", html, flags=re.I)
    # These visualizations depend on JavaScript/canvas and do not render in
    # email clients. Remove the complete sections before sending.
    for _section in ("research-activity", "topic-map", "prompt"):
        html = re.sub(
            rf'<section\b[^>]*\bid=["\']{re.escape(_section)}["\'][^>]*>[\s\S]*?</section>',
            "", html, flags=re.I,
        )
    html = re.sub(r'<nav class="toc"[\s\S]*?</nav>', "", html, flags=re.I)
    for _id in ("runNow", "settingsLink", "histLink", "promptLink", "runMsg"):
        html = re.sub(
            rf'<(?P<tag>button|a|span)[^>]*\bid="{_id}"[^>]*>[\s\S]*?</(?P=tag)>',
            "", html, flags=re.I,
        )
    html = re.sub(r'<div class="toolbar"[^>]*>[\s\S]*?</div>', "", html, flags=re.I)
    # Some saved/report variants render Settings as a plain link rather than
    # giving it an id; remove it by destination as a belt-and-braces measure.
    html = re.sub(r'<a\b[^>]*\bhref=["\'][^"\']*/settings(?:[?#][^"\']*)?["\'][^>]*>[\s\S]*?</a>', "", html, flags=re.I)
    html = re.sub(r'<div class="sec-actions">[\s\S]*?</div>', "", html, flags=re.I)
    html = re.sub(r'<button\b[\s\S]*?</button>', "", html, flags=re.I)
    html = re.sub(r'<div\b[^>]*\bid=["\']nd-email-toc["\'][^>]*>[\s\S]*?</div>',
                  "", html, flags=re.I)
    html = html.replace(_TOC_STYLE, "").replace(_LEGACY_TOC_STYLE, "")
    anchors = _ReportAnchors()
    anchors.feed(html)
    anchors.close()
    links = "".join(
        f'<a href="#{anchor}" style="color:#979791;text-decoration:none;padding:5px 10px">{label}</a>'
        for anchor, label in _TOC_LINKS if anchor in anchors.ids
    )
    if not links:
        return html
    toc = (
        '<div id="nd-email-toc" style="position:fixed;left:12px;right:12px;bottom:12px;'
        'z-index:9999;display:flex;flex-wrap:wrap;gap:2px 0;box-sizing:border-box;'
        'padding:8px;background:#0e1013;border:1px solid #2b2b28;'
        'font:13px/1.6 Georgia,\'Times New Roman\',serif;color:#979791">'
        '<b style="display:block;width:100%;margin:0 10px 4px;font-weight:600;color:#c8a96b;letter-spacing:.08em">目录</b>'
        f'{links}</div>'
    )
    html = re.sub(r"</head\s*>", lambda match: _TOC_STYLE + match[0], html, count=1, flags=re.I)
    # The TOC stays after the report content when fixed positioning is unavailable.
    html, placed = re.subn(r"</body\s*>|</html\s*>", lambda match: toc + match[0], html,
                           count=1, flags=re.I)
    if not placed:
        html += toc
    return html


def _report_parts(cfg: dict, attachments: list[str | ReportAttachment] | None) -> tuple[list[MIMEText], str]:
    if not cfg.get("attach_report", True):
        return [], "disabled"
    try:
        limit = max(0, int(float(cfg.get("attach_max_mb", 8)) * 1024 * 1024))
    except (TypeError, ValueError, OverflowError):
        limit = DEFAULT_CFG["attach_max_mb"] * 1024 * 1024
    parts = []
    omitted = "unavailable"
    for source in attachments or []:
        if isinstance(source, ReportAttachment):
            path, filename = source.source, source.filename
        else:
            path, filename = source, os.path.basename(source)
        if not filename.lower().endswith((".html", ".htm")):
            continue
        try:
            with open(path, encoding="utf-8-sig", newline="") as file:
                safe = email_safe_html(file.read())
            if not safe.strip():
                continue
            if len(safe.encode("utf-8")) > limit:
                omitted = "too_large"
                continue
            part = MIMEText(safe, "html", "utf-8")
            part.add_header("Content-Disposition", "attachment", filename=filename)
        except Exception:
            # A failed read, conversion, or encoding cannot attach the original file.
            continue
        parts.append(part)
    return parts, "attached" if parts else omitted


def _report_notice(html: str, text: str, status: str) -> tuple[str, str]:
    for language, labels in _LABELS.items():
        placeholder = _ATTACHMENT_PLACEHOLDER.format(language)
        if placeholder not in html:
            # Cached emails from older versions already contain a notice.
            placeholder = _ATTACHMENT_NOTICE_HTML.format(labels["attach"])
        if placeholder in html:
            notice = _ATTACHMENT_NOTICES[language][status]
            return html.replace(placeholder, _ATTACHMENT_NOTICE_HTML.format(notice), 1), text + "\n\n" + notice
    return html, text


def _build_message(cfg: dict, subject: str, html: str, text: str,
                   attachments: list[str | ReportAttachment] | None = None) -> MIMEMultipart:
    parts, status = _report_parts(cfg, attachments)
    html, text = _report_notice(html, text, status)
    msg = MIMEMultipart("mixed")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header(cfg.get("from_name", "NeuroDaily"), "utf-8")), cfg["from"]))
    msg["To"] = ", ".join(cfg["to"])
    msg["Date"] = formatdate(localtime=True)

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(text, "plain", "utf-8"))
    alt.attach(MIMEText(html, "html", "utf-8"))
    msg.attach(alt)
    for part in parts:
        msg.attach(part)
    return msg


class _SMTPDestinationError(OSError):
    pass


_SMTP_FAKE_IP_HOSTS = frozenset({"smtp.qq.com", "smtp.163.com", "smtp.gmail.com", "smtp.sjtu.edu.cn",
                               "smtp.office365.com", "smtp-mail.outlook.com"})


class _PinnedSMTPConnection:
    def _get_socket(self, host, port, timeout):
        try:
            addresses = service_addresses(host, port, "NEURODAILY_SMTP_PRIVATE_HOSTS",
                                         fake_ip_hosts=_SMTP_FAKE_IP_HOSTS)
        except ValueError as exc:
            raise _SMTPDestinationError("SMTP destination blocked or unresolved") from exc
        for index, address in enumerate(addresses):
            try:
                return super()._get_socket(address, port, timeout)
            except OSError:
                if index == len(addresses) - 1:
                    raise


class _SMTP(_PinnedSMTPConnection, smtplib.SMTP):
    pass


class _SMTP_SSL(_PinnedSMTPConnection, smtplib.SMTP_SSL):
    pass


@contextmanager
def _smtp_connection(cfg: dict, timeout: int):
    host, port = cfg["smtp_host"], int(cfg["smtp_port"])
    context = ssl.create_default_context()
    if cfg.get("use_ssl"):
        server = _SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        server = _SMTP(host, port, timeout=timeout)
    try:
        if not cfg.get("use_ssl"):
            server.starttls(context=context)
        yield server
    finally:
        try:
            server.quit()
        except Exception:
            server.close()


def test_connection(draft: dict) -> dict:
    """Check the configured SMTP transport and login without sending mail."""
    saved = load_cfg()
    fields = ("smtp_host", "smtp_port", "use_ssl", "username")
    cfg = {**saved, **{name: draft[name] for name in fields if name in draft}}
    host, port, username = (cfg[name] for name in ("smtp_host", "smtp_port", "username"))
    password = draft.get("password", "")
    if not isinstance(host, str) or not host.strip() or any(c.isspace() or c in "/@\\" for c in host):
        return {"ok": False, "message": "请输入 SMTP 主机名。"}
    if (type(port) is not int or not 1 <= port <= 65535 or type(cfg.get("use_ssl")) is not bool
            or not isinstance(username, str) or not username.strip()):
        return {"ok": False, "message": "请填写有效的 SMTP 端口、加密方式和登录账号。"}
    if not isinstance(password, str):
        return {"ok": False, "message": "请输入有效的 SMTP 授权码。"}
    password = password.strip()
    if not password:
        if _smtp_identity(cfg) != _smtp_identity(saved):
            return {"ok": False, "message": "更改服务器或账号后，请输入对应的 SMTP 授权码再测试。"}
        password = _password(saved)
    if not password:
        return {"ok": False, "message": "请填写 SMTP 授权码或应用专用密码。"}
    try:
        with _smtp_connection(cfg, timeout=8) as server:
            server.login(username, password)
    except (smtplib.SMTPAuthenticationError, UnicodeError):
        message = "服务器拒绝登录，请核对账号和 SMTP 授权码。"
    except ssl.SSLError:
        message = "TLS 握手或证书校验失败，请核对端口和加密方式。"
    except _SMTPDestinationError:
        message = "SMTP 地址无法解析或指向受限制的网络。"
    except smtplib.SMTPNotSupportedError:
        message = "服务器不支持所选的加密或登录方式。"
    except socket.gaierror:
        message = "无法解析 SMTP 主机名，请核对服务器地址。"
    except TimeoutError:
        message = "SMTP 连接超时，请检查网络、端口和加密方式。"
    except OSError:
        message = "无法连接或登录 SMTP 服务器，请检查网络和服务器配置。"
    else:
        return {"ok": True, "message": "SMTP 连接和登录成功。本次测试没有发送邮件。"}
    return {"ok": False, "message": message}


def send(subject: str, html: str, text: str, cfg: dict | None = None,
         attachments: list[str | ReportAttachment] | None = None) -> None:
    send_with_retry(subject, html, text, cfg, attachments, attempts=1)


def send_with_retry(subject: str, html: str, text: str, cfg: dict | None = None,
                    attachments: list[str | ReportAttachment] | None = None,
                    attempts: int = 3) -> None:
    import time

    if attempts < 1:
        raise ValueError("SMTP attempts must be positive")
    cfg = cfg or load_cfg()
    if not cfg.get("to"):
        raise RuntimeError("没有收件人：请用 `neurodaily mail --tui` 添加，或设置 config/email.json 的 to。")
    pw = _password(cfg)
    if not pw:
        raise RuntimeError(
            f"缺少 SMTP 密码：请写入 {cfg.get('password_file')}（chmod 600），"
            f"或设置环境变量 {cfg.get('password_env')}。"
        )
    message = _build_message(cfg, subject, html, text, attachments).as_string()
    for i in range(attempts):
        try:
            with _smtp_connection(cfg, int(cfg.get("smtp_timeout", 120))) as server:
                server.login(cfg["username"], pw)
                server.sendmail(cfg["from"], cfg["to"], message)
            return
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(3 * (i + 1))


def send_digest(result, cfg: dict | None = None,
                attachments: list[str | ReportAttachment] | None = None) -> bool:
    cfg = cfg or load_cfg()
    if not cfg.get("enabled", True) or not _password(cfg):
        return False
    subject, html, text = render_email(result, cfg)
    send_with_retry(subject, html, text, cfg, attachments)
    return True


def send_test(cfg: dict | None = None) -> None:
    cfg = cfg or load_cfg()
    subject = "NeuroDaily 邮件测试"
    html = ('<div style="font-family:-apple-system,sans-serif;padding:16px">'
            '<h2 style="color:#0369a1">NeuroDaily 邮件配置成功 ✓</h2>'
            '<p>如果你收到这封邮件，说明 SMTP 与收件人配置可用。</p></div>')
    send_with_retry(subject, html, "NeuroDaily 邮件配置成功", cfg)


def _last_path() -> str:
    from .workspace_state import isolated_workspace_active, runtime_output_dir

    if isolated_workspace_active():
        return str(runtime_output_dir() / "last_email.json")
    return LAST_PATH


def save_last(subject: str, html: str, text: str,
              attachment: str | ReportAttachment | None = None) -> None:
    """Remember the last rendered email so `mail --send-latest` can resend it."""
    data = {"subject": subject, "html": html, "text": text}
    if isinstance(attachment, ReportAttachment):
        data.update(attachment=attachment.source, attachment_name=attachment.filename)
    else:
        data["attachment"] = attachment or ""
    try:
        path = _last_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass


def load_last() -> dict | None:
    try:
        with open(_last_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def saved_attachment(last: dict) -> ReportAttachment | None:
    source = last.get("attachment")
    if source:
        return ReportAttachment(source, last.get("attachment_name") or os.path.basename(source))
    return None
