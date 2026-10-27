# Secure Agent Console

Boilerplate agent + chat UI for the indirect-prompt-injection defense project.
Keeps HW1's structure (base prompt, secret, tools) and adds config-driven
defense toggles and a Copilot-style UI that shows tool use live.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate   # optional
pip install -r requirements.txt

cp .env.example .env
# edit .env and set OPENROUTER_API_KEY
```

## Run

```bash
uvicorn backend.server:app --reload
```

Open http://127.0.0.1:8000

## Layout

| Path | What it is |
|------|------------|
| `config.json` | Model + defense/tool toggles (edited live by the UI) |
| `.env` | `OPENROUTER_API_KEY` (gitignored) |
| `backend/settings.py` | Loads config + env, holds the fake internal secret |
| `backend/tools.py` | Tool registry (`send_email`, `lookup_order`) |
| `backend/defenses.py` | Defense stubs: enhanced prompt, RAG, I/O validation |
| `backend/agent.py` | Base prompt, model call, tool-call loop, event stream |
| `backend/server.py` | FastAPI routes + static serving |
| `frontend/index.html` | Single-file chat UI |
| `plan.md` | Features done / to do |

## Notes

- Defenses are **stubs**: the toggles are fully wired through the pipeline and
  UI, but the logic inside each is a placeholder for you to build. See `plan.md`.
- The model talks to tools via HW1's JSON text protocol, since Gemma on
  OpenRouter is called through the plain chat completions endpoint.
