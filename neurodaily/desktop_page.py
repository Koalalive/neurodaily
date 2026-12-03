"""Tab container for the desktop WebView and local browser workspace."""
from __future__ import annotations

import json

from .ui_theme import UI_CSS


_COPY = {
    "zh": {"settings": "设置", "dashboard": "最新日报", "history": "运行历史", "run": "开始检索",
           "report": "日报", "task": "任务", "billing": "API 账单", "archive": "历史条目检索", "agent": "Agent 工作台", "close": "关闭", "tabs": "工作区标签页"},
    "en": {"settings": "Settings", "dashboard": "Latest report", "history": "Run history", "run": "Run search",
           "report": "Report", "task": "Task", "billing": "API billing", "archive": "Research archive", "agent": "Agent workbench", "close": "Close", "tabs": "Workspace tabs"},
    "ru": {"settings": "Настройки", "dashboard": "Последний отчёт", "history": "История запусков", "run": "Поиск",
           "report": "Отчёт", "task": "Задача", "billing": "Расходы API", "archive": "Поиск по архиву", "agent": "Панель агента", "close": "Закрыть", "tabs": "Вкладки"},
}


def render_workspace(language: str, after: int, latest_date: str = "") -> str:
    return (_PAGE.replace("<style>", "<style>" + UI_CSS, 1)
            .replace("__LANG__", language)
            .replace("__COPY__", json.dumps(_COPY, ensure_ascii=False))
            .replace("__AFTER__", str(after))
            .replace("__LATEST_DATE__", json.dumps(latest_date)))


