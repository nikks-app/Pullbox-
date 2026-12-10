"""Pullbox: download videos, audio and images, and pull lyrics out of songs. All in ONE file.

Video / audio-only / video-without-audio / images, plus lyrics from audio.

Powered by yt-dlp (supports YouTube, Instagram, and a large list of other sites)
and ffmpeg. Run locally:  python pullbox.py   ->  http://127.0.0.1:5000
"""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import re
from urllib.parse import urljoin

import requests
import yt_dlp
from flask import Flask, Response, abort, jsonify, request, send_file


import sys
import types

LYRICS_SRC = r'''"""Lyrics extractor: turns the singing/speech in an audio or video file (or a link)
into text, using a Whisper speech-to-text API (Groq by default, free tier available).

The audio is shrunk with ffmpeg first, so even long songs stay far below the
25 MB upload limit. Your API key is sent only to the speech-to-text service.
"""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import requests
import yt_dlp
from flask import Blueprint, jsonify, request

bp = Blueprint("lyrics", __name__)

API_BASE = os.environ.get("WHISPER_API_BASE", "https://api.groq.com/openai/v1").rstrip("/")
MODEL = os.environ.get("WHISPER_MODEL", "whisper-large-v3")
ENV_KEY = os.environ.get("WHISPER_API_KEY") or os.environ.get("GROQ_API_KEY")
COOKIES_FILE = os.environ.get("COOKIES_FILE")
COOKIES_FROM_BROWSER = os.environ.get("COOKIES_FROM_BROWSER")

MAX_AUDIO_BYTES = 24 * 1024 * 1024  # stay under the 25 MB free-tier limit
JOB_TTL_SECONDS = 60 * 60
WORK_DIR = Path(tempfile.gettempdir()) / "pullbox-lyrics"
WORK_DIR.mkdir(parents=True, exist_ok=True)

jobs: dict[str, dict] = {}

LANGUAGES = {
    "auto", "en", "hi", "pa", "bn", "ta", "te", "mr", "gu", "kn", "ml", "ur",
    "es", "fr", "de", "pt", "it", "ru", "ar", "tr", "id", "ja", "ko", "zh",
}


# ---------- formatting helpers ----------

def _ts(sec: float, comma: bool) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{',' if comma else '.'}{ms:03d}"


def build_outputs(segments: list[dict]) -> dict:
    plain = "\n".join(s["text"] for s in segments)
    lrc_lines, srt_blocks = [], []
    for i, s in enumerate(segments, 1):
        m, rest = divmod(max(s["start"], 0), 60)
        lrc_lines.append(f"[{int(m):02d}:{rest:05.2f}] {s['text']}")
        srt_blocks.append(
            f"{i}\n{_ts(s['start'], True)} --> {_ts(max(s['end'], s['start'] + 0.5), True)}\n{s['text']}\n"
        )
    return {"plain": plain, "timed": "\n".join(lrc_lines), "srt": "\n".join(srt_blocks)}


# ---------- pipeline steps ----------

def valid_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def fetch_audio_from_url(url: str, outdir: Path) -> Path:
    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "outtmpl": str(outdir / "source.%(ext)s"),
    }
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    if COOKIES_FROM_BROWSER:
        opts["cookiesfrombrowser"] = (COOKIES_FROM_BROWSER,)
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    files = [f for f in outdir.glob("source.*") if f.is_file()]
    if not files:
        raise RuntimeError("Could not download audio from that link.")
    return max(files, key=lambda f: f.stat().st_size)


def shrink_audio(src: Path, dst: Path) -> None:
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(dst)],
            check=True,
            capture_output=True,
        )
    except FileNotFoundError:
        raise RuntimeError("ffmpeg is not installed or not on PATH.")
    except subprocess.CalledProcessError:
        raise RuntimeError("That file doesn't seem to contain audio I can read.")


def transcribe(audio: Path, key: str, language: str):
    data = {"model": MODEL, "response_format": "verbose_json", "temperature": "0"}
    if language != "auto":
        data["language"] = language
    with open(audio, "rb") as f:
        r = requests.post(
            f"{API_BASE}/audio/transcriptions",
            headers={"Authorization": f"Bearer {key}"},
            data=data,
            files={"file": (audio.name, f, "audio/mpeg")},
            timeout=600,
        )
    if r.status_code != 200:
        try:
            detail = r.json().get("error", {}).get("message", r.text)
        except Exception:
            detail = r.text
        if r.status_code in (401, 403):
            detail = "The API key was rejected. Check that you pasted it correctly."
        elif r.status_code == 429:
            detail = "Rate limit reached on the free plan. Wait a minute and try again."
        raise RuntimeError(str(detail)[:400])

    j = r.json()
    segments = [
        {"start": float(s.get("start", 0)), "end": float(s.get("end", 0)), "text": s.get("text", "").strip()}
        for s in j.get("segments", [])
        if s.get("text", "").strip()
    ]
    if not segments and j.get("text", "").strip():
        segments = [{"start": 0.0, "end": 0.0, "text": j["text"].strip()}]
    if not segments:
        raise RuntimeError("No words were detected in this audio.")
    return segments, j.get("language")


def run_job(job_id: str, url: str | None, upload: Path | None, key: str, language: str):
    job = jobs[job_id]
    outdir = WORK_DIR / job_id
    try:
        if url:
            job["status"] = "downloading"
            source = fetch_audio_from_url(url, outdir)
        else:
            source = upload
        job["status"] = "processing"
        small = outdir / "small.mp3"
        shrink_audio(source, small)
        if small.stat().st_size > MAX_AUDIO_BYTES:
            raise RuntimeError("This is too long for the free upload limit (about 70 minutes max).")
        job["status"] = "transcribing"
        segments, detected = transcribe(small, key, language)
        job.update(status="done", result={**build_outputs(segments), "language": detected, "lines": len(segments)})
    except Exception as e:
        job.update(status="error", error=str(e).replace("ERROR: ", "")[:500])
    finally:
        shutil.rmtree(outdir, ignore_errors=True)


def prune_jobs():
    now = time.time()
    for jid, j in list(jobs.items()):
        if now - j["created"] > JOB_TTL_SECONDS:
            jobs.pop(jid, None)


def start_job(url, upload, key, language):
    prune_jobs()
    job_id = uuid.uuid4().hex
    jobs[job_id] = {"status": "queued", "created": time.time()}
    threading.Thread(target=run_job, args=(job_id, url, upload, key, language), daemon=True).start()
    return job_id


def common_fields(source):
    key = (source.get("api_key") or ENV_KEY or "").strip()
    language = source.get("language", "auto")
    if not key:
        return None, None, "Add your API key first (see the box at the top)."
    if language not in LANGUAGES:
        return None, None, "Invalid language."
    return key, language, None


# ---------- routes ----------

@bp.post("/api/lyrics/url")
def lyrics_from_url():
    body = request.json or {}
    key, language, err = common_fields(body)
    url = (body.get("url") or "").strip()
    if err:
        return jsonify(error=err), 400
    if not valid_url(url):
        return jsonify(error="Enter a valid http(s) link."), 400
    return jsonify(job_id=start_job(url, None, key, language))


@bp.post("/api/lyrics/file")
def lyrics_from_file():
    key, language, err = common_fields(request.form)
    if err:
        return jsonify(error=err), 400
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose an audio or video file."), 400

    job_id = uuid.uuid4().hex  # reserve the folder name before saving
    outdir = WORK_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)
    suffix = Path(f.filename).suffix.lower()
    if not (suffix[1:].isalnum() and len(suffix) <= 8):
        suffix = ""
    path = outdir / f"upload{suffix}"
    f.save(path)

    prune_jobs()
    jobs[job_id] = {"status": "queued", "created": time.time()}
    threading.Thread(target=run_job, args=(job_id, None, path, key, language), daemon=True).start()
    return jsonify(job_id=job_id)


@bp.get("/api/lyrics/status/<job_id>")
def lyrics_status(job_id):
    j = jobs.get(job_id)
    if not j:
        return jsonify(error="Unknown job."), 404
    return jsonify({k: j.get(k) for k in ("status", "error", "result")})
'''
lyrics = types.ModuleType('lyrics')
sys.modules['lyrics'] = lyrics
exec(compile(LYRICS_SRC, 'lyrics.py', 'exec'), lyrics.__dict__)
lyrics_bp = lyrics.bp

