/* ── State ─────────────────────────────────────────────── */
let currentTab = "textarea";
let uploadedUrls = [];
let currentBatchId = null;
let batchActive = false; // a batch is running right now
let lastBatch = null; // latest counts of that batch (for the button label)
const sentUploads = new Set(); // imported-file links already sent to the running batch
let pollInterval = null;
let linkItems = []; // { id, url, typeHint, detectedType }
let linkMode = "auto"; // auto | pages | direct
let defaultFolderPath = "";

/* ── Saved settings (stored in SQLite by the server) ──── */
let settingsReady = false; // true once saved settings were loaded; nothing is saved before that
let applyingSettings = false; // true while the page is being filled from saved settings
let saveTimer = null;
let savedFlashTimer = null;

function collectSettings() {
  const o = getDownloadOptions();
  let folder = document.getElementById("folder-path").value.trim();
  if (folder === defaultFolderPath) folder = ""; // '' = "use the default folder"
  return {
    link_mode: o.link_mode,
    asset_types: o.asset_types,
    same_site: o.same_site,
    embedded_videos: o.embedded_videos,
    video_quality: o.video_quality,
    folder_path: folder,
    auto_resume: document.getElementById("opt-auto-resume").checked,
    max_concurrent:
      parseInt(document.getElementById("opt-concurrent").value, 10) || 1,
  };
}

function scheduleSaveSettings() {
  if (!settingsReady || applyingSettings) return;
  clearTimeout(saveTimer);
  saveTimer = setTimeout(saveSettingsNow, 400); // wait for typing / quick clicks to settle
}

function saveSettingsNow() {
  if (!settingsReady) return Promise.resolve();
  clearTimeout(saveTimer);
  return fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(collectSettings()),
  })
    .then((r) => r.json())
    .then((data) => {
      const el = document.getElementById("settings-saved");
      if (!el) return;
      el.textContent = data.error ? "" : "✓ Saved";
      clearTimeout(savedFlashTimer);
      savedFlashTimer = setTimeout(() => {
        el.textContent = "";
      }, 1500);
    })
    .catch((err) => console.warn("Could not save settings:", err));
}

function applySettings(st) {
  applyingSettings = true;
  try {
    setLinkMode(st.link_mode);
    const chips = [...document.querySelectorAll("#asset-chips .chip")];
    const all = chips.find((c) => c.dataset.type === "all");
    const others = chips.filter((c) => c !== all);
    others.forEach((c) =>
      c.classList.toggle("checked", st.asset_types.includes(c.dataset.type)),
    );
    all.classList.toggle(
      "checked",
      others.every((c) => c.classList.contains("checked")),
    );
    chips.forEach((c) =>
      c.setAttribute("aria-checked", c.classList.contains("checked")),
    );
    document.getElementById("opt-same-site").checked = !!st.same_site;
    document.getElementById("opt-embedded").checked = !!st.embedded_videos;
    document.getElementById("opt-auto-resume").checked =
      st.auto_resume !== false;
    document.getElementById("opt-concurrent").value = String(
      st.max_concurrent || 1,
    );
    document.getElementById("opt-video-quality").value = st.video_quality;
    document.getElementById("folder-path").value =
      st.folder_path || defaultFolderPath;
  } finally {
    applyingSettings = false;
  }
}

function resetSettings() {
  if (
    !confirm("Reset all options and the destination folder to their defaults?")
  )
    return;
  fetch("/api/settings/reset", { method: "POST" })
    .then((r) => r.json())
    .then((st) => {
      applySettings(st);
      showToast("Options reset to defaults", "success");
    });
}

/* ── Initial Config (Default Destination Folder) ────────── */
function initConfig() {
  const savedReq = fetch("/api/settings")
    .then((r) => r.json())
    .catch(() => null);
  fetch("/api/config")
    .then((r) => r.json())
    .then(async (data) => {
      if (data && data.default_folder) {
        defaultFolderPath = data.default_folder;
        const folderInput = document.getElementById("folder-path");
        if (folderInput) {
          if (
            !folderInput.value ||
            folderInput.value.includes("Downloads\\BulkDownloads")
          ) {
            folderInput.value = defaultFolderPath;
          }
          folderInput.placeholder = `Default: ${defaultFolderPath}`;
        }
      }
      const saved = await savedReq;
      if (saved && !saved.error) {
        applySettings(saved); // the user's last options win over the defaults
        settingsReady = true;
      }
    })
    .catch((err) => console.warn("Could not load config:", err));
}

/* ── Real-Time SQLite Stats Loader ─────────────────────── */
function loadStats() {
  fetch("/api/stats")
    .then((r) => r.json())
    .then((data) => {
      if (data.server_status) {
        updateServerUI(data.server_status === "running");
      }
      if (data.lifetime) updateHistoryStats(data.lifetime);
      if (data.active_batch) {
        currentBatchId = data.active_batch.id;
        updateStats(data.active_batch);
        showResults();
        updateResultsSummary(data.active_batch);
        updateDownloadButton(data.active_batch);
        const cancelBtn = document.getElementById("btn-cancel-batch");
        if (cancelBtn) {
          cancelBtn.classList.remove("hidden");
          cancelBtn.disabled = false;
          cancelBtn.textContent = "Cancel Download";
        }
        if (!pollInterval) {
          pollInterval = setInterval(pollStatus, 1000);
        }
      } else {
        // Nothing is processing: hide the current-download counters (e.g. after a reload)
        const statsRow = document.getElementById("stats-row");
        if (statsRow) statsRow.classList.add("hidden");
      }
    })
    .catch((err) => console.warn("Could not load stats:", err));
}

/* Lifetime totals shown at the top of the History page */
function updateHistoryStats(t) {
  const set = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.textContent = v || 0;
  };
  set("hist-stat-total", t.total_links);
  set("hist-stat-success", t.total_success);
  set("hist-stat-images", t.total_images);
  set("hist-stat-videos", t.total_videos);
  set("hist-stat-pages", t.total_pages);
  set("hist-stat-other", t.total_other);
  set("hist-stat-failed", t.total_failed);
}

/* ── Server Status Controls ────────────────────────────── */
function updateServerUI(isRunning) {
  const stopBtn = document.getElementById("btn-stop-server");
  const startBtn = document.getElementById("btn-start-server");
  if (isRunning) {
    if (stopBtn) stopBtn.classList.remove("hidden");
    if (startBtn) startBtn.classList.add("hidden");
  } else {
    if (stopBtn) stopBtn.classList.add("hidden");
    if (startBtn) startBtn.classList.remove("hidden");
  }
}

function checkServerHealth() {
  fetch("/api/server/status")
    .then((r) => r.json())
    .then((data) => {
      updateServerUI(data.status === "running");
    })
    .catch(() => {
      updateServerUI(false);
    });
}

