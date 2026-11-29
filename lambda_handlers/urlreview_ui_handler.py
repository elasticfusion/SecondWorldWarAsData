"""Lambda handler for the URL (fetch-find) Review UI.

Human review of TEXTUAL fetch-provenance finds surfaced at the end of Phase 3 — EVEN AFTER Grok's
relevance confirmation. A reviewer AFFIRMS a URL (→ its kept page is submitted to Phase 0
by the affirmed batch, like an uploaded book) or REJECTS it (→ marked "won't do" = review_status
REJECTED, never ingested). Mirrors dedup_ui_handler / mdreview_ui_handler: an API-Gateway proxy
Lambda behind the shared DedupApi + Basic-auth authorizer.

Routes (all behind Basic auth):
  GET  /urlreview                   — HTML review page
  GET  /urlreview/api/pending       — JSON list of pending TEXTUAL finds (review_status=pending)
  POST /urlreview/api/action        — {fetch_event_id, decision: "affirm"|"reject"}

Fail-safe: every handler path returns a JSON/HTML response, never an unhandled 500. Untrusted
fields (URL/title/summary from scraped web content) are HTML-escaped before rendering (stored-XSS).
"""

from __future__ import annotations

import html
import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))


def _json(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "X-Content-Type-Options": "nosniff",
        },
        "body": json.dumps(body),
    }


# the page's own inline script/style only; data only from this origin; images over https only (a
# map find's image, D17). The image host still sees the reviewer's IP when it is shown (accepted,
# see PHASE3_DECISIONS D17); no Referer is sent.
_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src https:; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)
_PAGE_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Content-Security-Policy": _CSP,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def _html(status: int, body: str) -> dict:
    return {"statusCode": status, "headers": dict(_PAGE_HEADERS), "body": body}


def handler(event, _context):
    """API-Gateway proxy entrypoint. Fail-safe routing."""
    try:
        method = event.get("httpMethod", "GET")
        path = event.get("path", "/urlreview")
        route = f"{method} {path.rstrip('/') or '/urlreview'}"
        if route == "GET /urlreview":
            return _serve_ui()
        if route == "GET /urlreview/api/pending":
            return _get_pending()
        if route == "GET /urlreview/api/affirmed":
            return _get_affirmed()
        if route == "POST /urlreview/api/action":
            return _handle_action(event)
        if route == "POST /urlreview/api/submit":
            return _handle_submit()
        return _json(404, {"error": "not found", "route": route})
    except Exception as e:  # noqa: BLE001 - a review UI must never 500 unhandled
        logger.exception("urlreview handler error")
        return _json(500, {"error": str(e)[:200]})


def _get_pending() -> dict:
    """JSON list of pending TEXTUAL finds (safe subset of fields)."""
    from src.enrichment.fetch_review import list_pending

    finds = list_pending()
    items = [
        {
            "fetch_event_id": f.get("fetch_event_id", ""),
            "provider": f.get("provider", ""),
            "url": f.get("endpoint", ""),
            "summary": f.get("result_summary", ""),
            "queried_at": f.get("queried_at", ""),
            **_map_view(f),
            **_document_view(f),
        }
        for f in finds
        if f.get("fetch_event_id")
    ]
    return _json(200, {"count": len(items), "pending": items})


def _map_view(find: dict) -> dict:
    """What a reviewer needs to judge a map find (D17): the image Grok approved (https only), the
    place, the date and what Grok says it shows. Text only: the page renders it via textContent.
    """
    from src.extraction.map_finds import PROVIDER

    if find.get("provider") != PROVIDER:
        return {}
    p = find.get("request_params") or {}
    draft = p.get("map_draft") if isinstance(p.get("map_draft"), dict) else {}
    return {
        "map": {
            "image_url": _https(p.get("image_url")),
            "place": _cut(draft, "place_name", 120),
            "date": _cut(draft, "date", 40),
            "title": _cut(draft, "map_title", 200),
            "shows": _shows(draft),
            "finder": _cut(p, "finder", 30),
        }
    }


