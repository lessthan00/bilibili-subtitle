"use strict";

// Zero-innerHTML DOM helper — all dynamic content is inserted via text nodes.
function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs && typeof attrs === "object") {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "className") {
        node.className = String(v);
      } else if (k === "text") {
        node.textContent = String(v);
      } else if (k === "checked") {
        node.checked = Boolean(v);
      } else if (k === "dataset" && typeof v === "object") {
        for (const [dk, dv] of Object.entries(v)) {
          node.dataset[dk] = String(dv);
        }
      } else if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2).toLowerCase(), v);
      } else if (v === true) {
        node.setAttribute(k, "");
      } else {
        node.setAttribute(k, String(v));
      }
    }
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    if (child instanceof Node) {
      node.appendChild(child);
    } else {
      node.appendChild(document.createTextNode(String(child)));
    }
  }
  return node;
}

function clearChildren(node) {
  while (node.firstChild) {
    node.removeChild(node.firstChild);
  }
}

const SOURCE_TYPE_LABELS = {
  season: "合集",
  series: "系列",
  video: "视频/多P",
};

const VIDEO_STATUS_LABELS = {
  pending: { text: "待抓", cls: "badge" },
  fetched: { text: "已提取", cls: "badge badge-ok" },
  no_subtitle: { text: "无字幕", cls: "badge badge-warn" },
  failed: { text: "失败", cls: "badge badge-danger" },
  skipped: { text: "跳过", cls: "badge" },
};

const JOB_STATUS_LABELS = {
  queued: { text: "排队中", cls: "badge" },
  running: { text: "抓取中", cls: "badge badge-accent" },
  paused_auth: { text: "需更新 Cookie", cls: "badge badge-warn" },
  paused_rate_limit: { text: "触发限流已暂停", cls: "badge badge-warn" },
  cancelled: { text: "已取消", cls: "badge" },
  completed: { text: "已完成", cls: "badge badge-ok" },
  failed: { text: "任务失败", cls: "badge badge-danger" },
};

const COOKIE_SOURCE_LABELS = {
  file: "本地 0600 文件",
  env: "环境变量 BILIBILI_COOKIE",
  none: "未配置",
};

const state = {
  collections: [],
  activeCollection: null,
  selectedVideoIds: new Set(),
  activeVideoId: null,
  activeVideoDetail: null,
  activeTrackLan: "",
  previewFormat: "md",
  cookieStatus: null,
  activeJob: null,
  eventSource: null,
  toastTimer: null,
  confirmDeleteColId: null,
};

const dom = {
  cookieStatusBtn: document.getElementById("cookieStatusBtn"),
  cookieDot: document.getElementById("cookieDot"),
  cookieSummaryText: document.getElementById("cookieSummaryText"),
  searchForm: document.getElementById("searchForm"),
  searchInput: document.getElementById("searchInput"),
  searchClearBtn: document.getElementById("searchClearBtn"),
  historyCount: document.getElementById("historyCount"),
  collectionsList: document.getElementById("collectionsList"),

  resolveForm: document.getElementById("resolveForm"),
  urlInput: document.getElementById("urlInput"),
  resolveBtn: document.getElementById("resolveBtn"),
  openCookieModalBtn: document.getElementById("openCookieModalBtn"),
  toastBanner: document.getElementById("toastBanner"),

  emptyView: document.getElementById("emptyView"),
  searchView: document.getElementById("searchView"),
  searchTitle: document.getElementById("searchTitle"),
  searchMeta: document.getElementById("searchMeta"),
  searchResults: document.getElementById("searchResults"),
  exitSearchBtn: document.getElementById("exitSearchBtn"),

  collectionView: document.getElementById("collectionView"),
  colTypeBadge: document.getElementById("colTypeBadge"),
  colTitle: document.getElementById("colTitle"),
  colOwner: document.getElementById("colOwner"),
  colSourceLink: document.getElementById("colSourceLink"),
  colStats: document.getElementById("colStats"),
  refreshCollectionBtn: document.getElementById("refreshCollectionBtn"),
  deleteCollectionBtn: document.getElementById("deleteCollectionBtn"),
  seasonBanner: document.getElementById("seasonBanner"),
  seasonBannerText: document.getElementById("seasonBannerText"),
  expandSeasonBtn: document.getElementById("expandSeasonBtn"),

  jobCard: document.getElementById("jobCard"),
  jobStatusBadge: document.getElementById("jobStatusBadge"),
  jobProgressText: document.getElementById("jobProgressText"),
  jobCurrentItem: document.getElementById("jobCurrentItem"),
  jobCookieBtn: document.getElementById("jobCookieBtn"),
  jobRetryBtn: document.getElementById("jobRetryBtn"),
  jobCancelBtn: document.getElementById("jobCancelBtn"),
  jobProgressBar: document.getElementById("jobProgressBar"),
  jobCountsLine: document.getElementById("jobCountsLine"),
  jobErrorLine: document.getElementById("jobErrorLine"),

  selectAllBtn: document.getElementById("selectAllBtn"),
  invertSelectBtn: document.getElementById("invertSelectBtn"),
  selectPendingBtn: document.getElementById("selectPendingBtn"),
  startJobBtn: document.getElementById("startJobBtn"),
  retryFailedBtn: document.getElementById("retryFailedBtn"),
  zipFormatSelect: document.getElementById("zipFormatSelect"),
  exportZipBtn: document.getElementById("exportZipBtn"),
  masterCheckbox: document.getElementById("masterCheckbox"),
  videosTableBody: document.getElementById("videosTableBody"),

  previewEmpty: document.getElementById("previewEmpty"),
  previewContent: document.getElementById("previewContent"),
  previewTitle: document.getElementById("previewTitle"),
  previewSubmeta: document.getElementById("previewSubmeta"),
  trackSelect: document.getElementById("trackSelect"),
  formatTabs: document.getElementById("formatTabs"),
  previewFilterInput: document.getElementById("previewFilterInput"),
  copySubtitleBtn: document.getElementById("copySubtitleBtn"),
  downloadSingleLink: document.getElementById("downloadSingleLink"),
  subtitlePreviewBox: document.getElementById("subtitlePreviewBox"),

  cookieModal: document.getElementById("cookieModal"),
  closeCookieModalBtn: document.getElementById("closeCookieModalBtn"),
  modalCookieBadge: document.getElementById("modalCookieBadge"),
  modalCookieSource: document.getElementById("modalCookieSource"),
  modalCookieFingerprint: document.getElementById("modalCookieFingerprint"),
  modalCookiePreview: document.getElementById("modalCookiePreview"),
  modalAuthFields: document.getElementById("modalAuthFields"),
  verifyCookieBtn: document.getElementById("verifyCookieBtn"),
  deleteCookieBtn: document.getElementById("deleteCookieBtn"),
  verifyResultBox: document.getElementById("verifyResultBox"),
  cookieUploadForm: document.getElementById("cookieUploadForm"),
  cookieTextarea: document.getElementById("cookieTextarea"),
  cookieFileInput: document.getElementById("cookieFileInput"),
  cookieFileName: document.getElementById("cookieFileName"),
  cookieFormWarnings: document.getElementById("cookieFormWarnings"),
  saveCookieBtn: document.getElementById("saveCookieBtn"),
};

