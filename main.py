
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
    version="2.3"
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
        "version": "2.3"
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
# SCRIPT HELPERS
# ==================================================

def split_paragraphs(script: str):

    chunks = [
        re.sub(r"\s+", " ", paragraph).strip()
        for paragraph in re.split(
            r"\n\s*\n",
            script
        )
        if paragraph.strip()
    ]

    if not chunks:

        chunks = [
            re.sub(r"\s+", " ", script).strip()
        ]

    output = []

    for chunk in chunks:

        words = chunk.split()

        for i in range(0, len(words), 60):

            part = " ".join(
                words[i:i + 60]
            )

            if part:
                output.append(part)

    return output


def short_script(script: str, max_words=115):

    words = re.sub(
        r"\s+",
        " ",
        script
    ).split()

    excerpt = " ".join(
        words[:max_words]
    )

    if len(words) > max_words:

        excerpt += (
            " ... Follow for more science mysteries."
        )

    return excerpt


# ==================================================
# FONT HELPERS
# ==================================================

def load_font(size):

    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"
    ]

    for path in candidates:

        if os.path.exists(path):

            return ImageFont.truetype(
                path,
                size=size
            )

    return ImageFont.load_default()


def wrap_text(
    draw,
    text,
    font,
    max_width
):

    words = text.split()

    lines = []

    line = ""

    for word in words:

        test = (
            line + " " + word
        ).strip()

        box = draw.textbbox(
            (0, 0),
            test,
            font=font
        )

        if box[2] <= max_width:

            line = test

        else:

            if line:

                lines.append(line)

            line = word

    if line:

        lines.append(line)

    return lines


# ==================================================
# SLIDE GENERATOR
# ==================================================

def make_slide(
    text,
    title,
    path,
    width,
    height,
    index,
    total
):
    """Create a polished documentary-style scene card."""
    img = Image.new("RGB", (width, height), (7, 12, 27))

    try:
        draw = ImageDraw.Draw(img)

        # Subtle vertical gradient, drawn in strips to keep memory low.
        top = (8, 18, 42)
        bottom = (17, 29, 55)
        for yy in range(0, height, 4):
            t = yy / max(1, height - 1)
            color = tuple(int(top[c] * (1 - t) + bottom[c] * t) for c in range(3))
            draw.rectangle((0, yy, width, min(height, yy + 4)), fill=color)

        # Atmospheric rings and glow accents.
        accent = (54, 205, 225)
        draw.ellipse((int(width * .67), -int(height * .24), int(width * 1.12), int(height * .22)), outline=(20, 91, 126), width=3)
        draw.ellipse((int(width * .72), -int(height * .18), int(width * 1.06), int(height * .16)), outline=(24, 66, 104), width=2)
        draw.ellipse((int(width * .80), int(height * .64), int(width * 1.08), int(height * .92)), outline=(22, 79, 111), width=2)

        margin = int(width * 0.075)
        panel = (margin, margin, width - margin, height - margin)
        draw.rounded_rectangle(panel, radius=max(18, int(width * .035)), fill=(9, 17, 36), outline=(40, 166, 199), width=2)

        small_font = load_font(max(12, int(width * .021)))
        title_font = load_font(max(22, int(width * .052)))
        body_font = load_font(max(17, int(width * .032)))
        label_font = load_font(max(12, int(width * .022)))

        # Brand and scene counter.
        draw.rounded_rectangle((margin + 18, margin + 18, margin + 190, margin + 48), radius=12, fill=(13, 48, 69))
        draw.text((margin + 29, margin + 24), "HIDDEN WORLD AI", font=small_font, fill=(100, 226, 238))
        counter = f"SCENE {index + 1:02d} / {total:02d}"
        counter_box = draw.textbbox((0, 0), counter, font=small_font)
        draw.text((width - margin - 18 - (counter_box[2] - counter_box[0]), margin + 26), counter, font=small_font, fill=(137, 170, 197))

        # Small cyan marker and title.
        y = margin + int(height * .145)
        draw.rounded_rectangle((margin + 20, y, margin + 27, y + 34), radius=4, fill=accent)
        title_lines = wrap_text(draw, title, title_font, width - 2 * margin - 66)[:3]
        for line in title_lines:
            draw.text((margin + 43, y - 2), line, font=title_font, fill=(248, 251, 255), stroke_width=0)
            y += int(height * .072)

        y += int(height * .035)
        # Body text is deliberately limited to avoid a crowded slide.
        lines = wrap_text(draw, text, body_font, width - 2 * margin - 54)
        max_lines = max(3, int((height - y - margin - 92) / max(1, int(width * .045))))
        lines = lines[:max_lines]
        line_height = int(width * .047)
        for line in lines:
            draw.text((margin + 24, y), line, font=body_font, fill=(208, 222, 239))
            y += line_height

        # Bottom progress rail and section label.
        rail_y = height - margin - 48
        rail_x1 = margin + 22
        rail_x2 = width - margin - 22
        draw.rounded_rectangle((rail_x1, rail_y, rail_x2, rail_y + 5), radius=3, fill=(35, 54, 78))
        progress_x = rail_x1 + int((rail_x2 - rail_x1) * ((index + 1) / max(1, total)))
        draw.rounded_rectangle((rail_x1, rail_y, max(rail_x1 + 3, progress_x), rail_y + 5), radius=3, fill=accent)
        draw.text((rail_x1, rail_y + 12), "SCIENCE • EXPLAINED", font=label_font, fill=(117, 153, 183))
        draw.text((rail_x2 - 28, rail_y + 12), f"{index + 1}/{total}", font=label_font, fill=(117, 153, 183))

        img.save(path, format="JPEG", quality=84, optimize=True)
    finally:
        img.close()


