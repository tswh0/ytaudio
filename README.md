# ytaudio

Download audio from YouTube and SoundCloud as tagged `.m4a` files with square cover art.

## Dependencies

- `yt-dlp`
- `ffmpeg`
- `python3`
- `node` (optional, used by `yt-dlp` for YouTube JS challenges)

## Usage

```sh
./ytaudio [-w|--wait] <URL>
```

Prompts for song name, artist, album, and genre using metadata extracted from the source (including SoundCloud uploader usernames) while downloading the audio and thumbnail in the background. Once prompts are confirmed, the download and tagging job detaches into its own session so it survives terminal crashes and logs to `~/.cache/ytaudio.log`. Pass `-w`/`--wait` to stay in the foreground until finished.
