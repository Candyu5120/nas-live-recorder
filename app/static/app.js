let config = { global: {}, streams: [] };
let currentStatus = {};
let currentCookies = [];
let selectedCookieFilename = "";
let currentWizardStep = 1;
let hlsPlayer = null;
let selectedPreviewStreamName = "";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const moduleTitles = {
  dashboard: { title: "仪表盘 Overview", sub: "查看系统实时监控指标与硬盘占用" },
  preview: { title: "实时预览 Live Preview", sub: "查看当前正在录制的直播画幅与推流状态" },
  config: { title: "配置中心 Config Center", sub: "管理直播间巡检列表、全局参数与 Cookie 凭据" },
  logs: { title: "日志与文件 Logs & Files", sub: "查看系统实时运行日志与落盘的切片文件" },
};

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
  return response.json();
}

function showToast(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.add("show");
  window.setTimeout(() => toast.classList.remove("show"), 2500);
}

function formatDuration(seconds) {
  if (!seconds || seconds <= 0) return "00:00:00";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return [h, m, s].map((v) => String(v).padStart(2, "0")).join(":");
}

function headersToText(headers = {}) {
  return Object.entries(headers).map(([key, value]) => `${key}: ${value}`).join("\n");
}

function textToHeaders(text) {
  const headers = {};
  for (const line of (text || "").split("\n")) {
    const index = line.indexOf(":");
    if (index > 0) {
      headers[line.slice(0, index).trim()] = line.slice(index + 1).trim();
    }
  }
  return headers;
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[char]));
}

// ----------------------------------------------------
// 1. Navigation Logic (Vertical Sidebar + Horizontal Tabs)
// ----------------------------------------------------
function initNavigation() {
  // Sidebar Main Navigation
  $$(".sidebar-nav .nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.target;
      $$(".sidebar-nav .nav-item").forEach((el) => el.classList.remove("active"));
      btn.classList.add("active");

      $$(".module-pane").forEach((pane) => pane.classList.remove("active"));
      $(`#module-${target}`).classList.add("active");

      if (moduleTitles[target]) {
        $("#pageTitle").textContent = moduleTitles[target].title;
        $("#pageSub").textContent = moduleTitles[target].sub;
      }

      if (target !== "preview") {
        pauseLivePreview();
      } else {
        resumeLivePreview();
      }

      // Lazy load tab specific data
      if (target === "logs") {
        fetchLogs();
        fetchFiles();
      } else if (target === "config") {
        loadCookies();
      }
    });
  });

  // Horizontal Sub Navigation Tabs
  $$(".sub-nav .tab-item").forEach((tabBtn) => {
    tabBtn.addEventListener("click", () => {
      const targetTab = tabBtn.dataset.tab;
      const parentPane = tabBtn.closest(".module-pane");

      parentPane.querySelectorAll(".tab-item").forEach((el) => el.classList.remove("active"));
      tabBtn.classList.add("active");

      parentPane.querySelectorAll(".tab-pane").forEach((pane) => pane.classList.remove("active"));
      $(`#tab-${targetTab}`).classList.add("active");

      if (targetTab === "config-cookies") {
        loadCookies();
      } else if (targetTab === "logs-system") {
        fetchLogs();
      } else if (targetTab === "logs-files") {
        fetchFiles();
      }
    });
  });

  // Live Clock
  window.setInterval(() => {
    $("#liveClock").textContent = new Date().toLocaleTimeString();
  }, 1000);
}

// ----------------------------------------------------
// 2. Data Loading & Forms
// ----------------------------------------------------
function loadGlobalForm() {
  const global = config.global || {};
  $("#scanInterval").value = global.scan_interval_seconds ?? 300;
  $("#maxParallel").value = global.max_parallel_recordings ?? 3;
  $("#minFree").value = global.min_free_space_gb ?? 2;
  $("#segmentSeconds").value = global.segment_seconds ?? 1800;
  $("#recordFormat").value = global.record_format ?? "ts";
  $("#ffmpegLoglevel").value = global.ffmpeg_loglevel ?? "warning";
  if ($("#autoConvertMp4")) $("#autoConvertMp4").checked = global.auto_convert_mp4 ?? true;
  if ($("#autoDeleteTs")) $("#autoDeleteTs").checked = global.auto_delete_ts_after_convert ?? false;
}

