"""Review rules applied on top of the generated read table (see generated_ops.py).

Parameters that could select, sort, filter or count over withheld data are removed; page sizes are capped at 50;
lists the API cannot page get a local limit/offset; truncated replies say how to get the rest.
"""
import json
import re
from typing import Any

MAX_PAGE = 50

# free query languages and counters: they can reach or infer pay, custom or personal fields
DROP_PARAMS = frozenset((
    "filter", "order_by", "orderby", "sort", "sort_by", "sort_order", "select", "expand", "include_counts", "type",
    "fields", "include", "query",
))
_SIZE = ("page_size", "limit")
_PAGING = frozenset(("page", "page_size", "limit", "offset"))
# single-record reads that end in a path parameter but return a list
_LISTS_BY_ID = frozenset(("bamboohr_get_states_by_country_id",))


# (method, path pattern, wire name) of size parameters that are sent with MAX_PAGE when the caller gives none
_DEFAULTS: list = []


def default_params(method, path):
    return {wire: MAX_PAGE for m, rx, wire in _DEFAULTS if m == method and rx.match(path)}


def _local(py, desc):
    return {"py": py, "wire": py, "loc": "local", "req": False, "type": "integer", "item": None, "enum": None,
            "csv": False, "desc": desc, "local": True}


_STALE = re.compile(
    r"OData|(?<![\w-])filter(s|ing|ed)?\b|orderBy|\bselect\b|includeCounts|sparse fieldset|pageSize|page_size"
    r"|per page|\blimit\b|\boffset\b|[Pp]agination (is|matches)|[Ss]upports (optional |pagination)|support for filtering|`sort`"
    r"|may not exceed|[Dd]efaults? (to|are) |\bdefaults?:|[Mm]aximum \d|\bmax \d|[Oo]ut-of-range|clamped|`page\[")
_PAGED = frozenset(("page", "page_size", "limit", "offset"))


def _clean_summary(op):
    """Drop sentences that quote upstream page sizes or name parameters this server removed."""
    text = op["summary"] or ""
    kept = [s for s in re.split(r"(?<=[.!?])\s+", text) if "client-side" in s or not _STALE.search(s)]
    out = " ".join(kept)
    if any(p["py"] in _PAGED for p in op["params"]):
        out += f" Returns at most {MAX_PAGE} items per call; a cut reply says how to get the rest."
    return out.strip()


def apply(ops):
    for op in ops:
        if op["cls"] in ("write", "high_risk"):
            continue
        for p in op["params"]:
            if p["type"] == "object" and p["py"] == "page":
                p["desc"] = (f"Cursor pagination object: limit (1-{MAX_PAGE}, default {MAX_PAGE}; larger values are refused), "
                             "after / before (opaque cursors from meta.page of the previous reply).")
                _DEFAULTS.append((op["method"], re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(op["path"])) + "$"), "page[limit]"))
        op["params"] = [p for p in op["params"] if p["py"].lower() not in DROP_PARAMS]
        for p in op["params"]:
            if p["py"] in _SIZE:
                text = re.sub(r"\s*(Defaults? to|Maximum is|Max(imum)?[ :]|Must be between)[^.]*\.?", "", p["desc"] or p["wire"], flags=re.I)
                p["desc"] = f"{text.strip().rstrip('.')}. Defaults to {MAX_PAGE}; maximum {MAX_PAGE}; larger values are refused."
                _DEFAULTS.append((op["method"], re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(op["path"])) + "$"), p["wire"]))
        have = {p["py"] for p in op["params"]}
        if have & _PAGING:
            op["summary"] = _clean_summary(op)
            continue
        if op["path"].endswith("}") and op["name"] not in _LISTS_BY_ID:
            op["summary"] = _clean_summary(op)
            continue
        op["params"] = op["params"] + [
            _local("limit", f"Rows to return from the list (1-{MAX_PAGE}, default {MAX_PAGE}); sliced locally"),
            _local("offset", "Rows of the list to skip; use the offset named in a truncated reply to get the next page"),
        ]
        op["summary"] = _clean_summary(op)


async def guard(op, kw, client):
    """Refuse oversized or invalid page sizes before any request is made."""
    from . import generated as g

    for name in _SIZE:
        v = kw.get(name)
        if v is None or not any(p["py"] == name for p in op["params"]):
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 1 <= v <= MAX_PAGE:
            return g.error_envelope("invalid_argument", f"{name} must be between 1 and {MAX_PAGE}; nothing was requested.")
    page = kw.get("page")
    if isinstance(page, dict) and any(p["py"] == "page" and p["type"] == "object" for p in op["params"]):
        v = page.get("limit")
        if v is not None:
            try:
                bad = isinstance(v, bool) or isinstance(v, float) and not v.is_integer() or not 1 <= int(v) <= MAX_PAGE
            except (TypeError, ValueError):
                bad = True
            if bad:
                return g.error_envelope("invalid_argument", f"page.limit must be between 1 and {MAX_PAGE}; nothing was requested.")
        for k in page:
            if str(k) not in ("limit", "after", "before"):
                return g.error_envelope("invalid_argument", "page accepts only limit, after and before; nothing was requested.")
    body = kw.get("body")
    if op["cls"] in ("read", "restricted_read") and op["method"] != "GET" and isinstance(body, dict):
        bad = [k for k in body if str(k).lower() in ("filter", "filters", "orderby", "sort", "sortby", "order_by")]
        if bad:
            return g.error_envelope("invalid_argument", f"{', '.join(bad)} is not available on this tool; nothing was requested.")
    off = kw.get("offset")
    if off is not None and any(p["py"] == "offset" and p.get("local") for p in op["params"]) and off < 0:
        return g.error_envelope("invalid_argument", "offset must be 0 or more; nothing was requested.")
    return None


