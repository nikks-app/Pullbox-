# Pullbox

A small self-hosted web app. Paste a link or pick a file and Pullbox will:

- **Download video** (with audio, any resolution you choose)
- **Download audio only** (MP3, M4A, Opus, FLAC, WAV)
- **Download video without audio**
- **Download images** (direct image links, photo posts, or a page's main image)
- **Extract lyrics** from a song or video (plain text, timed lines, or SRT subtitles)

It runs on your own device. Under the hood it uses [yt-dlp](https://github.com/yt-dlp/yt-dlp), [ffmpeg](https://ffmpeg.org), [Flask](https://flask.palletsprojects.com), and a Whisper speech-to-text API for lyrics.

The whole app is one file: `pullbox.py`.

## Quick start (any computer)

You need Python 3.9+ and ffmpeg.

```
pip install -r requirements.txt
python pullbox.py
```

Open http://127.0.0.1:5000. Lyrics are at http://127.0.0.1:5000/lyrics.

## On an Android phone (Termux)

Install Termux from F-Droid, then:

```
pkg update -y && pkg install -y python ffmpeg git
git clone https://github.com/YOUR-USERNAME/YOUR-REPO.git
cd YOUR-REPO
pip install -r requirements.txt
python pullbox.py
```

Then open `127.0.0.1:5000` in Chrome. To update later: `git pull`.

## Lyrics setup

The lyrics page needs a speech-to-text API key. The default service is Groq, which has a free tier: create a key at https://console.groq.com/keys and paste it into the lyrics page once (it is saved only in your browser). You can also set `GROQ_API_KEY` before starting. Other OpenAI-compatible services work via `WHISPER_API_BASE` and `WHISPER_MODEL`.

The audio is sent to that service to be transcribed. Songs are harder than speech, so expect a few wrong words to fix by hand.

## Login-gated content

Some posts (for example on Instagram) need you to be logged in:

- `COOKIES_FROM_BROWSER=firefox python pullbox.py` (also `chrome`, `edge`, `brave`), or
- `COOKIES_FILE=/path/to/cookies.txt python pullbox.py`

Never commit a cookies file or API key to a public repository.

## Docker

```
docker build -t pullbox .
docker run -p 5000:5000 pullbox
```

## Keeping it working

Sites change often. If downloads start failing, update yt-dlp: `pip install -U yt-dlp`.

## Notes

- Listens on `127.0.0.1` only by default. Do not expose it to the internet without adding authentication.
- Finished files are kept in a temp folder and removed after one hour.
- Single items only (playlists are ignored).

## Responsible use

Only download or transcribe content you own, have permission to use, or that is otherwise allowed. You are responsible for following the terms of the sites you use and the copyright laws that apply to you. Pullbox does not bypass DRM or paywalls.

## License

MIT. See `LICENSE`.