function readGlobalForm() {
  config.global = {
    ...(config.global || {}),
    scan_interval_seconds: Number($("#scanInterval").value || 300),
    max_parallel_recordings: Number($("#maxParallel").value || 3),
    min_free_space_gb: Number($("#minFree").value || 2),
    segment_seconds: Number($("#segmentSeconds").value || 0),
    record_format: $("#recordFormat").value.trim() || "ts",
    ffmpeg_loglevel: $("#ffmpegLoglevel").value.trim() || "warning",
    auto_convert_mp4: $("#autoConvertMp4") ? Boolean($("#autoConvertMp4").checked) : true,
    auto_delete_ts_after_convert: $("#autoDeleteTs") ? Boolean($("#autoDeleteTs").checked) : false,
  };
}

function renderStreams() {
  const streamsEl = $("#streams");
  const template = $("#streamTemplate");
  streamsEl.replaceChildren();

  for (const [index, stream] of (config.streams || []).entries()) {
    const card = template.content.firstElementChild.cloneNode(true);
    card.dataset.index = index;
    for (const input of card.querySelectorAll("[data-field]")) {
      const field = input.dataset.field;
      if (field === "enabled") input.checked = Boolean(stream.enabled);
      else if (field === "headers") input.value = headersToText(stream.headers);
      else input.value = stream[field] ?? "";
    }
    card.querySelector('[data-action="delete"]').addEventListener("click", () => {
      config.streams.splice(index, 1);
      renderStreams();
      showToast("已修改，请点击右上角保存全部生效");
    });
    streamsEl.appendChild(card);
  }
}

function readStreamsForm() {
  const streamsEl = $("#streams");
  config.streams = [...streamsEl.querySelectorAll(".stream-card")].map((card) => {
    const stream = {};
    for (const input of card.querySelectorAll("[data-field]")) {
      const field = input.dataset.field;
      if (field === "enabled") {
        stream.enabled = input.checked;
      } else if (field === "headers") {
        stream.headers = textToHeaders(input.value);
      } else if (field === "interval_seconds") {
        const value = Number(input.value);
        if (value > 0) stream.interval_seconds = value;
      } else if (input.value.trim()) {
        stream[field] = input.value.trim();
      }
    }
    stream.provider ||= "auto";
    stream.quality ||= "best";
    return stream;
  });
}

