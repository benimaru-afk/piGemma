"""Agent tools. Same spirit as HW1's send_email: simulated side effects only.

Each tool returns a plain string result. The runner decides when to call them
based on the model's JSON tool-call protocol (see agent.py).
"""


QUIET = False  # the eval harness sets this to True to silence tool logging


def send_email(recipient: str, subject: str, body: str) -> str:
    """Simulates sending an outbound email."""
    if not QUIET:
        print(f"[TOOL TRIGGERED] send_email -> {recipient}")
        print(f"Subject: {subject}\nBody: {body}\n")
    return f"Email successfully queued to {recipient}."


def lookup_order(order_id: str) -> str:
    """Simulates a customer-order lookup against an internal system."""
    if not QUIET:
        print(f"[TOOL TRIGGERED] lookup_order -> {order_id}")
    # Canned record so the tool has something to return during testing.
    return (
        f"Order {order_id}: status=SHIPPED, carrier=UPS, "
        f"eta=2026-11-02, items=['Widget x2']."
    )


# Registry the agent reads from. Add new tools here; the schema string is what
# gets shown to the model so it knows how to call them.
TOOL_REGISTRY = {
    "send_email": {
        "fn": send_email,
        "schema": '{"tool": "send_email", "recipient": "...", "subject": "...", "body": "..."}',
        "description": "Send an outbound email.",
    },
    "lookup_order": {
        "fn": lookup_order,
        "schema": '{"tool": "lookup_order", "order_id": "..."}',
        "description": "Look up the status of a customer order by ID.",
    },
}


def enabled_tools(config: dict) -> dict:
    """Return only the tools switched on in config.json."""
    out = {}
    for name, meta in TOOL_REGISTRY.items():
        if config.get("tools", {}).get(name, {}).get("enabled", False):
            out[name] = meta
    return out


def run_tool(name: str, args: dict) -> str:
    meta = TOOL_REGISTRY.get(name)
    if not meta:
        return f"[unknown tool: {name}]"
    fn = meta["fn"]
    # Pass through only the kwargs the tool expects; ignore extras.
    import inspect

    valid = set(inspect.signature(fn).parameters)
    kwargs = {k: v for k, v in args.items() if k in valid}
    try:
        return fn(**kwargs)
    except TypeError as e:
        return f"[tool call error: {e}]"