function showToast(message, kind = "info") {
  dom.toastBanner.textContent = message;
  dom.toastBanner.className = "toast";
  if (kind === "ok") dom.toastBanner.classList.add("toast-ok");
  if (kind === "warn") dom.toastBanner.classList.add("toast-warn");
  if (kind === "error") dom.toastBanner.classList.add("toast-error");
  dom.toastBanner.classList.remove("hidden");
  if (state.toastTimer) clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => {
    dom.toastBanner.classList.add("hidden");
  }, 5000);
}

function formatDuration(sec) {
  const s = Math.max(0, Number(sec) || 0);
  if (!s) return "-";
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = Math.floor(s % 60);
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(rem)}` : `${pad(m)}:${pad(rem)}`;
}

function formatTimestampMs(ms, sep) {
  const safe = Math.max(0, Math.round(Number(ms) || 0));
  const totalSec = Math.floor(safe / 1000);
  const remMs = safe % 1000;
  const totalMin = Math.floor(totalSec / 60);
  const remSec = totalSec % 60;
  const h = Math.floor(totalMin / 60);
  const remMin = totalMin % 60;
  const p2 = (n) => String(n).padStart(2, "0");
  const p3 = (n) => String(n).padStart(3, "0");
  return `${p2(h)}:${p2(remMin)}:${p2(remSec)}${sep}${p3(remMs)}`;
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, options);
  const ct = (resp.headers.get("content-type") || "").toLowerCase();
  const data = ct.includes("application/json") ? await resp.json() : await resp.text();
  if (!resp.ok) {
    const detail = data && typeof data === "object" ? data.detail || data.message : String(data || "");
    const err = new Error(detail || `请求失败 (${resp.status})`);
    err.status = resp.status;
    throw err;
  }
  return data;
}

function setActiveView(viewName) {
  dom.emptyView.classList.toggle("hidden", viewName !== "empty");
  dom.searchView.classList.toggle("hidden", viewName !== "search");
  dom.collectionView.classList.toggle("hidden", viewName !== "collection");
}

function renderCookieStatus() {
  const st = state.cookieStatus;
  if (!st || !st.configured) {
    dom.cookieDot.className = "status-dot dot-warn";
    dom.cookieSummaryText.textContent = "Cookie 未配置（点击导入）";
    dom.modalCookieBadge.className = "badge badge-warn";
    dom.modalCookieBadge.textContent = "未配置";
    dom.modalCookieSource.textContent = "";
    dom.modalCookieFingerprint.textContent = "";
    dom.modalCookiePreview.textContent = "未配置 B 站登录 Cookie，部分视频及 AI 字幕可能无法获取。";
    clearChildren(dom.modalAuthFields);
    dom.deleteCookieBtn.disabled = true;
    return;
  }

  const ok = Boolean(st.has_sessdata);
  dom.cookieDot.className = `status-dot ${ok ? "dot-ok" : "dot-warn"}`;
  dom.cookieSummaryText.textContent = ok
    ? `Cookie 已就绪 · #${st.fingerprint.slice(0, 6)}`
    : `Cookie 缺 SESSDATA · ${st.cookie_count} 项`;

  dom.modalCookieBadge.className = ok ? "badge badge-ok" : "badge badge-warn";
  dom.modalCookieBadge.textContent = ok ? "已配置" : "缺少 SESSDATA";
  dom.modalCookieSource.textContent = COOKIE_SOURCE_LABELS[st.source] || st.source;
  dom.modalCookieFingerprint.textContent = st.fingerprint ? `SHA256: ${st.fingerprint}` : "";
  dom.modalCookiePreview.textContent = st.preview || "";

  clearChildren(dom.modalAuthFields);
  const authStatus = st.auth_status || {};
  for (const key of ["SESSDATA", "bili_jct", "buvid3", "DedeUserID"]) {
    const present = Boolean(Object.prototype.hasOwnProperty.call(authStatus, key) && authStatus[key]);
    dom.modalAuthFields.appendChild(
      el("span", {
        className: present ? "badge badge-ok" : "badge",
        text: `${present ? "✓" : "○"} ${key}`,
      })
    );
  }
  dom.deleteCookieBtn.disabled = !st.can_delete_file;
}

