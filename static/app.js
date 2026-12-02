const urlForm = document.getElementById("url-form");
const tagForm = document.getElementById("tag-form");
const progressPanel = document.getElementById("progress-panel");
const donePanel = document.getElementById("done-panel");
const urlInput = document.getElementById("url-input");
const pasteBtn = document.getElementById("paste-btn");
const fetchBtn = document.getElementById("fetch-btn");
const coverImg = document.getElementById("cover-img");
const sourceBadge = document.getElementById("source-badge");
const durationText = document.getElementById("duration-text");
const songInput = document.getElementById("song-input");
const artistInput = document.getElementById("artist-input");
const genreInput = document.getElementById("genre-input");
const cancelBtn = document.getElementById("cancel-btn");
const saveBtn = document.getElementById("save-btn");
const progressText = document.getElementById("progress-text");
const meterFill = document.getElementById("meter-fill");
const savedFile = document.getElementById("saved-file");
const copyBtn = document.getElementById("copy-btn");
const againBtn = document.getElementById("again-btn");
const errorLine = document.getElementById("error-line");
const liveStatus = document.getElementById("live-status");

const ALLOWED_HOSTS = new Set([
  "youtube.com",
  "www.youtube.com",
  "m.youtube.com",
  "music.youtube.com",
  "youtu.be",
  "soundcloud.com",
  "www.soundcloud.com",
  "m.soundcloud.com",
  "on.soundcloud.com",
]);

const POLL_RETRY_DELAYS = [1000, 2000, 3500, 5000];
const isCoarsePointer = () => window.matchMedia("(pointer: coarse)").matches;

let currentJobId = null;
let pollTimer = null;
let inspectAbort = null;

function announce(msg) {
  liveStatus.textContent = msg;
}

function showError(msg) {
  if (!msg) {
    errorLine.hidden = true;
    errorLine.textContent = "";
    return;
  }
  errorLine.textContent = msg;
  errorLine.hidden = false;
}

