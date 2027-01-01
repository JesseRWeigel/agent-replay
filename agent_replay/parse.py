"""Read a Claude Code transcript into a flat list of events.

A transcript is JSON Lines, one record per line, and the records are a linked list: each carries
a `parentUuid`. They are not guaranteed to be in order in the file, and a resumed session can
interleave records from more than one branch, so ordering by file position is wrong. Events are
sorted by timestamp with file position as the tie-break; parent IDs are retained as metadata.

Two decisions worth stating.

Thinking blocks are excluded unless explicitly asked for. They are the model's working notes
rather than its answer, someone sharing a run to report a bug is not necessarily choosing to
publish them, and the safe default for a tool whose output is meant to be posted publicly is the
quieter one.

A record this parser does not understand is kept as an `unknown` event rather than dropped.
Silently skipping is how an exporter produces a replay that looks complete and is not, and the
reader of a bug report has no way to tell that a third of the run is missing.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class Event:
    index: int
    kind: str                  # user | assistant | tool_use | tool_result | thinking | system | unknown
    role: str
    ts: str
    text: str = ""
    tool: str = ""
    tool_input: dict = field(default_factory=dict)
    tool_id: str = ""
    is_error: bool = False
    usage: dict = field(default_factory=dict)
    model: str = ""
    message_id: str = ""
    uuid: str = ""
    source_row: int = -1
    parent: str = ""
    sidechain: bool = False
    raw_type: str = ""
    hidden: bool = False


# Individual counters must be exactly representable in the browser's numeric format, and
# deeply nested data must remain serializable by all downstream replay stages.
MAX_SAFE_TOKEN_COUNT = (1 << 53) - 1
MAX_RECORD_DEPTH = 128

# Record types that carry no content a reader of a replay would want. They are counted and
# reported rather than silently dropped, so the totals still add up.
IGNORED_TYPES = {
    "last-prompt", "mode", "permission-mode", "file-history-snapshot", "file-history-delta",
    "queue-operation", "frame-link", "attachment", "ai-title",
}


def _blocks(content):
    """Return typed blocks; None marks a malformed block without retaining its data."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [b if isinstance(b, dict) and isinstance(b.get("type"), str) else None
                for b in content]
    # Absent content and empty lists can be legitimate accounting-only snapshots.
    return [] if content is None else [None]


_ISO_SECONDS_FRACTION = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})[.,]([0-9]+)"
)


def _chronological_key(record):
    source_row, rec = record
    raw = rec.get("timestamp")
    if raw:
        try:
            # Python 3.10's fromisoformat does not accept Z or arbitrary fraction widths.
            # Separate ISO fractional seconds so sorting also keeps sub-microsecond precision.
            normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            match = _ISO_SECONDS_FRACTION.match(normalized)
            fraction = match[2].rstrip("0") if match else ""
            if match:
                normalized = match[1] + normalized[match.end():]
            parsed = datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return (1, parsed.astimezone(timezone.utc), fraction, source_row)
        except (ValueError, OverflowError):
            pass
    # No reliable time: retain the event, ahead of timed rows, in file order.
    return (0, datetime.min.replace(tzinfo=timezone.utc), "", source_row)


def _valid_message_payload(rec):
    """Validate known fields before extraction; keep unsupported block types visible."""
    if any(not isinstance(rec.get(k, ""), (str, type(None)))
           for k in ("uuid", "parentUuid")):
        return False
    if not isinstance(rec.get("isSidechain"), (bool, type(None))):
        return False
    msg = rec.get("message") or {}
    if not isinstance(msg.get("model", ""), str):
        return False
    usage = msg.get("usage")
    if not isinstance(usage, (dict, type(None))):
        return False
    usage = usage or {}
    detail = usage.get("cache_creation")
    if not isinstance(detail, (dict, type(None))):
        return False
    detail = detail or {}
    for obj, names in ((usage, ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                "cache_creation_input_tokens")),
                       (detail, ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))):
        for name in names:
            value = obj.get(name)
            if value is not None and (type(value) is not int or not 0 <= value <= MAX_SAFE_TOKEN_COUNT):
                return False
    for block in _blocks(msg.get("content")):
        if block is None:
            continue
        kind = block.get("type")
        if kind in ("text", "thinking") and not isinstance(
                block.get(kind), (str, type(None))):
            return False
        if kind == "tool_use":
            if any(not isinstance(block.get(k, ""), str) for k in ("id", "name")):
                return False
            if not isinstance(block.get("input"), (dict, type(None))):
                return False
        if kind == "tool_result":
            if not isinstance(block.get("is_error"), (bool, type(None))):
                return False
            if not isinstance(block.get("tool_use_id", ""), str):
                return False
            content = block.get("content")
            if isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "text"
                and not isinstance(c.get("text", ""), str) for c in content):
                return False
    return True