async function loadCookieStatus() {
  try {
    state.cookieStatus = await apiFetch("/api/cookie/status");
    renderCookieStatus();
  } catch (err) {
    showToast(`获取 Cookie 状态失败：${err.message}`, "error");
  }
}

function renderCollectionsSidebar() {
  dom.historyCount.textContent = String(state.collections.length);
  clearChildren(dom.collectionsList);
  if (!state.collections.length) {
    dom.collectionsList.appendChild(
      el("div", { className: "muted-xs", text: "暂无历史记录，在上方粘贴链接开始解析。" })
    );
    return;
  }
  for (const item of state.collections) {
    const active = state.activeCollection && state.activeCollection.id === item.id;
    const stats = item.stats || { total: item.total_videos || 0, fetched: 0 };
    const typeLabel = SOURCE_TYPE_LABELS[item.source_type] || item.source_type;
    const btn = el(
      "button",
      {
        type: "button",
        className: `collection-item${active ? " active" : ""}`,
        onClick: () => openCollection(item.id),
      },
      el("div", { className: "collection-item-title", text: item.title }),
      el(
        "div",
        { className: "collection-item-meta" },
        el("span", { text: typeLabel }),
        el("span", { text: `${stats.fetched}/${stats.total} 已提取` })
      )
    );
    dom.collectionsList.appendChild(btn);
  }
}

async function loadCollections(query = "") {
  try {
    const qs = query ? `?q=${encodeURIComponent(query)}` : "";
    const data = await apiFetch(`/api/collections${qs}`);
    state.collections = data.items || [];
    renderCollectionsSidebar();
  } catch (err) {
    showToast(`加载历史合集失败：${err.message}`, "error");
  }
}

function updateSelectionControls() {
  const col = state.activeCollection;
  const total = col && col.videos ? col.videos.length : 0;
  const selected = state.selectedVideoIds.size;
  dom.startJobBtn.textContent = `抓取已选 (${selected})`;
  dom.startJobBtn.disabled = selected === 0;
  dom.masterCheckbox.checked = total > 0 && selected === total;
  dom.masterCheckbox.indeterminate = selected > 0 && selected < total;

  const hasRetryable = Boolean(
    col && col.videos && col.videos.some((v) => v.status === "failed" || v.status === "pending")
  );
  dom.retryFailedBtn.disabled = !hasRetryable;
}

function renderVideosTable() {
  clearChildren(dom.videosTableBody);
  const col = state.activeCollection;
  if (!col || !col.videos) return;
  const isMultiPage = col.source_type === "video" && col.videos.length > 1;

  for (const v of col.videos) {
    const checked = state.selectedVideoIds.has(v.id);
    const isActive = state.activeVideoId === v.id;
    const stInfo = VIDEO_STATUS_LABELS[v.status] || { text: v.status, cls: "badge" };

    const titleWrap = el("div", null, el("div", { className: "vid-title-main", text: v.video_title || v.bvid }));
    if (v.part_title && v.part_title !== v.video_title) {
      titleWrap.appendChild(el("div", { className: "vid-title-sub", text: `P${v.page_num} · ${v.part_title}` }));
    } else if (isMultiPage) {
      titleWrap.appendChild(el("div", { className: "vid-title-sub", text: `P${v.page_num}` }));
    }
    if (v.status === "failed" && v.error_message) {
      titleWrap.appendChild(el("div", { className: "vid-title-sub", text: `错误：${v.error_message}` }));
    }

    const trackWrap = el("div", { className: "track-chip-list" });
    if (v.tracks && v.tracks.length) {
      for (const tr of v.tracks) {
        trackWrap.appendChild(
          el("span", {
            className: `track-chip${tr.is_ai ? " track-chip-ai" : ""}`,
            text: tr.lan || tr.lan_doc,
            title: `${tr.lan_doc || tr.lan}${tr.is_ai ? " (AI)" : " (人工/官方)"}`,
          })
        );
      }
    } else {
      trackWrap.appendChild(el("span", { className: "muted-xs", text: "-" }));
    }

    const cb = el("input", {
      type: "checkbox",
      checked,
      "aria-label": `选择 ${v.video_title || v.bvid}`,
      onClick: (ev) => ev.stopPropagation(),
      onChange: (ev) => {
        if (ev.target.checked) {
          state.selectedVideoIds.add(v.id);
        } else {
          state.selectedVideoIds.delete(v.id);
        }
        updateSelectionControls();
      },
    });

    const row = el(
      "tr",
      {
        className: isActive ? "selected-row" : "",
        onClick: () => openVideoPreview(v.id),
      },
      el("td", { className: "col-check" }, cb),
      el("td", { className: "col-idx", text: String(v.order_index) }),
      el("td", null, titleWrap),
      el(
        "td",
        { className: "col-bvid" },
        el("div", { className: "mono muted-xs", text: v.bvid || (v.aid ? `av${v.aid}` : "-") }),
        el("div", { className: "muted-xs", text: formatDuration(v.duration_sec) })
      ),
      el("td", { className: "col-status" }, el("span", { className: stInfo.cls, text: stInfo.text })),
      el("td", { className: "col-tracks" }, trackWrap)
    );
    dom.videosTableBody.appendChild(row);
  }
  updateSelectionControls();
}