function stopServer() {
  if (
    !confirm(
      "Are you sure you want to stop the backend server? Active downloads will be halted.",
    )
  )
    return;
  const stopBtn = document.getElementById("btn-stop-server");
  if (stopBtn) {
    stopBtn.disabled = true;
    stopBtn.innerHTML = '<span class="spinner"></span> Stopping...';
  }
  fetch("/api/server/stop", { method: "POST" })
    .then((r) => r.json())
    .then((data) => {
      updateServerUI(false);
      showToast("Server stopped. Downloads halted.", "info");
      if (stopBtn) {
        stopBtn.disabled = false;
        stopBtn.innerHTML =
          '<span style="color:var(--red);margin-right:4px;">⏹</span> Stop Server';
      }
      loadStats();
    })
    .catch(() => {
      updateServerUI(false);
      showToast("Server stopped.", "info");
      if (stopBtn) {
        stopBtn.disabled = false;
        stopBtn.innerHTML =
          '<span style="color:var(--red);margin-right:4px;">⏹</span> Stop Server';
      }
    });
}

function startServer() {
  const startBtn = document.getElementById("btn-start-server");
  if (startBtn) {
    startBtn.disabled = true;
    startBtn.innerHTML = '<span class="spinner"></span> Starting...';
  }
  fetch("/api/server/start", { method: "POST" })
    .then((r) => r.json())
    .then((data) => {
      updateServerUI(true);
      showToast("Server started successfully!", "success");
      if (startBtn) {
        startBtn.disabled = false;
        startBtn.innerHTML =
          '<span style="color:var(--green);margin-right:4px;">▶</span> Start Server';
      }
      loadStats();
    })
    .catch(() => {
      if (startBtn) {
        startBtn.disabled = false;
        startBtn.innerHTML =
          '<span style="color:var(--green);margin-right:4px;">▶</span> Start Server';
      }
      showToast(
        'Backend process is not running. Please run "python app.py" in terminal.',
        "error",
      );
    });
}

document.addEventListener("DOMContentLoaded", () => {
  initConfig();
  loadStats();
  checkServerHealth();
  setInterval(checkServerHealth, 5000);
});

function resetToDefaultFolder() {
  if (defaultFolderPath) {
    document.getElementById("folder-path").value = defaultFolderPath;
    scheduleSaveSettings();
    showToast(`Destination set to default: ${defaultFolderPath}`, "info");
  }
}

function cancelCurrentBatch() {
  if (!currentBatchId) return;
  if (!confirm("Are you sure you want to cancel the active download?")) return;
  const btn = document.getElementById("btn-cancel-batch");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Cancelling...";
  }
  fetch(`/api/batch/${currentBatchId}/cancel`, { method: "POST" })
    .then((r) => r.json())
    .then(() => {
      showToast("Download cancellation requested", "info");
    })
    .catch((err) => showToast("Error cancelling batch: " + err, "error"));
}

/* ── Download options ──────────────────────────────────── */
const LINK_MODE_HINTS = {
  auto: "Image and video links are downloaded directly. Anything else (like https://example.com) is opened as a web page and scanned for files.",
  pages:
    "Every link is opened as a web page and scanned. A link that turns out to be a file is just downloaded as it is.",
  direct:
    "Each link is downloaded exactly as given. Nothing is scanned — use this only for links that point straight to a file.",
};

function setLinkMode(mode) {
  linkMode = mode;
  document
    .querySelectorAll("#link-mode-group button")
    .forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  document.getElementById("link-mode-hint").textContent = LINK_MODE_HINTS[mode];
  document
    .getElementById("page-options")
    .classList.toggle("opts-disabled", mode === "direct");
  renderLinkList();
  scheduleSaveSettings();
}

function toggleAssetChip(chip) {
  const chips = [...document.querySelectorAll("#asset-chips .chip")];
  const all = chips.find((c) => c.dataset.type === "all");
  const others = chips.filter((c) => c !== all);
  if (chip === all) {
    const on = !all.classList.contains("checked");
    chips.forEach((c) => c.classList.toggle("checked", on));
  } else {
    chip.classList.toggle("checked");
    all.classList.toggle(
      "checked",
      others.every((c) => c.classList.contains("checked")),
    );
  }
  chips.forEach((c) =>
    c.setAttribute("aria-checked", c.classList.contains("checked")),
  );
  scheduleSaveSettings();
}

function getSelectedAssetTypes() {
  return [...document.querySelectorAll("#asset-chips .chip.checked")]
    .map((c) => c.dataset.type)
    .filter((t) => t !== "all");
}

function getDownloadOptions() {
  return {
    link_mode: linkMode,
    asset_types: getSelectedAssetTypes(),
    same_site: document.getElementById("opt-same-site").checked,
    embedded_videos: document.getElementById("opt-embedded").checked,
    video_quality: document.getElementById("opt-video-quality").value,
  };
}

document.addEventListener("DOMContentLoaded", () => {
  const chipRow = document.getElementById("asset-chips");
  chipRow.addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (chip) toggleAssetChip(chip);
  });
  chipRow.addEventListener("keydown", (e) => {
    const chip = e.target.closest(".chip");
    if (chip && (e.key === "Enter" || e.key === " ")) {
      e.preventDefault();
      toggleAssetChip(chip);
    }
  });
  setLinkMode("auto");
  [
    "opt-same-site",
    "opt-embedded",
    "opt-auto-resume",
    "opt-concurrent",
    "opt-video-quality",
    "folder-path",
  ].forEach((id) => {
    const el = document.getElementById(id);
    el.addEventListener("change", scheduleSaveSettings);
    el.addEventListener("input", scheduleSaveSettings);
  });
});

/* ── Download Settings modal ───────────────────────────── */
function openSettingsModal() {
  document.getElementById("settings-modal").classList.remove("hidden");
  document.body.style.overflow = "hidden";
}

function closeSettingsModal() {
  document.getElementById("settings-modal").classList.add("hidden");
  document.body.style.overflow = "";
  saveSettingsNow(); // make sure nothing typed in the folder box is lost
}

document.addEventListener("keydown", (e) => {
  const m = document.getElementById("settings-modal");
  if (e.key === "Escape" && m && !m.classList.contains("hidden"))
    closeSettingsModal();
});

/* ── Navigation ────────────────────────────────────────── */
function showSection(name) {
  document
    .getElementById("section-download")
    .classList.toggle("hidden", name !== "download");
  document
    .getElementById("section-history")
    .classList.toggle("hidden", name !== "history");
  // document.getElementById('nav-download').classList.toggle('active', name === 'download');
  document
    .getElementById("nav-history")
    .classList.toggle("active", name === "history");
  if (name === "history") {
    historyPage = 1;
    loadHistory();
    loadStats();
  }
}

/* ── Tabs ──────────────────────────────────────────────── */
function switchTab(tab) {
  currentTab = tab;
  document
    .getElementById("tab-textarea")
    .classList.toggle("active", tab === "textarea");
  document
    .getElementById("tab-excel")
    .classList.toggle("active", tab === "excel");
  document
    .getElementById("tab-content-textarea")
    .classList.toggle("hidden", tab !== "textarea");
  document
    .getElementById("tab-content-excel")
    .classList.toggle("hidden", tab !== "excel");
}

/* ── Link Management ───────────────────────────────────── */
let linkIdCounter = 0;

