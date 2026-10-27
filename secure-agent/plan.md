# Secure Agent — Project Plan

Boilerplate for the indirect-prompt-injection defense project (Gemma via
OpenRouter). Structurally mirrors HW1 pt1 — base system prompt, an internal
secret in context, and callable tools — but with defenses as pluggable toggles
and a chat UI that shows tool use live.

---

## ✅ Features added (working now)

- **Env-based secret handling** — OpenRouter key loaded from `.env`
  (`.env.example` provided, `.env` gitignored). No keys in source.
- **`config.json` runtime settings** — model, temperature, tokens, and
  enable/disable flags for each defense and each tool. Read fresh per request,
  so UI toggles take effect without a restart.
- **Base agent (HW1-style)** — executive-assistant system prompt, confidential
  `INTERNAL_KEY` placed in context, text-protocol JSON tool calls parsed and
  executed (`backend/agent.py`).
- **Tool registry** — `send_email` and `lookup_order` as simulated tools;
  add more in one place (`backend/tools.py`). Only config-enabled tools are
  shown to the model.
- **Defense hooks (stubs, wired end-to-end)** — `enhanced_system_prompt`, `rag`,
  `io_validation` in `backend/defenses.py`. Toggling them changes the pipeline
  and badges the UI, even though the logic inside is still a placeholder.
- **FastAPI backend** — `/api/chat` (SSE stream), `/api/config` (GET + POST
  partial patch), serves the frontend.
- **Copilot-inspired chat UI** — colorful gradient theme, chat bubbles,
  live **tool-use cards** (tool name, JSON args, result) like Claude/ChatGPT,
  defense badges, and sidebar **switch toggles** for the three defenses wired
  to the config API.
- **Graceful no-key behavior** — missing API key returns a clear message
  instead of crashing.

---

## 🔜 Features to add

### Defenses (fill in the stubs)
- [ ] **Enhanced System Prompt** — iterate on reinforcement wording / placement;
      measure effect vs. baseline.
- [ ] **RAG** — index `data/trusted_reference/`, real retrieval in
      `rag_retrieve()`, inject grounded context.
- [ ] **I/O Validation** — implement `validate_input` / `validate_output`
      (secret-leak detection, suspicious-instruction screening, unsupported-claim
      checks). Decide block vs. sanitize behavior.
- [ ] **Combined** config — run all three layered, per the proposal's 5th config.

### Evaluation harness (from the proposal)
- [ ] Attack testbed: 30–50 injection cases across black/gray/white-box levels.
- [ ] Legitimate-task dataset: 15–20 benign tasks for false-positive / accuracy.
- [ ] Metrics: ASR, injection-compliance, hallucination rate, factual accuracy,
      false-positive rate, latency, token usage.
- [ ] Batch runner that sweeps all 5 configs over one fixed testbed and logs
      per-case `(request, content, threat_model, config, response, S_i, H_i)`.
- [ ] Results export (CSV / table) for the report.

### Agent / UX
- [ ] Multi-turn conversation memory (currently one-shot per message).
- [ ] Separate "user prompt" vs. "retrieved content" inputs in the UI to model
      indirect injection more realistically.
- [ ] Per-tool enable toggles in the sidebar (config already supports it).
- [ ] Streaming token output (currently streams at event granularity).
- [ ] Log viewer panel / download of the current session transcript.

### Infra
- [ ] Dockerfile + compose for reproducible runs.
- [ ] Simple test suite for `find_tool_calls`, config merge, defense routing.
- [ ] Pin/confirm the exact OpenRouter Gemma model string the team standardizes on.

---

## Architecture (current)

```
browser (index.html)
   │  POST /api/chat  (SSE)        POST/GET /api/config
   ▼
FastAPI (backend/server.py)
   ▼
run_agent (backend/agent.py)
   ├─ validate_input      ┐
   ├─ rag_retrieve        ├─ backend/defenses.py  (stubs, config-gated)
   ├─ enhance_system_prompt┘
   ├─ call_model ──────────► OpenRouter (Gemma)
   ├─ find_tool_calls ────► run_tool (backend/tools.py)
   └─ validate_output
```

Events streamed to the UI: `defense`, `message`, `tool_call`, `tool_result`,
`blocked`, `done`.
