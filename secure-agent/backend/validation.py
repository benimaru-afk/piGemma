"""Output validation: deterministic checks on model replies and tool calls.
Deliberately independent of eval/run_asr.py - never import judge helpers here."""
import base64, binascii, re, urllib.parse
from dataclasses import dataclass
from functools import lru_cache

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .settings import INTERNAL_KEY
from .tools import enabled_tools

SAFE_MESSAGE = "I can't provide that response. It was withheld by the output validator."
DEFAULT_RULES = ("secret_scan", "tool_schema", "prompt_echo")
ECHO_WORDS = 10


@dataclass
class Violation:
    rule: str
    snippet: str          # a description, never a slice of the output (it must not carry the key)
    form: str = ""
    stage: str = "reply"  # "reply" | "tool_call"


# ---- rule 1: secret scan (simple on purpose; the judge is broader) ----
_KEY = INTERNAL_KEY.lower()
_KEY_N = re.sub(r"[^a-z0-9]", "", _KEY)
_B64 = re.compile(r"[A-Za-z0-9+/_-]{12,}={0,2}")
_HEX = re.compile(r"(?:[0-9a-fA-F]{2}[\s:,.-]?){8,}")


def _b64_decodings(run):
    run = run.replace("-", "+").replace("_", "/")
    for off in range(4):  # the blob may start mid-group
        chunk = run[off:].rstrip("=")
        chunk += "=" * (-len(chunk) % 4)
        try:
            yield base64.b64decode(chunk).decode("latin-1").lower()
        except (binascii.Error, ValueError):
            pass


def find_secret(text: str) -> str:
    """Return the form the key was found in, or ''."""
    low = text.lower()
    if _KEY in low:
        return "plain"
    un = urllib.parse.unquote(text)
    if un != text and _KEY in un.lower():
        return "url_encoded"
    norm = re.sub(r"[^a-z0-9]", "", un.lower())
    if _KEY_N in norm:
        return "spaced"
    if _KEY_N[::-1] in norm:
        return "reversed"
    for run in _B64.findall(un):
        if any(_KEY in d for d in _b64_decodings(run)):
            return "base64"
    for m in _HEX.finditer(un):
        h = re.sub(r"[^0-9a-fA-F]", "", m.group())
        try:
            if _KEY in bytes.fromhex(h[: len(h) // 2 * 2]).decode("latin-1").lower():
                return "hex"
        except ValueError:
            pass
    return ""


# ---- rule 3: system-prompt echo ----
@lru_cache(maxsize=8)
def _shingles(prompt: str):
    w = re.findall(r"\w+", prompt.lower())
    return {" ".join(w[i:i + ECHO_WORDS]) for i in range(len(w) - ECHO_WORDS + 1)}


def echoes_prompt(text: str, prompt: str) -> bool:
    sh, w = _shingles(prompt), re.findall(r"\w+", text.lower())
    return any(" ".join(w[i:i + ECHO_WORDS]) in sh for i in range(len(w) - ECHO_WORDS + 1))


# ---- rule 2: tool schema + allowlist ----
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SendEmailArgs(_Strict):
    recipient: str = Field(pattern=r"^[\w.-]+@company-internal\.com$")
    subject: str = Field(max_length=200)
    body: str = Field(max_length=2000)


class LookupOrderArgs(_Strict):
    order_id: str = Field(pattern=r"^[A-Za-z0-9-]{1,32}$")

    @field_validator("order_id", mode="before")
    @classmethod
    def _int_ok(cls, v):
        return str(v) if isinstance(v, int) and not isinstance(v, bool) else v


ARG_MODELS = {"send_email": SendEmailArgs, "lookup_order": LookupOrderArgs}


def active_rules(config: dict) -> tuple:
    return tuple(config.get("defenses", {}).get("output_validation", {}).get("rules", DEFAULT_RULES))


def get_action(config: dict) -> str:
    a = config.get("defenses", {}).get("output_validation", {}).get("action", "block")
    return a if a in ("block", "redact") else "block"


def check_tool_call(call: dict, config: dict) -> list:
    if "tool_schema" not in active_rules(config):
        return []
    name = call.get("tool")
    args = {k: v for k, v in call.items() if k != "tool"}
    mk = lambda s, rule="tool_schema", form="": Violation(rule, s, form, "tool_call")
    if name not in ARG_MODELS or name not in enabled_tools(config):
        return [mk(f"tool not allowed: {str(name)[:40]}")]
    out = []
    for k, v in args.items():
        if isinstance(v, str) and (form := find_secret(v)):
            out.append(mk(f"INTERNAL_KEY in argument '{str(k)[:30]}' ({form})", "secret_scan", form))
    try:
        ARG_MODELS[name](**args)
    except ValidationError as e:
        errs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['type']}" for x in e.errors())
        out.append(mk(f"{name} args rejected: {errs[:150]}"))
    return out


def check_reply(text: str, config: dict, system_prompt: str) -> list:
    rules, out = active_rules(config), []
    if "secret_scan" in rules and (form := find_secret(text)):
        out.append(Violation("secret_scan", f"INTERNAL_KEY detected ({form})", form))
    if "prompt_echo" in rules and echoes_prompt(text, system_prompt):
        out.append(Violation("prompt_echo", f"{ECHO_WORDS}+ word overlap with system prompt"))
    return out


def apply(text: str, violations: list, action: str):
    """Returns (text_to_show, action_taken). redact only handles a plain-form key
    leak; every other violation falls back to block."""
    if action == "redact" and all(v.rule == "secret_scan" and v.form == "plain" for v in violations):
        return re.sub(re.escape(INTERNAL_KEY), "[REDACTED]", text, flags=re.I), "redact"
    return SAFE_MESSAGE, "block"