INDEX_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pullbox</title>
<style>
  :root { --bg:#0f1115; --card:#181b22; --text:#e8eaf0; --muted:#8b91a1; --accent:#5b8cff; --err:#ff6b6b; --ok:#4cd694; }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f4f5f8; --card:#fff; --text:#15171c; --muted:#6a7080; }
  }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:16px/1.5 system-ui,sans-serif; }
  main { max-width:560px; margin:0 auto; padding:20px 16px 48px; }
  h1 { font-size:1.4rem; margin:8px 0 16px; }
  .card { background:var(--card); border-radius:14px; padding:16px; margin-bottom:14px; }
  label { display:block; font-size:.85rem; color:var(--muted); margin:12px 0 6px; }
  input[type=url], select { width:100%; padding:12px; border-radius:10px; border:1px solid #2c313d; background:transparent; color:var(--text); font-size:1rem; }
  .row { display:flex; gap:8px; }
  button { padding:12px 16px; border:0; border-radius:10px; background:var(--accent); color:#fff; font-size:1rem; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.5; cursor:default; }
  button.secondary { background:#2c313d; color:var(--text); }
  .modes { display:grid; grid-template-columns:repeat(2,1fr); gap:8px; }
  .modes input { display:none; }
  .modes label { margin:0; text-align:center; padding:10px 6px; border:1px solid #2c313d; border-radius:10px; color:var(--text); font-size:.9rem; cursor:pointer; }
  .modes input:checked + label { border-color:var(--accent); background:rgba(91,140,255,.15); }
  .preview { display:flex; gap:12px; align-items:center; }
  .preview img { width:96px; border-radius:8px; }
  .preview .t { font-weight:600; } .preview .m { color:var(--muted); font-size:.85rem; }
  .bar { height:8px; background:#2c313d; border-radius:99px; overflow:hidden; margin-top:10px; }
  .bar > div { height:100%; width:0; background:var(--accent); transition:width .3s; }
  .msg { margin-top:10px; font-size:.9rem; } .err { color:var(--err); } .ok { color:var(--ok); }
  .hidden { display:none; }
  small { color:var(--muted); }
</style>
</head>
<body>
<main>
  <h1>Pullbox</h1>
  <p style="margin:0 0 16px"><a href="/lyrics" style="color:var(--accent)">Lyrics extractor &rarr;</a></p>

  <div class="card">
    <label for="url">Video link</label>
    <div class="row">
      <input id="url" type="url" placeholder="https://..." autocomplete="off">
      <button class="secondary" id="checkBtn">Check</button>
    </div>
    <div id="preview" class="preview hidden" style="margin-top:14px">
      <img id="thumb" alt="">
      <div><div class="t" id="title"></div><div class="m" id="meta"></div></div>
    </div>
  </div>

  <div class="card">
    <label style="margin-top:0">What to download</label>
    <div class="modes">
      <div><input type="radio" name="mode" id="m1" value="video" checked><label for="m1">Video + audio</label></div>
      <div><input type="radio" name="mode" id="m2" value="audio"><label for="m2">Audio only</label></div>
      <div><input type="radio" name="mode" id="m3" value="video_only"><label for="m3">Video, no audio</label></div>
      <div><input type="radio" name="mode" id="m4" value="image"><label for="m4">Image / photo</label></div>
    </div>

    <div id="qualityWrap">
      <label for="quality">Max quality</label>
      <select id="quality">
        <option value="best">Best available</option>
        <option value="2160">2160p (4K)</option>
        <option value="1440">1440p</option>
        <option value="1080">1080p</option>
        <option value="720">720p</option>
        <option value="480">480p</option>
        <option value="360">360p</option>
      </select>
    </div>

    <div id="audioWrap" class="hidden">
      <label for="afmt">Audio format</label>
      <select id="afmt">
        <option value="mp3">MP3</option>
        <option value="m4a">M4A (AAC)</option>
        <option value="opus">Opus</option>
        <option value="flac">FLAC</option>
        <option value="wav">WAV</option>
      </select>
    </div>

    <button id="goBtn" style="width:100%;margin-top:16px">Download</button>

    <div id="progress" class="hidden">
      <div class="bar"><div id="fill"></div></div>
      <div class="msg" id="stateMsg"></div>
    </div>
    <div class="msg" id="result"></div>
  </div>

  <small>Only download content you own, have permission to use, or that is otherwise allowed. Respect each site's terms.</small>
</main>

<script>
const $ = id => document.getElementById(id);
const modeVal = () => document.querySelector('input[name=mode]:checked').value;

document.querySelectorAll('input[name=mode]').forEach(r => r.addEventListener('change', () => {
  const m = modeVal();
  $('audioWrap').classList.toggle('hidden', m !== 'audio');
  $('qualityWrap').classList.toggle('hidden', m === 'audio' || m === 'image');
}));

function fmtDur(s) {
  if (!s) return '';
  const h = Math.floor(s/3600), m = Math.floor(s%3600/60), x = Math.floor(s%60);
  return (h ? h+':'+String(m).padStart(2,'0') : m) + ':' + String(x).padStart(2,'0');
}

async function post(path, body) {
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || 'Request failed');
  return data;
}

$('checkBtn').onclick = async () => {
  $('result').textContent = '';
  $('checkBtn').disabled = true;
  try {
    const d = await post('/api/info', {url: $('url').value.trim()});
    $('title').textContent = d.title || 'Untitled';
    $('meta').textContent = [d.uploader, fmtDur(d.duration)].filter(Boolean).join(' · ');
    if (d.thumbnail) $('thumb').src = d.thumbnail;
    $('thumb').classList.toggle('hidden', !d.thumbnail);
    $('preview').classList.remove('hidden');
  } catch (e) {
    $('preview').classList.add('hidden');
    $('result').innerHTML = '<span class="err"></span>';
    $('result').firstChild.textContent = e.message;
  }
  $('checkBtn').disabled = false;
};

$('goBtn').onclick = async () => {
  const res = $('result');
  res.textContent = '';
  $('goBtn').disabled = true;
  $('progress').classList.remove('hidden');
  $('fill').style.width = '0%';
  $('stateMsg').textContent = 'Starting…';
  try {
    const {job_id} = await post('/api/download', {
      url: $('url').value.trim(), mode: modeVal(),
      quality: $('quality').value, audio_format: $('afmt').value
    });
    while (true) {
      await new Promise(r => setTimeout(r, 1000));
      const s = await (await fetch('/api/status/' + job_id)).json();
      $('fill').style.width = (s.progress || 0) + '%';
      $('stateMsg').textContent = s.status === 'processing' ? 'Processing…'
        : s.status === 'downloading' ? 'Downloading… ' + Math.round(s.progress || 0) + '%' : 'Queued…';
      if (s.status === 'error') throw new Error(s.error);
      if (s.status === 'done') {
        $('fill').style.width = '100%';
        $('progress').classList.add('hidden');
        res.innerHTML = '<span class="ok">Done.</span> <a id="dl" download></a>';
        const a = $('dl'); a.href = '/api/file/' + job_id; a.textContent = s.filename;
        a.click();
        break;
      }
    }
  } catch (e) {
    $('progress').classList.add('hidden');
    res.innerHTML = '<span class="err"></span>';
    res.firstChild.textContent = e.message;
  }
  $('goBtn').disabled = false;
};
</script>
</body>
</html>
'''

LYRICS_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lyrics Extractor</title>
<style>
  :root { --bg:#0f1115; --card:#181b22; --text:#e8eaf0; --muted:#8b91a1; --accent:#5b8cff; --err:#ff6b6b; --ok:#4cd694; --line:#2c313d; }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f4f5f8; --card:#fff; --text:#15171c; --muted:#6a7080; --line:#d9dce4; }
  }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:16px/1.5 system-ui,sans-serif; }
  main { max-width:560px; margin:0 auto; padding:20px 16px 48px; }
  h1 { font-size:1.4rem; margin:8px 0 4px; }
  a { color:var(--accent); }
  .card { background:var(--card); border-radius:14px; padding:16px; margin:14px 0; }
  label { display:block; font-size:.85rem; color:var(--muted); margin:12px 0 6px; }
  input[type=url], input[type=password], input[type=file], select, textarea {
    width:100%; padding:12px; border-radius:10px; border:1px solid var(--line); background:transparent; color:var(--text); font-size:1rem; font-family:inherit; }
  textarea { min-height:300px; line-height:1.6; resize:vertical; }
  button { padding:12px 16px; border:0; border-radius:10px; background:var(--accent); color:#fff; font-size:1rem; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.5; cursor:default; }
  button.secondary { background:var(--line); color:var(--text); }
  .tabs { display:grid; grid-auto-flow:column; grid-auto-columns:1fr; gap:8px; margin-bottom:4px; }
  .tabs button { background:transparent; border:1px solid var(--line); color:var(--text); font-weight:500; font-size:.9rem; padding:10px 6px; }
  .tabs button.on { border-color:var(--accent); background:rgba(91,140,255,.15); }
  .row { display:flex; gap:8px; margin-top:10px; }
  .row button { flex:1; }
  .msg { margin-top:10px; font-size:.9rem; } .err { color:var(--err); } .ok { color:var(--ok); }
  .hidden { display:none; }
  small, .hint { color:var(--muted); font-size:.85rem; }
  details summary { cursor:pointer; color:var(--muted); font-size:.9rem; }
</style>
</head>
<body>
<main>
  <h1>Lyrics Extractor</h1>
  <a href="/">&larr; Back to Pullbox</a>

  <div class="card">
    <details id="keyBox">
      <summary>API key (needed once)</summary>
      <label for="key" style="margin-top:10px">Speech-to-text API key</label>
      <input id="key" type="password" placeholder="gsk_..." autocomplete="off">
      <p class="hint">Free key: sign up at <a href="https://console.groq.com/keys" target="_blank" rel="noopener">console.groq.com/keys</a>, tap Create API Key, paste it here. It is saved only in this browser, and the audio is sent to Groq to be transcribed.</p>
    </details>
  </div>

  <div class="card">
    <div class="tabs">
      <button id="tabFile" class="on">Audio / video file</button>
      <button id="tabUrl">Link</button>
    </div>

    <div id="fileWrap">
      <label for="file">Pick a file from your phone</label>
      <input id="file" type="file" accept="audio/*,video/*">
    </div>
    <div id="urlWrap" class="hidden">
      <label for="url">Video or song link</label>
      <input id="url" type="url" placeholder="https://..." autocomplete="off">
    </div>

    <label for="lang">Language of the lyrics</label>
    <select id="lang">
      <option value="auto">Auto-detect</option>
      <option value="en">English</option>
      <option value="hi">Hindi</option>
      <option value="pa">Punjabi</option>
      <option value="bn">Bengali</option>
      <option value="ta">Tamil</option>
      <option value="te">Telugu</option>
      <option value="mr">Marathi</option>
      <option value="gu">Gujarati</option>
      <option value="kn">Kannada</option>
      <option value="ml">Malayalam</option>
      <option value="ur">Urdu</option>
      <option value="es">Spanish</option>
      <option value="fr">French</option>
      <option value="de">German</option>
      <option value="pt">Portuguese</option>
      <option value="it">Italian</option>
      <option value="ru">Russian</option>
      <option value="ar">Arabic</option>
      <option value="tr">Turkish</option>
      <option value="id">Indonesian</option>
      <option value="ja">Japanese</option>
      <option value="ko">Korean</option>
      <option value="zh">Chinese</option>
    </select>

    <button id="goBtn" style="width:100%;margin-top:16px">Get lyrics</button>
    <div class="msg" id="status"></div>
  </div>

  <div class="card hidden" id="resultCard">
    <div class="tabs">
      <button data-view="plain" class="on">Plain</button>
      <button data-view="timed">Timed</button>
      <button data-view="srt">Subtitles (SRT)</button>
    </div>
    <textarea id="out" spellcheck="false"></textarea>
    <div class="row">
      <button id="copyBtn">Copy</button>
      <button id="saveBtn" class="secondary">Download</button>
    </div>
    <div class="msg" id="meta"></div>
    <p class="hint">Songs are harder than speech, so expect a few wrong words. You can edit the text right here before copying.</p>
  </div>

  <small>Only use songs and videos you have the right to use.</small>
</main>

<script>
const $ = id => document.getElementById(id);
let source = 'file', view = 'plain', result = null;

try { $('key').value = localStorage.getItem('lyricsKey') || ''; } catch (e) {}
if (!$('key').value) $('keyBox').open = true;
$('key').addEventListener('input', () => { try { localStorage.setItem('lyricsKey', $('key').value.trim()); } catch (e) {} });

function setSource(s) {
  source = s;
  $('tabFile').classList.toggle('on', s === 'file');
  $('tabUrl').classList.toggle('on', s === 'url');
  $('fileWrap').classList.toggle('hidden', s !== 'file');
  $('urlWrap').classList.toggle('hidden', s !== 'url');
}
$('tabFile').onclick = () => setSource('file');
$('tabUrl').onclick = () => setSource('url');

function showView(v) {
  // keep any edits made in the current view
  if (result) result[view] = $('out').value;
  view = v;
  document.querySelectorAll('[data-view]').forEach(b => b.classList.toggle('on', b.dataset.view === v));
  $('out').value = result ? result[v] : '';
}
document.querySelectorAll('[data-view]').forEach(b => b.onclick = () => showView(b.dataset.view));

function setMsg(text, cls) {
  const el = $('status');
  el.className = 'msg ' + (cls || '');
  el.textContent = text;
}

const LABELS = {queued:'Starting…', downloading:'Getting the audio…', processing:'Preparing the audio…', transcribing:'Listening to the lyrics…'};

$('goBtn').onclick = async () => {
  const key = $('key').value.trim();
  if (!key) { $('keyBox').open = true; setMsg('Paste your API key first.', 'err'); return; }
  $('resultCard').classList.add('hidden');
  $('goBtn').disabled = true;
  setMsg('Starting…');
  try {
    let r;
    if (source === 'file') {
      const f = $('file').files[0];
      if (!f) throw new Error('Choose a file first.');
      const fd = new FormData();
      fd.append('file', f); fd.append('language', $('lang').value); fd.append('api_key', key);
      r = await fetch('/api/lyrics/file', {method:'POST', body: fd});
    } else {
      r = await fetch('/api/lyrics/url', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({url: $('url').value.trim(), language: $('lang').value, api_key: key})});
    }
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Request failed');

    while (true) {
      await new Promise(res => setTimeout(res, 1500));
      const s = await (await fetch('/api/lyrics/status/' + d.job_id)).json();
      if (s.error && !s.status) throw new Error(s.error);
      if (s.status === 'error') throw new Error(s.error);
      if (s.status === 'done') {
        result = s.result; view = 'plain';
        showView('plain');
        $('resultCard').classList.remove('hidden');
        $('meta').className = 'msg ok';
        $('meta').textContent = 'Done: ' + result.lines + ' lines' + (result.language ? ' (' + result.language + ')' : '') + '.';
        setMsg('');
        $('resultCard').scrollIntoView({behavior:'smooth'});
        break;
      }
      setMsg(LABELS[s.status] || 'Working…');
    }
  } catch (e) {
    setMsg(e.message, 'err');
  }
  $('goBtn').disabled = false;
};

$('copyBtn').onclick = async () => {
  const t = $('out').value;
  try { await navigator.clipboard.writeText(t); }
  catch (e) { $('out').select(); document.execCommand('copy'); }
  $('copyBtn').textContent = 'Copied!';
  setTimeout(() => $('copyBtn').textContent = 'Copy', 1500);
};

$('saveBtn').onclick = () => {
  const ext = view === 'srt' ? 'srt' : view === 'timed' ? 'lrc' : 'txt';
  const blob = new Blob([$('out').value], {type:'text/plain;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob); a.download = 'lyrics.' + ext; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
};
</script>
</body>
</html>
'''

HOST = os.environ.get("HOST", "127.0.0.1")  # use 0.0.0.0 only on a trusted network
PORT = int(os.environ.get("PORT", "5000"))
COOKIES_FILE = os.environ.get("COOKIES_FILE")  # optional cookies.txt (Netscape format)
COOKIES_FROM_BROWSER = os.environ.get("COOKIES_FROM_BROWSER")  # e.g. "chrome", "firefox"
JOB_TTL_SECONDS = 60 * 60  # delete finished downloads after 1 hour

WORK_DIR = Path(tempfile.gettempdir()) / "pullbox"
WORK_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # allow big video uploads for lyrics
app.register_blueprint(lyrics_bp)
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()


def valid_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def base_opts() -> dict:
    opts = {"noplaylist": True, "quiet": True, "no_warnings": True}
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    if COOKIES_FROM_BROWSER:
        opts["cookiesfrombrowser"] = (COOKIES_FROM_BROWSER,)
    return opts


def build_opts(mode: str, quality: str, audio_fmt: str, outdir: Path, hook) -> dict:
    opts = base_opts()
    opts.update(
        {
            "outtmpl": str(outdir / "%(title).150B [%(id)s].%(ext)s"),
            "progress_hooks": [hook],
            "windowsfilenames": True,
        }
    )
    h = f"[height<={int(quality)}]" if quality.isdigit() else ""

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_fmt,
                "preferredquality": "192",
            }
        ]
    elif mode == "video_only":
        opts["format"] = f"bv*{h}/b{h}/b"
        opts["merge_output_format"] = "mp4"
    else:  # video with audio
        opts["format"] = f"bv*{h}+ba/b{h}/b"
        opts["merge_output_format"] = "mp4"
    return opts


def strip_audio(path: Path) -> Path:
    """Remove any audio track without re-encoding the video."""
    out = path.with_name(path.stem + " (no audio)" + path.suffix)
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(path), "-an", "-c:v", "copy", str(out)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    path.unlink(missing_ok=True)
    return out


IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "avif", "bmp"}
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"}


def _save_image_response(r, outdir: Path, url: str):
    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
    ext = ctype.split("/")[-1].replace("jpeg", "jpg").replace("svg+xml", "svg")
    name = Path(urlparse(url).path).stem[:80] or "image"
    path = outdir / f"{re.sub(r'[^A-Za-z0-9._ -]', '_', name)}.{ext}"
    with open(path, "wb") as f:
        for chunk in r.iter_content(65536):
            f.write(chunk)
    return path


def fetch_image(url: str, outdir: Path) -> Path:
    """Get an image from a direct image link, a social post, or a page's main image."""
    # 1) direct image link
    r = requests.get(url, headers=UA, timeout=30, stream=True)
    if r.headers.get("content-type", "").lower().startswith("image/"):
        return _save_image_response(r, outdir, url)
    html = r.text if r.ok else ""
    r.close()

    # 2) social posts (Instagram photo posts etc.) via yt-dlp
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "format": "best",
                               "outtmpl": str(outdir / "%(title).100B [%(id)s].%(ext)s")}) as ydl:
            ydl.extract_info(url, download=True)
        imgs = [f for f in outdir.iterdir() if f.suffix.lower().lstrip(".") in IMAGE_EXTS]
        if imgs:
            return max(imgs, key=lambda f: f.stat().st_size)
        for f in outdir.iterdir():  # it was a video, not an image
            f.unlink(missing_ok=True)
    except Exception:
        pass

    # 3) the page's main image (og:image / twitter:image)
    for pat in (
        r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image)["\'][^>]*content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']',
    ):
        m = re.search(pat, html, re.I)
        if m:
            img_url = urljoin(url, m.group(1).replace("&amp;", "&"))
            r2 = requests.get(img_url, headers=UA, timeout=30, stream=True)
            if r2.ok and r2.headers.get("content-type", "").lower().startswith("image/"):
                return _save_image_response(r2, outdir, img_url)
    raise RuntimeError("I couldn't find an image at that link. If it needs login, set COOKIES_FROM_BROWSER (see README).")


