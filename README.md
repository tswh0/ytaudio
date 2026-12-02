# ytaudio

Download audio from YouTube and SoundCloud as tagged `.m4a` files with square cover art.

## Dependencies

- `yt-dlp`
- `ffmpeg`
- `python3`
- `node` (optional, used by `yt-dlp` for YouTube JS challenges)

## Usage

```sh
./ytaudio <URL>
```

Prompts for song name, artist, album, and genre using metadata extracted from the source, while downloading the audio and thumbnail in the background. Outputs `<Artist> - <Song>.m4a` (or `<Song>.m4a`) in the current directory.