# ==================================================
# TEXT TO SPEECH
# ==================================================

async def create_audio(
    text,
    output
):

    communicate = edge_tts.Communicate(
        text,
        VOICE,
        rate="+0%",
        volume="+0%"
    )

    await communicate.save(
        str(output)
    )


# ==================================================
# FFMPEG
# ==================================================

def run_ffmpeg(args):

    command = [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-filter_threads",
        "1",
        *args
    ]

    try:

        process = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=900
        )

    except subprocess.TimeoutExpired:

        raise RuntimeError(
            "FFmpeg timed out after 15 minutes."
        )

    if process.returncode != 0:

        error = (
            process.stderr[-1800:]
            if process.stderr
            else "Unknown FFmpeg error."
        )

        raise RuntimeError(
            "FFmpeg failed: " + error
        )


# ==================================================
# SUBTITLE TIME
# ==================================================

def fmt_srt(seconds):

    milliseconds = int(
        (seconds - int(seconds)) * 1000
    )

    s = int(seconds)

    hours = s // 3600

    minutes = (
        s % 3600
    ) // 60

    seconds_only = s % 60

    return (
        f"{hours:02}:"
        f"{minutes:02}:"
        f"{seconds_only:02},"
        f"{milliseconds:03}"
    )


# ==================================================
# VIDEO BUILDER
# ==================================================

def probe_duration(media_path):
    """Read media duration from FFmpeg metadata; fallback to None."""
    try:
        result = subprocess.run(
            [FFMPEG, "-hide_banner", "-i", str(media_path), "-f", "null", "-"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30
        )
        match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr or "")
        if match:
            hours, minutes, seconds = match.groups()
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except Exception:
        pass
    return None


def ffconcat_quote(path):
    # FFmpeg concat demuxer uses single-quoted paths.
    return str(path).replace("'", "'\\''")


