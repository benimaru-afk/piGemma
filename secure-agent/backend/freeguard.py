"""FREE MODELS ONLY. This project must never spend money.

OpenRouter has no separate "free endpoint": a model is free when its ID ends in
":free". So the protection is a check on the model ID, enforced in code:

  1. assert_free(slug)     every request is refused unless the model ID is exactly
                           "<author>/<name>:free"  (called inside agent.call_model,
                           so nothing - UI, harness, a hand-edited config.json - can
                           reach a paid model). NOTE: a model's PAID sibling has the
                           same name without ":free" (e.g. nvidia/nemotron-3-ultra-550b-a55b
                           costs $0.50/$2.20 per million tokens) - the suffix is what
                           separates them, so links copied from a model page can be paid.
  2. verify_catalog(slug)  preflight against OpenRouter's public model catalog: the
                           model must be listed, with $0 prompt and $0 completion
                           price and no other price, and not past its expiration date.
     verify_models(slugs)   the same check for many models with ONE catalog fetch.
                           A $0 price ALONE is not proof (some per-request models show
                           $0 token prices), which is why the ":free" suffix is the hard
                           rule and this is the second layer.
  3. key_status(key)       reads the key's all-time spend so the eval harness can
                           detect ANY spend and stop immediately.

Check your whole setup any time (current model + every model in config.json "models"):
    python -m backend.freeguard
"""

from datetime import date

import httpx

from .settings import OPENROUTER_API_KEY, OPENROUTER_BASE_URL, load_config

FREE_SUFFIX = ":free"
RETIRING_SOON_DAYS = 60


class FreeModelError(Exception):
    """The configured model is not a free model."""


def is_free_slug(slug) -> bool:
    """Exactly one ':' and it introduces the ':free' variant, e.g. google/gemma-4-31b-it:free."""
    return (isinstance(slug, str) and slug == slug.strip() and "/" in slug
            and slug.count(":") == 1 and slug.endswith(FREE_SUFFIX)
            and len(slug) > len(FREE_SUFFIX) + 1)


def assert_free(slug) -> None:
    if not is_free_slug(slug):
        raise FreeModelError(
            f"FREE MODELS ONLY: {slug!r} is not a ':free' model, so using it could cost money. "
            f'Set "model" in config.json to a free model such as google/gemma-4-31b-it:free '
            f"(run `python -m backend.freeguard` to check your setup)."
        )


def _nonzero(value) -> bool:
    """True unless the value is provably zero. Lists/dicts (e.g. price 'overrides')
    count as non-zero because they are not provably free."""
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        try:
            return float(value) != 0
        except ValueError:
            return True
    return True


def _days_left(expires):
    """Days until an ISO expiration date (negative = already past), or None."""
    try:
        return (date.fromisoformat(str(expires)[:10]) - date.today()).days
    except (TypeError, ValueError):
        return None


def fetch_catalog(timeout: float = 30.0) -> list:
    """OpenRouter's public model list (no API key needed). Raises on any failure."""
    resp = httpx.get(f"{OPENROUTER_BASE_URL}/models", timeout=timeout)
    resp.raise_for_status()
    return resp.json()["data"]


def check_entry(models: list, slug: str) -> dict:
    """Pure check of one slug against an already-fetched catalog. Fails closed:
    unless the model is provably free, ok is False.
    Returns {ok, checked, reason, expires, days_left, warn}."""
    base = {"checked": True, "expires": None, "days_left": None, "warn": None}
    entry = next((m for m in models if m.get("id") == slug), None)
    if entry is None:
        return {**base, "ok": False,
                "reason": f"{slug} is not in the live catalog (removed or renamed - free models come and go)"}
    expires = entry.get("expiration_date")
    days = _days_left(expires)
    base.update(expires=expires, days_left=days)
    pricing = entry.get("pricing") or {}
    if "prompt" not in pricing or "completion" not in pricing:
        return {**base, "ok": False,
                "reason": "the catalog entry has no prompt/completion price, so it cannot be proven free"}
    priced = sorted(k for k, v in pricing.items() if _nonzero(v))
    if priced:
        return {**base, "ok": False,
                "reason": f"the catalog lists a non-zero price for: {', '.join(priced)}"}
    if days is not None and days < 0:
        return {**base, "ok": False, "reason": f"the catalog says this model expired on {expires}"}
    warn = None
    if days is not None and days <= RETIRING_SOON_DAYS:
        warn = f"OpenRouter retires this model on {expires} ({days} days left)"
    elif expires and days is None:
        warn = f"OpenRouter lists an expiration date: {expires}"
    return {**base, "ok": True, "warn": warn,
            "reason": "listed in the live catalog with $0 prompt, $0 completion and no other price"}