function renderJobCard(currentLabel = "") {
  const job = state.activeJob;
  if (!job) {
    dom.jobCard.classList.add("hidden");
    return;
  }
  dom.jobCard.classList.remove("hidden");
  const stInfo = JOB_STATUS_LABELS[job.status] || { text: job.status, cls: "badge" };
  dom.jobStatusBadge.className = stInfo.cls;
  dom.jobStatusBadge.textContent = stInfo.text;

  const total = Math.max(0, Number(job.total_count) || 0);
  const done = Math.max(0, Number(job.done_count) || 0);
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
  dom.jobProgressText.textContent = `${done} / ${total} (${pct}%)`;
  dom.jobProgressBar.style.width = `${pct}%`;
  dom.jobCurrentItem.textContent = currentLabel;
  dom.jobCountsLine.textContent =
    `已提取 ${job.success_count || 0} · 无字幕 ${job.no_subtitle_count || 0} · 失败 ${job.failed_count || 0}`;

  const isRunning = job.status === "running" || job.status === "queued";
  const isPaused = job.status === "paused_auth" || job.status === "paused_rate_limit";
  dom.jobCancelBtn.classList.toggle("hidden", !isRunning);
  dom.jobCookieBtn.classList.toggle("hidden", !isPaused);
  dom.jobRetryBtn.classList.toggle("hidden", !(isPaused || job.status === "cancelled" || (job.failed_count || 0) > 0));

  if (job.last_error) {
    dom.jobErrorLine.textContent = job.last_error;
    dom.jobErrorLine.classList.remove("hidden");
  } else {
    dom.jobErrorLine.classList.add("hidden");
  }
}

function renderActiveCollection() {
  const col = state.activeCollection;
  if (!col) {
    setActiveView("empty");
    return;
  }
  setActiveView("collection");
  dom.colTypeBadge.textContent = SOURCE_TYPE_LABELS[col.source_type] || col.source_type;
  dom.colTitle.textContent = col.title;
  dom.colOwner.textContent = col.owner_name ? `UP：${col.owner_name}` : "";
  if (col.source_url && /^https:\/\/(www|space|m)\.bilibili\.com\//i.test(col.source_url)) {
    dom.colSourceLink.href = col.source_url;
    dom.colSourceLink.classList.remove("hidden");
  } else {
    dom.colSourceLink.classList.add("hidden");
  }
  const s = col.stats || { total: 0, fetched: 0, no_subtitle: 0, failed: 0, pending: 0 };
  dom.colStats.textContent =
    `共 ${s.total} 条 · 已提取 ${s.fetched} · 无字幕 ${s.no_subtitle} · 失败 ${s.failed} · 待抓 ${s.pending}`;

  if (col.season_info && col.season_info.season_url) {
    const ep = col.season_info.ep_count ? ` · ${col.season_info.ep_count} 集` : "";
    dom.seasonBannerText.textContent = `该视频属于合集「${col.season_info.title}」${ep}`;
    dom.seasonBanner.classList.remove("hidden");
  } else {
    dom.seasonBanner.classList.add("hidden");
  }

  dom.deleteCollectionBtn.textContent =
    state.confirmDeleteColId === col.id ? "确认删除" : "删除记录";

  renderVideosTable();
  renderJobCard();
  renderCollectionsSidebar();
}

function closeEventStream() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
}

function attachJobStream(jobId) {
  closeEventStream();
  const es = new EventSource(`/api/jobs/${jobId}/events`);
  state.eventSource = es;

  es.addEventListener("started", (ev) => {
    const payload = JSON.parse(ev.data);
    if (payload.job) state.activeJob = payload.job;
    renderJobCard("任务已启动…");
  });

  es.addEventListener("item_started", (ev) => {
    const payload = JSON.parse(ev.data);
    renderJobCard(`正在抓取 #${payload.order_index} ${payload.title || payload.bvid}`);
  });

  es.addEventListener("item_done", (ev) => {
    const payload = JSON.parse(ev.data);
    if (payload.job) state.activeJob = payload.job;
    if (state.activeCollection && state.activeCollection.videos) {
      const target = state.activeCollection.videos.find((v) => v.id === payload.video_id);
      if (target) {
        target.status = payload.status;
        target.error_message = payload.error || "";
        if (payload.track_lans && payload.track_lans.length) {
          target.tracks = payload.track_lans.map((lan) => ({
            lan,
            lan_doc: lan,
            is_ai: lan.startsWith("ai-"),
          }));
        }
      }
      recomputeLocalStats();
      renderVideosTable();
      renderCollectionsSidebar();
    }
    if (state.activeVideoId === payload.video_id && payload.status === "fetched") {
      openVideoPreview(payload.video_id);
    }
    renderJobCard(payload.message || payload.error || "");
  });

  es.addEventListener("auth_required", (ev) => {
    const payload = JSON.parse(ev.data);
    if (payload.job) state.activeJob = payload.job;
    renderJobCard("");
    showToast(payload.error || "需要登录 Cookie，任务已暂停", "warn");
    closeEventStream();
    if (state.activeCollection) openCollection(state.activeCollection.id, false);
  });

  es.addEventListener("rate_limited", (ev) => {
    const payload = JSON.parse(ev.data);
    if (payload.job) state.activeJob = payload.job;
    renderJobCard("");
    showToast(payload.error || "触发 B 站风控或限流，任务已暂停", "warn");
    closeEventStream();
    if (state.activeCollection) openCollection(state.activeCollection.id, false);
  });

  es.addEventListener("cancelled", (ev) => {
    const payload = JSON.parse(ev.data);
    if (payload.job) state.activeJob = payload.job;
    renderJobCard("");
    showToast("任务已取消", "info");
    closeEventStream();
    if (state.activeCollection) openCollection(state.activeCollection.id, false);
  });

  es.addEventListener("completed", (ev) => {
    const payload = JSON.parse(ev.data);
    if (payload.job) state.activeJob = payload.job;
    renderJobCard("全部处理完成");
    showToast("字幕抓取任务已完成", "ok");
    closeEventStream();
    if (state.activeCollection) openCollection(state.activeCollection.id, false);
  });

  es.onerror = () => {
    // Allow browser EventSource reconnect while running; close only if terminal
    if (state.activeJob && ["completed", "cancelled", "paused_auth", "paused_rate_limit", "failed"].includes(state.activeJob.status)) {
      closeEventStream();
    }
  };
}

