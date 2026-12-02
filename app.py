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
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
SCRIPT_PATH = str(BASE_DIR / "ytaudio")
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", str(BASE_DIR / "downloads"))).resolve()
MAX_CONCURRENT = max(1, int(os.environ.get("MAX_CONCURRENT", "2")))
MAX_JOBS = max(2, int(os.environ.get("MAX_JOBS", "20")))
MAX_DURATION = max(0, int(os.environ.get("MAX_DURATION", "10800")))
READY_TTL = max(60, int(os.environ.get("READY_TTL", "300")))
JOB_TTL = max(60, int(os.environ.get("JOB_TTL", "1800")))
RATE_LIMIT = max(0, int(os.environ.get("RATE_LIMIT", "15")))
TRUSTED_PROXY = os.environ.get("TRUSTED_PROXY", "").strip()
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

CSP_VALUE = (
    "default-src 'self'; "
    "img-src 'self' data: https://*.ytimg.com https://i.ytimg.com https://*.sndcdn.com https://*.googleusercontent.com; "
    "style-src 'self'; "
    "script-src 'self'; "
    "frame-ancestors 'none'"
)

PCT_RE = re.compile(r"YTAUDIO_PCT:\s*([0-9]+(?:\.[0-9]+)?)%")

log = logging.getLogger("ytaudio")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_reserved_names: set[str] = set()
_staging_count = 0
_rate_hits: dict[str, deque[float]] = defaultdict(deque)
_executor: ThreadPoolExecutor | None = None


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
    encoded = cleaned.encode("utf-8")
    if len(encoded) > 200:
        cleaned = encoded[:200].decode("utf-8", "ignore").rstrip(" .")
    return cleaned or "audio"


def _reserve_output_path(artist: str, song: str) -> Path:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    base = _sanitize_filename(f"{artist} - {song}" if artist else song)
    name = f"{base}.m4a"
    candidate = OUTPUT_DIR / name
    if name not in _reserved_names and not candidate.exists():
        _reserved_names.add(name)
        return candidate
    index = 2
    while True:
        name = f"{base} ({index}).m4a"
        candidate = OUTPUT_DIR / name
        if name not in _reserved_names and not candidate.exists():
            _reserved_names.add(name)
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
    peer = request.client.host if request.client else "unknown"
    if TRUSTED_PROXY and (TRUSTED_PROXY == "*" or peer == TRUSTED_PROXY):
        for header in ("x-real-ip", "cf-connecting-ip", "x-forwarded-for"):
            val = request.headers.get(header)
            if val:
                return val.split(",")[0].strip()
    return peer


def _read_progress(workdir: str | None) -> tuple[str, int | None]:
    if not workdir:
        return "Downloading & tagging", None
    if os.path.isfile(os.path.join(workdir, "dl.exit")):
        return "Tagging & embedding cover", 85
    dl_log = os.path.join(workdir, "dl.log")
    try:
        with open(dl_log, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            tail = fh.read().decode("utf-8", "ignore")
        matches = PCT_RE.findall(tail)
        if matches:
            pct = min(100.0, max(0.0, float(matches[-1])))
            scaled = int(round(pct * 0.75))
            return f"Downloading ({int(round(pct))}%)", scaled
    except OSError:
        pass
    return "Downloading", None


def _purge_expired() -> None:
    now = time.monotonic()
    with _lock:
        expired_ids = [
            jid
            for jid, job in _jobs.items()
            if (job["status"] == "ready" and now - job["updated_at"] > READY_TTL)
            or (job["status"] in ("done", "error") and now - job["updated_at"] > JOB_TTL)
            or (job["status"] == "saving" and now - job["updated_at"] > MAX_DURATION + JOB_TTL)
        ]
        for jid in expired_ids:
            job = _jobs.pop(jid)
            _cleanup_job_files(job)
        stale_ips = [
            ip for ip, hits in _rate_hits.items() if not hits or now - hits[-1] > 60.0
        ]
        for ip in stale_ips:
            _rate_hits.pop(ip, None)


class SecurityMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET").upper()
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}

        if path.startswith("/api/") and method in ("POST", "DELETE"):
            origin = headers.get("origin")
            host = headers.get("host", "").lower()
            if origin:
                origin_host = (urlparse(origin).netloc or "").lower()
                if origin_host != host:
                    resp = JSONResponse({"error": "Cross-origin request rejected."}, status_code=403)
                    await resp(scope, receive, send)
                    return
            if method == "POST":
                ctype = headers.get("content-type", "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    resp = JSONResponse({"error": "Content-Type must be application/json."}, status_code=415)
                    await resp(scope, receive, send)
                    return

        content_length = headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
            resp = JSONResponse({"error": "Request too large."}, status_code=413)
            await resp(scope, receive, send)
            return

        received = 0
        too_large = False

        async def limited_receive() -> Message:
            nonlocal received, too_large
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    too_large = True
                    raise ValueError("body_too_large")
            return message

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                extra = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-frame-options", b"DENY"),
                    (b"content-security-policy", CSP_VALUE.encode("latin-1")),
                ]
                if path.startswith("/static/"):
                    extra.append((b"cache-control", b"public, max-age=3600"))
                raw_headers.extend(extra)
                message = {**message, "headers": raw_headers}
            await send(message)

        try:
            await self.app(scope, limited_receive, send_with_headers)
        except ValueError as exc:
            if too_large or str(exc) == "body_too_large":
                resp = JSONResponse({"error": "Request too large."}, status_code=413)
                await resp(scope, receive, send_with_headers)
                return
            raise