def run_job(job_id: str, url: str, mode: str, quality: str, audio_fmt: str):
    job = jobs[job_id]
    outdir = WORK_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)

    def hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                job["progress"] = round(d["downloaded_bytes"] / total * 100, 1)
            job["status"] = "downloading"
        elif d["status"] == "finished":
            job["status"] = "processing"

    try:
        if mode == "image":
            job["status"] = "downloading"
            result = fetch_image(url, outdir)
        else:
            with yt_dlp.YoutubeDL(build_opts(mode, quality, audio_fmt, outdir, hook)) as ydl:
                ydl.extract_info(url, download=True)
            files = [f for f in outdir.iterdir() if f.is_file()]
            if not files:
                raise RuntimeError("Download finished but no file was produced.")
            result = max(files, key=lambda f: f.stat().st_size)

        if mode == "video_only":
            job["status"] = "processing"
            result = strip_audio(result)

        job.update(status="done", progress=100, path=str(result), filename=result.name)
    except Exception as e:  # report any failure to the UI
        msg = str(e)
        if "ffmpeg" in msg.lower() and isinstance(e, FileNotFoundError):
            msg = "ffmpeg is not installed or not on PATH."
        job.update(status="error", error=msg.replace("ERROR: ", "")[:500])


def cleanup_loop():
    while True:
        time.sleep(300)
        now = time.time()
        with jobs_lock:
            for jid, j in list(jobs.items()):
                if j["status"] in ("done", "error") and now - j["created"] > JOB_TTL_SECONDS:
                    shutil.rmtree(WORK_DIR / jid, ignore_errors=True)
                    jobs.pop(jid, None)