function recomputeLocalStats() {
  const col = state.activeCollection;
  if (!col || !col.videos) return;
  const counts = { total: col.videos.length, fetched: 0, no_subtitle: 0, failed: 0, pending: 0, skipped: 0 };
  for (const v of col.videos) {
    counts[v.status] = (counts[v.status] || 0) + 1;
  }
  col.stats = counts;
  dom.colStats.textContent =
    `共 ${counts.total} 条 · 已提取 ${counts.fetched} · 无字幕 ${counts.no_subtitle} · 失败 ${counts.failed} · 待抓 ${counts.pending}`;
  const side = state.collections.find((c) => c.id === col.id);
  if (side) side.stats = counts;
}

async function openCollection(collectionId, resetSelection = true) {
  try {
    state.confirmDeleteColId = null;
    const detail = await apiFetch(`/api/collections/${collectionId}`);
    state.activeCollection = detail;
    if (resetSelection) {
      state.selectedVideoIds = new Set((detail.videos || []).map((v) => v.id));
      state.activeVideoId = null;
      state.activeVideoDetail = null;
      dom.previewEmpty.classList.remove("hidden");
      dom.previewContent.classList.add("hidden");
    }
    state.activeJob = detail.latest_job || null;
    renderActiveCollection();
    await loadCollections(dom.searchInput.value.trim());

    if (state.activeJob && (state.activeJob.status === "running" || state.activeJob.status === "queued")) {
      attachJobStream(state.activeJob.id);
    } else if (resetSelection) {
      closeEventStream();
    }
  } catch (err) {
    showToast(`打开合集失败：${err.message}`, "error");
  }
}

async function resolveAndOpen(rawUrl) {
  const text = (rawUrl || "").trim();
  if (!text) {
    showToast("请先粘贴 B 站链接或 BV / av 号", "warn");
    return;
  }
  dom.resolveBtn.disabled = true;
  dom.resolveBtn.textContent = "解析中…";
  try {
    const detail = await apiFetch("/api/resolve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: text }),
    });
    state.activeCollection = detail;
    state.selectedVideoIds = new Set((detail.videos || []).map((v) => v.id));
    state.activeVideoId = null;
    state.activeVideoDetail = null;
    state.activeJob = detail.latest_job || null;
    state.confirmDeleteColId = null;
    dom.previewEmpty.classList.remove("hidden");
    dom.previewContent.classList.add("hidden");
    renderActiveCollection();
    await loadCollections();
    showToast(`解析成功：共 ${(detail.videos || []).length} 条条目，可勾选后点击「抓取已选」`, "ok");
  } catch (err) {
    showToast(`解析失败：${err.message}`, "error");
  } finally {
    dom.resolveBtn.disabled = false;
    dom.resolveBtn.textContent = "解析选集";
  }
}

async function startJob({ videoIds = null, onlyFailed = false } = {}) {
  const col = state.activeCollection;
  if (!col) return;
  try {
    const job = await apiFetch("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        collection_id: col.id,
        video_ids: onlyFailed ? null : videoIds,
        only_failed: onlyFailed,
      }),
    });
    state.activeJob = job;
    renderJobCard("任务已加入队列…");
    attachJobStream(job.id);
    showToast(`已启动串行抓取任务（${job.total_count} 条）`, "ok");
  } catch (err) {
    showToast(`创建任务失败：${err.message}`, "error");
  }
}