function formatDuration(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0) {
    return "";
  }
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${m}:${String(s).padStart(2, "0")}`;
}

function setProgress(pct) {
  if (typeof pct === "number" && Number.isFinite(pct)) {
    meterFill.classList.remove("indeterminate");
    meterFill.style.width = `${Math.max(4, Math.min(100, Math.round(pct)))}%`;
  } else {
    meterFill.style.width = "";
    meterFill.classList.add("indeterminate");
  }
}

function setView(view) {
  urlForm.hidden = view !== "url";
  tagForm.hidden = view !== "tag";
  progressPanel.hidden = view !== "progress";
  donePanel.hidden = view !== "done";
  if (view === "progress") {
    document.body.dataset.state = "working";
  } else {
    delete document.body.dataset.state;
  }
}

function clearJobState() {
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  currentJobId = null;
  saveBtn.disabled = false;
  setProgress(null);
}

function resetAll() {
  if (inspectAbort) {
    inspectAbort.abort();
    inspectAbort = null;
  }
  clearJobState();
  urlInput.value = "";
  songInput.value = "";
  artistInput.value = "";
  genreInput.value = "";
  coverImg.hidden = true;
  coverImg.removeAttribute("src");
  fetchBtn.disabled = false;
  fetchBtn.textContent = "Fetch track";
  copyBtn.textContent = "Copy name";
  showError("");
  setView("url");
  if (!isCoarsePointer()) {
    urlInput.focus();
  }
}

function isSupportedUrl(raw) {
  try {
    const u = new URL(raw);
    return (u.protocol === "http:" || u.protocol === "https:") && ALLOWED_HOSTS.has(u.hostname.toLowerCase());
  } catch {
    return false;
  }
}

coverImg.addEventListener("error", () => {
  coverImg.hidden = true;
  coverImg.removeAttribute("src");
});

pasteBtn.addEventListener("click", async () => {
  showError("");
  if (!navigator.clipboard || !navigator.clipboard.readText) {
    showError("Clipboard paste needs HTTPS or localhost — paste directly into the field.");
    urlInput.focus();
    return;
  }
  try {
    const text = (await navigator.clipboard.readText()).trim();
    if (!text) {
      showError("Clipboard is empty.");
      return;
    }
    urlInput.value = text;
    if (isSupportedUrl(text)) {
      urlForm.requestSubmit();
    } else {
      urlInput.focus();
    }
  } catch {
    showError("Clipboard access denied — paste directly into the field.");
    urlInput.focus();
  }
});

urlForm.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  showError("");
  const url = urlInput.value.trim();
  if (!url) {
    showError("Paste a YouTube or SoundCloud URL first.");
    urlInput.focus();
    return;
  }
  if (inspectAbort) {
    inspectAbort.abort();
  }
  inspectAbort = new AbortController();
  const timeoutId = setTimeout(() => inspectAbort.abort(), 65000);

  fetchBtn.disabled = true;
  fetchBtn.textContent = "Reading metadata…";
  document.body.dataset.state = "working";
  try {
    const res = await fetch("/api/inspect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
      signal: inspectAbort.signal,
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.error || "Could not read track metadata.");
    }
    currentJobId = data.id;
    saveBtn.disabled = false;
    songInput.value = data.song || "";
    artistInput.value = data.artist || "";
    genreInput.value = data.genre || "";
    sourceBadge.textContent = (data.extractor || "audio").split(":")[0];
    durationText.textContent = formatDuration(data.duration);
    if (data.thumbnail) {
      coverImg.hidden = false;
      coverImg.src = data.thumbnail;
    } else {
      coverImg.hidden = true;
      coverImg.removeAttribute("src");
    }
    setView("tag");
    announce("Track metadata loaded. Confirm title, artist, and genre.");
    if (!isCoarsePointer()) {
      songInput.focus();
    }
  } catch (err) {
    delete document.body.dataset.state;
    if (err.name === "AbortError") {
      showError("Timed out reading track metadata. Try again.");
    } else {
      showError(err.message || "Failed to fetch track.");
    }
  } finally {
    clearTimeout(timeoutId);
    inspectAbort = null;
    fetchBtn.disabled = false;
    fetchBtn.textContent = "Fetch track";
  }
});

cancelBtn.addEventListener("click", () => {
  const jid = currentJobId;
  resetAll();
  if (jid) {
    fetch(`/api/jobs/${encodeURIComponent(jid)}`, { method: "DELETE" }).catch(() => {});
  }
});

async function pollJob(jobId, retries = 0) {
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.error || "Job failed.");
    }
    if (data.status === "done") {
      clearJobState();
      savedFile.textContent = data.filename || "Saved";
      copyBtn.textContent = "Copy name";
      setView("done");
      announce(`Saved ${data.filename || "track"}`);
      return;
    }
    if (data.status === "error") {
      clearJobState();
      setView("url");
      showError(data.error || "Conversion failed.");
      return;
    }
    progressText.textContent = data.phase ? `${data.phase}…` : "Downloading & tagging…";
    setProgress(data.progress);
    pollTimer = setTimeout(() => pollJob(jobId, 0), 700);
  } catch (err) {
    if (retries < POLL_RETRY_DELAYS.length) {
      pollTimer = setTimeout(() => pollJob(jobId, retries + 1), POLL_RETRY_DELAYS[retries]);
      return;
    }
    clearJobState();
    setView("url");
    showError(err.message || "Lost connection to server.");
  }
}

tagForm.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  showError("");
  const song = songInput.value.trim();
  if (!song) {
    showError("Title cannot be empty.");
    songInput.focus();
    return;
  }
  if (!currentJobId) {
    resetAll();
    return;
  }
  saveBtn.disabled = true;
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(currentJobId)}/save`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        song,
        artist: artistInput.value.trim(),
        genre: genreInput.value.trim(),
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.error || "Could not save track.");
    }
    progressText.textContent = "Downloading & tagging…";
    setProgress(null);
    setView("progress");
    announce("Saving track.");
    pollJob(currentJobId, 0);
  } catch (err) {
    saveBtn.disabled = false;
    showError(err.message || "Failed to save track.");
  }
});

copyBtn.addEventListener("click", async () => {
  const name = savedFile.textContent.trim();
  if (!name || !navigator.clipboard || !navigator.clipboard.writeText) {
    return;
  }
  try {
    await navigator.clipboard.writeText(name);
    copyBtn.textContent = "Copied";
    setTimeout(() => {
      copyBtn.textContent = "Copy name";
    }, 1500);
  } catch {}
});

againBtn.addEventListener("click", resetAll);
