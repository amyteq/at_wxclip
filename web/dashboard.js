/**
 * The dashboard's whole front end. Plain DOM, no framework, no build step, no CDN - it is
 * served from localhost next to the files it lists and should keep working offline.
 *
 * Two rules it does not get to break:
 *
 * 1. `decode_key` is text, always. It is a 64-bit integer, so Number() or any arithmetic
 *    on it silently rounds it (13835058055282163712 -> 13835058055282164000) and the
 *    keystream would be unrelated. It arrives as a JSON string, goes into textContent,
 *    and is never converted. Nothing here needs its value.
 * 2. Captured text - a clip's description, an author's nickname, a file name - is written
 *    with textContent or createElement, never innerHTML. It comes from a WeChat page.
 */

const POLL_BUSY = 1000;
const POLL_IDLE = 3000;
const BUSY_STATES = ["queued", "running"];

const STATE_LABEL = {
  queued: "排队中",
  running: "下载中",
  done: "完成",
  failed: "失败",
  skipped: "已存在",
};

const el = (id) => document.getElementById(id);
let timer = null;
let pending = new Set();

/** One cell, with its text set safely. */
function cell(row, text, className) {
  const td = document.createElement("td");
  if (className) td.className = className;
  td.textContent = text === null || text === undefined ? "" : String(text);
  row.appendChild(td);
  return td;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function showError(message) {
  const box = el("error");
  box.textContent = message;
  box.hidden = !message;
}

let generation = 0;

async function poll() {
  const current = ++generation;
  let state;
  try {
    const response = await fetch("/api/state", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state = await response.json();
    if (current !== generation) return;
    showError("");
  } catch (err) {
    if (current !== generation) return;
    showError(`读不到面板状态：${err.message}。wx-dlh serve 还在跑吗？`);
    schedule(POLL_IDLE);
    return;
  }
  const active = await render(state, current);
  if (current !== generation) return;
  const busy = active || state.jobs.some((job) => BUSY_STATES.includes(job.state));
  schedule(busy ? POLL_BUSY : POLL_IDLE);
}

function schedule(delay) {
  clearTimeout(timer);
  timer = setTimeout(poll, delay);
}

function render(state, current) {
  renderStatus(state);
  renderMedia(state.media);
  renderJobs(state.jobs);
  return updateFiles(state, current);
}

function renderStatus(state) {
  const up = state.proxy.listening;
  el("proxy-dot").className = `dot ${up ? "up" : "down"}`;
  el("proxy-text").textContent = up
    ? `代理在 ${state.proxy.host}:${state.proxy.port}`
    : `代理没在跑（${state.proxy.host}:${state.proxy.port}）`;
  el("proxy-hint").hidden = up;
  el("proxy-command").textContent = state.proxy.command;

  el("media-count").textContent = state.media.length;
  el("file-count").textContent = state.downloads.filter((f) => !f.partial).length;
  el("version").textContent = `wx-dlh ${state.version}`;
  el("capture-dir").textContent = state.capture_dir;
  el("log-count").textContent = state.logs.length ? `（${state.logs.length} 份日志）` : "（还没有日志）";
  el("download-dir").textContent = state.download_dir;
}

function renderMedia(media) {
  const body = el("media");
  clear(body);
  el("media-empty").hidden = media.length > 0;

  media.forEach((item, index) => {
    const row = document.createElement("tr");
    cell(row, index, "num");
    cell(row, item.capture_time || "未知", "muted");

    const what = cell(row, "");
    const title = document.createElement("div");
    title.className = "title";
    title.textContent =
      item.description || (item.liteapp ? "来自 liteapp，可能是微信预加载的视频" : "(无说明)");
    what.appendChild(title);
    if (item.nickname) {
      const who = document.createElement("div");
      who.className = "muted";
      who.textContent = item.nickname;
      what.appendChild(who);
    }

    cell(row, item.human_size || "未知", "num");

    // Text, never a number - see the header of this file.
    const key = cell(row, item.decode_key || "-", "mono");
    if (!item.decode_key_ok) {
      const bad = document.createElement("span");
      bad.className = "badge bad";
      bad.textContent = "不是数字串";
      key.append(" ", bad);
    }

    const url = cell(row, item.url, "mono url");
    url.title = item.url;

    const actions = cell(row, "");
    if (item.downloaded) {
      const done = document.createElement("span");
      done.className = "badge";
      done.textContent = "已下载";
      actions.appendChild(done);
    }
    const button = document.createElement("button");
    button.textContent = item.downloaded ? "重新下载" : "下载";
    button.disabled = !item.decode_key_ok || pending.has(item.url);
    button.addEventListener("click", () => download(item, button));
    actions.appendChild(button);

    body.appendChild(row);
  });
}

async function download(item, button) {
  button.disabled = true;
  pending.add(item.url);
  try {
    const response = await fetch("/api/download", {
      method: "POST",
      headers: { "content-type": "application/json" },
      // The url of a captured entry is the only thing the server accepts here; it
      // refuses anything it did not capture itself.
      body: JSON.stringify({ url: item.url, overwrite: item.downloaded }),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
    showError("");
  } catch (err) {
    showError(`下载没能开始：${err.message}`);
    button.disabled = false;
  } finally {
    pending.delete(item.url);
  }
  schedule(POLL_BUSY);
}

function renderJobs(jobs) {
  const body = el("jobs");
  clear(body);
  el("jobs-empty").hidden = jobs.length > 0;

  for (const job of jobs) {
    const row = document.createElement("tr");
    cell(row, job.name, "mono");

    const status = cell(row, STATE_LABEL[job.state] || job.state);
    if (job.state === "failed" && job.error) {
      status.className = "muted";
      status.textContent = `${STATE_LABEL.failed}：${job.error}`;
    }
    if (job.state === "done" && job.looks_like_mp4 === false) {
      const bad = document.createElement("span");
      bad.className = "badge bad";
      bad.textContent = "头部不是 mp4，key 可能不对";
      status.append(" ", bad);
    }

    const progress = cell(row, "");
    if (job.fraction === null) {
      progress.textContent = job.state === "running" ? "大小未知" : "";
    } else {
      const bar = document.createElement("div");
      bar.className = "bar";
      const fill = document.createElement("i");
      fill.style.width = `${(job.fraction * 100).toFixed(1)}%`;
      bar.appendChild(fill);
      progress.appendChild(bar);
    }

    cell(row, job.human_downloaded, "num");
    body.appendChild(row);
  }
}

async function showPictures(file) {
  el("video").pause();
  el("player").hidden = true;
  const viewer = el("pictures");
  clear(viewer);
  const title = document.createElement("h3");
  title.textContent = file.title || file.name;
  const transcript = document.createElement("pre");
  transcript.textContent = "正在读取文字…";
  viewer.append(title, transcript);
  const prefix = `/pictures/${file.sha256}/`;
  for (let page = 1; page <= file.page_count; page++) {
    const image = document.createElement("img");
    image.src = prefix + page;
    image.alt = `第 ${page} 页，共 ${file.page_count} 页`;
    image.loading = "lazy";
    viewer.appendChild(image);
  }
  viewer.hidden = false;
  viewer.scrollIntoView({ block: "start" });
  try {
    const response = await fetch(prefix + "text", { cache: "no-store" });
    if (!response.ok) throw new Error();
    transcript.textContent = (await response.text()) || "未识别到文字。";
  } catch {
    transcript.textContent = "读取文字失败，请检查本地图文目录。";
  }
}

function renderFiles(files, progress) {
  const body = el("files");
  clear(body);
  el("files-empty").hidden = files.length > 0;

  for (const file of files) {
    const row = document.createElement("tr");
    const name = cell(row, file.title || file.name, file.title ? "title" : "mono");
    if (file.title) {
      const detail = document.createElement("div");
      detail.className = "muted mono";
      detail.textContent = file.name;
      name.appendChild(detail);
    }
    cell(row, file.author || "–");
    cell(row, file.card_date || "–");
    const pictures = file.kind === "pictures";
    const duration = file.duration_s ? `${Number(file.duration_s.toFixed(2))} 秒` : "–";
    cell(row, pictures ? "不适用" : duration, "num");
    cell(row, file.source || "–");
    if (file.partial) {
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = "未完成，可续传";
      name.append(" ", badge);
    }
    cell(row, file.human_size, "num");
    cell(row, file.modified.replace("T", " ").replace("+00:00", " UTC"), "muted");

    const actions = cell(row, "");
    if (pictures) {
      const view = document.createElement("button");
      view.textContent = `查看图文（${file.page_count} 页）`;
      view.addEventListener("click", () => showPictures(file));
      actions.appendChild(view);
    } else if (!file.partial) {
      const href = `/files/${encodeURIComponent(file.name)}`;
      const play = document.createElement("button");
      play.textContent = "播放";
      play.addEventListener("click", () => {
        el("pictures").hidden = true;
        el("player").hidden = false;
        el("video").src = href;
        el("video").scrollIntoView({ block: "nearest" });
      });
      const save = document.createElement("a");
      save.href = href;
      save.download = file.name;
      save.textContent = "另存为";
      actions.append(play, " ", save);
    }
    body.appendChild(row);
    if (progress && file.video_id) {
      renderProgress(body, file, progress[file.video_id]);
    }
  }
}


const PAGE_SIZE = 50;
const STATUS = {
  new: "未运行", unavailable: "状态不可用", pending: "等待", running: "运行中",
  success: "成功", failed: "失败", skipped: "跳过", interrupted: "中断",
};
const REASON = {
  "nonzero exit": "程序以非零退出码结束",
  "missing artifacts": "缺少产物",
  timeout: "超时",
  "cannot start or isolate step": "无法启动或隔离步骤",
  "cleanup unconfirmed": "无法确认进程已结束",
  "previous step failed": "前一步失败",
  "runner exited": "运行进程已退出",
};
const MANUAL = {
  pending: "面板请求等待中", running: "面板请求运行中",
  failed: "面板请求失败，请检查文件和流水线配置后重新选择",
  blocked: "面板请求受阻，请查看本机的 blocked.log 并核对进程",
};
const selected = new Set();
const expanded = new Map();
let pageIndex = 0;
let submitting = false;
let toolbar;
let lastPage;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function action(label, handler) {
  const button = element("button", label);
  button.addEventListener("click", handler);
  return button;
}

function notice(id, text) {
  el(id).textContent = text || "";
  el(id).hidden = !text;
}

function updateSelection() {
  if (!toolbar) return;
  toolbar.count.textContent = "已选 " + selected.size + " 个视频";
  toolbar.resume.disabled = toolbar.force.disabled = submitting || !selected.size;
  toolbar.select.disabled = submitting;
}

function setupToolbar(names) {
  const select = element("select");
  const label = element("label", "运行流水线 ");
  for (const name of names) select.appendChild(element("option", name));
  select.value = names[0];
  label.appendChild(select);
  const resume = action("续跑", () => submitWorkflow("resume"));
  const force = action("全部重跑", () => submitWorkflow("force"));
  const count = element("span");
  const reset = action("清空选择", () => {
    selected.clear();
    if (lastPage) lastPage.files = null;
    updateSelection();
    poll();
  });
  const controls = element("div", "", "row");
  controls.append(label, count, reset, resume, force);

  function changePage(delta) {
    pageIndex += delta;
    poll();
  }
  const prev = action("上一页", () => changePage(-1));
  const next = action("下一页", () => changePage(1));
  const pageNumber = element("span");
  const pages = element("div", "", "row");
  pages.append(prev, pageNumber, next);
  const tools = el("workflow-tools");
  clear(tools);
  tools.append(controls, element("div",
    "按勾选顺序处理。续跑会复用可用的成功步骤，全部重跑会另开一轮。重复调用外部服务可能再次收费。",
    "muted"), pages);
  toolbar = { names, select, count, resume, force, pages, prev, next, pageNumber };
}

async function submitWorkflow(mode) {
  if (submitting || !selected.size) return;
  submitting = true;
  const videos = [...selected];
  const pipeline = toolbar.select.value;
  updateSelection();
  notice("workflow-message", "正在提交…");
  try {
    const response = await fetch("/api/workflow", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ videos, pipeline, mode }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "HTTP " + response.status);
    notice("workflow-message", "已受理 " + videos.length + " 个视频，进度将在下方更新。");
    for (const id of videos) selected.delete(id);
    if (lastPage) lastPage.files = null;
  } catch (err) {
    notice("workflow-message", "提交失败：" + err.message);
  } finally {
    submitting = false;
    updateSelection();
    schedule(POLL_BUSY);
  }
}

async function updateFiles(state, current) {
  const names = state.pipelines;
  const files = state.downloads;
  notice("workflow-config", state.workflow_error);
  el("workflow-tools").hidden = !names;
  el("local").className = names ? "scroll paged" : "scroll";
  if (!names) {
    toolbar = lastPage = null;
    selected.clear();
    expanded.clear();
    pageIndex = 0;
    notice("workflow-read", "");
    notice("workflow-message", "");
    renderFiles(files);
    return false;
  }

  if (!toolbar || JSON.stringify(names) !== JSON.stringify(toolbar.names)) setupToolbar(names);
  const valid = new Set(files.map(f => f.video_id));
  for (const id of selected) {
    if (!valid.has(id)) {
      selected.delete(id);
      notice("workflow-message", "文件或配置已变更，已清除失效的选择，请重新勾选。");
    }
  }
  updateSelection();
  const pages = Math.max(1, Math.ceil(files.length / PAGE_SIZE));
  pageIndex = Math.min(pages - 1, Math.max(0, pageIndex));
  toolbar.pages.hidden = pages === 1;
  toolbar.pageNumber.textContent = "第 " + (pageIndex + 1) + " / " + pages + " 页";
  toolbar.prev.disabled = !pageIndex;
  toolbar.next.disabled = pageIndex === pages - 1;
  const page = files.slice(pageIndex * PAGE_SIZE, (pageIndex + 1) * PAGE_SIZE);
  const ids = page.map(f => f.video_id).filter(Boolean);
  let progress = {};
  try {
    if (ids.length) {
      const response = await fetch("/api/workflow/state?ids=" + ids.join(","), { cache: "no-store" });
      if (!response.ok) throw new Error();
      progress = await response.json();
    }
    if (current !== generation) return;
    notice("workflow-read", "");
  } catch {
    if (current !== generation) return;
    notice("workflow-read", "暂时读不到流水线进度，正在等待下一次刷新。");
    for (const id of ids) {
      if (lastPage?.progress[id]) progress[id] = lastPage.progress[id];
    }
  }
  for (const [key, entry] of expanded) {
    const record = progress[entry.id]?.[entry.name];
    if (!record?.steps.length) expanded.delete(key);
  }
  const listing = JSON.stringify(page);
  const summary = JSON.stringify(progress);
  if (lastPage?.files !== listing || lastPage?.summary !== summary) {
    renderFiles(page, progress);
    lastPage = { files: listing, summary, progress };
  }
  return Object.values(progress).some(row => Object.values(row).some(record =>
    record.status === "running" || ["pending", "running"].includes(record.manual)));
}

function renderProgress(body, file, records) {
  const id = file.video_id;
  const row = element("tr");
  const panel = cell(row, "", "workflow");
  panel.colSpan = 8;
  body.appendChild(row);
  const label = element("label");
  const check = element("input");
  check.type = "checkbox";
  check.checked = selected.has(id);
  check.addEventListener("change", () => {
    if (check.checked) selected.add(id);
    else selected.delete(id);
    updateSelection();
  });
  label.append(check, "选择此视频");
  check.ariaLabel = "选择视频 " + file.name;
  panel.appendChild(label);
  for (const name of toolbar.names) {
    const record = records?.[name] || { status: "unavailable", steps: [] };
    const group = element("div");
    const heading = element("div", "", "row");
    heading.appendChild(element("strong", name));
    if (record.manual) heading.appendChild(element("span", MANUAL[record.manual], "warning"));
    const prefix = record.manual ? "已记录进度：" : "";
    heading.appendChild(element("span", prefix + STATUS[record.status]));
    group.appendChild(heading);
    panel.appendChild(group);
    if (!record.steps.length) continue;
    const steps = element("ol");
    for (const step of record.steps) {
      const reason = step.reason ? " · " + (REASON[step.reason] || step.reason) : "";
      steps.appendChild(element("li", step.name + " · " + STATUS[step.status] + reason,
        step.status === "failed" ? "warning" : ""));
    }
    group.appendChild(steps);
    const key = id + "/" + name;
    const box = element("div");
    function load() {
      const node = element("div", "", "detail");
      const entry = { id, name, revision: record.revision, node };
      expanded.set(key, entry);
      display();
      return readDetail(key, entry, record.steps);
    }
    const toggle = action("", () => {
      if (!expanded.has(key)) return load();
      expanded.delete(key);
      display();
    });
    function display() {
      clear(box);
      const entry = expanded.get(key);
      toggle.textContent = entry ? "收起详情" : "详情 · 日志和文字";
      toggle.ariaLabel = toggle.textContent + " " + file.name + " " + name;
      if (!entry) return;
      if (entry.revision !== record.revision) {
        // Invalidate the previous request without fetching details on a poll.
        expanded.set(key, { id, name, revision: record.revision });
      }
      const current = expanded.get(key);
      if (current.node) box.appendChild(current.node);
      else box.append("进度已变更。", action("刷新详情", load));
    }
    heading.appendChild(toggle);
    group.appendChild(box);
    display();
  }
}

async function readDetail(key, entry, steps) {
  const { id, name, revision, node } = entry;
  node.textContent = "正在读取详情…";
  try {
    const path = "/api/workflow/detail?video=" + id + "&pipeline=" + encodeURIComponent(name);
    const response = await fetch(path, { cache: "no-store" });
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (expanded.get(key) !== entry) return;
    if (data.revision !== revision) {
      node.textContent = "进度已变更，请重新查看详情。";
      return;
    }
    node.textContent = "";
    node.appendChild(element("strong", "步骤日志"));
    steps.forEach((step, index) => {
      const log = data.logs[index];
      const fields = log ? [
        STATUS[log.status] || log.status, "开始 " + (log.started_at ?? "—"),
        "结束 " + (log.finished_at ?? "—"), "原因 " + (REASON[log.reason] || log.reason || "—"),
        "退出码 " + (log.exit_code ?? "—"),
      ].join(" · ") : "日志不可用";
      node.appendChild(element("p", step.name + " · " + fields));
    });
    node.appendChild(element("strong", "本轮文字结果"));
    if (!data.results.length) node.appendChild(element("p", "无可用结果"));
    for (const result of data.results) {
      node.append(element("p", result.name, "mono"), element("pre", result.text));
    }
  } catch {
    if (expanded.get(key) === entry) node.textContent = "详情不可用，请稍后重新查看。";
  }
}

poll();