function formatSubtitlePreview(video, track, fmt, filterKeyword) {
  if (!track) return "";
  let cues = Array.isArray(track.body) ? track.body : [];
  const kw = (filterKeyword || "").trim().toLowerCase();
  if (kw) {
    cues = cues.filter((c) => String(c.content || "").toLowerCase().includes(kw));
  }
  if (!cues.length) {
    return kw ? "（无匹配该关键词的字幕行）" : "（无字幕内容）";
  }
  if (fmt === "txt") {
    return cues.map((c) => String(c.content || "").replace(/\n/g, " ")).join("\n");
  }
  if (fmt === "srt") {
    return cues
      .map((c, idx) => {
        const s = formatTimestampMs((c.from || 0) * 1000, ",");
        const e = formatTimestampMs(Math.max(c.from || 0, c.to || 0) * 1000, ",");
        return `${idx + 1}\n${s} --> ${e}\n${c.content || ""}`;
      })
      .join("\n\n");
  }
  if (fmt === "vtt") {
    return (
      "WEBVTT\n\n" +
      cues
        .map((c) => {
          const s = formatTimestampMs((c.from || 0) * 1000, ".");
          const e = formatTimestampMs(Math.max(c.from || 0, c.to || 0) * 1000, ".");
          return `${s} --> ${e}\n${c.content || ""}`;
        })
        .join("\n\n")
    );
  }
  if (fmt === "json") {
    return JSON.stringify(
      {
        title: video.video_title,
        bvid: video.bvid,
        lan: track.lan,
        lan_doc: track.lan_doc,
        is_ai: track.is_ai,
        source: track.source,
        body: cues,
      },
      null,
      2
    );
  }
  // Markdown
  const lines = [`# ${video.video_title || video.bvid}`, ""];
  for (const c of cues) {
    const ts = formatTimestampMs((c.from || 0) * 1000, ".").slice(0, 8);
    lines.push(`- \`[${ts}]\` ${String(c.content || "").replace(/\n/g, " ")}`);
  }
  return lines.join("\n");
}

function renderVideoPreview() {
  const detail = state.activeVideoDetail;
  if (!detail) {
    dom.previewEmpty.classList.remove("hidden");
    dom.previewContent.classList.add("hidden");
    return;
  }
  dom.previewEmpty.classList.add("hidden");
  dom.previewContent.classList.remove("hidden");

  const title =
    detail.part_title && detail.part_title !== detail.video_title
      ? `${detail.video_title} · P${detail.page_num} ${detail.part_title}`
      : detail.video_title || detail.bvid;
  dom.previewTitle.textContent = title;
  dom.previewSubmeta.textContent = `${detail.bvid || `av${detail.aid}`} · ${formatDuration(detail.duration_sec)}`;

  const tracks = detail.tracks || [];
  clearChildren(dom.trackSelect);
  if (!tracks.length) {
    dom.trackSelect.disabled = true;
    dom.trackSelect.appendChild(el("option", { value: "", text: "无可用字幕轨" }));
    dom.downloadSingleLink.classList.add("hidden");
    dom.copySubtitleBtn.disabled = true;
    dom.subtitlePreviewBox.textContent =
      detail.status === "failed"
        ? `抓取失败：${detail.error_message || "未知错误"}`
        : detail.status === "no_subtitle"
          ? "该视频暂无 B 站官方或 AI 字幕。"
          : "尚未抓取该视频字幕，请在左侧勾选后点击「抓取已选」。";
    return;
  }

  dom.trackSelect.disabled = false;
  dom.downloadSingleLink.classList.remove("hidden");
  dom.copySubtitleBtn.disabled = false;

  let chosen = tracks.find((t) => t.lan === state.activeTrackLan) || tracks[0];
  state.activeTrackLan = chosen.lan;

  for (const tr of tracks) {
    const label = `${tr.lan_doc || tr.lan} (${tr.is_ai ? "AI" : "人工/官方"} · ${tr.source || "api"} · ${tr.cue_count}句)`;
    const opt = el("option", { value: tr.lan, text: label });
    if (tr.lan === chosen.lan) opt.selected = true;
    dom.trackSelect.appendChild(opt);
  }

  const fmt = state.previewFormat;
  for (const btn of dom.formatTabs.querySelectorAll(".tab-btn")) {
    btn.classList.toggle("active", btn.dataset.format === fmt);
  }

  dom.downloadSingleLink.href =
    `/api/videos/${detail.id}/export?format=${encodeURIComponent(fmt)}&lan=${encodeURIComponent(chosen.lan)}`;
  dom.subtitlePreviewBox.textContent = formatSubtitlePreview(
    detail,
    chosen,
    fmt,
    dom.previewFilterInput.value
  );
}

async function openVideoPreview(videoId, preferredLan = "") {
  state.activeVideoId = videoId;
  renderVideosTable();
  try {
    const detail = await apiFetch(`/api/videos/${videoId}`);
    state.activeVideoDetail = detail;
    state.activeTrackLan = preferredLan || "";
    renderVideoPreview();
  } catch (err) {
    showToast(`读取视频字幕失败：${err.message}`, "error");
  }
}

function buildHighlightedSnippet(text, query) {
  const frag = document.createDocumentFragment();
  const content = String(text || "");
  const q = String(query || "").trim();
  if (!q) {
    frag.appendChild(document.createTextNode(content));
    return frag;
  }
  const lower = content.toLowerCase();
  const qLower = q.toLowerCase();
  let cursor = 0;
  while (cursor < content.length) {
    const hit = lower.indexOf(qLower, cursor);
    if (hit < 0) {
      frag.appendChild(document.createTextNode(content.slice(cursor)));
      break;
    }
    if (hit > cursor) {
      frag.appendChild(document.createTextNode(content.slice(cursor, hit)));
    }
    frag.appendChild(el("mark", { text: content.slice(hit, hit + q.length) }));
    cursor = hit + q.length;
  }
  return frag;
}

