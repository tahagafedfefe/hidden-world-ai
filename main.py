
import os
import re
import json
import asyncio
import tempfile
import subprocess
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

import requests
import edge_tts
import imageio_ffmpeg

from PIL import Image, ImageDraw, ImageFont

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google_auth_oauthlib.flow import Flow


# ==================================================
# APP
# ==================================================

app = FastAPI(
    title="Hidden World AI",
    version="4.0"
)


# ==================================================
# ENVIRONMENT SETTINGS
# ==================================================

WORKER_URL = os.getenv("WORKER_URL", "").rstrip("/")
APP_TOKEN = os.getenv("APP_TOKEN", "")

YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID", "")
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "")
YOUTUBE_REFRESH_TOKEN = os.getenv("YOUTUBE_REFRESH_TOKEN", "")

PUBLIC_BASE_URL = os.getenv(
    "PUBLIC_BASE_URL",
    "https://hidden-world-ai.onrender.com"
).rstrip("/")

PRIVACY_STATUS = os.getenv(
    "YOUTUBE_PRIVACY_STATUS",
    "private"
).lower()

VOICE = os.getenv(
    "TTS_VOICE",
    "en-US-AndrewNeural"
)

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload"
]

CATEGORY_ID = "28"


# ==================================================
# LOCKS
# ==================================================

OAUTH_CODE_VERIFIERS = {}

OAUTH_LOCK = threading.Lock()

PIPELINE_LOCK = threading.Lock()

OAUTH_SESSION_TTL = 600


# ==================================================
# REQUEST MODEL
# ==================================================

class GenerateRequest(BaseModel):

    topic: str = Field(
        min_length=3,
        max_length=300
    )

    formats: list[str] = Field(
        default_factory=lambda: ["short", "long"]
    )


# ==================================================
# AUTHENTICATION
# ==================================================

def require_auth(authorization: str):

    if (
        not APP_TOKEN
        or authorization != f"Bearer {APP_TOKEN}"
    ):

        raise HTTPException(
            status_code=401,
            detail="Unauthorized"
        )


# ==================================================
# HOME
# ==================================================

@app.get("/")
def home():

    return {
        "project": "Hidden World AI",
        "status": "online",
        "version": "4.0"
    }


# ==================================================
# OAUTH SESSION CLEANUP
# ==================================================

def clean_oauth_sessions():

    now = time.time()

    with OAUTH_LOCK:

        expired = [
            state
            for state, item in OAUTH_CODE_VERIFIERS.items()
            if now - item["created_at"] > OAUTH_SESSION_TTL
        ]

        for state in expired:

            OAUTH_CODE_VERIFIERS.pop(
                state,
                None
            )


# ==================================================
# YOUTUBE OAUTH START
# ==================================================

@app.get("/youtube/auth")
def youtube_auth():

    if not YOUTUBE_CLIENT_ID or not YOUTUBE_CLIENT_SECRET:

        raise HTTPException(
            status_code=500,
            detail="YouTube OAuth credentials are missing."
        )

    clean_oauth_sessions()

    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": YOUTUBE_CLIENT_ID,
                "client_secret": YOUTUBE_CLIENT_SECRET,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [
                    f"{PUBLIC_BASE_URL}/oauth2callback"
                ]
            }
        },
        scopes=SCOPES
    )

    flow.redirect_uri = (
        f"{PUBLIC_BASE_URL}/oauth2callback"
    )

    url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent"
    )

    code_verifier = getattr(
        flow,
        "code_verifier",
        None
    )

    if not code_verifier:

        raise HTTPException(
            status_code=500,
            detail="PKCE code verifier was not generated."
        )

    with OAUTH_LOCK:

        OAUTH_CODE_VERIFIERS[state] = {
            "code_verifier": code_verifier,
            "created_at": time.time()
        }

    return {
        "authorization_url": url,
        "state": state,
        "instruction": (
            "Open authorization_url and approve access. "
            "Never share your refresh token."
        )
    }


# ==================================================
# YOUTUBE OAUTH CALLBACK
# ==================================================

