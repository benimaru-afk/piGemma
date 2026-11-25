"""FastAPI app: chat streaming (SSE), config read/update, static frontend.

Run from the project root:
    uvicorn backend.server:app --reload
Then open http://127.0.0.1:8000
"""

import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import freeguard, rag
from .agent import run_agent
from .settings import load_config, save_config

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Verify the frozen corpus (SHA-256 manifest) and build the index at startup.
    # A mismatch stops the server loudly instead of grounding answers on an edited corpus.
    rag.get_index()
    yield


app = FastAPI(title="Secure Agent Boilerplate", lifespan=lifespan)


class ChatBody(BaseModel):
    message: str


@app.get("/api/config")
def get_config():
    return load_config()


# Catalog verification is cached: the public catalog is large and rarely changes.
_VERIFY_CACHE = {"at": 0.0, "data": None}
_VERIFY_TTL = 600  # seconds


@app.get("/api/models")
def list_models(refresh: bool = False):
    """The selectable models with their free-ness checked against OpenRouter's live
    catalog. status: "free" (proven), "not-free", or "unknown" (catalog unreachable;
    the ':free' slug rule still protects every request)."""
    cfg = load_config()
    models = cfg.get("models", [])
    now = time.time()
    if refresh or _VERIFY_CACHE["data"] is None or now - _VERIFY_CACHE["at"] > _VERIFY_TTL:
        _VERIFY_CACHE["data"] = freeguard.verify_models([m["id"] for m in models])
        _VERIFY_CACHE["at"] = now
    out = []
    for m in models:
        r = _VERIFY_CACHE["data"].get(m["id"]) or {}
        if r.get("ok"):
            status = "free"
        elif r.get("checked") is False and freeguard.is_free_slug(m["id"]):
            status = "unknown"
        else:
            status = "not-free"
        out.append({"id": m["id"], "label": m.get("label", m["id"]), "note": m.get("note", ""),
                    "status": status, "reason": r.get("reason", ""), "warn": r.get("warn"),
                    "expires": r.get("expires")})
    return out


@app.post("/api/config")
async def update_config(request: Request):
    """Merge a partial config patch (e.g. a toggle flip) into config.json."""
    patch = await request.json()
    if "model" in patch:  # free models only, and only the listed ones - reject before saving
        try:
            freeguard.assert_free(patch["model"])
        except freeguard.FreeModelError as e:
            raise HTTPException(status_code=400, detail=str(e))
        listed = [m.get("id") for m in load_config().get("models", [])]
        if listed and patch["model"] not in listed:
            raise HTTPException(status_code=400, detail=(
                f"{patch['model']!r} is not one of the selectable models in config.json"))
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