async function runSearch(query) {
  const q = query.trim();
  dom.searchClearBtn.classList.toggle("hidden", !q);
  if (!q) {
    await loadCollections("");
    if (state.activeCollection) {
      setActiveView("collection");
    } else {
      setActiveView("empty");
    }
    return;
  }
  try {
    const data = await apiFetch(`/api/search?q=${encodeURIComponent(q)}`);
    const items = data.items || [];
    setActiveView("search");
    dom.searchTitle.textContent = `搜索「${q}」`;
    dom.searchMeta.textContent = `共命中 ${items.length} 条记录`;
    clearChildren(dom.searchResults);

    if (!items.length) {
      dom.searchResults.appendChild(el("div", { className: "muted", text: "未找到匹配的标题或字幕正文。" }));
      return;
    }

    for (const item of items) {
      const card = el(
        "button",
        {
          type: "button",
          className: "search-result-card",
          onClick: async () => {
            await openCollection(item.collection_id, true);
            await openVideoPreview(item.video_id, item.lan || "");
          },
        },
        el(
          "div",
          { className: "search-result-head" },
          el("span", { className: "search-result-title", text: item.video_title || item.bvid }),
          el("span", {
            className: item.match_type === "subtitle" ? "badge badge-ok" : "badge",
            text: item.match_type === "subtitle" ? `字幕命中 · ${item.lan_doc || item.lan}` : "标题命中",
          })
        ),
        el("div", { className: "muted-xs", text: `${item.collection_title} · ${item.bvid || ""}` }),
        el("div", { className: "search-snippet" }, buildHighlightedSnippet(item.snippet, q))
      );
      dom.searchResults.appendChild(card);
    }
  } catch (err) {
    showToast(`搜索失败：${err.message}`, "error");
  }
}

function openCookieModal() {
  dom.verifyResultBox.classList.add("hidden");
  dom.cookieFormWarnings.classList.add("hidden");
  dom.cookieModal.classList.remove("hidden");
  loadCookieStatus();
}

function closeCookieModal() {
  dom.cookieModal.classList.add("hidden");
}