function addLinkFromInput() {
  const input = document.getElementById("single-link-input");
  const url = input.value.trim();
  if (!url) return;
  if (!url.startsWith("http")) {
    showToast("Please enter a valid URL starting with http/https", "error");
    return;
  }
  addLinkItem(url);
  input.value = "";
  input.focus();
}

// Allow Enter key to add link
document.addEventListener("DOMContentLoaded", () => {
  const singleInput = document.getElementById("single-link-input");
  if (singleInput) {
    singleInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        addLinkFromInput();
      }
    });
  }
});

document.addEventListener("DOMContentLoaded", () => {
  const ta = document.getElementById("bulk-links-input");
  if (ta) ta.addEventListener("input", refreshStartButton);
});

function addBulkLinks() {
  const textarea = document.getElementById("bulk-links-input");
  const val = textarea.value.trim();
  if (!val) return;
  const lines = val
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l.startsWith("http"));
  if (!lines.length) {
    showToast("No valid URLs found", "error");
    return;
  }
  lines.forEach((url) => addLinkItem(url));
  textarea.value = "";
  showToast(
    `Added ${lines.length} URL${lines.length !== 1 ? "s" : ""}`,
    "success",
  );
}

function addLinkItem(url) {
  // Check for duplicates
  if (linkItems.some((item) => item.url === url)) {
    showToast("This URL is already in the list", "error");
    return;
  }
  linkIdCounter++;
  const detected = detectTypeFromUrl(url);
  linkItems.push({
    id: linkIdCounter,
    url: url,
    typeHint: "auto",
    detectedType: detected,
  });
  renderLinkList();
}

function removeLinkItem(id) {
  linkItems = linkItems.filter((item) => item.id !== id);
  renderLinkList();
}

// Remove every link of the list at once. Links already sent to a running download are
// in its queue: they stay (use "Cancel Download" to stop those).
function clearLinkList() {
  const n = linkItems.filter((i) => !i.sent).length;
  if (!n) {
    showToast(
      'These links are already downloading. Use "Cancel Download" to stop them.',
      "info",
    );
    return;
  }
  if (
    n > 1 &&
    !confirm(
      `Remove ${n === linkItems.length ? "all " : ""}${n} links from the list?`,
    )
  )
    return;
  linkItems = linkItems.filter((i) => i.sent);
  renderLinkList();
  showToast(`Removed ${n} link${n !== 1 ? "s" : ""}`, "success");
}

function setLinkType(id, typeHint) {
  const item = linkItems.find((i) => i.id === id);
  if (item) {
    item.typeHint = typeHint;
    renderLinkList();
  }
}

function detectTypeFromUrl(url) {
  const imageExts = [
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".svg",
    ".ico",
    ".tiff",
    ".tif",
    ".avif",
    ".heic",
    ".heif",
  ];
  const videoExts = [
    ".mp4",
    ".webm",
    ".mkv",
    ".avi",
    ".mov",
    ".wmv",
    ".flv",
    ".m4v",
    ".mpg",
    ".mpeg",
    ".3gp",
  ];
  const videoHosts = [
    "youtube.com",
    "youtu.be",
    "vimeo.com",
    "dailymotion.com",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "facebook.com",
    "reddit.com",
    "twitch.tv",
    "bilibili.com",
  ];

  const lowerUrl = url.toLowerCase();
  const path = new URL(url, "http://x").pathname.toLowerCase();
  const ext = path.substring(path.lastIndexOf("."));

  const fileExts = [
    ".css",
    ".js",
    ".mjs",
    ".pdf",
    ".zip",
    ".rar",
    ".7z",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".csv",
    ".txt",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".mp3",
    ".m4a",
    ".wav",
    ".ogg",
  ];

  if (imageExts.includes(ext)) return "image";
  if (videoExts.includes(ext)) return "video";
  const host = new URL(url, "http://x").hostname.replace(/^www\./, "");
  if (videoHosts.some((h) => host === h || host.endsWith("." + h)))
    return "video";
  if (fileExts.includes(ext)) return "file";
  return "page";
}

// What will actually happen to this link (per-link choice wins over the global mode)
function effectiveType(item) {
  if (
    item.typeHint === "page" ||
    item.typeHint === "image" ||
    item.typeHint === "video"
  )
    return item.typeHint;
  if (item.detectedType === "page" && linkMode === "direct") return "file";
  return item.detectedType;
}

function renderLinkList() {
  const list = document.getElementById("link-list");
  const empty = document.getElementById("link-list-empty");
  const countNum = document.getElementById("link-count-num");
  const breakdown = document.getElementById("link-count-breakdown");

  countNum.textContent = linkItems.length;

  // "Clear all" is offered while there are links that are not downloading yet
  const clearBtn = document.getElementById("btn-clear-links");
  if (clearBtn) {
    clearBtn.style.display = linkItems.some((i) => !i.sent) ? "" : "none";
    clearBtn.textContent = linkItems.some((i) => i.sent)
      ? "Clear new links"
      : "Clear all";
  }

  const images = linkItems.filter((i) => effectiveType(i) === "image").length;
  const videos = linkItems.filter((i) => effectiveType(i) === "video").length;
  const pages = linkItems.filter((i) => effectiveType(i) === "page").length;
  const files = linkItems.filter((i) => effectiveType(i) === "file").length;
  const parts = [];
  if (pages) parts.push(`${pages} page${pages !== 1 ? "s" : ""} to scan`);
  if (images) parts.push(`${images} image${images !== 1 ? "s" : ""}`);
  if (videos) parts.push(`${videos} video${videos !== 1 ? "s" : ""}`);
  if (files) parts.push(`${files} other file${files !== 1 ? "s" : ""}`);
  breakdown.textContent = parts.join(", ");

  if (linkItems.length === 0) {
    list.innerHTML = "";
    empty.style.display = "block";
    refreshStartButton();
    return;
  }

  empty.style.display = "none";
  let html = "";
  linkItems.forEach((item, idx) => {
    const t = effectiveType(item);
    const icon =
      t === "image" ? "🖼" : t === "video" ? "🎬" : t === "page" ? "🌐" : "🔗";
    const urlClass =
      t === "image" ? "detected-image" : t === "video" ? "detected-video" : "";
    const badgeClass =
      t === "image"
        ? "badge-image"
        : t === "video"
          ? "badge-video"
          : t === "page"
            ? "badge-page"
            : "badge-auto";
    const badgeLabel =
      t === "image"
        ? "IMG"
        : t === "video"
          ? "VID"
          : t === "page"
            ? "PAGE"
            : "FILE";

    html += `
        <div class="link-row ${item.sent ? "sent" : ""}">
          <span class="link-row-number">${idx + 1}</span>
          <span class="link-row-icon">${icon}</span>
          <span class="link-row-url ${urlClass}" title="${escapeHtml(item.url)}">${escapeHtml(item.url)}</span>
          ${item.sent ? '<span class="queued-tag">In queue</span>' : ""}
          <span class="detected-badge ${badgeClass}">${badgeLabel}</span>
          <select class="link-type-select" ${item.sent ? "disabled" : ""} onchange="setLinkType(${item.id}, this.value)" title="How should this URL be downloaded?">
            <option value="auto" ${item.typeHint === "auto" ? "selected" : ""}>Auto</option>
            <option value="page" ${item.typeHint === "page" ? "selected" : ""}>Web page</option>
            <option value="image" ${item.typeHint === "image" ? "selected" : ""}>Image</option>
            <option value="video" ${item.typeHint === "video" ? "selected" : ""}>Video</option>
          </select>
          <button class="link-row-remove" onclick="removeLinkItem(${item.id})" title="Remove">✕</button>
        </div>`;
  });
  list.innerHTML = html;
  refreshStartButton();
}

