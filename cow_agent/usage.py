"""Extract optional usage from one agent's local JSON report or JSONL stream."""

import json
import os
import re
import stat
from pathlib import Path


MAX_BYTES = 4 * 1024 * 1024


def _read(path):
    # The agent can replace either its workspace or the report before collection.
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY
        descriptor = os.open(path.name, flags, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(MAX_BYTES + 1)
            if len(data) <= MAX_BYTES:
                return data.decode("utf-8")
    finally:
        os.close(descriptor)


def _object(value):
    return value if isinstance(value, dict) else {}


def _tokens(value):
    if type(value) is int and 0 <= value < 2**63:
        return value


def _cost(value):
    if type(value) in (int, float) and 0 <= value < 2**63:
        return value


def _sum_counts(pairs):
    totals = [None, None]
    for pair in pairs:
        for index, count in enumerate(pair):
            if _tokens(count) is not None:
                totals[index] = (totals[index] or 0) + count
    return totals


def _counts(usage):
    return (usage.get("input_tokens", usage.get("prompt_tokens")),
            usage.get("output_tokens", usage.get("completion_tokens")))


def _report(provider, counts, cost=None):
    inputs, outputs = map(_tokens, counts)
    cost = _cost(cost)
    if inputs is None and outputs is None and cost is None:
        return {}
    if not isinstance(provider, str) or not re.fullmatch(r"[\w. /+-]{1,64}", provider):
        provider = None
    return dict(provider=provider, input_tokens=inputs, output_tokens=outputs, cost_usd=cost)


def _single(event):
    stats = _object(event.get("stats"))
    models = _object(stats.get("models"))
    cost = event.get("cost_usd", event.get("total_cost_usd"))
    if "input_tokens" in stats or "output_tokens" in stats:
        return _report("gemini", _counts(stats), cost)
    if models:
        tokens = (_object(_object(model).get("tokens")) for model in models.values())
        counts = _sum_counts((t.get("prompt", t.get("input")), t.get("candidates", t.get("output")))
                             for t in tokens)
        return _report("gemini", counts, cost)
    metadata = _object(event.get("usageMetadata"))
    if metadata:
        return _report("gemini", (metadata.get("promptTokenCount"),
                                  metadata.get("candidatesTokenCount")), cost)
    usage = _object(event.get("usage")) or event
    provider = event.get("provider")
    if not provider and ("total_cost_usd" in event or event.get("type") == "result"):
        provider = "claude"
    return _report(provider, _counts(usage), cost if cost is not None else usage.get("cost_usd"))


def _decode(data):
    # Limit decimal conversion on older Python versions as well.
    return _object(json.loads(data, parse_int=lambda s: int(s) if len(s) <= 19 else None))


def _parse(data):
    try:
        event = _decode(data)
    except json.JSONDecodeError:
        events = (_decode(line) for line in data.split("\n") if line.strip())
    else:
        if event.get("type") not in ("turn.completed", "event_msg", "token_count"):
            return _single(event)
        events = (event,)

    turns = []
    summary = {}
    for event in events:
        kind = event.get("type")
        if kind == "turn.completed":
            turns.append(_counts(_object(event.get("usage"))))
        elif kind in ("event_msg", "token_count"):
            payload = _object(event.get("payload")) if kind == "event_msg" else event
            if payload.get("type") == "token_count":
                total = _object(_object(payload.get("info")).get("total_token_usage"))
                summary = _report("codex", _counts(total)) or summary
        elif kind == "result":
            summary = _single(event) or summary
    # A cumulative report supersedes individual Codex turns.
    return summary or _report("codex", _sum_counts(turns))


def read_usage(path: Path) -> dict:
    """Return only validated usage fields, or {} when the optional report is unusable."""
    try:
        data = _read(path)
        return _parse(data) if data else {}
    except (OSError, ValueError, RecursionError, OverflowError):
        return {}