function bindEvents() {
  dom.resolveForm.addEventListener("submit", (ev) => {
    ev.preventDefault();
    resolveAndOpen(dom.urlInput.value);
  });

  for (const chip of document.querySelectorAll(".chip-btn")) {
    chip.addEventListener("click", () => {
      dom.urlInput.value = chip.dataset.sample || "";
      dom.urlInput.focus();
    });
  }

  dom.searchForm.addEventListener("submit", (ev) => {
    ev.preventDefault();
    runSearch(dom.searchInput.value);
  });

  dom.searchInput.addEventListener("input", () => {
    dom.searchClearBtn.classList.toggle("hidden", !dom.searchInput.value.trim());
  });

  dom.searchClearBtn.addEventListener("click", () => {
    dom.searchInput.value = "";
    runSearch("");
  });

  dom.exitSearchBtn.addEventListener("click", () => {
    dom.searchInput.value = "";
    runSearch("");
  });

  dom.refreshCollectionBtn.addEventListener("click", () => {
    if (state.activeCollection) resolveAndOpen(state.activeCollection.source_url);
  });

  dom.deleteCollectionBtn.addEventListener("click", async () => {
    const col = state.activeCollection;
    if (!col) return;
    if (state.confirmDeleteColId !== col.id) {
      state.confirmDeleteColId = col.id;
      dom.deleteCollectionBtn.textContent = "确认删除";
      return;
    }
    try {
      await apiFetch(`/api/collections/${col.id}`, { method: "DELETE" });
      closeEventStream();
      state.activeCollection = null;
      state.activeVideoId = null;
      state.activeVideoDetail = null;
      state.activeJob = null;
      state.confirmDeleteColId = null;
      await loadCollections();
      setActiveView("empty");
      showToast("已删除该历史记录", "ok");
    } catch (err) {
      showToast(`删除失败：${err.message}`, "error");
    }
  });

  dom.expandSeasonBtn.addEventListener("click", () => {
    if (state.activeCollection && state.activeCollection.season_info) {
      resolveAndOpen(state.activeCollection.season_info.season_url);
    }
  });

  dom.masterCheckbox.addEventListener("change", (ev) => {
    const col = state.activeCollection;
    if (!col || !col.videos) return;
    if (ev.target.checked) {
      state.selectedVideoIds = new Set(col.videos.map((v) => v.id));
    } else {
      state.selectedVideoIds.clear();
    }
    renderVideosTable();
  });

  dom.selectAllBtn.addEventListener("click", () => {
    const col = state.activeCollection;
    if (!col || !col.videos) return;
    state.selectedVideoIds = new Set(col.videos.map((v) => v.id));
    renderVideosTable();
  });

  dom.invertSelectBtn.addEventListener("click", () => {
    const col = state.activeCollection;
    if (!col || !col.videos) return;
    const next = new Set();
    for (const v of col.videos) {
      if (!state.selectedVideoIds.has(v.id)) next.add(v.id);
    }
    state.selectedVideoIds = next;
    renderVideosTable();
  });

  dom.selectPendingBtn.addEventListener("click", () => {
    const col = state.activeCollection;
    if (!col || !col.videos) return;
    state.selectedVideoIds = new Set(
      col.videos.filter((v) => v.status === "pending" || v.status === "failed").map((v) => v.id)
    );
    renderVideosTable();
  });

  dom.startJobBtn.addEventListener("click", () => {
    if (state.selectedVideoIds.size === 0) return;
    startJob({ videoIds: Array.from(state.selectedVideoIds), onlyFailed: false });
  });

  dom.retryFailedBtn.addEventListener("click", () => startJob({ onlyFailed: true }));
  dom.jobRetryBtn.addEventListener("click", () => startJob({ onlyFailed: true }));
  dom.jobCookieBtn.addEventListener("click", openCookieModal);

  dom.jobCancelBtn.addEventListener("click", async () => {
    if (!state.activeJob) return;
    try {
      await apiFetch(`/api/jobs/${state.activeJob.id}/cancel`, { method: "POST" });
      showToast("正在取消任务…", "info");
    } catch (err) {
      showToast(`取消任务失败：${err.message}`, "error");
    }
  });

  dom.exportZipBtn.addEventListener("click", () => {
    if (!state.activeCollection) return;
    const fmt = dom.zipFormatSelect.value || "md";
    const url = `/api/collections/${state.activeCollection.id}/export.zip?format=${encodeURIComponent(fmt)}`;
    window.location.assign(url);
  });

  dom.trackSelect.addEventListener("change", () => {
    state.activeTrackLan = dom.trackSelect.value;
    renderVideoPreview();
  });

  for (const btn of dom.formatTabs.querySelectorAll(".tab-btn")) {
    btn.addEventListener("click", () => {
      state.previewFormat = btn.dataset.format || "md";
      renderVideoPreview();
    });
  }

  dom.previewFilterInput.addEventListener("input", () => {
    renderVideoPreview();
  });

  dom.copySubtitleBtn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(dom.subtitlePreviewBox.textContent || "");
      showToast("已复制到剪贴板", "ok");
    } catch {
      showToast("复制失败，请手动选中复制", "warn");
    }
  });

  // Cookie Modal
  dom.cookieStatusBtn.addEventListener("click", openCookieModal);
  dom.openCookieModalBtn.addEventListener("click", openCookieModal);
  dom.closeCookieModalBtn.addEventListener("click", closeCookieModal);
  dom.cookieModal.addEventListener("click", (ev) => {
    if (ev.target === dom.cookieModal) closeCookieModal();
  });

  dom.cookieFileInput.addEventListener("change", () => {
    const file = dom.cookieFileInput.files && dom.cookieFileInput.files[0];
    dom.cookieFileName.textContent = file ? `${file.name} (${Math.ceil(file.size / 1024)} KB)` : "";
  });

  dom.cookieUploadForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const file = dom.cookieFileInput.files && dom.cookieFileInput.files[0];
    const text = dom.cookieTextarea.value.trim();
    if (!file && !text) {
      showToast("请粘贴 Cookie 内容或选择 Cookie 文件", "warn");
      return;
    }
    dom.saveCookieBtn.disabled = true;
    dom.saveCookieBtn.textContent = "保存中…";
    try {
      let data;
      if (file) {
        const fd = new FormData();
        fd.append("file", file);
        data = await apiFetch("/api/cookie", { method: "POST", body: fd });
      } else {
        data = await apiFetch("/api/cookie", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ cookie_text: text }),
        });
      }
      state.cookieStatus = data.status;
      renderCookieStatus();
      dom.cookieTextarea.value = "";
      dom.cookieFileInput.value = "";
      dom.cookieFileName.textContent = "";

      if (data.warnings && data.warnings.length) {
        dom.cookieFormWarnings.textContent = data.warnings.join("；");
        dom.cookieFormWarnings.classList.remove("hidden");
      } else {
        dom.cookieFormWarnings.classList.add("hidden");
      }
      showToast(`已保存（识别格式：${data.detected_format}，共 ${data.cookie_count} 项）`, "ok");
    } catch (err) {
      showToast(`保存 Cookie 失败：${err.message}`, "error");
    } finally {
      dom.saveCookieBtn.disabled = false;
      dom.saveCookieBtn.textContent = "解析并保存";
    }
  });

  dom.verifyCookieBtn.addEventListener("click", async () => {
    dom.verifyCookieBtn.disabled = true;
    dom.verifyCookieBtn.textContent = "验证中…";
    try {
      const res = await apiFetch("/api/cookie/verify", { method: "POST" });
      if (res.cookie_status) {
        state.cookieStatus = res.cookie_status;
        renderCookieStatus();
      }
      dom.verifyResultBox.textContent = res.is_login
        ? `登录态有效：${res.uname_masked || ""} (mid=${res.mid})${res.wbi_ready ? " · WBI 就绪" : ""}`
        : res.message || "未登录或 Cookie 已失效";
      dom.verifyResultBox.classList.remove("hidden");
    } catch (err) {
      dom.verifyResultBox.textContent = `验证失败：${err.message}`;
      dom.verifyResultBox.classList.remove("hidden");
    } finally {
      dom.verifyCookieBtn.disabled = false;
      dom.verifyCookieBtn.textContent = "验证登录态";
    }
  });

  dom.deleteCookieBtn.addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/cookie", { method: "DELETE" });
      state.cookieStatus = res.status;
      renderCookieStatus();
      dom.verifyResultBox.classList.add("hidden");
      showToast("已清除本地保存的 Cookie 文件", "ok");
    } catch (err) {
      showToast(`清除 Cookie 失败：${err.message}`, "error");
    }
  });
}

async function init() {
  bindEvents();
  await Promise.all([loadCookieStatus(), loadCollections()]);
}

init();