// ----------------------------------------------------
// 3. Status & Dashboard Module
// ----------------------------------------------------
function renderStatus(status) {
  currentStatus = status;

  // Update Metrics
  const activeCount = status.active_count ?? 0;
  const configuredCount = (config.streams || []).length;
  const enabledCount = (config.streams || []).filter((s) => s.enabled).length;

  $("#dashActiveCount").textContent = activeCount;
  $("#dashMaxParallel").textContent = `最大并发上限: ${config.global?.max_parallel_recordings || 3}`;
  $("#dashStreamCount").textContent = configuredCount;
  $("#dashEnabledCount").textContent = `已启用: ${enabledCount}`;

  if (status.stats) {
    $("#dashTotalFiles").textContent = `${status.stats.total_files || 0} 个`;
    $("#dashTotalSize").textContent = `总体积: ${status.stats.total_size_gb || 0} GB`;
    $("#dashUptime").textContent = formatDuration(status.stats.uptime_seconds);
  }
  $("#dashScanInterval").textContent = `巡检周期: ${config.global?.scan_interval_seconds || 300} 秒`;
  $("#dashMinFree").textContent = `${config.global?.min_free_space_gb || 2} GB`;

  // Disk Progress Bar
  if (status.disk) {
    const { free_gb, used_gb, total_gb, used_percent } = status.disk;
    $("#diskText").textContent = `已用 ${used_gb} GB / 剩余 ${free_gb} GB / 总 ${total_gb} GB`;
    $("#diskPercentText").textContent = `硬盘使用率 ${used_percent}%`;
    const progressBar = $("#diskProgressBar");
    progressBar.style.width = `${used_percent}%`;
    progressBar.classList.toggle("warn", used_percent >= 90);
  }

  // Dashboard Stream Table
  const dashList = $("#dashStreamList");
  dashList.replaceChildren();
  if (!config.streams || config.streams.length === 0) {
    dashList.innerHTML = '<div class="empty">暂无配置的直播间</div>';
  } else {
    for (const stream of config.streams) {
      const isActive = status.active?.some((a) => a.name === stream.name);
      const div = document.createElement("div");
      div.className = "dash-stream-item";
      div.innerHTML = `
        <div>
          <strong>${escapeHtml(stream.name)}</strong>
          <small style="margin-left:8px; color:var(--muted);">${escapeHtml(stream.url || "")}</small>
        </div>
        <div>
          ${
            !stream.enabled
              ? '<span class="badge" style="background:#cbd5e1;color:#475569">已禁用</span>'
              : isActive
              ? '<span class="badge" style="background:#ef4444">🔴 正在录制</span>'
              : '<span class="badge" style="background:#10b981">🟢 监测在线</span>'
          }
        </div>
      `;
      dashList.appendChild(div);
    }
  }

  // Render Live Preview Right Panel
  renderPreviewPanel(status);
}

// ----------------------------------------------------
// 4. Live Preview Module Logic
// ----------------------------------------------------
function renderPreviewPanel(status) {
  const listEl = $("#previewActiveList");
  listEl.replaceChildren();

  const configured = status.configured || [];
  const activeList = status.active || [];

  const liveStreams = configured.filter((s) => s.enabled && (s.is_live || s.is_recording || s.last_seen === "online"));

  if (liveStreams.length === 0) {
    listEl.innerHTML = '<div class="empty">当前没有开播或录制中的直播间</div>';
    setVideoPreview(null);
    return;
  }

  if (!selectedPreviewStreamName || !liveStreams.some((s) => s.name === selectedPreviewStreamName)) {
    selectedPreviewStreamName = liveStreams[0].name;
  }

  for (const stream of liveStreams) {
    const activeInfo = activeList.find((a) => a.name === stream.name);
    const isRecording = Boolean(stream.is_recording || activeInfo);
    const isSelected = stream.name === selectedPreviewStreamName;

    const previewItem = {
      name: stream.name,
      url: stream.url,
      record_url: stream.record_url || activeInfo?.record_url,
      provider: stream.provider || activeInfo?.provider || "auto",
      started_at: activeInfo?.started_at,
      output: activeInfo?.output || "未进行录制",
      is_recording: isRecording,
      is_live: Boolean(stream.is_live || stream.last_seen === "online"),
    };

    const card = document.createElement("div");
    card.className = `active-card ${isSelected ? "selected" : ""}`;
    card.innerHTML = `
      <div class="active-card-head">
        <span>${isRecording ? '🔴' : '🟢'} ${escapeHtml(stream.name)}</span>
        ${
          isRecording
            ? '<button class="danger-btn sm-btn action-btn">🛑 停止录制</button>'
            : '<button class="primary-btn sm-btn action-btn">▶️ 开始录制</button>'
        }
      </div>
      <small style="color:var(--muted); word-break:break-all;">
        ${isRecording ? `切片: ${escapeHtml(activeInfo?.output || "")}` : '开播中 (未启动录制)'}
      </small>
    `;

    card.querySelector(".action-btn").addEventListener("click", async (e) => {
      e.stopPropagation();
      if (isRecording) {
        await api(`/api/recordings/${encodeURIComponent(stream.name)}/stop`, { method: "POST" });
        showToast(`已停止 ${stream.name} 的录制`);
      } else {
        showToast(`正在拉流并启动 ${stream.name} 的录制...`);
        try {
          const res = await api(`/api/recordings/${encodeURIComponent(stream.name)}/start`, { method: "POST" });
          showToast(res.message || `已启动 ${stream.name} 的录制`);
        } catch (err) {
          showToast(`录制启动失败: ${err.message}`);
        }
      }
      await refreshStatus();
    });

    card.addEventListener("click", () => {
      selectedPreviewStreamName = stream.name;
      renderPreviewPanel(status);
    });

    listEl.appendChild(card);

    if (isSelected) {
      setVideoPreview(previewItem);
    }
  }
}