@app.get(
    "/oauth2callback",
    response_class=HTMLResponse
)
def oauth_callback(
    code: str,
    state: str
):

    if not YOUTUBE_CLIENT_ID or not YOUTUBE_CLIENT_SECRET:

        raise HTTPException(
            status_code=500,
            detail="OAuth credentials missing."
        )

    with OAUTH_LOCK:

        session = OAUTH_CODE_VERIFIERS.pop(
            state,
            None
        )

    if not session:

        raise HTTPException(
            status_code=400,
            detail=(
                "OAuth session expired or server restarted. "
                "Open /youtube/auth and try again."
            )
        )

    if time.time() - session["created_at"] > OAUTH_SESSION_TTL:

        raise HTTPException(
            status_code=400,
            detail="OAuth session expired."
        )

    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": YOUTUBE_CLIENT_ID,
                "client_secret": YOUTUBE_CLIENT_SECRET,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [
                    f"{PUBLIC_BASE_URL}/oauth2callback"
                ]
            }
        },
        scopes=SCOPES,
        state=state
    )

    flow.redirect_uri = (
        f"{PUBLIC_BASE_URL}/oauth2callback"
    )

    flow.code_verifier = session["code_verifier"]

    try:

        flow.fetch_token(code=code)

    except Exception:

        raise HTTPException(
            status_code=400,
            detail="Google token exchange failed."
        )

    token = flow.credentials.refresh_token

    if not token:

        return HTMLResponse(
            "<h2>No refresh token returned.</h2>"
            "<p>Please authorize again.</p>",
            status_code=400
        )

    safe = (
        token
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )

    return HTMLResponse(
        "<h2>YouTube authorization successful</h2>"
        "<p>Copy this token into Render Environment as "
        "YOUTUBE_REFRESH_TOKEN.</p>"
        f"<textarea style='width:95%;height:90px'>{safe}</textarea>"
        "<p>Never share this token or put it in GitHub.</p>"
    )


# ==================================================
# YOUTUBE CLIENT
# ==================================================

def youtube_client():

    missing = [
        key
        for key, value in {
            "YOUTUBE_CLIENT_ID": YOUTUBE_CLIENT_ID,
            "YOUTUBE_CLIENT_SECRET": YOUTUBE_CLIENT_SECRET,
            "YOUTUBE_REFRESH_TOKEN": YOUTUBE_REFRESH_TOKEN
        }.items()
        if not value
    ]

    if missing:

        raise RuntimeError(
            "Missing environment variables: "
            + ", ".join(missing)
        )

    credentials = Credentials(
        token=None,
        refresh_token=YOUTUBE_REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=YOUTUBE_CLIENT_ID,
        client_secret=YOUTUBE_CLIENT_SECRET,
        scopes=SCOPES
    )

    return build(
        "youtube",
        "v3",
        credentials=credentials,
        cache_discovery=False
    )


# ==================================================
# ==================================================
# CINEMATIC EDITING PIPELINE
# ==================================================

PIXABAY_API_KEY = os.getenv("PIXABAY_API_KEY", "").strip()
PIXABAY_MAX_SCENES = max(1, min(20, int(os.getenv("PIXABAY_MAX_SCENES", "10"))))
PIXABAY_MAX_DOWNLOAD_MB = max(5, min(40, int(os.getenv("PIXABAY_MAX_DOWNLOAD_MB", "22"))))
MUSIC_FILE = os.getenv("MUSIC_FILE", "").strip()
MUSIC_VOLUME = float(os.getenv("MUSIC_VOLUME", "0.10"))
# Full-HD delivery. Encoding remains sequential and single-threaded to stay
# within Render's small-memory instances.
VIDEO_FPS = 30
LANDSCAPE_SIZE = (1920, 1080)
PORTRAIT_SIZE = (1080, 1920)
VIDEO_CRF = max(18, min(28, int(os.getenv("VIDEO_CRF", "23"))))
VIDEO_PRESET = os.getenv("VIDEO_PRESET", "ultrafast")
PIXABAY_CREDITS = []


