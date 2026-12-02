# ytaudio

Download audio from YouTube and SoundCloud as tagged `.m4a` files with square cover art — via CLI or a small self-hosted Web UI.

## CLI

Dependencies: `yt-dlp`, `ffmpeg`, `python3`, and optionally `node` (for YouTube JS challenges).

```sh
./ytaudio [-w|--wait] <URL>
```

Prompts for song name, artist, album, and genre using metadata extracted from the source (including SoundCloud uploader usernames) while downloading the audio and thumbnail in the background. Once prompts are confirmed, the download and tagging job detaches into its own session so it survives terminal crashes and logs to `~/.cache/ytaudio.log`. Pass `-w`/`--wait` to stay in the foreground until finished.

## Web UI (Docker)

```sh
OUTPUT_DIR=./downloads docker compose up -d --build
```

Opens on `http://127.0.0.1:8080` (no authentication — put behind a reverse proxy or LAN-only).

- **Output folder**: configured via `OUTPUT_DIR` in `compose.yaml` (defaults to `./downloads`, mounted at `/output`).
- **Rootless & hardened**: runs as `${UID:-10001}:${GID:-10001}` with `read_only: true`, `/tmp` tmpfs, `cap_drop: [ALL]`, and `no-new-privileges`. Make sure your host `OUTPUT_DIR` is writable by that UID/GID.
- **Auto-suffix**: if `<Artist> - <Song>.m4a` already exists in `OUTPUT_DIR`, saves as `<Artist> - <Song> (2).m4a`, etc.
- **YouTube cookies (optional)**: if datacenter IPs trigger bot checks, mount a Netscape `cookies.txt` read-only and set `COOKIES_FILE`.

UI built with [Oat](https://oat.ink).
