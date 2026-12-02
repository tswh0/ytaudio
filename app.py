import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
SCRIPT_PATH = str(BASE_DIR / "ytaudio")
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", str(BASE_DIR / "downloads"))).resolve()
MAX_CONCURRENT = max(1, int(os.environ.get("MAX_CONCURRENT", "2")))
MAX_JOBS = max(2, int(os.environ.get("MAX_JOBS", "20")))
MAX_DURATION = max(0, int(os.environ.get("MAX_DURATION", "10800")))
JOB_TTL = max(60, int(os.environ.get("JOB_TTL", "1800")))
RATE_LIMIT = max(0, int(os.environ.get("RATE_LIMIT", "15")))
MAX_BODY_BYTES = 65536

ALLOWED_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "soundcloud.com",
    "www.soundcloud.com",
    "m.soundcloud.com",
    "on.soundcloud.com",
}

log = logging.getLogger("ytaudio")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT)
_rate_hits: dict[str, deque[float]] = defaultdict(deque)


def _kill_pg(pid: int | None) -> None:
    if not pid:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def _cleanup_job_files(job: dict) -> None:
    _kill_pg(job.get("dl_pid"))
    job["dl_pid"] = None
    workdir = job.get("workdir")
    if workdir and os.path.isdir(workdir):
        shutil.rmtree(workdir, ignore_errors=True)
    job["workdir"] = None


def _validate_url(raw: str) -> str:
    url = raw.strip()
    if not url or len(url) > 2048:
        raise ValueError("Enter a valid YouTube or SoundCloud URL.")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://.")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError("Only YouTube and SoundCloud URLs are supported.")
    if host.endswith("youtube.com"):
        qs = parse_qs(parsed.query)
        if parsed.path.startswith("/playlist") or ("list" in qs and "v" not in qs):
            raise ValueError("Playlists are not supported; paste a single track URL.")
    return url


def _clean_tag(value: object, max_len: int = 200) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", value).strip()
    return cleaned[:max_len]


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:\*\?"<>\|\x00-\x1f]', "_", name.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or "audio"


def _unique_output_path(artist: str, song: str) -> Path:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    base = _sanitize_filename(f"{artist} - {song}" if artist else song)
    candidate = OUTPUT_DIR / f"{base}.m4a"
    if not candidate.exists():
        return candidate
    index = 2
    while True:
        candidate = OUTPUT_DIR / f"{base} ({index}).m4a"
        if not candidate.exists():
            return candidate
        index += 1


def _check_rate_limit(client_ip: str) -> bool:
    if RATE_LIMIT <= 0:
        return True
    now = time.monotonic()
    with _lock:
        hits = _rate_hits[client_ip]
        while hits and now - hits[0] > 60.0:
            hits.popleft()
        if len(hits) >= RATE_LIMIT:
            return False
        hits.append(now)
        return True


def _client_ip(request: Request) -> str:
    for header in ("x-real-ip", "cf-connecting-ip", "x-forwarded-for"):
        val = request.headers.get(header)
        if val:
            return val.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _purge_expired() -> None:
    now = time.monotonic()
    with _lock:
        expired_ids = [
            jid
            for jid, job in _jobs.items()
            if (job["status"] in ("done", "error", "ready") and now - job["updated_at"] > JOB_TTL)
            or (job["status"] == "saving" and now - job["updated_at"] > MAX_DURATION + JOB_TTL)
        ]
        for jid in expired_ids:
            job = _jobs.pop(jid)
            _cleanup_job_files(job)


class SecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        content_length = request.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
            return JSONResponse({"error": "Request too large."}, status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' https: data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'"
        )
        return response