def _document_view(find: dict) -> dict:
    """The document the found page leads to (D37-1): its link (a clean http(s) URL only), format,
    size and how it was found, for the reviewer. Text only (rendered via textContent).
    """
    from src.utils.url_hygiene import clean_url

    doc = (find.get("request_params") or {}).get("document")
    if not isinstance(doc, dict):
        return {}
    url = clean_url(str(doc.get("url") or ""))
    if not url:
        return {}
    from urllib.parse import urlsplit

    size, pages = doc.get("bytes"), doc.get("pages")
    resolved = clean_url(str(doc.get("resolved_url") or "")) or url
    return {
        "document": {
            "url": url,
            "host": (urlsplit(resolved).hostname or "")[
                :100
            ],  # where the file really is
            "same_site": doc.get("same_site") is True,
            "format": _cut(doc, "format", 10),
            "bytes": size if _count(size, 10**11) else None,
            "pages": pages if _count(pages, 10**6) else None,
            "found_by": _cut(doc, "found_by", 30),
        }
    }


def _count(value: Any, limit: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < limit


def _cut(d: Any, key: str, n: int) -> str:
    return str((d if isinstance(d, dict) else {}).get(key) or "")[:n]


def _https(url: object) -> str:
    """``url`` as ``clean_url`` gives it when https (the page shows it as an image), else ""."""
    from src.utils.url_hygiene import clean_url

    image = clean_url(str(url or ""))
    return image if image and image.startswith("https://") else ""


def _shows(draft: Any) -> str:
    """What Grok says the map shows (its units and places), for the reviewer."""
    shows = draft.get("depicted") if isinstance(draft.get("depicted"), dict) else {}
    seen = [str(x) for k in ("units", "places") for x in (shows.get(k) or [])[:6]]
    return ", ".join(seen)[:300]


def _get_affirmed() -> dict:
    """Count of AFFIRMED-not-yet-submitted finds that become documents (the 'Submit N to Phase 1'
    batch bar), and of approved maps (D17: Phase 3 turns them into map records, never submitted).
    """
    from src.enrichment.fetch_review import list_affirmed
    from src.utils import fetch_provenance as fp

    affirmed = list_affirmed()
    maps = sum(1 for f in affirmed if f.get("provider") in fp.RECORD_FINDS)
    return _json(200, {"count": len(affirmed) - maps, "maps": maps})


def _handle_submit() -> dict:
    """Submit ALL affirmed finds to Phase 1 as ONE batch (single infra spin-up)."""
    from src.enrichment.fetch_review import submit_affirmed_batch

    result = submit_affirmed_batch()
    logger.info(
        "OBSERV urlreview.submit submitted=%d skipped=%d",
        result.get("submitted", 0),
        result.get("skipped", 0),
    )
    return _json(200, result)


def _handle_action(event) -> dict:
    """Affirm (→ stage for Phase-0/1 ingestion) or reject (→ won't-do) one find."""
    from src.enrichment.fetch_review import list_pending

    parsed = _parse_action(event)
    if isinstance(parsed, dict):  # an error response
        return parsed
    fid, decision = parsed

    find = next((f for f in list_pending() if f.get("fetch_event_id") == fid), None)
    if find is None:
        return _json(404, {"error": f"no pending find {fid}"})
    resp = _apply_decision(find, fid, decision)
    logger.info(
        "OBSERV urlreview.action decision=%s fetch_event_id=%s status=%d",
        decision,
        fid,
        resp.get("statusCode", 0),
    )
    return resp


def _parse_action(event):
    """Validate the action body. Returns (fetch_event_id, decision) or an error dict response."""
    try:
        body = json.loads(event.get("body") or "{}")
    except Exception:  # noqa: BLE001
        return _json(400, {"error": "invalid JSON body"})
    fid = str(body.get("fetch_event_id", "")).strip()
    decision = str(body.get("decision", "")).strip().lower()
    if not fid or decision not in ("affirm", "reject", "exclude"):
        return _json(
            400,
            {"error": "require fetch_event_id + decision in {affirm,reject,exclude}"},
        )
    return fid, decision


def _apply_decision(find: dict, fid: str, decision: str) -> dict:
    """Execute a reviewer decision: reject → won't-do, exclude → site/url denylist (Grok scope),
    or affirm → stage for ingestion."""
    from src.enrichment.fetch_review import affirm_fetch_find, reject_fetch_find

    if decision == "reject":
        ok = reject_fetch_find(find)
        return _json(
            200 if ok else 500,
            {"fetch_event_id": fid, "decision": "rejected", "ok": ok},
        )

    if decision == "exclude":
        return _do_exclude(find, fid)

    # affirm -> recorded; the affirmed batch submits the page kept when the find was judged
    # (nothing on the queue item chooses what is ingested)
    source_id = affirm_fetch_find(find)
    return _json(
        200 if source_id is not None else 500,
        {
            "fetch_event_id": fid,
            "decision": "affirmed",
            "ok": source_id is not None,
            "staged_source_id": source_id,
        },
    )


def _grok_client():
    """Best-effort GrokClient for the exclude-scope decision. None on any error (→ fail-closed to
    URL-only scope in exclude_fetch_find)."""
    try:
        from src.grok_client import GrokClient
        from src.utils.backends import create_cache_backend
        from src.utils.config import load_config
        from pathlib import Path

        config = load_config()
        cache = create_cache_backend(config, Path("cache/api"))
        api_key = (config.get("secrets", {}) or {}).get(
            "grok_api_key"
        ) or os.environ.get("GROK_API_KEY", "")
        return GrokClient(cache, api_key=api_key)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "OBSERV urlreview.grok_unavailable err=%s status=warn - the exclude decision falls "
            "back to the URL-only scope; check CACHE_TABLE and the Grok secret on this Lambda",
            type(e).__name__,
        )
        return None