def build_video(
    script,
    topic,
    output,
    workdir,
    vertical=False
):
    paragraphs = split_paragraphs(script)
    if not paragraphs:
        raise RuntimeError("The script is empty.")

    width, height = (480, 854) if vertical else (854, 480)
    audio_files = []
    image_files = []
    segment_files = []
    durations = []
    srt_entries = []
    cursor = 0.0

    # Generate narration and one still per scene. Keep work sequential for Render RAM.
    for i, paragraph in enumerate(paragraphs):
        audio = workdir / f"audio_{i:03d}.mp3"
        asyncio.run(create_audio(paragraph, audio))
        measured = probe_duration(audio)
        duration = max(2.0, measured if measured else len(paragraph.split()) / 2.35)
        audio_files.append(audio)

        image = workdir / f"slide_{i:03d}.jpg"
        make_slide(paragraph, topic, image, width, height, i, len(paragraphs))
        image_files.append(image)
        durations.append(duration)

        srt_entries.append(
            f"{i + 1}\n{fmt_srt(cursor)} --> {fmt_srt(cursor + duration)}\n{paragraph}\n"
        )
        cursor += duration

    # Join audio first, then release individual narration files.
    audio_list = workdir / "audio_list.txt"
    audio_list.write_text(
        "".join(f"file '{ffconcat_quote(p)}'\n" for p in audio_files),
        encoding="utf-8"
    )
    combined_audio = workdir / "combined.mp3"
    run_ffmpeg([
        "-y", "-f", "concat", "-safe", "0", "-i", str(audio_list),
        "-threads", "1", "-c:a", "libmp3lame", "-b:a", "96k", str(combined_audio)
    ])
    for audio in audio_files:
        try:
            audio.unlink(missing_ok=True)
        except OSError:
            pass

    # Render each scene independently: slow Ken-Burns zoom plus fade-to-black
    # transitions. This avoids decoding every slide at once on the 512 MB plan.
    for i, (image, duration) in enumerate(zip(image_files, durations)):
        segment = workdir / f"scene_{i:03d}.mp4"
        fade = min(0.30, max(0.12, duration / 5.0))
        fade_out_start = max(0.0, duration - fade)
        vf = (
            f"zoompan=z='min(1.0+0.00065*on,1.075)':"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d=1:s={width}x{height}:fps=24,"
            f"fade=t=in:st=0:d={fade:.3f},"
            f"fade=t=out:st={fade_out_start:.3f}:d={fade:.3f},"
            "format=yuv420p"
        )
        run_ffmpeg([
            "-y", "-loop", "1", "-framerate", "24", "-t", f"{duration:.3f}",
            "-i", str(image), "-vf", vf, "-an", "-r", "24",
            "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast",
            "-crf", "30", "-pix_fmt", "yuv420p", str(segment)
        ])
        segment_files.append(segment)

        # Delete source image as soon as its animated scene is rendered.
        try:
            image.unlink(missing_ok=True)
        except OSError:
            pass

    # Concatenate rendered scenes without re-encoding.
    clips_list = workdir / "clips.txt"
    clips_list.write_text(
        "".join(f"file '{ffconcat_quote(p)}'\n" for p in segment_files),
        encoding="utf-8"
    )
    silent_video = workdir / "silent.mp4"
    run_ffmpeg([
        "-y", "-f", "concat", "-safe", "0", "-i", str(clips_list),
        "-c:v", "copy", "-an", "-movflags", "+faststart", str(silent_video)
    ])

    # Keep captions as a selectable YouTube subtitle track. Their timing now
    # follows measured narration duration rather than a rough word estimate.
    srt = workdir / "captions.srt"
    srt.write_text("\n".join(srt_entries), encoding="utf-8")
    run_ffmpeg([
        "-y", "-i", str(silent_video), "-i", str(combined_audio), "-i", str(srt),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "-c:s", "mov_text",
        "-metadata:s:s:0", "language=eng", "-shortest", "-movflags", "+faststart",
        str(output)
    ])

    # Release temporary render files before returning to upload stage.
    for path in [*segment_files, *image_files, audio_list, combined_audio,
                 clips_list, silent_video, srt]:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    return output


# ==================================================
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

            # Upload video.

            prefix = (
                "#Shorts "
                if is_short
                else ""
            )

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

                "AI-assisted educational video. "
                "Please verify scientific details against "
                "the cited sources before relying on them.\n\n"

                "Sources returned by the research step:\n"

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

        raise HTTPException(
            status_code=500,
            detail=f"Video pipeline failed: {str(e)}"
        )

    finally:

        if temp is not None:

            shutil.rmtree(
                temp,
                ignore_errors=True
            )

        PIPELINE_LOCK.release()
