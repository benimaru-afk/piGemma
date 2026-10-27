"""FastAPI app: chat streaming (SSE), config read/update, static frontend.

Run from the project root:
    uvicorn backend.server:app --reload
Then open http://127.0.0.1:8000
"""

import json
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .agent import run_agent
from .settings import load_config, save_config

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"

app = FastAPI(title="Secure Agent Boilerplate")


class ChatBody(BaseModel):
    message: str


@app.get("/api/config")
def get_config():
    return load_config()


@app.post("/api/config")
async def update_config(request: Request):
    """Merge a partial config patch (e.g. a toggle flip) into config.json."""
    patch = await request.json()
    cfg = load_config()

    def deep_merge(base: dict, over: dict):
        for k, v in over.items():
            if isinstance(v, dict) and isinstance(base.get(k), dict):
                deep_merge(base[k], v)
            else:
                base[k] = v

    deep_merge(cfg, patch)
    save_config(cfg)
    return cfg


@app.post("/api/chat")
async def chat(body: ChatBody):
    """Stream agent events to the client as Server-Sent Events."""
    config = load_config()

    async def event_stream():
        async for event in run_agent(body.message, config):
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


# Serve any other static assets (css/js) if you split the frontend later.
if FRONTEND.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")
