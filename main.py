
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


app = FastAPI(title="Hidden World AI", version="2.1")


# --------------------------------------------------
# ENVIRONMENT SETTINGS
# --------------------------------------------------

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

VOICE = os.getenv("TTS_VOICE", "en-US-AndrewNeural")

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload"
]

CATEGORY_ID = "28"


# --------------------------------------------------
# OAUTH PKCE STORAGE
# --------------------------------------------------

# Stores the PKCE verifier temporarily between the
# Google authorization request and callback.
#
# IMPORTANT:
# Keep one Render instance and WEB_CONCURRENCY=1.
# If the service restarts during authorization,
# simply start the authorization process again.

OAUTH_CODE_VERIFIERS = {}
OAUTH_LOCK = threading.Lock()

OAUTH_SESSION_TTL = 600


def clean_oauth_sessions():
    now = time.time()

    with OAUTH_LOCK:
        expired = [
            state
            for state, item in OAUTH_CODE_VERIFIERS.items()
            if now - item["created_at"] > OAUTH_SESSION_TTL
        ]

        for state in expired:
            OAUTH_CODE_VERIFIERS.pop(state, None)


# --------------------------------------------------
# REQUEST MODEL
# --------------------------------------------------

class GenerateRequest(BaseModel):
    topic: str = Field(min_length=3, max_length=300)
    formats: list[str] = Field(
        default_factory=lambda: ["short", "long"]
    )


# --------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------

def require_auth(authorization: str):
    if not APP_TOKEN or authorization != f"Bearer {APP_TOKEN}":
        raise HTTPException(
            status_code=401,
            detail="Unauthorized"
        )


# --------------------------------------------------
# HOME
# --------------------------------------------------

@app.get("/")
def home():
    return {
        "project": "Hidden World AI",
        "status": "online",
        "version": "2.1"
    }


# --------------------------------------------------
# YOUTUBE OAUTH START
# --------------------------------------------------

@app.get("/youtube/auth")
def youtube_auth():

    if not YOUTUBE_CLIENT_ID or not YOUTUBE_CLIENT_SECRET:
        raise HTTPException(
            status_code=500,
            detail="Set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET first."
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

    flow.redirect_uri = f"{PUBLIC_BASE_URL}/oauth2callback"

    url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent"
    )

    # Save the PKCE verifier before redirecting to Google.
    code_verifier = getattr(flow, "code_verifier", None)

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
            "Open authorization_url, approve access, then copy "
            "the refresh_token shown on the callback page into "
            "Render as YOUTUBE_REFRESH_TOKEN. Never share it in chat."
        )
    }


# --------------------------------------------------
# YOUTUBE OAUTH CALLBACK
# --------------------------------------------------

@app.get("/oauth2callback", response_class=HTMLResponse)
def oauth_callback(code: str, state: str):

    if not YOUTUBE_CLIENT_ID or not YOUTUBE_CLIENT_SECRET:
        raise HTTPException(
            status_code=500,
            detail="OAuth credentials missing."
        )

    # Retrieve the original PKCE verifier.
    with OAUTH_LOCK:
        session = OAUTH_CODE_VERIFIERS.pop(state, None)

    if not session:
        raise HTTPException(
            status_code=400,
            detail=(
                "OAuth session expired or was restarted. "
                "Open /youtube/auth and try again."
            )
        )

    if time.time() - session["created_at"] > OAUTH_SESSION_TTL:
        raise HTTPException(
            status_code=400,
            detail="OAuth session expired. Please authorize again."
        )

    code_verifier = session["code_verifier"]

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

    flow.redirect_uri = f"{PUBLIC_BASE_URL}/oauth2callback"

    # Restore the verifier created during /youtube/auth.
    flow.code_verifier = code_verifier

    try:
        flow.fetch_token(code=code)
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Google token exchange failed: {str(e)}"
        )

    token = flow.credentials.refresh_token

    if not token:
        return HTMLResponse(
            "<h2>No refresh token returned.</h2>"
            "<p>Open /youtube/auth again and approve access.</p>",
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
        "<p>Copy this refresh token into Render → Environment → "
        "YOUTUBE_REFRESH_TOKEN.</p>"
        f"<textarea style='width:95%;height:90px'>{safe}</textarea>"
        "<p>Do not share this token or put it in GitHub. "
        "After saving it in Render, redeploy.</p>"
    )


# --------------------------------------------------
# YOUTUBE API CLIENT
# --------------------------------------------------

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
            "Missing YouTube environment variables: "
            + ", ".join(missing)
        )

    creds = Credentials(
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
        credentials=creds,
        cache_discovery=False
    )


# --------------------------------------------------
# SCRIPT HELPERS
# --------------------------------------------------

def split_paragraphs(script: str):

    chunks = [
        re.sub(r"\s+", " ", paragraph).strip()
        for paragraph in re.split(r"\n\s*\n", script)
        if paragraph.strip()
    ]

    if not chunks:
        chunks = [
            re.sub(r"\s+", " ", script).strip()
        ]

    output = []

    for chunk in chunks:
        words = chunk.split()

        for i in range(0, len(words), 75):
            output.append(
                " ".join(words[i:i + 75])
            )

    return output


