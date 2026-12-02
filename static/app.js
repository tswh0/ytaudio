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
const savedFile = document.getElementById("saved-file");
const againBtn = document.getElementById("again-btn");
const errorLine = document.getElementById("error-line");

let currentJobId = null;
let pollTimer = null;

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

function resetAll() {
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  currentJobId = null;
  urlInput.value = "";
  songInput.value = "";
  artistInput.value = "";
  genreInput.value = "";
  coverImg.hidden = true;
  coverImg.removeAttribute("src");
  fetchBtn.disabled = false;
  fetchBtn.textContent = "Fetch track";
  saveBtn.disabled = false;
  showError("");
  setView("url");
  urlInput.focus();
}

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
    urlInput.focus();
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
  fetchBtn.disabled = true;
  fetchBtn.textContent = "Reading metadata…";
  document.body.dataset.state = "working";
  try {
    const res = await fetch("/api/inspect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.error || "Could not read track metadata.");
    }
    currentJobId = data.id;
    songInput.value = data.song || "";
    artistInput.value = data.artist || "";
    genreInput.value = data.genre || "";
    sourceBadge.textContent = (data.extractor || "audio").split(":")[0];
    durationText.textContent = formatDuration(data.duration);
    if (data.thumbnail) {
      coverImg.src = data.thumbnail;
      coverImg.hidden = false;
    } else {
      coverImg.hidden = true;
    }
    setView("tag");
    songInput.focus();
  } catch (err) {
    delete document.body.dataset.state;
    showError(err.message || "Failed to fetch track.");
  } finally {
    fetchBtn.disabled = false;
    fetchBtn.textContent = "Fetch track";
  }
});

cancelBtn.addEventListener("click", async () => {
  const jid = currentJobId;
  resetAll();
  if (jid) {
    fetch(`/api/jobs/${encodeURIComponent(jid)}`, { method: "DELETE" }).catch(() => {});
  }
});

async function pollJob(jobId) {
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.error || "Job failed.");
    }
    if (data.status === "done") {
      savedFile.textContent = data.filename || "Saved";
      setView("done");
      return;
    }
    if (data.status === "error") {
      setView("url");
      showError(data.error || "Conversion failed.");
      return;
    }
    progressText.textContent = data.phase ? `${data.phase}…` : "Downloading & tagging…";
    pollTimer = setTimeout(() => pollJob(jobId), 700);
  } catch (err) {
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
    setView("progress");
    pollJob(currentJobId);
  } catch (err) {
    saveBtn.disabled = false;
    showError(err.message || "Failed to save track.");
  }
});

againBtn.addEventListener("click", resetAll);