function countLinks() {
  // Legacy — now handled by renderLinkList
  renderLinkList();
}

/* ── File Upload ───────────────────────────────────────── */
const uploadZone = document.getElementById("upload-zone");

uploadZone.addEventListener("dragover", (e) => {
  e.preventDefault();
  uploadZone.classList.add("drag-over");
});
uploadZone.addEventListener("dragleave", () =>
  uploadZone.classList.remove("drag-over"),
);
uploadZone.addEventListener("drop", (e) => {
  e.preventDefault();
  uploadZone.classList.remove("drag-over");
  const file = e.dataTransfer.files[0];
  if (file) processFile(file);
});

function handleFileUpload(e) {
  const file = e.target.files[0];
  if (file) processFile(file);
}

function processFile(file) {
  const formData = new FormData();
  formData.append("file", file);

  fetch("/api/import-excel", { method: "POST", body: formData })
    .then((r) => r.json())
    .then((data) => {
      if (data.error) {
        showToast(data.error, "error");
        return;
      }
      uploadedUrls = data.urls;
      document.getElementById("preview-filename").textContent = file.name;
      document.getElementById("preview-count").textContent =
        `${data.count} URLs found`;
      document.getElementById("upload-preview").classList.add("show");
      renderExcelPreview();
      showToast(`Imported ${data.count} URLs from ${file.name}`, "success");
    })
    .catch((err) => showToast("Failed to parse file: " + err, "error"));
}

function renderExcelPreview() {
  const list = document.getElementById("excel-link-list");
  const more = document.getElementById("excel-link-more");
  const SHOW = 50;
  list.innerHTML = uploadedUrls
    .slice(0, SHOW)
    .map((url, i) => {
      const item = { typeHint: "auto", detectedType: detectTypeFromUrl(url) };
      const t = effectiveType(item);
      const badgeClass =
        t === "image"
          ? "badge-image"
          : t === "video"
            ? "badge-video"
            : t === "page"
              ? "badge-page"
              : "badge-auto";
      const badgeLabel =
        t === "image"
          ? "IMG"
          : t === "video"
            ? "VID"
            : t === "page"
              ? "PAGE"
              : "FILE";
      return `<div class="link-row"><span class="link-row-number">${i + 1}</span>
          <span class="link-row-url" title="${escapeHtml(url)}">${escapeHtml(url)}</span>
          <span class="detected-badge ${badgeClass}">${badgeLabel}</span></div>`;
    })
    .join("");
  more.textContent =
    uploadedUrls.length > SHOW ? `…and ${uploadedUrls.length - SHOW} more` : "";
}

function clearFile() {
  uploadedUrls = [];
  document.getElementById("excel-link-list").innerHTML = "";
  document.getElementById("excel-link-more").textContent = "";
  document.getElementById("file-input").value = "";
  document.getElementById("upload-preview").classList.remove("show");
}

/* ── Folder helpers ────────────────────────────────────── */
function getUserPath(folderName) {
  // Detect OS and build a plausible default path
  const isWindows = navigator.userAgent.indexOf("Windows") !== -1;
  if (isWindows) {
    // Try to detect the real username from the browser's user agent or other hints
    // Browsers don't expose the username directly, so we try common patterns
    let username = "testu"; // default fallback

    // Try to get username from the last saved path
    const lastPath = localStorage.getItem("lastFolderPath") || "";
    if (lastPath) {
      // Extract username from path like C:\Users\USERNAME\...
      const match = lastPath.match(/^[A-Z]:\\Users\\([^\\]+)/i);
      if (match) username = match[1];
    }

    return `C:\\Users\\${username}\\${folderName}`;
  }
  return `/home/user/${folderName}`;
}

/* ── Folder Browse ─────────────────────────────────────── */
function browseFolder() {
  // Strategy: Use showDirectoryPicker to let user pick a folder,
  // then combine the picked folder name with the known base path
  // to build a full path like C:\Users\testu\Downloads\PickedFolder

  if ("showDirectoryPicker" in window) {
    window
      .showDirectoryPicker({ mode: "readwrite" })
      .then((handle) => {
        const pickedName = handle.name;
        // Get the base path (parent directory) from localStorage or use default
        const lastPath = localStorage.getItem("lastFolderPath") || "";
        let basePath;

        if (lastPath) {
          // Use the directory of the last saved path as the base
          // e.g., "C:\Users\testu\Downloads\OldFolder" -> "C:\Users\testu\Downloads"
          const sep = lastPath.includes("\\") ? "\\" : "/";
          const parts = lastPath.split(sep);
          parts.pop();
          basePath = parts.join(sep);
        } else {
          basePath = "C:\\Users\\testu";
        }

        const fullPath = `${basePath}\\${pickedName}`;
        document.getElementById("folder-path").value = fullPath;
        scheduleSaveSettings();
        showToast(
          `Selected "${pickedName}" — verify the path is correct`,
          "success",
        );
      })
      .catch((err) => {
        if (err.name !== "AbortError") {
          promptForFolderPath();
        }
      });
    return;
  }

  // Fallback for browsers without showDirectoryPicker
  promptForFolderPath();
}

function promptForFolderPath() {
  const lastPath =
    localStorage.getItem("lastFolderPath") || "C:\\Users\\testu\\Downloads";
  const path = prompt(
    "Enter the full destination folder path:\n\nExample: C:\\Users\\testu\\Downloads\\MyFolder\n\nTip: Open File Explorer, navigate to your folder, and copy the path from the address bar.",
    lastPath,
  );
  if (path) {
    document.getElementById("folder-path").value = path.trim();
    scheduleSaveSettings();
  }
}

/* ── Drag and Drop folder detection ────────────────────── */
// Allow user to drag a file from the target folder to auto-fill the path
document.addEventListener("dragover", function (e) {
  e.preventDefault();
  e.dataTransfer.dropEffect = "copy";
});