def short_script(script: str, max_words=115):

    words = re.sub(r"\s+", " ", script).split()

    excerpt = " ".join(words[:max_words])

    if len(words) > max_words:
        excerpt += " ... Follow for more science mysteries."

    return excerpt


# --------------------------------------------------
# IMAGE / FONT HELPERS
# --------------------------------------------------

def load_font(size):

    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"
    ]

    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)

    return ImageFont.load_default()


def wrap_text(draw, text, font, max_width):

    words = text.split()
    lines = []
    line = ""

    for word in words:

        test = (line + " " + word).strip()

        if draw.textbbox((0, 0), test, font=font)[2] <= max_width:
            line = test
        else:
            if line:
                lines.append(line)

            line = word

    if line:
        lines.append(line)

    return lines


def make_slide(text, title, path, width, height, index, total):

    img = Image.new(
        "RGB",
        (width, height),
        (9, 17, 35)
    )

    draw = ImageDraw.Draw(img)

    margin = int(width * 0.085)

    draw.rounded_rectangle(
        (
            margin,
            margin,
            width - margin,
            height - margin
        ),
        radius=28,
        outline=(66, 190, 220),
        width=3
    )

    title_font = load_font(max(22, int(width * 0.045)))
    body_font = load_font(max(20, int(width * 0.035)))
    small_font = load_font(max(14, int(width * 0.022)))

    draw.text(
        (margin + 28, margin + 35),
        "HIDDEN WORLD AI",
        font=small_font,
        fill=(88, 215, 230)
    )

    y = margin + int(height * 0.16)

    title_lines = wrap_text(
        draw,
        title,
        title_font,
        width - 2 * margin - 56
    )[:3]

    for line in title_lines:
        draw.text(
            (margin + 28, y),
            line,
            font=title_font,
            fill=(255, 255, 255)
        )

        y += int(height * 0.065)

    y += int(height * 0.035)

    lines = wrap_text(
        draw,
        text,
        body_font,
        width - 2 * margin - 56
    )

    line_height = int(width * 0.048)

    max_lines = max(
        5,
        int((height - y - margin - 100) / line_height)
    )

    lines = lines[:max_lines]

    for line in lines:
        draw.text(
            (margin + 28, y),
            line,
            font=body_font,
            fill=(214, 225, 238)
        )

        y += line_height

    footer = f"SCIENCE • {index + 1}/{total}"

    draw.text(
        (margin + 28, height - margin - 58),
        footer,
        font=small_font,
        fill=(120, 155, 180)
    )

    img.save(path, quality=92)


# --------------------------------------------------
# TEXT TO SPEECH
# --------------------------------------------------

async def create_audio(text, output):

    communicate = edge_tts.Communicate(
        text,
        VOICE,
        rate="+0%",
        volume="+0%"
    )

    await communicate.save(str(output))


# --------------------------------------------------
# FFMPEG HELPERS
# --------------------------------------------------

def run_ffmpeg(args):

    process = subprocess.run(
        [FFMPEG] + args,
        capture_output=True,
        text=True
    )

    if process.returncode != 0:
        raise RuntimeError(
            "FFmpeg failed: "
            + (
                process.stderr[-1800:]
                if process.stderr
                else "unknown error"
            )
        )


def fmt_srt(seconds):

    milliseconds = int(
        (seconds - int(seconds)) * 1000
    )

    s = int(seconds)

    hours = s // 3600
    minutes = (s % 3600) // 60
    seconds_only = s % 60

    return (
        f"{hours:02}:"
        f"{minutes:02}:"
        f"{seconds_only:02},"
        f"{milliseconds:03}"
    )


# --------------------------------------------------
# VIDEO BUILDER
# --------------------------------------------------

def build_video(script, topic, output, workdir, vertical=False):

    paragraphs = split_paragraphs(script)

    if not paragraphs:
        raise RuntimeError("The script is empty.")

    width, height = (
        (720, 1280)
        if vertical
        else (1280, 720)
    )

    audio_files = []
    image_files = []
    durations = []

    srt_entries = []
    cursor = 0.0

    for i, paragraph in enumerate(paragraphs):

        audio = workdir / f"audio_{i:03d}.mp3"

        asyncio.run(
            create_audio(paragraph, audio)
        )

        duration = max(
            2.5,
            len(paragraph.split()) / 2.35
        )

        audio_files.append(audio)

        image = workdir / f"slide_{i:03d}.png"

        make_slide(
            paragraph,
            topic,
            image,
            width,
            height,
            i,
            len(paragraphs)
        )

        image_files.append(image)
        durations.append(duration)

        start = cursor
        end = cursor + duration

        srt_entries.append(
            f"{i + 1}\n"
            f"{fmt_srt(start)} --> {fmt_srt(end)}\n"
            f"{paragraph}\n"
        )

        cursor = end

    # Combine narration audio.

    audio_list = workdir / "audio_list.txt"

    audio_list.write_text(
        "".join(
            f"file '{path.as_posix()}'\n"
            for path in audio_files
        ),
        encoding="utf-8"
    )

    combined_audio = workdir / "combined.mp3"

    run_ffmpeg([
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(audio_list),
        "-c:a", "libmp3lame",
        str(combined_audio)
    ])

    # Create slideshow input.

    concat_file = workdir / "slides.txt"

    rows = []

    for image, duration in zip(image_files, durations):
        rows.append(
            f"file '{image.as_posix()}'"
        )
        rows.append(
            f"duration {duration:.3f}"
        )

    rows.append(
        f"file '{image_files[-1].as_posix()}'"
    )

    concat_file.write_text(
        "\n".join(rows) + "\n",
        encoding="utf-8"
    )

    # Create subtitles.

    srt = workdir / "captions.srt"

    srt.write_text(
        "\n".join(srt_entries),
        encoding="utf-8"
    )

    # Render final MP4.

    run_ffmpeg([
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_file),
        "-i", str(combined_audio),
        "-i", str(srt),
        "-vf", "fps=24,format=yuv420p",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "27",
        "-c:a", "aac",
        "-b:a", "128k",
        "-c:s", "mov_text",
        "-shortest",
        "-movflags", "+faststart",
        str(output)
    ])

    return output