def _unique_members(pairs):
    """Reject conflicting JSON object members, including nested message fields."""
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON object member")
        result[name] = value
    return result


def _reject_nonfinite_constant(value):
    # Python's decoder accepts these non-JSON tokens by default. They cannot
    # be faithfully represented as JSON in the exported replay.
    raise ValueError("Non-finite JSON constant")


def _finite_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("JSON number outside finite float range")
    return parsed


def _check_depth(value):
    # The decoder may accept more nesting than a later encoder, depending on
    # the interpreter and call stack. Reject just that row before extraction.
    stack = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > MAX_RECORD_DEPTH:
            raise ValueError("Excessive JSON nesting")
        if isinstance(current, dict):
            stack.extend((child, depth + 1) for child in current.values())
        elif isinstance(current, list):
            stack.extend((child, depth + 1) for child in current)


def parse_transcript(path, *, include_thinking: bool = False, include_sidechains: bool = True):
    """Return events and counts, skipping unparseable JSON or invalid record envelopes."""
    records = []
    stats = {"lines": 0, "unparsable": 0, "ignored": 0, "sidechain": 0,
             "unlinked_tool_results": 0}
    # Preserve universal newline handling while distinguishing invalid source bytes
    # from an actual U+FFFD replacement character in valid transcript text.
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        for source_row, line in enumerate(fh):
            line = line.strip()
            if not line:
                continue
            stats["lines"] += 1
            try:
                # surrogateescape preserves undecodable bytes as low surrogates.
                # Reject that row rather than silently presenting altered text as
                # evidence; a literal JSON surrogate escape is still parsed normally.
                line.encode("utf-8")
                rec = json.loads(line, object_pairs_hook=_unique_members,
                                 parse_constant=_reject_nonfinite_constant,
                                 parse_float=_finite_float)
                _check_depth(rec)
            except (UnicodeEncodeError, ValueError, RecursionError):
                # Counted, not hidden. A truncated final line is normal for a live session.
                stats["unparsable"] += 1
                continue
            # The line can be valid JSON without being a record. Reject incompatible
            # envelopes before sorting or message extraction, without losing the good rows.
            if (not isinstance(rec, dict)
                    or not isinstance(rec.get("timestamp", ""), (str, type(None)))
                    or not isinstance(rec.get("type", ""), str)
                    or not isinstance(rec.get("message"), (dict, type(None)))
                    or not _valid_message_payload(rec)):
                stats["unparsable"] += 1
                continue
            records.append((source_row, rec))
    # Sort by instant, not timestamp spelling. Keep file order for equal instants.
    records.sort(key=_chronological_key)

    events: list[Event] = []
    i = 0
    # Index validated calls before the sidechain filter. Hidden calls can still
    # establish that a result's explicit parent belongs to another branch, but
    # their tool names must never be assigned to a visible main-chain result.
    by_id = {}
    by_parent = {}
    for source_row, rec in records:
        rtype = rec.get("type", "")
        if rtype in IGNORED_TYPES:
            stats["ignored"] += 1
            continue
        side = bool(rec.get("isSidechain"))
        if rtype in ("user", "assistant"):
            for block in _blocks((rec.get("message") or {}).get("content")):
                if block is not None and block.get("type") == "tool_use" and block.get("id"):
                    call_id = block["id"]
                    name = block.get("name", "?")
                    uuid = rec.get("uuid")
                    by_id.setdefault((side, call_id), []).append(name)
                    if uuid:
                        by_parent.setdefault((uuid, call_id), []).append((side, name))
        if side:
            stats["sidechain"] += 1
            if not include_sidechains:
                continue
        ts = rec.get("timestamp") or ""
        uuid = rec.get("uuid") or ""
        parent = rec.get("parentUuid") or ""
        msg = rec.get("message") or {}
        usage = msg.get("usage") or {}
        model = msg.get("model", "")
        message_id = msg.get("id", "")
        if not isinstance(message_id, str):
            message_id = ""
        row_event_start = len(events)

        if rtype in ("user", "assistant"):
            for b in _blocks(msg.get("content")):
                if b is None:
                    events.append(Event(i, "unknown", rtype, ts,
                                        text="[unrendered malformed message block]",
                                        uuid=uuid, parent=parent, sidechain=side, raw_type=rtype))
                    i += 1
                    continue
                bt = b.get("type")
                if bt == "text":
                    # Ignore whitespace-only blocks, but keep significant indentation
                    # and boundary newlines in real message text.
                    txt = b.get("text") or ""
                    if not txt.strip():
                        continue
                    events.append(Event(i, rtype, rtype, ts, text=txt, usage=usage,
                                        model=model, uuid=uuid, parent=parent,
                                        sidechain=side, raw_type=rtype))
                elif bt == "thinking":
                    if not include_thinking:
                        continue
                    events.append(Event(i, "thinking", "assistant", ts,
                                        text=(b.get("thinking") or "").strip(), usage=usage,
                                        model=model, uuid=uuid, parent=parent,
                                        sidechain=side, raw_type=rtype))
                elif bt == "tool_use":
                    events.append(Event(i, "tool_use", "assistant", ts,
                                        tool=b.get("name", "?"),
                                        tool_input=b.get("input") or {},
                                        tool_id=b.get("id", ""), usage=usage, model=model,
                                        uuid=uuid, parent=parent, sidechain=side,
                                        raw_type=rtype))
                elif bt == "tool_result":
                    content = b.get("content")
                    if isinstance(content, list):
                        parts = []
                        for item in content:
                            kind = item.get("type") if isinstance(item, dict) else None
                            if kind == "text":
                                parts.append(item.get("text", ""))
                            elif kind in ("image", "document"):
                                # State that evidence was omitted; never copy binary data,
                                # URLs or other metadata from a non-text result into HTML.
                                parts.append(f"[omitted {kind} content]")
                            else:
                                parts.append("[omitted unsupported content]")
                        text = "\n".join(parts)
                    elif isinstance(content, dict) and content.get("type") in ("image", "document"):
                        # A singleton media block may arrive without the usual array
                        # wrapper. Apply the same omission policy before serialization.
                        text = f"[omitted {content['type']} content]"
                    else:
                        # Keep the complete serialized result for redaction; the renderer
                        # applies the caller's output limit and reports the omitted length.
                        text = content if isinstance(content, str) else json.dumps(content)
                    events.append(Event(i, "tool_result", "user", ts, text=text or "",
                                        tool_id=b.get("tool_use_id", ""),
                                        is_error=bool(b.get("is_error")), uuid=uuid,
                                        parent=parent, sidechain=side, raw_type=rtype))
                else:
                    events.append(Event(i, "unknown", rtype, ts,
                                        text=f"[unrendered block of type {bt!r}]",
                                        uuid=uuid, parent=parent, sidechain=side, raw_type=rtype))
                i += 1
        elif rtype == "system":
            events.append(Event(i, "system", "system", ts,
                                text=str(rec.get("content") or rec.get("subtype") or "system"),
                                uuid=uuid, parent=parent, sidechain=side, raw_type=rtype))
            i += 1
        else:
            events.append(Event(i, "unknown", "system", ts,
                                text=f"[record of type {rtype!r} is not rendered]",
                                uuid=uuid, parent=parent, sidechain=side, raw_type=rtype))
            i += 1

        row_events = events[row_event_start:]
        if usage and not any(event.usage for event in row_events):
            # A cumulative usage update may have empty content, hidden thinking only, or only
            # block types this parser cannot render. Keep its accounting without inventing a
            # visible transcript row or exposing hidden content.
            events.append(Event(i, "accounting", "assistant", ts, usage=usage, model=model,
                                uuid=uuid, parent=parent, sidechain=side, raw_type=rtype,
                                hidden=True))
            i += 1

        for event in events[row_event_start:]:
            event.message_id = message_id
            event.source_row = source_row

    # Attribute results only when the recorded parent and tool ID identify one
    # call, or the ID is otherwise unique within the same sidechain scope. A
    # reused ID without a matching parent is not evidence that the last call was
    # its source. Keep the result, including any error, without a guessed name.
    for e in events:
        if e.kind != "tool_result":
            continue
        direct = by_parent.get((e.parent, e.tool_id), [])
        if direct:
            if len(direct) == 1 and direct[0][0] == e.sidechain:
                e.tool = direct[0][1]
        else:
            candidates = by_id.get((e.sidechain, e.tool_id), [])
            if len(candidates) == 1:
                e.tool = candidates[0]
        if not e.tool:
            stats["unlinked_tool_results"] += 1

    stats["events"] = sum(not event.hidden for event in events)
    return events, stats