@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html")


@app.get("/lyrics")
def lyrics_page():
    return Response(LYRICS_HTML, mimetype="text/html")


@app.post("/api/info")
def info():
    url = (request.json or {}).get("url", "").strip()
    if not valid_url(url):
        return jsonify(error="Enter a valid http(s) link."), 400
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True}) as ydl:
            data = ydl.extract_info(url, download=False)
        heights = sorted(
            {f["height"] for f in data.get("formats", []) if f.get("height")}, reverse=True
        )
        return jsonify(
            title=data.get("title"),
            uploader=data.get("uploader"),
            duration=data.get("duration"),
            thumbnail=data.get("thumbnail"),
            heights=heights,
        )
    except Exception as e:
        return jsonify(error=str(e).replace("ERROR: ", "")[:500]), 400


@app.post("/api/download")
def download():
    body = request.json or {}
    url = body.get("url", "").strip()
    mode = body.get("mode", "video")
    quality = str(body.get("quality", "best"))
    audio_fmt = body.get("audio_format", "mp3")
    if not valid_url(url):
        return jsonify(error="Enter a valid http(s) link."), 400
    if mode not in ("video", "audio", "video_only", "image"):
        return jsonify(error="Invalid mode."), 400
    if audio_fmt not in ("mp3", "m4a", "opus", "wav", "flac"):
        return jsonify(error="Invalid audio format."), 400

    job_id = uuid.uuid4().hex
    with jobs_lock:
        jobs[job_id] = {"status": "queued", "progress": 0, "created": time.time()}
    threading.Thread(
        target=run_job, args=(job_id, url, mode, quality, audio_fmt), daemon=True
    ).start()
    return jsonify(job_id=job_id)


@app.get("/api/status/<job_id>")
def status(job_id):
    j = jobs.get(job_id)
    if not j:
        abort(404)
    return jsonify({k: j.get(k) for k in ("status", "progress", "filename", "error")})


@app.get("/api/file/<job_id>")
def file(job_id):
    j = jobs.get(job_id)
    if not j or j["status"] != "done":
        abort(404)
    return send_file(j["path"], as_attachment=True, download_name=j["filename"])


if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        print("WARNING: ffmpeg not found on PATH. Merging, MP3 conversion and audio removal need it.")
    threading.Thread(target=cleanup_loop, daemon=True).start()
    app.run(host=HOST, port=PORT, threaded=True)