document.addEventListener("drop", function (e) {
  e.preventDefault();
  if (e.dataTransfer.files.length > 0) {
    const file = e.dataTransfer.files[0];
    let folderPath = "";

    // Try to get the full path from the file
    if (file.path) {
      // file.path is available in some browsers (Electron, older Chrome)
      const parts = file.path.split("/");
      parts.pop(); // Remove filename
      folderPath = parts.join("/");
      // Convert /C:/ style to C:\ style for Windows
      if (folderPath.match(/^\/[A-Za-z]:/)) {
        folderPath = folderPath.substring(1).replace(/\//g, "\\");
      }
    } else if (file.webkitRelativePath) {
      // webkitRelativePath gives "folderName/subfolder/file.ext"
      const relativePath = file.webkitRelativePath;
      const parts = relativePath.split("/");
      parts.pop(); // Remove filename
      // We only get relative path, not full path
      // Use as a hint
      folderPath = parts.join("\\");
    }

    if (folderPath) {
      document.getElementById("folder-path").value = folderPath;
      scheduleSaveSettings();
      showToast(`Path set to: ${folderPath}`, "success");
    } else {
      // Can't determine path — show prompt
      showToast(
        "Could not detect full path. Please type it manually.",
        "error",
      );
      promptForFolderPath();
    }
  }
});

/* ── Start Download ────────────────────────────────────── */
function startDownload() {
  // Process any pending text in the bulk textarea first
  addBulkLinks();

  // While a batch is running, only links that are not in its queue yet are sent
  const joining = batchActive && !!currentBatchId;
  let items = [];
  if (currentTab === "textarea") {
    items = linkItems
      .filter((item) => !(joining && item.sent))
      .map((item) => ({ url: item.url, type_hint: item.typeHint }));
  } else {
    items = uploadedUrls
      .filter((url) => !(joining && sentUploads.has(url)))
      .map((url) => ({ url: url, type_hint: "auto" }));
  }

  if (!items.length) {
    showToast("Please add at least one URL", "error");
    return;
  }

  // Destination folder is optional: fallback to defaultFolderPath
  let folder = document.getElementById("folder-path").value.trim();
  if (!folder) {
    folder = defaultFolderPath || "";
    if (folder) document.getElementById("folder-path").value = folder;
  }

  const options = getDownloadOptions();
  if (linkMode !== "direct" && options.asset_types.length === 0) {
    showToast("Select at least one file type to download from pages", "error");
    openSettingsModal();
    return;
  }

  if (folder) localStorage.setItem("lastFolderPath", folder);
  saveSettingsNow();

  const btn = document.getElementById("btn-download");
  btn.disabled = true;
  btn.innerHTML =
    '<span class="spinner"></span> ' +
    (joining ? "Adding to queue..." : "Starting...");
  btn.dataset.shown = "";

  // Show cancel button in Live Results header
  const cancelBtn = document.getElementById("btn-cancel-batch");
  if (cancelBtn) {
    cancelBtn.classList.remove("hidden");
    cancelBtn.disabled = false;
    cancelBtn.textContent = "Cancel Download";
  }

  fetch("/api/download", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      items,
      folder_path: folder,
      options,
      batch_id: joining ? currentBatchId : undefined,
    }),
  })
    .then((r) => r.json())
    .then((data) => {
      if (data.error) {
        showToast(data.error, "error");
        if (joining) {
          refreshStartButton();
          return;
        }
        btn.disabled = false;
        btn.innerHTML = originalBtnHtml;
        if (cancelBtn) cancelBtn.classList.add("hidden");
        return;
      }
      if (data.queued) {
        // joined the running batch: same Live Results, the new links wait at the end of the queue
        markSubmitted(items);
        let msg = `Added ${data.added} link${data.added !== 1 ? "s" : ""} to the queue`;
        if (data.skipped) msg += ` (${data.skipped} already in this download)`;
        showToast(msg, "success");
        refreshStartButton();
        return;
      }
      if (joining) {
        // the previous batch had just finished: its links are done, this starts a new batch
        linkItems = linkItems.filter((i) => !i.sent);
        sentUploads.clear();
      }
      currentBatchId = data.batch_id;
      batchActive = true;
      if (data.folder_path && !folder) {
        document.getElementById("folder-path").value = data.folder_path;
      }
      showToast(
        "Started processing " +
          data.total +
          " link" +
          (data.total !== 1 ? "s" : ""),
        "success",
      );
      setDownloadButtonBusy("Downloading… 0 / " + data.total);
      updateStats({ total_links: data.total, status: "pending" }); // zeroed counters for this batch
      showResults();
      markSubmitted(items);
      if (!pollInterval) pollInterval = setInterval(pollStatus, 1000);
    })
    .catch((err) => {
      showToast("Error: " + err, "error");
      if (joining) {
        refreshStartButton();
        return;
      }
      btn.disabled = false;
      btn.innerHTML = originalBtnHtml;
      if (cancelBtn) cancelBtn.classList.add("hidden");
    });
}

/* ── Queue helpers: links added while a download is running ───────── */
function markSubmitted(items) {
  const urls = new Set(items.map((i) => i.url));
  linkItems.forEach((i) => {
    if (urls.has(i.url)) i.sent = true;
  });
  if (currentTab !== "textarea") items.forEach((i) => sentUploads.add(i.url));
  renderLinkList();
}

function unsentCount() {
  let n = 0;
  if (currentTab === "textarea") {
    n = linkItems.filter((i) => !i.sent).length;
    const ta = document.getElementById("bulk-links-input");
    if (ta) {
      const typed = ta.value
        .split("\n")
        .map((l) => l.trim())
        .filter((l) => l.startsWith("http"));
      n += typed.filter((u) => !linkItems.some((i) => i.url === u)).length;
    }
  } else {
    n = uploadedUrls.filter((u) => !sentUploads.has(u)).length;
  }
  return n;
}

function setStartButton(html, disabled) {
  const btn = document.getElementById("btn-download");
  if (btn.dataset.shown !== html) {
    btn.innerHTML = html;
    btn.dataset.shown = html;
  }
  btn.disabled = disabled;
}

// While a batch runs: "Add N links to queue" when there are new links, otherwise the progress label
function refreshStartButton() {
  if (!batchActive) return;
  const n = unsentCount();
  if (n > 0) {
    setStartButton(
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg> Add ' +
        n +
        " link" +
        (n !== 1 ? "s" : "") +
        " to queue",
      false,
    );
  } else if (lastBatch) {
    const b = lastBatch;
    const done = (b.total_success || 0) + (b.total_failed || 0);
    const total = b.total_links || 0;
    const onlyWaiting = (b.waiting || 0) > 0 && !(b.downloading || 0);
    const label = onlyWaiting ? "Waiting for network…" : "Downloading…";
    setStartButton(
      '<span class="spinner"></span> ' +
        label +
        (total ? ` ${done} / ${total}` : ""),
      true,
    );
  }
}

// Start Download button while a batch runs: shows real progress instead of "Starting..."
function setDownloadButtonBusy(text) {
  const btn = document.getElementById("btn-download");
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span> ' + text;
  btn.dataset.shown = btn.innerHTML;
}

function updateDownloadButton(b) {
  if (!b || b.status === "completed" || b.status === "cancelled") return;
  batchActive = true;
  lastBatch = b;
  refreshStartButton();
}

const originalBtnHtml =
  '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> Start Download';