def _marked(o: Any) -> bool:
    if isinstance(o, dict):
        return "_truncated" in o or any(_marked(v) for v in o.values())
    if isinstance(o, list):
        return any(_marked(v) for v in o)
    return False


def _next_hint(op, kw, size):
    have = {p["py"]: p for p in op["params"]}
    if "page" in have and have["page"]["type"] == "object":
        return ('Output was cut. Continue with page={"after": "<cursor>"} using the cursor in meta.page of the previous reply '
                f'(it is not shown if it was cut off), and a smaller page={{"limit": N}} (N up to {MAX_PAGE}) so that fewer '
                "items are omitted; items inside this page were omitted, so use a smaller limit or a narrower request to see them.")
    if "page" in have:
        try:
            page = int(kw.get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        return (f"Output was cut. Call again with page={page + 1} for the next page"
                + (" (and a smaller page_size if this page itself was cut)" if "page_size" in have else "")
                + "; items inside this page were omitted, so use a smaller page_size or a narrower request to see them.")
    if "offset" in have and not have["offset"].get("local"):
        off = int(kw.get("offset") or 0)
        return f"Output was cut. Call again with offset={off + size} (use a smaller limit if this page itself was cut)."
    return "Output was cut and this tool cannot page; narrow the request."


_NO_DESCRIPTION = frozenset(("bamboohr_get_job_summaries",))


def _strip_description(o: Any) -> Any:
    """Job summaries carry the free-form posting text; keep only the structured fields."""
    if isinstance(o, dict):
        return {k: _strip_description(v) for k, v in o.items() if "description" not in str(k).lower()}
    if isinstance(o, list):
        return [_strip_description(v) for v in o]
    return o


def _cut(text):
    """True when render() replaced the reply with a truncated envelope (parsed, not matched by prefix)."""
    try:
        out = json.loads(text)
    except ValueError:
        return False
    return isinstance(out, dict) and out.get("truncated") is True and "partial" in out


def _entries(data):
    """(container, key) of what a local limit/offset slices: the list itself, or the largest list / map of entries in a dict."""
    if isinstance(data, list):
        return data, None
    if not isinstance(data, dict):
        return None, None
    vals = list(data.values())
    if vals and all(isinstance(v, (dict, list)) for v in vals):
        return data, None  # a map keyed by id: the entries are the top-level pairs
    best = None
    for k, v in data.items():
        if isinstance(v, (list, dict)) and len(v) > 1 and (best is None or len(v) > len(data[best])):
            best = k
    return (data[best], best) if best is not None else (None, None)


def _take(cont, skip, n):
    if isinstance(cont, list):
        return cont[skip:skip + n]
    return dict(list(cont.items())[skip:skip + n])


def _put(data, key, part):
    if key is None:
        return part
    return {**data, key: part}


def shape(op, kw, data):
    """Local limit/offset for lists and maps of entries, and a how-to-continue note whenever the reply is cut."""
    from . import generated as g

    have = {p["py"]: p for p in op["params"]}
    local = have.get("limit", {}).get("local")
    note = None
    sliced = False
    cont, key = _entries(data) if local else (None, None)
    if cont is not None:
        sliced = True
        size = min(max(int(kw.get("limit") or MAX_PAGE), 1), MAX_PAGE)
        skip = max(int(kw.get("offset") or 0), 0)
        total = len(cont)
        n = max(min(size, total - skip), 0)
        while n > 1 and _cut(g.render(_put(data, key, _take(cont, skip, n)))):
            n = max(n // 2, 1)
        data = _put(data, key, _take(cont, skip, n))
        if skip + n < total:
            where = f' of "{key}"' if key else ""
            note = f"{total - skip - n} more entries{where} remain: call again with offset={skip + n}."
    if op["name"] in _NO_DESCRIPTION:
        data = _strip_description(data)
    text = g.render(data)
    try:
        out = json.loads(text)
    except ValueError:
        return text
    if note is None and (_cut(text) or _marked(out)):
        size = int(kw.get("limit") or kw.get("page_size") or MAX_PAGE) if not isinstance(kw.get("page_size"), dict) else MAX_PAGE
        note = _next_hint(op, kw, size)
    if note is None:
        return text if sliced else None
    if isinstance(out, dict):
        out["next"] = note
    else:
        out = {"items": out, "truncated": True, "next": note}
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