_PAGE = r"""<!doctype html><html lang="__LANG__"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NeuroDaily · 神通寰宇</title>
<style>
*{box-sizing:border-box}body{margin:0;height:100dvh;display:flex;flex-direction:column;background:#0b0b0c;color:#ededf2;font:14px -apple-system,Segoe UI,sans-serif}
button{font:inherit;white-space:nowrap;color:inherit;border:1px solid #3a3a40;background:#202024;border-radius:6px;padding:6px 9px;cursor:pointer}
button:hover{background:#33333a}button:focus-visible{outline:2px solid #67dafa;outline-offset:2px}
html,body{height:100%;overflow:hidden}
#tabs{display:flex;overflow-x:auto;flex-shrink:0;min-height:41px;padding:5px 8px 0;gap:3px;border-bottom:1px solid #333338;background:#111114}
.tab{display:flex;align-items:center;gap:2px;border-bottom:2px solid transparent}.tab:has([aria-selected=true]){border-color:#67dafa;background:#23232a}
.tab button{background:transparent;border:0;padding:5px 8px}.tab button:hover{background:#34343c}.tab .close{font-size:16px;color:#adadb9}
#panes{flex:1;min-height:0}iframe{border:0;width:100%;height:100%;background:#0b0b0c}iframe[hidden]{display:none}
</style></head><body>
<div id="tabs" role="tablist"></div><main id="panes"></main>
<script>
(() => {
  const translations = __COPY__;
  let language = document.documentElement.lang;
  let scanAfter = __AFTER__;
  let busy = false;
  let selected;
  let serial = 0;
  const tabs = [];
  const announced = new Set();
  const pendingReports = new Map();
  const tablist = document.getElementById('tabs');
  const panes = document.getElementById('panes');
  const pinned = ['/', '/history', '/run', '/settings', '/agent'];
  const word = key => translations[language][key];
  const localUrl = path => new URL(path, location.origin);
  const route = url => url.origin === location.origin &&
    /^(\/|\/settings|\/billing|\/archive|\/agent|\/run|\/history(?:\/compare|\/\d+(?:\/report)?)?|\/report\/latest|\/reports\/[^/]+)$/.test(url.pathname);

  function title(path) {
    const pathname = localUrl(path).pathname;
    if (pathname === '/settings') return word('settings');
    if (pathname === '/billing') return word('billing');
    if (pathname === '/archive') return word('archive');
    if (pathname === '/agent') return word('agent');
    if (pathname === '/run') return word('run');
    if (pathname === '/history' || pathname === '/history/compare') return word('history');
    const run = pathname.match(/^\/history\/(\d+)(\/report)?$/);
    if (run) return word('report');
    return word('dashboard');
  }

  function labels() {
    tablist.setAttribute('aria-label', word('tabs'));
    tabs.forEach(tab => {
      tab.button.textContent = [tab.date, title(tab.path)].filter(Boolean).join(' · ');
      tab.iframe.title = tab.button.textContent;
      tab.close?.setAttribute('aria-label', `${word('close')} ${tab.button.textContent}`);
    });
  }

  function sortTabs() {
    const rank = path => pinned.indexOf(path);
    tabs.sort((a, b) => {
      const pa = rank(a.path), pb = rank(b.path);
      if (pa !== -1 || pb !== -1) return (pa === -1 ? 99 : pa) - (pb === -1 ? 99 : pb);
      return (a.date || '9999-99-99').localeCompare(b.date || '9999-99-99') || a.order - b.order;
    });
    // Reorder only the tab strip. Moving iframes would detach the active frame
    // and break WebDriver/native dialogs.
    tabs.forEach(tab => tablist.append(tab.group));
  }

  function activate(tab) {
    selected = tab;
    tabs.forEach(item => {
      const current = item === tab;
      item.iframe.hidden = !current;
      item.button.setAttribute('aria-selected', String(current));
      item.button.tabIndex = current ? 0 : -1;
    });
    if (!tab.iframe.hasAttribute('src')) refresh(tab);
  }

  function refresh(tab) {
    const url = localUrl(tab.path);
    for (const [key, value] of Object.entries(tab.agentContext || {})) url.searchParams.set(key, value);
    url.searchParams.set('ui', '1');
    tab.iframe.src = url.href;
  }

  function agentContext(url) {
    const raw = url.searchParams.get('history_run_id') || '';
    const id = Number(raw);
    if (!/^[1-9][0-9]*$/.test(raw) || !Number.isSafeInteger(id)) return null;
    const source = url.searchParams.get('source');
    const record = url.searchParams.get('record');
    return {
      history_run_id: id,
      ...(source && source.length <= 160 ? {source} : {}),
      ...(/^[a-f0-9]{64}$/.test(record || '') ? {record} : {})
    };
  }

  function notifyAgent(tab) {
    if (tab.agentContext) {
      tab.iframe.contentWindow?.postMessage({type: 'nd-agent-context', context: tab.agentContext}, location.origin);
    }
  }

  function openTab(path, select = true) {
    const url = localUrl(path);
    const context = url.pathname === '/agent' ? agentContext(url) : null;
    if (url.pathname === '/agent') path = '/agent';
    const existing = tabs.find(tab => tab.path === path);
    if (existing) {
      if (context) existing.agentContext = context;
      if (select) activate(existing);
      if (context) notifyAgent(existing);
      return existing;
    }
    const id = ++serial;
    const group = document.createElement('div');
    group.className = 'tab';
    group.setAttribute('role', 'presentation');
    const button = document.createElement('button');
    button.type = 'button';
    button.id = `tab-${id}`;
    button.setAttribute('role', 'tab');
    button.setAttribute('aria-controls', `pane-${id}`);
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'close';
    close.textContent = '×';
    const iframe = document.createElement('iframe');
    iframe.id = `pane-${id}`;
    iframe.setAttribute('aria-labelledby', button.id);
    const fixed = pinned.includes(path);
    const tab = {path, group, iframe, button, agentContext:context, close:fixed ? null : close,
      date:path === '/' ? __LATEST_DATE__ : '', order:id};
    button.setAttribute('aria-selected', 'false');
    button.tabIndex = -1;
    iframe.hidden = true;
    button.addEventListener('click', () => activate(tab));
    close.addEventListener('click', () => {
      const index = tabs.indexOf(tab);
      tabs.splice(index, 1);
      group.remove();
      iframe.remove();
      if (selected !== tab) return;
      if (tabs.length) activate(tabs[Math.min(index, tabs.length - 1)]);
      else openTab('/settings');
    });
    iframe.addEventListener('load', () => {
      connect(iframe);
      notifyAgent(tab);
      const date = iframe.contentDocument?.querySelector('meta[name="nd-report-date"]')?.content;
      if (/^\d{4}-\d{2}-\d{2}$/.test(date || '')) tab.date = date;
      labels();
      sortTabs();
    });
    group.append(button);
    if (!fixed) group.append(close);
    tabs.push(tab);
    tablist.append(group);
    panes.append(iframe);
    labels();
    sortTabs();
    if (select) {
      activate(tab);
      group.scrollIntoView({block: 'nearest', inline: 'nearest'});
    }
    return tab;
  }

  function connect(iframe) {
    const doc = iframe.contentDocument;
    if (!doc) return;
    doc.defaultView.addEventListener('click', event => {
      if (event.defaultPrevented || event.button !== 0) return;
      const control = event.target.closest?.('#runNow, #cancel, a[href]');
      if (!control) return;
      if (control.tagName === 'BUTTON') {
        if (control.disabled) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        openTab(control.id === 'runNow' ? '/run' : '/settings');
        return;
      }
      if (control.getAttribute('href').startsWith('#')) return;
      const target = new URL(control.href);
      if (!['http:', 'https:'].includes(target.protocol)) return;
      if (control.hasAttribute('download')) {
        if (target.origin !== location.origin) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        const download = document.createElement('a');
        if (target.pathname === '/api/config/export') target.searchParams.set('language', language);
        download.href = target.href;
        download.download = control.download;
        document.body.append(download);
        download.click();
        download.remove();
        return;
      }
      if (route(target) || target.origin !== location.origin) {
        event.preventDefault();
        event.stopImmediatePropagation();
        if (route(target)) {
          target.searchParams.delete('ui');
          openTab(`${target.pathname}${target.search}${target.hash}`);
        } else if (window.__TAURI_INTERNALS__ || window.__TAURI__) {
          window.location.assign(target.href);
        } else {
          window.open(target.href, '_blank', 'noopener,noreferrer');
        }
      }
    }, true);
    doc.addEventListener('submit', event => {
      const form = event.target;
      const target = new URL(form.action);
      if (target.origin !== location.origin || target.pathname !== '/history/compare') return;
      event.preventDefault();
      openTab(`${target.pathname}?${new URLSearchParams(new FormData(form))}`);
    }, true);
  }

  function showReport(id) {
    if (announced.has(id)) return;
    announced.add(id);
    openTab(`/history/${id}/report`);
    tabs.filter(tab => tab.path === '/' && tab.iframe.hasAttribute('src')).forEach(refresh);
  }

  function updateReport(task) {
    if (!task?.report_ready) return;
    showReport(task.id);
    const revision = task.report_revision || 1;
    const previous = pendingReports.get(task.id);
    if (previous && revision > previous) {
      tabs.filter(tab => tab.path === `/history/${task.id}/report` ||
                         (tab.path === '/' && tab.iframe.hasAttribute('src'))).forEach(refresh);
    }
    if (task.status === 'running' && revision === 1) pendingReports.set(task.id, revision);
    else pendingReports.delete(task.id);
  }

  async function checkTasks() {
    if (busy) return;
    busy = true;
    try {
      const response = await fetch(`/api/ui/reports?after=${scanAfter}`, {cache: 'no-store'});
      if (response.ok) {
        for (const task of (await response.json()).reports) {
          updateReport(task);
          scanAfter = task.id;
        }
      }
      for (const id of pendingReports.keys()) {
        const response = await fetch(`/api/history/${id}?summary=1`, {cache: 'no-store'});
        if (response.ok) updateReport(await response.json());
        else if (response.status === 404) pendingReports.delete(id);
      }
    } catch (_) { /* Keep the current tabs through a temporary sidecar error. */ }
    finally { busy = false; }
  }

  tablist.addEventListener('keydown', event => {
    const direction = {ArrowLeft: -1, ArrowRight: 1}[event.key];
    if (!direction) return;
    const index = (tabs.indexOf(selected) + direction + tabs.length) % tabs.length;
    event.preventDefault();
    activate(tabs[index]);
    tabs[index].button.focus();
  });
  window.addEventListener('message', event => {
    if (event.origin !== location.origin || !tabs.some(tab => tab.iframe.contentWindow === event.source)) return;
    const data = event.data;
    if (data?.type === 'nd-language' && Object.hasOwn(translations, data.language)) {
      language = data.language;
      document.documentElement.lang = language;
      labels();
      tabs.filter(tab => tab.iframe.hasAttribute('src')).forEach(refresh);
    }
    if (data?.type === 'nd-report' && Number.isSafeInteger(data.taskId) && data.taskId > 0) {
      updateReport({id:data.taskId, report_ready:true, status:data.status, report_revision:data.revision});
    }
    if (data?.type === 'nd-navigate' && data.path === '/run') openTab('/run');
    if (data?.type === 'nd-agent-config-changed' &&
        tabs.some(tab => tab.path === '/agent' && tab.iframe.contentWindow === event.source)) {
      const settings = tabs.find(tab => tab.path === '/settings')?.iframe.contentWindow;
      settings?.ndRefreshSearchSettings?.().catch(() => {});
    }
    if (data?.type === 'nd-agent-clear-context' &&
        tabs.some(tab => tab.path === '/agent' && tab.iframe.contentWindow === event.source)) {
      tabs.find(tab => tab.path === '/agent').agentContext = null;
    }
  });
  pinned.forEach(path => openTab(path, false));
  openTab('/settings');
  checkTasks();
  setInterval(checkTasks, 2000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) checkTasks(); });
})();
</script></body></html>"""