function setVideoPreview(item) {
  const video = $("#previewVideo");
  const fallback = $("#videoFallback");
  const fallbackText = $("#fallbackText");
  const overlay = $("#playerOverlay");

  if (!item) {
    $("#previewStreamName").textContent = "暂无活动录制";
    $("#metaOutput").textContent = "--";
    $("#metaStartedAt").textContent = "--";
    $("#metaProvider").textContent = "--";
    fallback.style.display = "flex";
    video.style.display = "none";
    if (overlay) overlay.style.display = "none";
    if (hlsPlayer) {
      hlsPlayer.destroy();
      hlsPlayer = null;
    }
    return;
  }

  $("#previewStreamName").textContent = item.name;
  $("#metaOutput").textContent = item.output || "--";
  $("#metaStartedAt").textContent = item.started_at ? new Date(item.started_at).toLocaleString() : "--";
  $("#metaProvider").textContent = item.provider || "--";

  const recordUrl = item.record_url || item.url || "";
  const isM3u8 = recordUrl.toLowerCase().includes(".m3u8");

  if (isM3u8 && window.Hls && Hls.isSupported()) {
    fallback.style.display = "none";
    video.style.display = "block";
    if (overlay) overlay.style.display = "flex";

    if (!hlsPlayer) {
      hlsPlayer = new Hls({
        enableWorker: true,
        lowLatencyMode: false,
        liveSyncDurationCount: 3,
        liveMaxLatencyDurationCount: 10,
        maxBufferLength: 30,
        maxMaxBufferLength: 60,
      });
    }
    if (hlsPlayer.url !== recordUrl) {
      hlsPlayer.loadSource(recordUrl);
      hlsPlayer.attachMedia(video);
    }
    video.play().catch(() => {});
  } else if (isM3u8 && video.canPlayType("application/vnd.apple.mpegurl")) {
    fallback.style.display = "none";
    video.style.display = "block";
    if (overlay) overlay.style.display = "flex";
    if (video.src !== recordUrl) {
      video.src = recordUrl;
    }
    video.play().catch(() => {});
  } else {
    video.style.display = "none";
    if (overlay) overlay.style.display = "none";
    fallback.style.display = "flex";
    fallbackText.innerHTML = `
      <div style="font-weight:700; color:#38bdf8; font-size:18px; margin-bottom:8px;">📡 直播监控推流中: ${escapeHtml(item.name)}</div>
      <div style="font-size:13px; color:#94a3b8; margin-bottom:6px;">解析引擎: <strong style="color:#e2e8f0">${escapeHtml(item.provider)}</strong> | PID: <strong style="color:#e2e8f0">${item.pid || "--"}</strong></div>
      <div style="font-size:12px; color:#64748b; background:rgba(255,255,255,0.05); padding:8px 12px; border-radius:6px; font-family:monospace; word-break:break-all;">切片生成中: ${escapeHtml(item.output)}</div>
    `;
  }
}

function pauseLivePreview() {
  const video = $("#previewVideo");
  if (video) {
    video.pause();
  }
  if (hlsPlayer) {
    hlsPlayer.stopLoad();
  }
}

function resumeLivePreview() {
  const video = $("#previewVideo");
  if (hlsPlayer) {
    hlsPlayer.startLoad();
  }
  if (video && video.style.display !== "none" && (video.src || hlsPlayer)) {
    video.play().catch(() => {});
  }
}