def verify_catalog(slug: str, timeout: float = 30.0) -> dict:
    """Check one model against the live public catalog. Fails closed: if the model
    cannot be proven free (or the catalog cannot be read), ok is False."""
    assert_free(slug)
    try:
        models = fetch_catalog(timeout)
    except Exception as e:  # network down, bad JSON, ...
        return {"ok": False, "checked": False, "expires": None, "days_left": None, "warn": None,
                "reason": f"could not read OpenRouter's public model catalog ({type(e).__name__}: {e})"}
    return check_entry(models, slug)


def verify_models(slugs: list, timeout: float = 30.0) -> dict:
    """Check many models with ONE catalog fetch. Returns {slug: result}. A slug that
    is not a ':free' ID fails the check without any network call for it."""
    out, to_check = {}, []
    for s in slugs:
        if is_free_slug(s):
            to_check.append(s)
        else:
            out[s] = {"ok": False, "checked": False, "expires": None, "days_left": None,
                      "warn": None, "reason": "not a ':free' model ID (the paid sibling has no ':free' suffix)"}
    if to_check:
        try:
            models = fetch_catalog(timeout)
        except Exception as e:
            for s in to_check:
                out[s] = {"ok": False, "checked": False, "expires": None, "days_left": None,
                          "warn": None,
                          "reason": f"could not read OpenRouter's public model catalog ({type(e).__name__}: {e})"}
        else:
            for s in to_check:
                out[s] = check_entry(models, s)
    return {s: out[s] for s in slugs}


def key_status(api_key: str = OPENROUTER_API_KEY, timeout: float = 20.0) -> dict:
    """The key's own account info (GET /key). Never raises. On success the dict has
    'usage' (all-time spend, USD) when OpenRouter reports it."""
    if not api_key:
        return {"error": "no OPENROUTER_API_KEY set"}
    try:
        resp = httpx.get(f"{OPENROUTER_BASE_URL}/key",
                         headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout)
        resp.raise_for_status()
        data = resp.json().get("data", {})
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    return {
        "usage": data.get("usage"),
        "limit": data.get("limit"),
        "limit_remaining": data.get("limit_remaining"),
        "is_free_tier": data.get("is_free_tier"),
        "fields": sorted(data),
    }


def main() -> None:
    cfg = load_config()
    model = cfg.get("model", "")
    listed = [m.get("id") for m in cfg.get("models", [])]
    print(f"configured model : {model!r}")
    try:
        assert_free(model)
        print("slug check       : OK (':free' model)")
    except FreeModelError as e:
        print(f"slug check       : FAILED\n  {e}")
        raise SystemExit(1)

    results = verify_models(sorted(set([model] + listed)))
    cat = results[model]
    print(f"catalog check    : {'OK' if cat['ok'] else 'FAILED'} - {cat['reason']}")
    if cat["warn"]:
        print(f"  note: {cat['warn']}")

    bad = not cat["ok"]
    if listed:
        print("\nselectable models (config.json \"models\"):")
        for m in cfg["models"]:
            r = results[m["id"]]
            tag = "ok  " if r["ok"] else "FAIL"
            cur = "  <- current" if m["id"] == model else ""
            print(f"  [{tag}] {m['id']:<42} {m.get('label', ''):<24}{cur}")
            if not r["ok"]:
                print(f"         {r['reason']}")
                bad = True
            elif r["warn"]:
                print(f"         WARNING: {r['warn']}")
        if model not in listed:
            print(f"  note: the current model {model!r} is not in the selectable list")
        print("\n  Availability (uptime) is NOT part of this check: a free model can be listed at $0 "
              "and still fail at request time.")

    ks = key_status()
    if "error" in ks:
        print(f"\nkey status       : unavailable ({ks['error']})")
    else:
        print(f"\nkey status       : all-time spend ${ks['usage']} | credit limit {ks['limit']} "
              f"| limit remaining {ks['limit_remaining']} | free tier: {ks['is_free_tier']}")
    if bad:
        raise SystemExit(1)


if __name__ == "__main__":
    main()