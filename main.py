

import os
import requests
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Hidden World AI")

WORKER_URL = os.getenv("WORKER_URL", "").rstrip("/")
APP_TOKEN = os.getenv("APP_TOKEN", "")

class TopicRequest(BaseModel):
    topic: str

@app.get("/")
def home():
    return {
        "project": "Hidden World AI",
        "status": "online",
        "version": "1.0"
    }

@app.post("/generate")
def generate(
    data: TopicRequest,
    authorization: str = Header(default="")
):
    if not APP_TOKEN or authorization != f"Bearer {APP_TOKEN}":
        raise HTTPException(status_code=401, detail="Unauthorized")

    if not WORKER_URL:
        raise HTTPException(status_code=500, detail="WORKER_URL missing")

    if not data.topic.strip():
        raise HTTPException(status_code=400, detail="Topic is required")

    try:
        response = requests.post(
            f"{WORKER_URL}/generate",
            headers={
                "Authorization": f"Bearer {APP_TOKEN}",
                "Content-Type": "application/json"
            },
            json={"topic": data.topic},
            timeout=120
        )
        response.raise_for_status()
        return response.json()

    except requests.RequestException as error:
        raise HTTPException(
            status_code=502,
            detail=f"AI Worker error: {str(error)}"
        )