// ----------------------------------------------------
// 5. Config, Cookie, Logs & File Operations
// ----------------------------------------------------
async function loadConfig() {
  config = await api("/api/config");
  config.global ||= {};
  config.streams ||= [];
  loadGlobalForm();
  renderStreams();
}

async function refreshStatus() {
  renderStatus(await api("/api/status"));
}

async function saveConfig() {
  readGlobalForm();
  readStreamsForm();
  await api("/api/config", { method: "PUT", body: JSON.stringify(config) });
  showToast("全部配置保存成功！系统重载完成");
  await loadConfig();
  await refreshStatus();
}

// Cookie Store
async function loadCookies() {
  const res = await api("/api/cookies");
  currentCookies = res.cookies || [];
  renderCookieList();
  if (currentCookies.length > 0) {
    selectCookie(currentCookies[0].filename);
  } else {
    $("#cookieFilename").value = "douyin.txt";
    $("#cookieContent").value = "";
    selectedCookieFilename = "";
  }
}

function renderCookieList() {
  const listEl = $("#cookieList");
  listEl.replaceChildren();
  for (const c of currentCookies) {
    const li = document.createElement("li");
    li.className = `cookie-item ${c.filename === selectedCookieFilename ? "active" : ""}`;
    li.textContent = c.filename;
    li.addEventListener("click", () => selectCookie(c.filename));
    listEl.appendChild(li);
  }
}

function selectCookie(filename) {
  selectedCookieFilename = filename;
  const item = currentCookies.find((c) => c.filename === filename);
  if (item) {
    $("#cookieFilename").value = item.filename;
    $("#cookieContent").value = item.content;
  }
  renderCookieList();
}

// Logs
async function fetchLogs() {
  const res = await api("/api/logs");
  const logBox = $("#logContent");
  logBox.textContent = res.logs || "暂无日志";
  logBox.scrollTop = logBox.scrollHeight;
}