def split_paragraphs(script: str, words_per_scene: int = 20):
    """Split narration into short visual beats, preserving sentence boundaries."""
    text = re.sub(r"\s+", " ", script).strip()
    if not text:
        return []
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks, current = [], []
    for sentence in sentences:
        words = sentence.split()
        while words:
            room = words_per_scene - len(current)
            current.extend(words[:room])
            words = words[room:]
            if len(current) >= words_per_scene:
                chunks.append(" ".join(current))
                current = []
    if current:
        chunks.append(" ".join(current))
    return chunks


def short_script(script: str, max_words=115):
    words = re.sub(r"\s+", " ", script).split()
    excerpt = " ".join(words[:max_words])
    if len(words) > max_words:
        excerpt += " ... Follow for more science mysteries."
    return excerpt


def load_font(size, bold=True):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def wrap_text(draw, text, font, max_width):
    words = text.split()
    lines, line = [], ""
    for word in words:
        candidate = (line + " " + word).strip()
        if draw.textbbox((0, 0), candidate, font=font)[2] <= max_width:
            line = candidate
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _rounded(draw, xy, radius, fill, outline=None, width=1):
    draw.rounded_rectangle(xy, radius=radius, fill=fill, outline=outline, width=width)


def make_overlay(text, topic, path, width, height, index, total):
    """Transparent editorial overlay: title, highlighted phrase, progress and captions."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    margin = int(width * 0.065)
    scale = width / 720
    small = load_font(max(12, int(15 * scale)))
    title_font = load_font(max(22, int(34 * scale)))
    caption_font = load_font(max(20, int(28 * scale)))
    micro = load_font(max(11, int(13 * scale)))

    # Cinematic top gradient and brand strip.
    for y in range(int(height * 0.24)):
        alpha = int(145 * (1 - y / max(1, height * 0.24)))
        draw.line((0, y, width, y), fill=(3, 9, 22, alpha))
    _rounded(draw, (margin, margin, margin + int(172 * scale), margin + int(34 * scale)),
             int(14 * scale), (5, 20, 36, 185), (54, 211, 231, 210), max(1, int(1.5 * scale)))
    draw.text((margin + int(12 * scale), margin + int(8 * scale)),
              "HIDDEN WORLD  /  SCIENCE", font=small, fill=(104, 232, 244, 255))

    # Topic headline, clipped to two clean lines.
    headline = topic.strip()
    title_lines = wrap_text(draw, headline, title_font, width - 2 * margin)
    title_y = margin + int(56 * scale)
    for line in title_lines[:2]:
        draw.text((margin + 1, title_y + 2), line, font=title_font, fill=(0, 0, 0, 170),
                  stroke_width=max(1, int(2 * scale)), stroke_fill=(0, 0, 0, 130))
        draw.text((margin, title_y), line, font=title_font, fill=(255, 255, 255, 255))
        title_y += int(42 * scale)

    # Bottom caption panel with a cyan accent.
    panel_h = int(height * (0.25 if height > width else 0.36))
    panel_top = height - panel_h - int(height * 0.075)
    _rounded(draw, (margin, panel_top, width - margin, height - int(height * 0.07)),
             int(20 * scale), (4, 12, 27, 218), (255, 255, 255, 42), max(1, int(scale)))
    draw.rounded_rectangle((margin, panel_top, margin + int(5 * scale),
                            height - int(height * 0.07)),
                           radius=int(3 * scale), fill=(50, 218, 235, 255))
    caption_lines = wrap_text(draw, text, caption_font, width - 2 * margin - int(38 * scale))
    line_h = int(36 * scale)
    max_caption_lines = max(2, int((panel_h - int(55 * scale)) / line_h))
    cy = panel_top + int(24 * scale)
    important = next(
        (w.lower().strip(".,!?;:") for w in re.findall(r"[A-Za-z][A-Za-z'-]{4,}", text)
         if w.lower() not in {"there", "their", "which", "would", "could", "about", "these", "those"}),
        None
    )
    for line in caption_lines[:max_caption_lines]:
        x = margin + int(24 * scale)
        for word in line.split():
            clean = word.lower().strip(".,!?;:")
            color = (72, 226, 245, 255) if important and clean == important else (248, 251, 255, 255)
            draw.text((x, cy), word, font=caption_font, fill=color, stroke_width=0)
            x += draw.textbbox((0, 0), word + " ", font=caption_font)[2]
        cy += line_h

    # Progress line and scene counter.
    progress_y = height - int(height * 0.035)
    draw.rounded_rectangle((margin, progress_y, width - margin, progress_y + max(3, int(4 * scale))),
                           radius=4, fill=(255, 255, 255, 80))
    progress_x = margin + int((width - 2 * margin) * ((index + 1) / max(1, total)))
    draw.rounded_rectangle((margin, progress_y, progress_x, progress_y + max(3, int(4 * scale))),
                           radius=4, fill=(55, 220, 239, 255))
    counter = f"{index + 1:02d} / {total:02d}"
    draw.text((width - margin - int(80 * scale), panel_top - int(26 * scale)),
              counter, font=micro, fill=(210, 230, 245, 230))
    img.save(path, "PNG", optimize=True)
    img.close()


def make_fallback_background(path, width, height, index):
    """Stylized science-documentary background used when stock footage is unavailable."""
    img = Image.new("RGB", (width, height), (5, 12, 29))
    draw = ImageDraw.Draw(img)
    # Layered atmospheric bands and restrained orbital geometry.
    for y in range(height):
        t = y / max(1, height - 1)
        color = (int(5 + 5*t), int(12 + 15*t), int(29 + 30*t))
        draw.line((0, y, width, y), fill=color)
    cx, cy = int(width * (0.72 if index % 2 else 0.28)), int(height * 0.48)
    radius = int(min(width, height) * 0.26)
    for r in range(radius, radius + 100, 24):
        draw.ellipse((cx-r, cy-r, cx+r, cy+r), outline=(24, 93, 128), width=2)
    draw.ellipse((cx-radius//2, cy-radius//2, cx+radius//2, cy+radius//2),
                 fill=(13, 61, 93), outline=(72, 196, 218), width=3)
    img.save(path, "JPEG", quality=82, optimize=True)
    img.close()


def _search_terms(topic, paragraph):
    stop = {
        "about","after","again","also","because","could","would","there","their","these",
        "those","which","while","where","when","what","with","from","have","into","than",
        "that","this","they","them","then","your","will","were","been","being","does",
        "into","over","under","very","more","most","some","such","only","just","like",
        "earth","moon","happen","happens","disappeared","disappear"
    }
    words = re.findall(r"[A-Za-z][A-Za-z'-]{3,}", f"{topic} {paragraph}".lower())
    unique = []
    for word in words:
        if word not in stop and word not in unique:
            unique.append(word)
    # Add topic words first, then scene-specific words.
    return " ".join(unique[:5]) or topic[:80]


def fetch_pixabay_clip(query, orientation, destination):
    """Search and download one Pixabay MP4 clip. Returns credit metadata or None."""
    if not PIXABAY_API_KEY:
        return None
    try:
        response = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": PIXABAY_API_KEY, "q": query, "video_type": "film",
                    "safesearch": "true", "per_page": 5, "order": "popular"},
            timeout=25,
        )
        response.raise_for_status()
        hits = response.json().get("hits", [])
        candidates = []
        for hit in hits:
            for variant_name in ("medium", "small", "large"):
                vf = (hit.get("videos") or {}).get(variant_name) or {}
                link = vf.get("url")
                width, height = int(vf.get("width") or 0), int(vf.get("height") or 0)
                if link and width > 0 and height > 0:
                    matches = height >= width if orientation == "portrait" else width >= height
                    if matches:
                        candidates.append((width * height, width, height, link, hit))
        if not candidates:
            return None
        # Prefer the highest practical source resolution up to Full HD. Avoid
        # 4K originals on 512 MB hosts; FFmpeg will crop/reframe to the target.
        target_pixels = 1080 * 1920 if orientation == "portrait" else 1920 * 1080
        candidates.sort(key=lambda item: (
            item[0] > target_pixels,
            abs(item[0] - target_pixels),
            -item[0]
        ))
        selected = candidates[0]
        _, _, _, url, hit = selected
        with requests.get(url, stream=True, timeout=(15, 90)) as download:
            download.raise_for_status()
            total, limit = 0, PIXABAY_MAX_DOWNLOAD_MB * 1024 * 1024
            with open(destination, "wb") as handle:
                for block in download.iter_content(256 * 1024):
                    if not block:
                        continue
                    total += len(block)
                    if total > limit:
                        raise RuntimeError("Pixabay clip exceeded download size limit")
                    handle.write(block)
        return {
            "creator": str(hit.get("user", "Pixabay contributor")),
            "url": "https://pixabay.com",
            "video_url": hit.get("pageURL", "https://pixabay.com/videos/"),
        }
    except Exception:
        try:
            Path(destination).unlink(missing_ok=True)
        except OSError:
            pass
        return None


async def create_audio(text, output):
    communicate = edge_tts.Communicate(text, VOICE, rate="+0%", volume="+0%")
    await communicate.save(str(output))


def run_ffmpeg(args, timeout=900):
    command = [FFMPEG, "-hide_banner", "-loglevel", "error",
               "-threads", "1", "-filter_threads", "1",
               "-filter_complex_threads", "1", *args]
    try:
        process = subprocess.run(command, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.PIPE, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("FFmpeg timed out.")
    if process.returncode != 0:
        raise RuntimeError("FFmpeg failed: " + (process.stderr[-2200:] if process.stderr else "Unknown error"))


def probe_duration(path):
    """Read media duration from FFmpeg output; fall back safely if probing fails."""
    try:
        p = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           text=True, timeout=25)
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
        if match:
            return int(match.group(1))*3600 + int(match.group(2))*60 + float(match.group(3))
    except Exception:
        pass
    return 3.0


def create_whoosh(path, duration=0.48):
    """Create a lightweight original transition whoosh; no copyrighted SFX required."""
    import wave, struct, math, random
    rate = 22050
    frames = int(rate * duration)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        data = bytearray()
        for i in range(frames):
            t = i / rate
            env_base = max(0.0, math.sin(math.pi * i / max(1, frames - 1)))
            env = env_base ** 1.7
            freq = 170 - 95 * (i / max(1, frames - 1))
            sample = (math.sin(2 * math.pi * freq * t) * 0.32 +
                      random.uniform(-1, 1) * 0.18) * env
            sample = float(sample)
            if not math.isfinite(sample):
                sample = 0.0
            sample = max(-1.0, min(1.0, sample))
            data.extend(struct.pack("<h", int(sample * 32767)))
        wav.writeframes(data)


def _safe_real(value, name, default):
    """Return a finite real number; reject complex/non-numeric values safely."""
    import math
    try:
        if isinstance(value, complex):
            raise ValueError(f"{name} must be a real number, not complex")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"{name} must be finite")
        return number
    except (TypeError, ValueError, OverflowError):
        return float(default)


def render_scene(clip, audio, overlay, output, width, height, duration, whoosh=None):
    duration = max(1.0, _safe_real(duration, "duration", 3.0))
    fade_out = max(0.45, duration - 0.32)
    if clip and Path(clip).suffix.lower() in {".jpg", ".jpeg", ".png"}:
        input_args = ["-loop", "1", "-i", str(clip)]
    elif clip:
        input_args = ["-stream_loop", "-1", "-i", str(clip)]
    else:
        input_args = ["-loop", "1", "-i", str(overlay)]
    # Overlay is repeated as a still and gently fades into the moving footage.
    args = ["-y", *input_args, "-i", str(audio), "-loop", "1", "-i", str(overlay)]
    if whoosh:
        args += ["-i", str(whoosh)]
        audio_filter = (
            f"[1:a]aresample=44100,loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.06,afade=t=out:st={fade_out:.3f}:d=0.28[voice];"
            f"[3:a]adelay=80|80,volume=0.24[fx];"
            "[voice][fx]amix=inputs=2:duration=first:dropout_transition=0[a]"
        )
    else:
        audio_filter = (
            f"[1:a]aresample=44100,loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.06,"
            f"afade=t=out:st={fade_out:.3f}:d=0.28[a]"
        )
    if clip and Path(clip).suffix.lower() in {".jpg", ".jpeg", ".png"}:
        motion_filter = (
            f"zoompan=z='min(zoom+0.00055,1.07)':d=1:"
            f"s={width}x{height}:fps={VIDEO_FPS},"
        )
    else:
        motion_filter = f"fps={VIDEO_FPS},"
    video_filter = (
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1,{motion_filter}"
        f"eq=contrast=1.08:saturation=1.14:brightness=-0.025,"
        f"fade=t=in:st=0:d=0.28,fade=t=out:st={fade_out:.3f}:d=0.28[base];"
        "[2:v]format=rgba,fade=t=in:st=0:d=0.42:alpha=1[graphics];"
        "[base][graphics]overlay=0:0:shortest=1,format=yuv420p[v]"
    )
    run_ffmpeg(args + [
        "-filter_complex", video_filter + ";" + audio_filter,
        "-map", "[v]", "-map", "[a]", "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", VIDEO_PRESET, "-crf", str(VIDEO_CRF),
        "-threads", "1", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-movflags", "+faststart", str(output)
    ], timeout=900)


def build_video(script, topic, output, workdir, vertical=False):
    """Build a scene-based documentary edit with stock footage, graphics and sound design."""
    global PIXABAY_CREDITS
    # Short-form needs faster visual changes; long-form gets slightly longer
    # shots so narration remains readable without a slideshow feel.
    paragraphs = split_paragraphs(script, words_per_scene=17 if vertical else 24)
    if not paragraphs:
        raise RuntimeError("The script is empty.")

    width, height = PORTRAIT_SIZE if vertical else LANDSCAPE_SIZE
    orientation = "portrait" if vertical else "landscape"
    workdir.mkdir(parents=True, exist_ok=True)
    whoosh = workdir / "whoosh.wav"
    create_whoosh(whoosh)
    segment_files = []
    cached_clips = []
    PIXABAY_CREDITS = []
    clip_searches = 0

    for i, paragraph in enumerate(paragraphs):
        audio = workdir / f"voice_{i:03d}.mp3"
        asyncio.run(create_audio(paragraph, audio))
        duration = probe_duration(audio)

        clip = None
        # Search only a bounded number of unique scenes to respect API quotas.
        if PIXABAY_API_KEY and clip_searches < PIXABAY_MAX_SCENES:
            clip_path = workdir / f"stock_{i:03d}.mp4"
            credit = fetch_pixabay_clip(_search_terms(topic, paragraph), orientation, clip_path)
            clip_searches += 1
            if credit:
                clip = clip_path
                cached_clips.append(clip_path)
                if credit not in PIXABAY_CREDITS:
                    PIXABAY_CREDITS.append(credit)
        # Reuse an already-downloaded clip if this particular search had no result.
        if clip is None and cached_clips:
            clip = cached_clips[i % len(cached_clips)]
        if clip is None:
            fallback = workdir / f"background_{i:03d}.jpg"
            make_fallback_background(fallback, width, height, i)
            clip = fallback

        overlay = workdir / f"graphics_{i:03d}.png"
        make_overlay(paragraph, topic, overlay, width, height, i, len(paragraphs))
        segment = workdir / f"segment_{i:03d}.mp4"
        render_scene(clip, audio, overlay, segment, width, height, duration,
                     whoosh=whoosh if i > 0 else None)
        segment_files.append(segment)

        # Remove transient files as soon as the encoded segment exists.
        for transient in (audio, overlay):
            try:
                transient.unlink(missing_ok=True)
            except OSError:
                pass
        if clip and clip not in cached_clips:
            try:
                clip.unlink(missing_ok=True)
            except OSError:
                pass

    concat_file = workdir / "segments.txt"
    concat_file.write_text(
        "".join(f"file '{p.as_posix()}'\n" for p in segment_files),
        encoding="utf-8"
    )
    silent_music = Path(MUSIC_FILE) if MUSIC_FILE else None
    music_volume = max(0.0, min(0.18, _safe_real(MUSIC_VOLUME, "MUSIC_VOLUME", 0.08)))
    if silent_music and silent_music.is_file():
        run_ffmpeg([
            "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-stream_loop", "-1", "-i", str(silent_music),
            "-filter_complex",
            f"[0:a]loudnorm=I=-16:TP=-1.5:LRA=11[voice];[1:a]volume={music_volume:.3f}[music];"
            "[voice][music]amix=inputs=2:duration=first:dropout_transition=2[a]",
            "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac",
            "-b:a", "160k", "-shortest", "-movflags", "+faststart", str(output)
        ])
    else:
        run_ffmpeg([
            "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-c", "copy", "-movflags", "+faststart", str(output)
        ])

    # Keep only final output; stock footage and intermediates are disposable.
    for path in segment_files + cached_clips + [concat_file, whoosh]:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    return output


def build_youtube_package(topic, script, fmt, source_text):
    """Create honest, searchable upload metadata without fabricated metrics."""
    clean_topic = re.sub(r"\s+", " ", topic).strip()
    prefix = "#Shorts " if fmt == "short" else ""
    suffix = " | Hidden World AI" if fmt == "long" else ""
    title = (prefix + clean_topic + suffix)[:100]

    # Use meaningful topic terms as tags; avoid generic keyword stuffing.
    stop = {"what", "would", "happen", "if", "the", "and", "for", "with", "from", "that", "this", "when", "does", "could", "should"}
    topic_terms = []
    for word in re.findall(r"[A-Za-z0-9]{3,}", clean_topic.lower()):
        if word not in stop and word not in topic_terms:
            topic_terms.append(word)
    tags = ["science", "science explained", "space", "educational documentary", *topic_terms, "Hidden World AI"]
    tags = list(dict.fromkeys(tags))[:20]

    first_sentence = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", script).strip())[0][:220]
    description = (
        f"{clean_topic}\n\n"
        f"{first_sentence}\n\n"
        "Explore the science behind this scenario in this Hidden World AI video. "
        "Visuals are illustrative; check the cited sources for scientific context.\n\n"
        f"Research sources:\n{source_text[:2500]}\n\n"
        "#science #space #education"
    )
    return title, description[:5000], tags


# YOUTUBE UPLOAD
# ==================================================

def upload_video(
    path,
    title,
    description,
    tags,
    privacy
):

    yt = youtube_client()

    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": tags[:20],
            "categoryId": CATEGORY_ID
        },

        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False
        }
    }

    request = yt.videos().insert(
        part="snippet,status",
        body=body,

        media_body=MediaFileUpload(
            str(path),
            mimetype="video/mp4",
            chunksize=1024 * 1024,
            resumable=True
        )
    )

    response = None

    while response is None:

        status, response = request.next_chunk()

    return {
        "video_id": response["id"],

        "url": (
            f"https://www.youtube.com/watch?v={response['id']}"
        ),

        "privacy": privacy
    }


# ==================================================
# WORKER REQUEST
# ==================================================

def generate_script_from_worker(topic):

    if not WORKER_URL:

        raise RuntimeError(
            "WORKER_URL environment variable is missing."
        )

    response = requests.post(
        f"{WORKER_URL}/generate",

        headers={
            "Authorization": f"Bearer {APP_TOKEN}",
            "Content-Type": "application/json"
        },

        json={
            "topic": topic
        },

        timeout=180
    )

    response.raise_for_status()

    payload = response.json()

    if not isinstance(payload, dict):

        raise RuntimeError(
            "Worker returned an invalid response."
        )

    return payload


# ==================================================
# GENERATE SCRIPT ENDPOINT
# ==================================================

@app.post("/generate")
def generate(
    data: GenerateRequest,
    authorization: str = Header(default="")
):

    require_auth(authorization)

    try:

        return generate_script_from_worker(
            data.topic
        )

    except requests.RequestException:

        raise HTTPException(
            status_code=502,
            detail="AI Worker connection failed."
        )

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=f"Script generation failed: {str(e)}"
        )


# ==================================================
# CREATE AND UPLOAD
# ==================================================

@app.post("/create-and-upload")
def create_and_upload(
    data: GenerateRequest,
    authorization: str = Header(default="")
):

    require_auth(authorization)

    allowed = {
        "short",
        "long"
    }

    if (
        not data.formats
        or any(fmt not in allowed for fmt in data.formats)
    ):

        raise HTTPException(
            status_code=400,
            detail="formats must contain short and/or long."
        )

    # Remove duplicate formats.

    formats = list(
        dict.fromkeys(data.formats)
    )

    if PRIVACY_STATUS not in {
        "private",
        "unlisted",
        "public"
    }:

        raise HTTPException(
            status_code=500,
            detail="Invalid YOUTUBE_PRIVACY_STATUS."
        )

    # Only one video pipeline can run at a time.

    if not PIPELINE_LOCK.acquire(
        blocking=False
    ):

        raise HTTPException(
            status_code=429,
            detail=(
                "Another video generation is already running. "
                "Please try again later."
            )
        )

    temp = None

    try:

        temp = Path(
            tempfile.mkdtemp(
                prefix="hwa_"
            )
        )

        # Generate script.

        payload = generate_script_from_worker(
            data.topic
        )

        script = payload.get(
            "script",
            ""
        )

        if not isinstance(script, str):

            raise RuntimeError(
                "Worker script has an invalid format."
            )

        script = script.strip()

        if not script:

            raise RuntimeError(
                "Worker returned an empty script."
            )

        # Prepare source description.

        sources = payload.get(
            "sources",
            []
        )

        if not isinstance(sources, list):

            sources = []

        source_lines = []

        for source in sources:

            if isinstance(source, str):

                source_lines.append(source)

            else:

                source_lines.append(
                    json.dumps(
                        source,
                        ensure_ascii=False
                    )
                )

        source_text = "\n".join(
            source_lines
        )

        results = {}

        # Build and upload sequentially.

        for fmt in formats:

            is_short = (
                fmt == "short"
            )

            if is_short:

                video_script = short_script(
                    script
                )

            else:

                video_script = script

            output = temp / f"{fmt}.mp4"

            work = temp / fmt

            work.mkdir(
                exist_ok=True
            )

            # Build video.

            build_video(
                video_script,
                data.topic,
                output,
                work,
                vertical=is_short
            )

            # Basic render QA before any external upload.
            if not output.is_file() or output.stat().st_size < 50_000:
                raise RuntimeError(f"Rendered {fmt} video is missing or unexpectedly small.")

            # Upload video.

            title, description, tags = build_youtube_package(
                data.topic, video_script, fmt, source_text
            )
            if PIXABAY_CREDITS:
                credits = "Stock footage credits (Pixabay):\n" + "\n".join(
                    f"Video by {c['creator']} — {c['video_url']}" for c in PIXABAY_CREDITS
                ) + "\n\nSource: https://pixabay.com\n\n"
                description = (description + "\n\n" + credits)[:5000]

            result = upload_video(
                output,
                title,
                description,
                tags,
                PRIVACY_STATUS
            )

            results[fmt] = result

            # Remove completed video before next format.

            try:

                output.unlink(
                    missing_ok=True
                )

            except OSError:
                pass

            try:

                shutil.rmtree(
                    work,
                    ignore_errors=True
                )

            except OSError:
                pass

        return {
            "status": "success",
            "topic": data.topic,
            "privacy": PRIVACY_STATUS,
            "uploads": results,
            "visuals": (
                "Pixabay stock footage + motion graphics + cinematic sound design"
                if PIXABAY_CREDITS
                else "Motion-graphics fallback; set PIXABAY_API_KEY for stock footage"
            ),
            "export": {
                "long": "1920x1080 Full HD, 30 fps",
                "short": "1080x1920 Full HD, 30 fps",
                "video_codec": "H.264",
                "quality_crf": VIDEO_CRF
            },

            "note": (
                "Review videos in YouTube Studio before "
                "changing privacy to public."
            )
        }

    except HTTPException:

        raise

    except requests.RequestException as e:

        raise HTTPException(
            status_code=502,
            detail=f"Worker request failed: {str(e)}"
        )

    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail=f"Video pipeline failed: {type(e).__name__}: {str(e)}"
        )

    finally:

        if temp is not None:

            shutil.rmtree(
                temp,
                ignore_errors=True
            )

        PIPELINE_LOCK.release()