/* ── Poll Status ───────────────────────────────────────── */
function pollStatus() {
  if (!currentBatchId) return;
  fetch(`/api/batch/${currentBatchId}/status`)
    .then((r) => r.json())
    .then((data) => {
      updateStats(data.batch);
      updateResultsSummary(data.batch);
      updateResultsTable(data.items, data.total_items);
      updateDownloadButton(data.batch);

      if (
        data.batch.status === "completed" ||
        data.batch.status === "cancelled"
      ) {
        clearInterval(pollInterval);
        pollInterval = null;
        batchActive = false;
        lastBatch = null;
        const btn = document.getElementById("btn-download");
        btn.disabled = false;
        btn.innerHTML = originalBtnHtml;
        btn.dataset.shown = "";
        const cancelBtn = document.getElementById("btn-cancel-batch");
        if (cancelBtn) cancelBtn.classList.add("hidden");

        const isCancelled = data.batch.status === "cancelled";
        document.getElementById("live-status-badge").textContent = isCancelled
          ? "Cancelled"
          : "Completed";
        document.getElementById("live-status-badge").className =
          `badge ${isCancelled ? "badge-error" : "badge-success"}`;
        showToast(
          isCancelled
            ? "Download batch cancelled"
            : "Download batch completed!",
          isCancelled ? "error" : "success",
        );

        if (!isCancelled) {
          // Remove the links that were downloaded; links added meanwhile and not sent yet stay
          linkItems = linkItems.filter((i) => !i.sent);
        } else {
          linkItems.forEach((i) => {
            delete i.sent;
          });
        }
        sentUploads.clear();
        renderLinkList();

        // Smoothly hide top progress bar after a moment
        setTimeout(() => {
          const topWrap = document.getElementById("top-progress-wrap");
          if (topWrap) topWrap.classList.add("hidden");
        }, 1800);
      }
    });
}

/* ── Manual resume of interrupted files ────────────────── */
// Page shows a running batch again (after a Resume)
function enterRunningState() {
  const badge = document.getElementById("live-status-badge");
  badge.textContent = "Downloading...";
  badge.className = "badge badge-info";
  const cancelBtn = document.getElementById("btn-cancel-batch");
  if (cancelBtn) {
    cancelBtn.classList.remove("hidden");
    cancelBtn.disabled = false;
    cancelBtn.textContent = "Cancel Download";
  }
  document.getElementById("btn-resume-failed").classList.add("hidden");
  batchActive = true;
  setDownloadButtonBusy("Downloading…");
  if (!pollInterval) pollInterval = setInterval(pollStatus, 1000);
}