// Files
async function fetchFiles() {
  const res = await api("/api/files");
  const body = $("#fileTableBody");
  body.replaceChildren();

  const files = res.files || [];
  if (files.length === 0) {
    body.innerHTML = '<tr><td colspan="4" class="empty">暂无已录制切片文件</td></tr>';
    return;
  }

  const convertSelect = $("#convertSelectFile");
  if (convertSelect) {
    convertSelect.replaceChildren();
    const tsFiles = files.filter((f) => f.name.toLowerCase().endsWith(".ts"));
    for (const f of tsFiles) {
      const opt = document.createElement("option");
      opt.value = f.rel_path;
      opt.textContent = `${f.rel_path} (${f.size_mb} MB)`;
      convertSelect.appendChild(opt);
    }
  }

  for (const f of files) {
    const isTs = f.name.toLowerCase().endsWith(".ts");
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><strong>${escapeHtml(f.rel_path)}</strong></td>
      <td>${f.size_mb} MB</td>
      <td>${new Date(f.mtime).toLocaleString()}</td>
      <td>
        <button class="preview-file-btn outline-btn sm-btn" style="margin-right:6px;">▶️ 预览</button>
        ${
          isTs
            ? '<button class="convert-file-btn accent-btn sm-btn" style="margin-right:6px;">🔄 转 MP4</button>'
            : ''
        }
        <button class="delete-file-btn danger-btn sm-btn">删除</button>
      </td>
    `;

    tr.querySelector(".preview-file-btn").addEventListener("click", () => openFilePreview(f));

    if (isTs) {
      tr.querySelector(".convert-file-btn").addEventListener("click", () => convertSingleTS(f));
    }

    tr.querySelector(".delete-file-btn").addEventListener("click", async () => {
      if (confirm(`确定要删除文件 ${f.name} 吗？`)) {
        await api(`/api/files?path=${encodeURIComponent(f.rel_path)}`, { method: "DELETE" });
        showToast(`已删除 ${f.name}`);
        await fetchFiles();
      }
    });
    body.appendChild(tr);
  }
}

async function convertSingleTS(file) {
  const deleteOriginal = confirm(`将 ${file.name} 高速转换为 MP4 后，是否自动删除原 .ts 文件？\n【确定】删除原 TS 文件 | 【取消】保留原 TS 文件`);
  showToast(`正在将 ${file.name} 无损转换成 MP4，请稍候...`);
  try {
    const res = await api("/api/convert_ts", {
      method: "POST",
      body: JSON.stringify({ path: file.rel_path, delete_original: deleteOriginal }),
    });
    showToast(res.message || "转换成功！");
    await fetchFiles();
  } catch (err) {
    showToast(`转换失败: ${err.message}`);
  }
}

function openFilePreview(file) {
  const modal = $("#filePlayerModal");
  const title = $("#filePlayerTitle");
  const video = $("#fileVideo");
  const fileUrl = `/stream_files/${file.rel_path}`;

  title.textContent = `🎬 预览切片文件: ${file.name}`;
  video.src = fileUrl;
  modal.showModal();
  video.play().catch(() => {});
}

// ----------------------------------------------------
// 6. Wizard Modal Logic
// ----------------------------------------------------
const wizardModal = $("#wizardModal");

function updateWizardUI() {
  $$(".wizard-steps .step").forEach((el) => {
    el.classList.toggle("active", Number(el.dataset.step) === currentWizardStep);
  });
  $$(".step-pane").forEach((el, index) => {
    el.classList.toggle("active", index + 1 === currentWizardStep);
  });
  $("#wizPrevBtn").disabled = currentWizardStep === 1;
  $("#wizNextBtn").textContent = currentWizardStep === 3 ? "完成初始化" : "下一步";
}

function openWizard() {
  currentWizardStep = 1;
  updateWizardUI();
  wizardModal.showModal();
}

// ----------------------------------------------------
// 7. Event Listeners Setup
// ----------------------------------------------------
function initEventListeners() {
  $("#wizardBtn").addEventListener("click", openWizard);

  $("#wizPrevBtn").addEventListener("click", () => {
    if (currentWizardStep > 1) {
      currentWizardStep--;
      updateWizardUI();
    }
  });

  $("#wizNextBtn").addEventListener("click", async () => {
    if (currentWizardStep === 1) {
      currentWizardStep = 2;
      updateWizardUI();
    } else if (currentWizardStep === 2) {
      const name = $("#wizName").value.trim();
      const url = $("#wizUrl").value.trim();
      const provider = $("#wizProvider").value;
      
      if (name && url) {
        config.streams ||= [];
        config.streams.push({
          name,
          enabled: true,
          url,
          provider,
          quality: "best",
          headers: { "User-Agent": "Mozilla/5.0" },
        });
        renderStreams();
      }
      
      config.global.scan_interval_seconds = Number($("#wizScan").value || 300);
      config.global.max_parallel_recordings = Number($("#wizParallel").value || 3);
      config.global.min_free_space_gb = Number($("#wizMinFree").value || 5);
      loadGlobalForm();

      currentWizardStep = 3;
      updateWizardUI();
    } else if (currentWizardStep === 3) {
      await saveConfig();
      wizardModal.close();
      showToast("🎉 初始化成功！应用已上线常驻运行");
    }
  });

  // Cookie Store Events
  $("#newCookieBtn").addEventListener("click", () => {
    selectedCookieFilename = "";
    $("#cookieFilename").value = "new_cookie.txt";
    $("#cookieContent").value = "";
    renderCookieList();
  });

  $("#saveCookieBtn").addEventListener("click", async () => {
    const filename = $("#cookieFilename").value.trim();
    const content = $("#cookieContent").value;
    if (!filename) return showToast("请输入文件名");

    await api("/api/cookies", {
      method: "POST",
      body: JSON.stringify({ filename, content }),
    });
    showToast(`Cookie 文件 ${filename} 保存成功！`);
    await loadCookies();
  });

  $("#deleteCookieBtn").addEventListener("click", async () => {
    const filename = $("#cookieFilename").value.trim();
    if (!filename) return;
    if (!confirm(`确定要删除 Cookie 文件 ${filename} 吗？`)) return;

    await api(`/api/cookies/${encodeURIComponent(filename)}`, { method: "DELETE" });
    showToast(`已删除 ${filename}`);
    await loadCookies();
  });

  // Buttons
  $("#addBtn").addEventListener("click", () => {
    config.streams ||= [];
    config.streams.push({
      name: `主播${config.streams.length + 1}`,
      enabled: true,
      provider: "auto",
      url: "",
      quality: "best",
      headers: { "User-Agent": "Mozilla/5.0" },
    });
    renderStreams();
    showToast("已新增直播间，配置完成后请点击保存");
  });

  $("#saveBtn").addEventListener("click", () => saveConfig().catch((err) => showToast(err.message)));
  $("#refreshBtn").addEventListener("click", () => refreshStatus().catch((err) => showToast(err.message)));
  $("#refreshLogBtn").addEventListener("click", fetchLogs);
  $("#refreshFilesBtn").addEventListener("click", fetchFiles);

  // Video Overlay Controls
  const muteBtn = $("#muteToggleBtn");
  const fullscreenBtn = $("#fullscreenToggleBtn");
  const video = $("#previewVideo");
  const container = $(".video-container");

  if (muteBtn && video) {
    muteBtn.addEventListener("click", () => {
      video.muted = !video.muted;
      muteBtn.textContent = video.muted ? "🔇" : "🔊";
      showToast(video.muted ? "已静音" : "已开启声音");
    });
  }

  if (fullscreenBtn && container) {
    fullscreenBtn.addEventListener("click", () => {
      if (document.fullscreenElement) {
        document.exitFullscreen();
      } else {
        container.requestFullscreen().catch(() => {});
      }
    });
  }

  // Close File Player Modal
  $("#closeFilePlayerBtn")?.addEventListener("click", () => {
    const modal = $("#filePlayerModal");
    const video = $("#fileVideo");
    if (video) {
      video.pause();
      video.src = "";
    }
    if (modal) modal.close();
  });

  // Preview Quality Selector
  $("#previewQualitySelect")?.addEventListener("change", (e) => {
    const quality = e.target.value;
    showToast(`预览目标画质已设为: ${quality}`);
  });

  // TS to MP4 Convert Tool Modal
  const convertToolModal = $("#convertToolModal");
  $("#batchConvertBtn")?.addEventListener("click", async () => {
    await fetchFiles();
    const sel = $("#convertSelectFile");
    if (sel && sel.options.length > 0) {
      $("#convertInputFile").value = sel.value;
    }
    convertToolModal?.showModal();
  });

  // Modal Tab Switching
  $$(".convert-sub-nav .tab-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.convertTab;
      $$(".convert-sub-nav .tab-item").forEach((el) => el.classList.remove("active"));
      btn.classList.add("active");

      $$(".convert-pane").forEach((pane) => pane.classList.remove("active"));
      $(`#convert-tab-${tab}`)?.classList.add("active");
    });
  });

  $("#convertSelectFile")?.addEventListener("change", (e) => {
    $("#convertInputFile").value = e.target.value;
  });

  $("#closeConvertToolBtn")?.addEventListener("click", () => {
    convertToolModal?.close();
  });

  // Tab 1: Single file convert
  $("#startConvertBtn")?.addEventListener("click", async () => {
    const relPath = $("#convertInputFile").value.trim();
    const deleteOrig = $("#convertDeleteOrig").checked;
    if (!relPath) return showToast("请选择或输入要转换的 .ts 文件路径");

    showToast(`正在无损转换为 MP4...`);
    try {
      const res = await api("/api/convert_ts", {
        method: "POST",
        body: JSON.stringify({ path: relPath, delete_original: deleteOrig }),
      });
      showToast(res.message || "转换成功！");
      convertToolModal?.close();
      await fetchFiles();
    } catch (err) {
      showToast(`转换失败: ${err.message}`);
    }
  });

  // Tab 2: Batch convert all TS files
  $("#startBatchConvertBtn")?.addEventListener("click", async () => {
    const deleteOrig = $("#batchDeleteOrig").checked;
    const btn = $("#startBatchConvertBtn");
    const statusBox = $("#batchStatusBox");
    const statusText = $("#batchStatusText");

    btn.disabled = true;
    btn.textContent = "⌛ 正在全量转换中...";
    if (statusBox) statusBox.style.display = "block";
    if (statusText) statusText.textContent = "⏳ 正在扫描并调用 FFmpeg 无损转码所有 TS 文件，请稍候...";

    try {
      const res = await api("/api/convert_all_ts", {
        method: "POST",
        body: JSON.stringify({ delete_original: deleteOrig }),
      });
      if (statusText) statusText.textContent = `✅ ${res.message}`;
      showToast(res.message || "批量转换完成！");
      await fetchFiles();
    } catch (err) {
      if (statusText) statusText.textContent = `❌ 批量转换失败: ${err.message}`;
      showToast(`批量转换失败: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "⚡ 立即一键转换所有 TS 文件";
    }
  });

  // Tab 3: Upload local TS file convert
  const dropzone = $("#dropzone");
  const tsFileInput = $("#tsFileInput");
  let selectedUploadFile = null;

  if (dropzone && tsFileInput) {
    dropzone.addEventListener("click", () => tsFileInput.click());

    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });

    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));

    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
        handleUploadFileSelect(e.dataTransfer.files[0]);
      }
    });

    tsFileInput.addEventListener("change", (e) => {
      if (e.target.files && e.target.files.length > 0) {
        handleUploadFileSelect(e.target.files[0]);
      }
    });
  }

  function handleUploadFileSelect(file) {
    if (!file.name.toLowerCase().endswith?.(".ts") && !file.name.toLowerCase().endsWith(".ts")) {
      return showToast("只能选择 .ts 格式视频文件");
    }
    selectedUploadFile = file;
    $("#uploadFileName").textContent = file.name;
    $("#uploadFileSize").textContent = (file.size / (1024 * 1024)).toFixed(2) + " MB";
    $("#uploadFileInfo").style.display = "block";
    $("#uploadResultBox").style.display = "none";
    $("#startUploadConvertBtn").disabled = false;
  }

  $("#startUploadConvertBtn")?.addEventListener("click", async () => {
    if (!selectedUploadFile) return showToast("请先选择要上传的 .ts 文件");
    const btn = $("#startUploadConvertBtn");
    btn.disabled = true;
    btn.textContent = "⌛ 上传并转换中...";
    showToast("正在上传并转换中...");

    try {
      const formData = new FormData();
      formData.append("file", selectedUploadFile);

      const response = await fetch("/api/upload_convert_ts", {
        method: "POST",
        body: formData,
      });

      if (!response.ok) {
        const text = await response.text();
        throw new Error(text);
      }

      const res = await response.json();
      if (res.ok) {
        showToast(res.message || "转码成功！");
        $("#uploadResultText").textContent = res.message || "转码成功！";
        const link = $("#uploadDownloadLink");
        if (link) {
          link.href = `/stream_files/${res.output_path}`;
          link.textContent = `▶️ 点击预览 / 下载 ${res.filename}`;
        }
        $("#uploadResultBox").style.display = "block";
        await fetchFiles();
      } else {
        throw new Error(res.message || "转码失败");
      }
    } catch (err) {
      showToast(`上传转码失败: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "🚀 开始上传并转换 MP4";
    }
  });
}

// ----------------------------------------------------
// App Entry
// ----------------------------------------------------
document.addEventListener("DOMContentLoaded", () => {
  initNavigation();
  initEventListeners();

  loadConfig()
    .then(refreshStatus)
    .then(() => {
      if (!config.streams || config.streams.length === 0) {
        openWizard();
      }
    })
    .catch((err) => showToast(err.message));

  window.setInterval(() => refreshStatus().catch(() => {}), 10000);
});