async def _janitor(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            _purge_expired()


@asynccontextmanager
async def lifespan(_app: Starlette):
    global _executor
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    _executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="ytaudio")
    stop_event = asyncio.Event()
    task = asyncio.create_task(_janitor(stop_event))
    yield
    stop_event.set()
    await task
    if _executor:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    with _lock:
        for job in list(_jobs.values()):
            _cleanup_job_files(job)
        _jobs.clear()
        _reserved_names.clear()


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
                job["progress"] = 100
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
        with _lock:
            _reserved_names.discard(output_path.name)


async def index(_request: Request):
    return FileResponse(STATIC_DIR / "index.html")


async def healthz(_request: Request):
    return PlainTextResponse("ok")


async def inspect_url(request: Request):
    global _staging_count
    ip = _client_ip(request)
    if not _check_rate_limit(ip):
        return JSONResponse({"error": "Too many requests. Wait a moment."}, status_code=429, headers={"Retry-After": "30"})

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "JSON body must be an object."}, status_code=400)

    try:
        url = _validate_url(str(body.get("url", "")))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    with _lock:
        active = sum(1 for j in _jobs.values() if j["status"] in ("ready", "saving")) + _staging_count
        staged = sum(1 for j in _jobs.values() if j["status"] == "ready") + _staging_count
        if active >= MAX_JOBS or staged >= MAX_CONCURRENT * 2:
            return JSONResponse({"error": "Too many active jobs. Try again shortly."}, status_code=429)
        _staging_count += 1

    workdir = tempfile.mkdtemp(prefix="ytaudio-")
    try:
        meta = await asyncio.to_thread(_run_stage, workdir, url)
    except Exception as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        return JSONResponse({"error": str(exc)}, status_code=400)
    finally:
        with _lock:
            _staging_count -= 1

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
            "progress": None,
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
    if not isinstance(body, dict):
        return JSONResponse({"error": "JSON body must be an object."}, status_code=400)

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
        output_path = _reserve_output_path(artist, song)
        job["status"] = "saving"
        job["phase"] = "Queued"
        job["progress"] = None
        job["filename"] = output_path.name
        job["updated_at"] = time.monotonic()

    if _executor is not None:
        _executor.submit(_run_finish, job_id, output_path, song, artist, genre)
    else:
        threading.Thread(
            target=_run_finish,
            args=(job_id, output_path, song, artist, genre),
            daemon=True,
        ).start()

    return JSONResponse({"id": job_id, "status": "saving", "filename": output_path.name}, status_code=202)


async def job_status(request: Request):
    job_id = request.path_params["job_id"]
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return JSONResponse({"error": "Job not found."}, status_code=404)
        status = job["status"]
        phase = job["phase"]
        progress = job["progress"]
        workdir = job["workdir"]
        filename = job["filename"]
        error = job["error"]

    if status == "saving" and workdir:
        live_phase, live_pct = _read_progress(workdir)
        if live_pct is not None:
            phase = live_phase
            progress = live_pct

    return JSONResponse(
        {
            "id": job_id,
            "status": status,
            "phase": phase,
            "progress": progress,
            "filename": filename,
            "error": error,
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