# --------------------------------------------------
# YOUTUBE UPLOAD
# --------------------------------------------------

def upload_video(path, title, description, tags, privacy):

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
            chunksize=8 * 1024 * 1024,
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


# --------------------------------------------------
# GENERATE SCRIPT THROUGH CLOUDFLARE WORKER
# --------------------------------------------------

@app.post("/generate")
def generate(
    data: GenerateRequest,
    authorization: str = Header(default="")
):

    require_auth(authorization)

    if not WORKER_URL:
        raise HTTPException(
            status_code=500,
            detail="WORKER_URL missing"
        )

    try:

        response = requests.post(
            f"{WORKER_URL}/generate",
            headers={
                "Authorization": f"Bearer {APP_TOKEN}",
                "Content-Type": "application/json"
            },
            json={
                "topic": data.topic
            },
            timeout=150
        )

        response.raise_for_status()

        return response.json()

    except requests.RequestException as e:

        raise HTTPException(
            status_code=502,
            detail=f"AI Worker error: {e}"
        )


# --------------------------------------------------
# CREATE AND UPLOAD VIDEOS
# --------------------------------------------------

@app.post("/create-and-upload")
def create_and_upload(
    data: GenerateRequest,
    authorization: str = Header(default="")
):

    require_auth(authorization)

    allowed = {"short", "long"}

    if (
        not data.formats
        or any(fmt not in allowed for fmt in data.formats)
    ):
        raise HTTPException(
            status_code=400,
            detail="formats must contain short and/or long"
        )

    if not WORKER_URL:
        raise HTTPException(
            status_code=500,
            detail="WORKER_URL missing"
        )

    if PRIVACY_STATUS not in {
        "private",
        "unlisted",
        "public"
    }:
        raise HTTPException(
            status_code=500,
            detail="Invalid YOUTUBE_PRIVACY_STATUS"
        )

    temp = Path(
        tempfile.mkdtemp(prefix="hwa_")
    )

    try:

        response = requests.post(
            f"{WORKER_URL}/generate",
            headers={
                "Authorization": f"Bearer {APP_TOKEN}",
                "Content-Type": "application/json"
            },
            json={
                "topic": data.topic
            },
            timeout=180
        )

        response.raise_for_status()

        payload = response.json()

        script = payload.get("script", "").strip()

        if not script:
            raise RuntimeError(
                "Worker returned an empty script."
            )

        sources = payload.get("sources", [])

        source_text = "\n".join(
            (
                source
                if isinstance(source, str)
                else json.dumps(
                    source,
                    ensure_ascii=False
                )
            )
            for source in sources
        )

        results = {}

        for fmt in data.formats:

            is_short = fmt == "short"

            video_script = (
                short_script(script)
                if is_short
                else script
            )

            output = temp / f"{fmt}.mp4"

            work = temp / fmt
            work.mkdir()

            build_video(
                video_script,
                data.topic,
                output,
                work,
                vertical=is_short
            )

            prefix = "#Shorts " if is_short else ""

            title = (
                prefix
                + data.topic
                + (
                    " | Hidden World AI"
                    if not is_short
                    else ""
                )
            )[:100]

            description = (
                f"{data.topic}\n\n"
                "AI-assisted educational video. Please verify "
                "scientific details against the cited sources "
                "before relying on them.\n\n"
                f"Sources returned by the research step:\n"
                f"{source_text}\n\n"
                "#science #space #education"
            )

            tags = [
                "science",
                "education",
                "space",
                "facts",
                "Hidden World AI"
            ]

            results[fmt] = upload_video(
                output,
                title,
                description,
                tags,
                PRIVACY_STATUS
            )

        return {
            "status": "success",
            "topic": data.topic,
            "privacy": PRIVACY_STATUS,
            "uploads": results,
            "note": (
                "Review videos in YouTube Studio before "
                "changing privacy to public."
            )
        }

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=f"Video pipeline failed: {str(e)}"
        )

    finally:

        shutil.rmtree(
            temp,
            ignore_errors=True
        )