def _do_exclude(find: dict, fid: str) -> dict:
    """Exclude action: Grok decides SITE vs URL scope; persist at that scope."""
    from src.enrichment.fetch_review import exclude_fetch_find

    result = exclude_fetch_find(find, _grok_client())
    return _json(
        200 if result.get("ok") else 500,
        {
            "fetch_event_id": fid,
            "decision": "excluded",
            "scope": result.get("scope"),
            "host": result.get("host"),
            "ok": bool(result.get("ok")),
        },
    )


def _serve_ui() -> dict:
    """Render the review page. Untrusted fields are escaped client-side via textContent in the JS
    (no innerHTML of find data), and server-side any embedded strings are html.escaped.
    """
    title = (
        html.escape(os.getenv("ENV_NAME", "dev"))
        + " — URL Review (Phase 3 fetch finds)"
    )
    page = f"""<!doctype html><html><head><meta charset="utf-8">
<title>{title}</title>
<style>
 body{{font-family:system-ui,sans-serif;margin:2rem;max-width:60rem}}
 h1{{font-size:1.3rem}} .find{{border:1px solid #ccc;border-radius:8px;padding:1rem;margin:.75rem 0}}
 .prov{{color:#555;font-size:.85rem}} .u{{word-break:break-all}} button{{margin-right:.5rem;padding:.4rem .8rem}}
 .affirm{{background:#2a7;color:#fff;border:0;border-radius:4px}} .reject{{background:#a33;color:#fff;border:0;border-radius:4px}}
 .exclude{{background:#555;color:#fff;border:0;border-radius:4px}}
 .empty{{color:#777}} .msg{{margin:.5rem 0;color:#06a}}
 .bar{{position:sticky;top:0;background:#eef;padding:.6rem .8rem;border-radius:6px;margin:.5rem 0;display:flex;align-items:center;gap:1rem}}
 .submit{{background:#15c;color:#fff;border:0;border-radius:4px;padding:.45rem 1rem}} .submit:disabled{{background:#aab;cursor:not-allowed}}
</style></head><body>
<h1>{title}</h1>
<p>Approve URLs individually — "Approve" just marks a find approved (it does NOT start the pipeline).
When you've approved a set, click "Submit batch to Phase 1" ONCE: all approved URLs are handed to
Phase 1 together in a single run, so the pipeline spins up once for the whole batch, not per URL.
Reject marks a find "won't do"; "Exclude" asks Grok whether to skip just this URL or the whole site.</p>
<div class="bar">
  <span>Approved &amp; ready: <b id="acount">0</b></span>
  <button id="submit" class="submit" disabled>Submit batch to Phase 1</button>
</div>
<div id="msg" class="msg"></div>
<div id="list"><p class="empty">loading…</p></div>
<script>
const base = location.pathname.replace(/\\/$/, "");
async function load() {{
  await loadAffirmedCount();
  const r = await fetch(base + "/api/pending");
  const d = await r.json();
  const list = document.getElementById("list");
  list.innerHTML = "";
  if (!d.pending || !d.pending.length) {{ list.innerHTML = '<p class="empty">No URLs pending review.</p>'; return; }}
  for (const f of d.pending) {{
    const div = document.createElement("div"); div.className = "find";
    const u = document.createElement("div"); u.className = "u"; u.textContent = f.url || "(no url)";
    const p = document.createElement("div"); p.className = "prov";
    p.textContent = "provider=" + (f.provider||"") + "  •  " + (f.summary||"") + "  •  " + (f.queried_at||"");
    const a = document.createElement("button"); a.className="affirm"; a.textContent="Approve";
    const x = document.createElement("button"); x.className="reject"; x.textContent="Reject (won't do)";
    const e = document.createElement("button"); e.className="exclude"; e.textContent="Exclude (ask Grok: site?)";
    const m = f.map ? document.createElement("div") : null;
    if (m) {{
      m.className = "map";
      if ((f.map.image_url || "").startsWith("https://")) {{
        const img = document.createElement("img");
        img.referrerPolicy = "no-referrer"; img.loading = "lazy"; img.alt = "map image";
        img.style.maxWidth = "480px"; img.src = f.map.image_url;
        m.append(img);
      }}
      const t = document.createElement("div");
      t.textContent = "Map of " + (f.map.place||"?") + "  •  " + (f.map.date||"no date") +
        "  •  " + (f.map.title||"") + "  •  shows: " + (f.map.shows||"-") + "  •  found by " + (f.map.finder||"");
      m.append(t);
    }}
    const dv = f.document ? document.createElement("div") : null;
    if (dv) {{
      dv.className = "prov";
      const kb = f.document.bytes ? " " + Math.round(f.document.bytes / 1024) + " KB" : "";
      const pg = f.document.pages ? " " + f.document.pages + " pages" : "";
      dv.append("Document (as the server describes it; not opened): " +
        (f.document.format || "?").toUpperCase() + kb + pg + " on " + (f.document.host || "?") +
        (f.document.same_site ? "" : " - ANOTHER SITE than the page") +
        " (found by " + (f.document.found_by || "?") + ") ");
      const du = f.document.url || "";
      if (du.startsWith("https://") || du.startsWith("http://")) {{
        const l = document.createElement("a");
        l.href = f.document.url; l.textContent = f.document.url;
        l.rel = "noopener noreferrer"; l.target = "_blank"; l.referrerPolicy = "no-referrer";
        dv.append(l);
      }}
    }}
    a.onclick = () => act(f.fetch_event_id, "affirm");
    x.onclick = () => act(f.fetch_event_id, "reject");
    e.onclick = () => act(f.fetch_event_id, "exclude");
    div.append(u, p); if (dv) div.append(dv); if (m) div.append(m); div.append(a, x, e); list.append(div);
  }}
}}
async function loadAffirmedCount() {{
  try {{
    const r = await fetch(base + "/api/affirmed");
    const d = await r.json();
    const n = d.count || 0;
    document.getElementById("acount").textContent = n +
      (d.maps ? " (+ " + d.maps + " approved map(s): Phase 3 imports them, not submitted)" : "");
    document.getElementById("submit").disabled = (n === 0);
  }} catch (err) {{ /* leave bar as-is on error */ }}
}}
document.getElementById("submit").onclick = submit;
async function submit() {{
  const btn = document.getElementById("submit"); btn.disabled = true;
  document.getElementById("msg").textContent = "submitting batch to Phase 1…";
  try {{
    const r = await fetch(base + "/api/submit", {{method:"POST"}});
    const d = await r.json();
    document.getElementById("msg").textContent =
      "submitted " + (d.submitted||0) + " to Phase 1"
      + (d.deduped ? (" (" + d.deduped + " duplicate" + (d.deduped>1?"s":"") + " skipped)") : "")
      + (d.skipped ? (" (" + d.skipped + " failed)") : "");
  }} catch (err) {{ document.getElementById("msg").textContent = "submit failed: " + err; }}
  load();
}}
async function act(id, decision) {{
  document.getElementById("msg").textContent = "…";
  const r = await fetch(base + "/api/action", {{method:"POST",headers:{{"Content-Type":"application/json"}},
    body: JSON.stringify({{fetch_event_id:id, decision}})}});
  const d = await r.json();
  let note = "";
  if (d.staged_source_id) note = " — staged " + d.staged_source_id;
  else if (d.scope) note = " — scope=" + d.scope + (d.host ? " (" + d.host + ")" : "");
  document.getElementById("msg").textContent = d.ok ? (decision + " ok" + note) : ("failed: " + (d.error||""));
  load();
}}
load();
</script></body></html>"""
    return _html(200, page)