function resumeFailed() {
  if (!currentBatchId) return;
  fetch(`/api/batch/${currentBatchId}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  })
    .then((r) => r.json())
    .then((data) => {
      if (data.error) {
        showToast(data.error, "error");
        return;
      }
      showToast(
        `Resuming ${data.resumed} file${data.resumed !== 1 ? "s" : ""}…`,
        "success",
      );
      enterRunningState();
    })
    .catch((err) => showToast("Error: " + err, "error"));
}

/* ── Update Stats ──────────────────────────────────────── */
function updateStats(batch) {
  const statsRow = document.getElementById("stats-row");
  if (statsRow) statsRow.classList.remove("hidden");
  document.getElementById("stat-total").textContent = batch.total_links || 0;
  document.getElementById("stat-success").textContent =
    batch.total_success || 0;
  document.getElementById("stat-images").textContent = batch.total_images || 0;
  document.getElementById("stat-videos").textContent = batch.total_videos || 0;
  const pagesEl = document.getElementById("stat-pages");
  if (pagesEl) pagesEl.textContent = batch.total_pages || 0;
  document.getElementById("stat-other").textContent = batch.total_other || 0;
  document.getElementById("stat-failed").textContent = batch.total_failed || 0;

  const total = batch.total_links || 1;
  const done = (batch.total_success || 0) + (batch.total_failed || 0);
  const pct = Math.min(100, Math.round((done / total) * 100));

  // Live progress bar in black color fixed on top
  const topWrap = document.getElementById("top-progress-wrap");
  const topBar = document.getElementById("top-progress-bar");
  if (topWrap && topBar) {
    if (batch.status === "downloading" || (pct > 0 && pct < 100)) {
      topWrap.classList.remove("hidden");
      topBar.style.width = `${pct}%`;
    } else if (pct === 100) {
      topBar.style.width = "100%";
    }
  }
}

/* ── Show Results ──────────────────────────────────────── */
function showResults() {
  document.getElementById("results-card").classList.remove("hidden");
  document.getElementById("results-body").innerHTML = "";
  rowCache.clear();
  updateResultsSummary({});
  document.getElementById("live-status-badge").textContent = "Downloading...";
  document.getElementById("live-status-badge").className = "badge badge-info";
}

/* ── Update Results Table ──────────────────────────────── */
const TYPE_ICONS = {
  image: "🖼",
  video: "🎬",
  audio: "🎵",
  html: "🌐",
  page: "🌐",
  css: "🎨",
  js: "⚙️",
  font: "🔤",
  document: "📄",
};

function updateResultsSummary(b) {
  const set = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.textContent = v || 0;
  };
  set("sum-downloading", b.downloading);
  set("sum-pending", b.pending);
  set("sum-waiting", b.waiting);
  set("sum-paused", b.paused);
  const banner = document.getElementById("net-banner");
  if (banner) {
    banner.classList.toggle("hidden", !(b.waiting > 0));
    document.getElementById("net-banner-count").textContent = b.waiting || 0;
  }
  // Manual Resume: only for a finished batch that still has interrupted files
  const rb = document.getElementById("btn-resume-failed");
  if (rb) {
    const finished = b.status === "completed" || b.status === "cancelled";
    rb.classList.toggle("hidden", !(finished && b.resumable > 0));
    rb.textContent = `Resume all (${b.resumable || 0})`;
  }
  set("sum-completed", b.total_success);
  set("sum-failed", b.total_failed);
  set("sum-total", b.total_links);
}

// "obtained / total" text and a coloured bar for one file
function sizeCell(item) {
  const st = item.status;
  let done = item.bytes_done || 0,
    total = item.bytes_total || 0;
  let cls = "pbar-blue",
    pct = 0,
    text = "—";

  if (st === "completed") {
    const sz = item.file_size || total || done;
    cls = "pbar-green";
    pct = 100;
    if (sz) text = `${formatSize(sz)} / ${formatSize(sz)}`;
  } else if (st === "failed") {
    cls = "pbar-red";
    pct = total > 0 ? Math.min(100, (done / total) * 100) : 100;
    if (done || total)
      text = `${formatSize(done)} / ${total ? formatSize(total) : "?"}`;
  } else if (st === "paused" || st === "stopped") {
    cls = "pbar-gray";
    pct = total > 0 ? Math.min(100, (done / total) * 100) : 0;
    if (done || total)
      text = `${formatSize(done)} / ${total ? formatSize(total) : "?"}`;
  } else if (st === "waiting") {
    cls = "pbar-amber";
    pct = total > 0 ? Math.min(100, (done / total) * 100) : done ? 50 : 0;
    text = `${formatSize(done)} / ${total ? formatSize(total) : "?"}`;
  } else if (st === "downloading") {
    if (total > 0) pct = Math.min(100, (done / total) * 100);
    else cls = "pbar-indeterminate";
    text = `${formatSize(done)} / ${total ? formatSize(total) : "?"}`;
    const sp = item.speed_bps || 0;
    text += ` · <span class="speed-text">${sp > 0 ? formatSpeed(sp) : "starting…"}</span>`;
  }
  return `<div class="size-text">${text}</div>
        <div class="pbar ${cls}"><span style="width:${pct.toFixed(1)}%"></span></div>`;
}

// Buttons for one row, depending on what the file is doing
function actionButtons(item) {
  const st = item.status;
  const btn = (act, label, cls) =>
    `<button class="btn-act ${cls}" data-act="${act}" data-id="${item.id}">${label}</button>`;
  // a page that is still being scanned has nothing to pause
  const isScan =
    (item.file_type === "page" || item.file_type === "html") &&
    !item.bytes_total &&
    !item.bytes_done;
  if (st === "downloading" || st === "waiting" || st === "pending") {
    if (isScan && st !== "pending") return "";
    return (
      btn("pause", "⏸ Pause", "act-pause") + btn("stop", "⏹ Stop", "act-stop")
    );
  }
  if (st === "paused")
    return (
      btn("resume", "▶ Resume", "act-resume") +
      btn("stop", "⏹ Stop", "act-stop")
    );
  if (st === "failed" && item.resume_info)
    return (
      btn("resume", "▶ Resume", "act-resume") +
      btn("stop", "⏹ Stop", "act-stop")
    );
  if (st === "stopped" && item.resume_info)
    return btn("resume", "↻ Restart", "act-resume");
  return "";
}

function itemAction(id, act, btnEl) {
  if (btnEl) btnEl.disabled = true;
  fetch(`/api/item/${id}/${act}`, { method: "POST" })
    .then((r) => r.json())
    .then((data) => {
      if (data.error) {
        showToast(data.error, "error");
        return;
      }
      if (act === "resume") enterRunningState();
      pollStatus();
    })
    .catch((err) => showToast("Error: " + err, "error"))
    .finally(() => {
      if (btnEl) btnEl.disabled = false;
    });
}

// One click handler for all rows (rows are updated in place, so buttons keep working)
document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("results-body").addEventListener("click", (e) => {
    const b = e.target.closest("[data-act]");
    if (b) itemAction(parseInt(b.dataset.id, 10), b.dataset.act, b);
  });
});

const rowCache = new Map(); // item id -> <tr>

function setCell(td, html) {
  if (td.dataset.h !== html) {
    td.innerHTML = html;
    td.dataset.h = html;
  }
}

function updateResultsTable(items, total) {
  const tbody = document.getElementById("results-body");
  const noteEl = document.getElementById("results-note");
  const offset = Math.max((total || items.length) - items.length, 0);
  noteEl.classList.toggle("hidden", offset === 0);
  if (offset > 0)
    noteEl.textContent = `Showing the latest ${items.length} of ${total} items — all of them are still being saved.`;

  const keep = new Set();
  items.forEach((item, i) => {
    keep.add(item.id);
    let tr = rowCache.get(item.id);
    if (!tr || !tr.isConnected) {
      tr = document.createElement("tr");
      for (let c = 0; c < 6; c++) tr.appendChild(document.createElement("td"));
      tr.children[1].className = "td-url";
      tr.children[2].style.whiteSpace = "nowrap";
      rowCache.set(item.id, tr);
    }
    const statusClass =
      {
        completed: "badge-success",
        failed: "badge-error",
        waiting: "badge-waiting",
        paused: "badge-paused",
        stopped: "badge-stopped",
      }[item.status] || "badge-pending";
    const icon = TYPE_ICONS[item.file_type];
    const typeCell = icon
      ? `${icon} <span style="font-size:11px;color:var(--ink-4)">${escapeHtml(item.file_type)}</span>`
      : "—";

    let note = "";
    if (item.status === "failed" && item.error_message) {
      note = `<div class="td-note error" title="${escapeHtml(item.error_message)}">${escapeHtml(item.error_message)}</div>`;
    } else if (item.error_message) {
      const warn = item.status === "waiting" ? "warn" : "";
      note = `<div class="td-note ${warn}">${escapeHtml(item.error_message)}</div>`;
    } else if (item.status === "completed" && item.file_name) {
      note = `<div class="td-note">→ ${escapeHtml(item.file_name)}</div>`;
    }
    const from = item.page_url ? `from ${item.page_url}\n` : "";

    const tds = tr.children;
    setCell(tds[0], String(offset + i + 1));
    tds[1].title = from + item.url;
    setCell(tds[1], `${escapeHtml(item.url)}${note}`);
    setCell(tds[2], typeCell);
    setCell(tds[3], `<span class="badge ${statusClass}">${item.status}</span>`);
    setCell(tds[4], sizeCell(item));
    setCell(tds[5], `<div class="row-actions">${actionButtons(item)}</div>`);

    // keep the order without touching rows that are already in place
    if (tbody.children[i] !== tr)
      tbody.insertBefore(tr, tbody.children[i] || null);
  });
  [...rowCache.keys()].forEach((id) => {
    // drop rows that are no longer listed
    if (!keep.has(id)) {
      rowCache.get(id).remove();
      rowCache.delete(id);
    }
  });
}

/* ── History ───────────────────────────────────────────── */
const HISTORY_PAGE_SIZES = [10, 25, 50, 100, 500, 1000];
let historyPage = 1;
let historyPageSize = parseInt(localStorage.getItem("historyPageSize"), 10);
if (!HISTORY_PAGE_SIZES.includes(historyPageSize)) historyPageSize = 50; // default

function setHistoryPage(n) {
  historyPage = n;
  loadHistory();
}

function setHistoryPageSize(size) {
  historyPageSize = parseInt(size, 10) || 50;
  localStorage.setItem("historyPageSize", historyPageSize);
  historyPage = 1;
  loadHistory();
}

// 1 … 4 5 [6] 7 8 … 20
function pageButtons(page, pages) {
  const nums = new Set([
    1,
    pages,
    page - 2,
    page - 1,
    page,
    page + 1,
    page + 2,
  ]);
  const list = [...nums]
    .filter((n) => n >= 1 && n <= pages)
    .sort((a, b) => a - b);
  let out = "",
    prev = 0;
  list.forEach((n) => {
    if (n - prev > 1) out += '<span class="pager-gap">…</span>';
    out += `<button class="btn btn-sm ${n === page ? "btn-primary" : "btn-secondary"}" onclick="setHistoryPage(${n})">${n}</button>`;
    prev = n;
  });
  return out;
}

function historyPager(data) {
  const { page, pages, total, page_size } = data;
  const from = total ? (page - 1) * page_size + 1 : 0;
  const to = Math.min(page * page_size, total);
  const sizes = HISTORY_PAGE_SIZES.map(
    (n) =>
      `<option value="${n}" ${n === page_size ? "selected" : ""}>${n}</option>`,
  ).join("");
  return `<div class="history-pager">
        <div class="pager-size">
          <span>Rows per page</span>
          <select class="opt-select" onchange="setHistoryPageSize(this.value)">${sizes}</select>
          <span>Showing ${from}–${to} of ${total}</span>
        </div>
        <div class="pager-pages">
          <button class="btn btn-sm btn-secondary" onclick="setHistoryPage(1)" ${page <= 1 ? "disabled" : ""}>« First</button>
          <button class="btn btn-sm btn-secondary" onclick="setHistoryPage(${page - 1})" ${page <= 1 ? "disabled" : ""}>‹ Prev</button>
          ${pageButtons(page, pages)}
          <button class="btn btn-sm btn-secondary" onclick="setHistoryPage(${page + 1})" ${page >= pages ? "disabled" : ""}>Next ›</button>
          <button class="btn btn-sm btn-secondary" onclick="setHistoryPage(${pages})" ${page >= pages ? "disabled" : ""}>Last »</button>
        </div>
      </div>`;
}

function loadHistory() {
  fetch(`/api/history?page=${historyPage}&page_size=${historyPageSize}`)
    .then((r) => r.json())
    .then((data) => {
      const container = document.getElementById("history-content");
      const toolbar = document.getElementById("history-toolbar");
      if (toolbar)
        toolbar.style.display =
          data.batches && data.total > 0 ? "flex" : "none";
      if (!data.batches || data.total === 0) {
        container.innerHTML = `<div class="empty-state"><div class="empty-icon">📦</div><h3>No downloads yet</h3><p>Your download history will appear here after your first batch.</p></div>`;
        return;
      }
      historyPage = data.page; // the server may have moved us to a valid page
      const offset = (data.page - 1) * data.page_size;
      let html = `<div class="history-table-wrap"><table class="history-table">
            <thead><tr>
              <th>#</th>
              <th>Date</th>
              <th>Status</th>
              <th>Destination Folder</th>
              <th class="num">Total</th>
              <th class="num">Done</th>
              <th class="num">Images</th>
              <th class="num">Videos</th>
              <th class="num">Pages</th>
              <th class="num">Other</th>
              <th class="num">Failed</th>
              <th class="col-actions"></th>
            </tr></thead><tbody>`;
      data.batches.forEach((b, i) => {
        const date = new Date(b.created_at).toLocaleString();
        const statusClass =
          b.status === "completed"
            ? "badge-success"
            : b.status === "failed"
              ? "badge-error"
              : "badge-pending";
        html += `
            <tr>
              <td>${offset + i + 1}</td>
              <td class="col-date">${date}</td>
              <td><span class="badge ${statusClass}">${escapeHtml(b.status)}</span></td>
              <td class="col-folder">${escapeHtml(b.folder_path)}</td>
              <td class="num">${b.total_links || 0}</td>
              <td class="num" style="color:var(--green-text)">${b.total_success || 0}</td>
              <td class="num" style="color:var(--accent-text)">${b.total_images || 0}</td>
              <td class="num" style="color:var(--ship)">${b.total_videos || 0}</td>
              <td class="num" style="color:var(--develop)">${b.total_pages || 0}</td>
              <td class="num">${b.total_other || 0}</td>
              <td class="num" style="color:var(--red-text)">${b.total_failed || 0}</td>
              <td class="col-actions"><button class="btn btn-sm btn-danger" onclick="deleteHistory('${b.id}')">Delete</button></td>
            </tr>`;
      });
      html += "</tbody></table></div>" + historyPager(data);
      container.innerHTML = html;
    });
}

function deleteHistory(id) {
  if (!confirm("Delete this history record?")) return;
  fetch(`/api/history/${id}`, { method: "DELETE" }).then(() => {
    showToast("Deleted", "success");
    loadHistory();
    loadStats();
  });
}

function deleteAllHistory() {
  const total = document.getElementById("hist-stat-total").textContent;
  if (
    !confirm(
      `Delete the entire download history?\n\nThis removes every record and resets the totals above (${total} items).\nFiles you already downloaded stay on your disk. A download that is running right now is kept.`,
    )
  )
    return;
  fetch("/api/history", { method: "DELETE" })
    .then((r) => r.json())
    .then((data) => {
      if (data.error) {
        showToast(data.error, "error");
        return;
      }
      let msg = "History deleted";
      if (data.kept_running) msg += " (the running download was kept)";
      showToast(msg, "success");
      // the counters of a deleted batch must not stay on the Downloader page
      if (!(data.kept || []).includes(currentBatchId)) resetDownloadCounters();
      historyPage = 1;
      loadHistory();
      loadStats();
    })
    .catch((err) => showToast("Could not delete the history: " + err, "error"));
}

// Back to zero: the Downloader page's counters, Live Results and progress bar
function resetDownloadCounters() {
  if (pollInterval) {
    clearInterval(pollInterval);
    pollInterval = null;
  }
  currentBatchId = null;
  batchActive = false;
  lastBatch = null;
  [
    "stat-total",
    "stat-success",
    "stat-images",
    "stat-videos",
    "stat-pages",
    "stat-other",
    "stat-failed",
  ].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.textContent = "0";
  });
  updateResultsSummary({});
  document.getElementById("results-body").innerHTML = "";
  rowCache.clear();
  [
    "stats-row",
    "results-card",
    "top-progress-wrap",
    "btn-cancel-batch",
    "results-note",
  ].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.classList.add("hidden");
  });
  const topBar = document.getElementById("top-progress-bar");
  if (topBar) topBar.style.width = "0%";
}

/* ── Clear All ─────────────────────────────────────────── */
function clearAll() {
  linkItems = [];
  renderLinkList();
  const bulkInput = document.getElementById("bulk-links-input");
  if (bulkInput) bulkInput.value = "";
  const singleInput = document.getElementById("single-link-input");
  if (singleInput) singleInput.value = "";
  clearFile();
  const topWrap = document.getElementById("top-progress-wrap");
  if (topWrap) topWrap.classList.add("hidden");
  const cancelBtn = document.getElementById("btn-cancel-batch");
  if (cancelBtn) cancelBtn.classList.add("hidden");
  loadStats();
}

/* ── Toast ─────────────────────────────────────────────── */
function showToast(msg, type = "info") {
  const container = document.getElementById("toast-container");
  const toast = document.createElement("div");
  toast.className = `toast toast-${type}`;
  const icon = type === "success" ? "✓" : type === "error" ? "✕" : "ℹ";
  toast.innerHTML = `<span>${icon}</span> ${escapeHtml(msg)}`;
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = "0";
    toast.style.transform = "translateY(8px)";
    setTimeout(() => toast.remove(), 300);
  }, 4000);
}

/* ── Helpers ───────────────────────────────────────────── */
function formatSize(bytes) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + " KB";
  return (bytes / 1048576).toFixed(1) + " MB";
}

function formatSpeed(bps) {
  if (bps < 1024) return bps + " B/s";
  if (bps < 1048576) return (bps / 1024).toFixed(0) + " KB/s";
  return (bps / 1048576).toFixed(2) + " MB/s";
}

function escapeHtml(str) {
  const div = document.createElement("div");
  div.textContent = str;
  return div.innerHTML;
}