async def _janitor(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            _purge_expired()


@asynccontextmanager
async def lifespan(_app: Starlette):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stop_event = asyncio.Event()
    task = asyncio.create_task(_janitor(stop_event))
    yield
    stop_event.set()
    await task
    with _lock:
        for job in list(_jobs.values()):
            _cleanup_job_files(job)
        _jobs.clear()


def _run_stage(workdir: str, url: str) -> dict:
    env = os.environ.copy()
    env["MAX_DURATION"] = str(MAX_DURATION)
    proc = subprocess.run(
        [SCRIPT_PATH, "--stage", workdir, url],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "Failed to read track metadata.").strip().splitlines()
        msg = err[-1] if err else "Failed to read track metadata."
        msg = re.sub(r"^(ytaudio|ERROR):\s*", "", msg)
        raise RuntimeError(msg)
    return json.loads(proc.stdout)


def _run_finish(job_id: str, output_path: Path, song: str, artist: str, genre: str) -> None:
    acquired = _semaphore.acquire(timeout=300)
    if not acquired:
        with _lock:
            job = _jobs.get(job_id)
            if job:
                job["status"] = "error"
                job["error"] = "Server busy; try again shortly."
                job["updated_at"] = time.monotonic()
                _cleanup_job_files(job)
        return
    try:
        with _lock:
            job = _jobs.get(job_id)
            if not job:
                return
            workdir = job["workdir"]
            dl_pid = str(job["dl_pid"])
            job["phase"] = "Downloading & tagging"
            job["updated_at"] = time.monotonic()
        proc = subprocess.run(
            [
                SCRIPT_PATH,
                "--finish",
                workdir,
                dl_pid,
                str(output_path),
                song,
                artist,
                song,
                genre,
            ],
            capture_output=True,
            text=True,
            timeout=max(600, MAX_DURATION),
        )
        with _lock:
            job = _jobs.get(job_id)
            if not job:
                return
            job["dl_pid"] = None
            job["workdir"] = None
            job["updated_at"] = time.monotonic()
            if proc.returncode != 0:
                lines = (proc.stderr or proc.stdout or "Conversion failed.").strip().splitlines()
                msg = lines[-1] if lines else "Conversion failed."
                job["status"] = "error"
                job["error"] = re.sub(r"^ytaudio:\s*", "", msg)
                log.warning("job=%s failed url=%s err=%s", job_id, job["url"], job["error"])
            else:
                job["status"] = "done"
                job["phase"] = "Saved"
                job["filename"] = output_path.name
                log.info("job=%s saved file=%s ip=%s", job_id, output_path.name, job["ip"])
    except Exception as exc:
        with _lock:
            job = _jobs.get(job_id)
            if job:
                job["status"] = "error"
                job["error"] = str(exc)
                job["updated_at"] = time.monotonic()
                _cleanup_job_files(job)
    finally:
        _semaphore.release()


async def index(_request: Request):
    return FileResponse(STATIC_DIR / "index.html")


async def healthz(_request: Request):
    return PlainTextResponse("ok")


async def inspect_url(request: Request):
    ip = _client_ip(request)
    if not _check_rate_limit(ip):
        return JSONResponse({"error": "Too many requests. Wait a moment."}, status_code=429, headers={"Retry-After": "30"})

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)

    try:
        url = _validate_url(str(body.get("url", "")))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    with _lock:
        active = sum(1 for j in _jobs.values() if j["status"] in ("ready", "saving"))
        if active >= MAX_JOBS:
            return JSONResponse({"error": "Too many active jobs. Try again shortly."}, status_code=429)

    workdir = tempfile.mkdtemp(prefix="ytaudio-")
    try:
        meta = await asyncio.to_thread(_run_stage, workdir, url)
    except Exception as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        return JSONResponse({"error": str(exc)}, status_code=400)

    job_id = uuid.uuid4().hex[:12]
    with _lock:
        _jobs[job_id] = {
            "id": job_id,
            "url": url,
            "ip": ip,
            "workdir": workdir,
            "dl_pid": meta["dl_pid"],
            "status": "ready",
            "phase": "Ready to confirm",
            "filename": None,
            "error": None,
            "updated_at": time.monotonic(),
        }

    return JSONResponse(
        {
            "id": job_id,
            "song": meta.get("song", ""),
            "artist": meta.get("artist", ""),
            "genre": meta.get("genre", ""),
            "thumbnail": meta.get("thumbnail", ""),
            "duration": meta.get("duration"),
            "extractor": meta.get("extractor", ""),
        }
    )


async def save_job(request: Request):
    job_id = request.path_params["job_id"]
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)

    song = _clean_tag(body.get("song"))
    artist = _clean_tag(body.get("artist"))
    genre = _clean_tag(body.get("genre"))
    if not song:
        return JSONResponse({"error": "Title cannot be empty."}, status_code=400)

    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return JSONResponse({"error": "Session expired. Fetch the URL again."}, status_code=404)
        if job["status"] != "ready":
            return JSONResponse({"error": "Job already submitted."}, status_code=409)
        output_path = _unique_output_path(artist, song)
        job["status"] = "saving"
        job["phase"] = "Queued"
        job["filename"] = output_path.name
        job["updated_at"] = time.monotonic()

    thread = threading.Thread(
        target=_run_finish,
        args=(job_id, output_path, song, artist, genre),
        daemon=True,
    )
    thread.start()

    return JSONResponse({"id": job_id, "status": "saving", "filename": output_path.name}, status_code=202)


async def job_status(request: Request):
    job_id = request.path_params["job_id"]
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return JSONResponse({"error": "Job not found."}, status_code=404)
        return JSONResponse(
            {
                "id": job["id"],
                "status": job["status"],
                "phase": job["phase"],
                "filename": job["filename"],
                "error": job["error"],
            }
        )


async def cancel_job(request: Request):
    job_id = request.path_params["job_id"]
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return JSONResponse({"ok": True})
        if job["status"] == "ready":
            _jobs.pop(job_id, None)
            _cleanup_job_files(job)
    return JSONResponse({"ok": True})


routes = [
    Route("/", index),
    Route("/healthz", healthz),
    Route("/api/inspect", inspect_url, methods=["POST"]),
    Route("/api/jobs/{job_id}/save", save_job, methods=["POST"]),
    Route("/api/jobs/{job_id}", job_status, methods=["GET"]),
    Route("/api/jobs/{job_id}", cancel_job, methods=["DELETE"]),
    Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
]

app = Starlette(
    routes=routes,
    middleware=[Middleware(SecurityMiddleware)],
    lifespan=lifespan,
)
