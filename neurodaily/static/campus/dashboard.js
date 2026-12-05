"use strict";

const settings = document.getElementById("settings");
const settingsStatus = document.getElementById("settings-status");
const runStatus = document.getElementById("run-status");
const save = document.getElementById("save");
const run = document.getElementById("run");
const demo = document.getElementById("demo");
const reports = document.getElementById("reports");
let refreshTimer;

async function api(path, method = "GET", body) {
  const response = await fetch(path, {
    method,
    headers: body === undefined ? {} : {"Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401) {
    window.location.assign("/");
    throw new Error("请重新登录。");
  }
  if (!response.ok) {
    const error = (await response.json().catch(() => ({}))).detail;
    const message = Array.isArray(error) ? error.map(item => item.msg).join("。") : error;
    throw new Error(message || "请求失败，请重试。");
  }
  return response.json();
}

async function refreshReports(delay = 2500) {
  clearTimeout(refreshTimer);
  try {
    const result = await api("/api/reports");
    run.disabled = demo.disabled = result.running;
    runStatus.textContent = result.running ? "检索进行中…" :
      result.status === "failed" ? "上次运行失败，可以重试。" :
      result.status === "completed" ? "日报已生成。" : "暂无运行记录。";
    reports.replaceChildren(...result.reports.map(filename => {
      const row = document.createElement("li");
      const link = document.createElement("a");
      link.href = "/reports/" + encodeURIComponent(filename);
      const timestamp = filename.slice("neurodaily_campus_".length).slice(0, 16);
      const date = new Date(timestamp.replace(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/, "$1-$2-$3T$4:$5:$6Z"));
      link.textContent = new Intl.DateTimeFormat("zh-CN", {
        dateStyle: "medium", timeStyle: "medium", timeZone: "Asia/Shanghai",
      }).format(date) + (filename.endsWith("-demo.html") ? " 样例日报" : " 日报");
      row.append(link);
      return row;
    }));
    if (result.running) refreshTimer = setTimeout(refreshReports, delay);
  } catch (error) {
    runStatus.textContent = error.message;
    refreshTimer = setTimeout(refreshReports, 5000);
  }
}

settings.addEventListener("submit", async event => {
  event.preventDefault();
  save.disabled = true;
  const form = new FormData(settings);
  try {
    await api("/api/settings", "PUT", {
      preset: form.get("preset"),
      keywords: form.get("keywords").split(/\r?\n/).map(term => term.trim()).filter(Boolean),
      query: form.get("query"),
      language: form.get("language"),
    });
    settingsStatus.textContent = "设置已保存。";
  } catch (error) {
    settingsStatus.textContent = error.message;
  } finally {
    save.disabled = false;
  }
});

for (const button of [run, demo]) {
  button.addEventListener("click", async () => {
    run.disabled = demo.disabled = true;
    runStatus.textContent = "正在提交…";
    try {
      await api("/api/run", "POST", {demo: button === demo});
      await refreshReports();
    } catch (error) {
      runStatus.textContent = error.message;
      run.disabled = demo.disabled = false;
    }
  });
}

document.getElementById("logout").addEventListener("click", async () => {
  const response = await fetch("/auth/logout", {method: "POST"});
  if (response.ok) window.location.assign("/");
  else settingsStatus.textContent = "退出失败，请重试。";
});

api("/api/settings").then(value => {
  for (const name of ["preset", "query", "language"]) settings.elements[name].value = value[name];
  settings.elements.keywords.value = value.keywords.join("\n");
  save.disabled = false;
}).catch(error => { settingsStatus.textContent = error.message; });
refreshReports();
