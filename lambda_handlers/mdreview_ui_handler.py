"""Lambda handler for the OCR markdown-review web UI.

Shows a human reviewer the original scanned page image (display-only
90-degree-reorientable) beside an editable Markdown **snippet** for that page,
and saves the corrected snippet to S3. Used for OCR pages whose 2-D task-org
tables PP-StructureV3's layout model could not recover (see
docs/current/dataquality/CHANDRA_OCR_DESIGN.md "Recovery limits & the
human-review compromise"). The saved snippet overrides that page's raw OCR at
merge time and is consumed once the merge succeeds (see
``submit_ocr_job.merge_outputs`` / ``_load_reviewed_snippets``).

Data contract (per book ``{book}`` under the data bucket):
  - Candidates: ``ocr-output/{book}/recovery/pN.recovery.json`` with
    ``recovered_a_table == false`` (a flagged, un-recovered page).
  - Page image: ``ocr-output/{book}/recovery/pN.png`` (300-DPI render).
  - Saved correction: ``ocr-output/{book}/reviewed/pN.md`` (this handler writes).

Protected by the same API Gateway basic-auth authorizer as the dedup UI, and hardened the same
way (``lambda_handlers/_ui_common``): same-origin JSON POSTs only (CSRF), security headers + CSP,
generic errors, every client value that reaches an S3 key validated (book slug, page number).

Routes:
  GET  /mdreview                  — HTML review page
  GET  /mdreview/api/pages        — JSON list of flagged pages (book, page, status)
  GET  /mdreview/api/page         — one page: image (base64) + current snippet
  POST /mdreview/api/save         — write the corrected snippet to reviewed/pN.md
"""

import base64
import json
import logging
import os
from typing import Any, Dict, List, Optional, Tuple


from lambda_handlers import _ui_common as ui_common
from lambda_handlers._ui_common import UiError
from src.ingestion.book_slug import is_safe_slug
from src.utils.observe import observe, observe_error, observe_warn_counted
from src.utils.aws_clients import data_bucket, get_s3

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

_json = ui_common.json_response


def _s3():
    """Return an S3 client bound to the configured region."""
    return get_s3()


def _bucket() -> str:
    """Return the data bucket name from the environment."""
    return data_bucket()


def _list_flagged_pages(s3, bucket: str) -> List[Dict[str, Any]]:
    """Scan every book's recovery JSONs for pages that recovered no table.

    Returns ``[{book, page, has_review}]`` sorted by (book, page). ``has_review``
    is True when a ``reviewed/pN.md`` already exists (in-progress/done).
    """
    pages: List[Dict[str, Any]] = []
    paginator = s3.get_paginator("list_objects_v2")
    for obj_page in paginator.paginate(Bucket=bucket, Prefix="ocr-output/"):
        for obj in obj_page.get("Contents", []) or []:
            key = obj["Key"]
            if not key.endswith(".recovery.json"):
                continue
            book, page_num = _parse_recovery_key(key)
            if book is None or page_num is None:
                continue
            try:
                doc = json.loads(
                    s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
                )
            except (
                Exception
            ) as e:  # noqa: BLE001 - one bad file must not hide the others
                observe_warn_counted(
                    "mdreview_ui",
                    "recovery_unreadable",
                    key=("recovery_unreadable", type(e).__name__),
                    note="a recovery JSON could not be read, so its page is missing from the "
                    "list: check the file under ocr-output/<book>/recovery/ and S3 read access",
                    error_type=type(e).__name__,
                )
                continue
            if doc.get("recovered_a_table"):
                continue  # already recovered; not a review candidate
            review_key = f"ocr-output/{book}/reviewed/p{page_num}.md"
            pages.append(
                {
                    "book": book,
                    "page": page_num,
                    "has_review": _exists(s3, bucket, review_key),
                }
            )
    pages.sort(key=lambda p: (p["book"], p["page"]))
    return pages


def _parse_recovery_key(key: str) -> Tuple[Optional[str], Optional[int]]:
    """Parse ``ocr-output/{book}/recovery/pN.recovery.json`` → (book, N)."""
    parts = key.split("/")
    if len(parts) < 4 or parts[0] != "ocr-output" or parts[-2] != "recovery":
        return None, None
    book = parts[1]
    if not is_safe_slug(book):
        return None, None  # never listed, so never offered to the reviewer or sent back
    stem = parts[-1]
    num = stem[1:].split(".", 1)[0]
    if stem.startswith("p") and num.isdigit():
        return book, int(num)
    return None, None


def _exists(s3, bucket: str, key: str) -> bool:
    """Return True if an S3 object exists."""
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except Exception as e:  # noqa: BLE001
        if ui_common.is_not_found(e):
            return False
        raise


def _get_object_text(s3, bucket: str, key: str) -> Optional[str]:
    """Return an object's UTF-8 text, or None if absent (any other error propagates: a 500)."""
    try:
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
    except Exception as e:  # noqa: BLE001
        if ui_common.is_not_found(e):
            return None
        raise


def _page_snippet(s3, bucket: str, book: str, page_num: int) -> str:
    """Return the current editable snippet for a page.

    Prefers an existing ``reviewed/pN.md`` (in-progress edit); otherwise falls
    back to the Chandra-parsed ``flattened_hints`` from the recovery JSON,
    rendered as a starting-point markdown scaffold the reviewer completes.
    """
    reviewed = _get_object_text(
        s3, bucket, f"ocr-output/{book}/reviewed/p{page_num}.md"
    )
    if reviewed is not None:
        return reviewed
    recovery = _get_object_text(
        s3, bucket, f"ocr-output/{book}/recovery/p{page_num}.recovery.json"
    )
    if not recovery:
        return ""
    try:
        doc = json.loads(recovery)
    except json.JSONDecodeError:
        observe_warn_counted(
            "mdreview_ui",
            "recovery_not_json",
            key=("recovery_not_json",),
            note="a recovery JSON is not valid JSON, so the page opens without a scaffold: "
            "re-run the page's recovery or type the table by hand",
        )
        return ""
    return _scaffold_from_hints(doc.get("flattened_hints", []))


def _scaffold_from_hints(hints: List[dict]) -> str:
    """Render flattened_hints into a starting-point markdown scaffold."""
    lines: List[str] = [
        "<!-- Reviewer: rebuild the 2-D table below from the page image. "
        "The groups/units are Chandra's flattened reading (columns not "
        "recovered). -->",
        "",
    ]
    for span in hints:
        for snap in span.get("snapshots", []):
            label = snap.get("label") or "(unlabeled)"
            descriptor = snap.get("descriptor")
            header = f"### {label}" + (f" — {descriptor}" if descriptor else "")
            lines.append(header)
            for grp in snap.get("groups", []):
                units = ", ".join(grp.get("units", []))
                lines.append(f"- **{grp.get('group')}**: {units}")
            lines.append("")
    return "\n".join(lines)


_MAX_PAGE = 100000  # no book has more pages; bounds the key space a client can name
_MAX_MARKDOWN_BYTES = 512 * 1024  # a page's table snippet is a few KB


def _page_number(value: Any, *, query: bool = False) -> int:
    """``value`` as a page number (1.._MAX_PAGE), else a 400. A JSON int from the save body, or
    the digits-only string of the query (``query=True``)."""
    if (
        query
        and isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and len(value) <= 6
    ):
        value = int(value)
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= _MAX_PAGE
    ):
        raise UiError(400, "page must be a whole number of a page in the book")
    return value


def _book(value: Any) -> str:
    """The book slug a client names (``is_safe_slug``), else a 400 that is counted."""
    try:
        return ui_common.safe_book(value)
    except UiError:
        observe_warn_counted(
            "mdreview_ui",
            "unsafe_book",
            key=("unsafe_book",),
            note="a request named a book that is not a safe slug and was refused (400, no S3 "
            "access): a script or a hand-edited URL is calling this API; no action needed "
            "unless it repeats",
        )
        raise


def _save_snippet(event, s3, bucket: str) -> Dict[str, Any]:
    """Write a corrected snippet to ``reviewed/pN.md``."""
    payload = ui_common.parse_json_body(event)
    book = _book(payload.get("book"))
    page_num = _page_number(payload.get("page"))
    if not isinstance(payload.get("markdown"), str):
        raise UiError(400, "markdown must be a string")
    body = payload["markdown"].encode("utf-8")
    if len(body) > _MAX_MARKDOWN_BYTES:
        raise UiError(413, "markdown is too large")
    key = f"ocr-output/{book}/reviewed/p{page_num}.md"
    s3.put_object(Bucket=bucket, Key=key, Body=body)
    observe(
        "mdreview",
        "saved",
        status="ok",
        key=key,
        bytes=len(body),
    )
    return _json(200, {"saved": key})


def _get_page(event, s3, bucket: str) -> Dict[str, Any]:
    """Return one page's image (base64) + current editable snippet."""
    params = event.get("queryStringParameters") or {}
    safe = _book(params.get("book"))
    page_num = _page_number(params.get("page"), query=True)
    img = None
    try:
        raw = s3.get_object(
            Bucket=bucket, Key=f"ocr-output/{safe}/recovery/p{page_num}.png"
        )["Body"].read()
        img = base64.b64encode(raw).decode("ascii")
    except (
        Exception
    ) as e:  # noqa: BLE001 - the image is optional, but only when it is absent
        if not ui_common.is_not_found(e):
            raise
    return _json(
        200,
        {
            "book": safe,
            "page": page_num,
            "image_b64": img,
            "snippet": _page_snippet(s3, bucket, safe, page_num),
        },
    )


def _api_route(route: str, event, bucket: str) -> Dict[str, Any]:
    """The S3-backed routes (the S3 client is made only here)."""
    s3 = _s3()
    if route == "GET /mdreview/api/pages":
        return _json(200, {"pages": _list_flagged_pages(s3, bucket)})
    if route == "GET /mdreview/api/page":
        return _get_page(event, s3, bucket)
    if route == "POST /mdreview/api/save":
        return _save_snippet(event, s3, bucket)
    return _json(404, {"error": "not found"})


def handler(event, _context=None):
    """API Gateway proxy handler for the markdown-review UI. Every failure is a generic JSON
    response (the detail goes to the log and an observe_error, never to the client)."""
    try:
        method = event.get("httpMethod", "GET")
        path = (event.get("path") or "/mdreview").rstrip("/") or "/mdreview"
        if method == "POST":
            ui_common.check_post(event)  # CSRF: same-origin JSON only, before any work
        route = f"{method} {path}"
        if route == "GET /mdreview":
            return ui_common.html_response(200, _HTML_UI, allow_data_images=True)
        bucket = _bucket()
        if bucket:
            return _api_route(route, event, bucket)
        observe_error(
            "mdreview_ui",
            "no_bucket",
            note="S3_BUCKET is not set on the mdreview Lambda: fix its environment in "
            "cloudformation/compute.yaml and redeploy",
        )
        return _json(500, {"error": "not configured (see the Lambda log)"})
    except Exception as e:  # noqa: BLE001 - a review UI must never 500 unhandled
        if not isinstance(e, UiError):
            logger.exception("mdreview handler error")
        return ui_common.error_response("mdreview_ui", e, where="handler")


_HTML_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>OCR Markdown Review</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:system-ui,sans-serif;background:#f5f7fa;color:#1f2937}
.header{background:linear-gradient(135deg,#667eea,#764ba2);color:#fff;padding:16px;text-align:center}
.wrap{display:flex;height:calc(100vh - 56px)}
.sidebar{width:220px;background:#fff;border-right:1px solid #e5e7eb;overflow-y:auto}
.sidebar h3{padding:12px;font-size:13px;color:#6b7280;text-transform:uppercase}
.pageitem{padding:10px 12px;cursor:pointer;border-bottom:1px solid #f0f0f0;font-size:14px}
.pageitem:hover{background:#f0f4ff}
.pageitem.active{background:#667eea;color:#fff}
.pageitem .done{color:#10b981;font-weight:bold}
.pageitem.active .done{color:#d1fae5}
.panes{flex:1;display:flex;overflow:hidden}
.pane{flex:1;display:flex;flex-direction:column;overflow:hidden}
.pane.left{border-right:1px solid #e5e7eb;background:#fff}
.toolbar{padding:8px;background:#f9fafb;border-bottom:1px solid #e5e7eb;display:flex;gap:8px;align-items:center}
.imgbox{flex:1;overflow:auto;display:flex;align-items:center;justify-content:center;background:#374151}
.imgbox img{max-width:100%;max-height:100%;transition:transform .2s}
textarea{flex:1;width:100%;border:none;padding:16px;font-family:ui-monospace,Menlo,monospace;font-size:13px;resize:none;outline:none}
button{background:#667eea;color:#fff;border:none;padding:8px 14px;border-radius:6px;cursor:pointer;font-size:13px}
button:hover{background:#5568d3}
button.ghost{background:#e5e7eb;color:#374151}
.save{background:#10b981}
.save:hover{background:#059669}
.status{font-size:13px;color:#6b7280;margin-left:auto}
</style>
</head>
<body>
<div class="header"><h2>OCR Markdown Review</h2></div>
<div class="wrap">
  <div class="sidebar"><h3>Flagged pages</h3><div id="pagelist"></div></div>
  <div class="panes">
    <div class="pane left">
      <div class="toolbar">
        <button class="ghost" id="rotl">&#8630; Rotate</button>
        <button class="ghost" id="rotr">Rotate &#8631;</button>
        <span class="status" id="imgstatus"></span>
      </div>
      <div class="imgbox"><img id="pageimg" alt="page image"></div>
    </div>
    <div class="pane">
      <div class="toolbar">
        <button class="save" id="savebtn">Save</button>
        <span class="status" id="savestatus"></span>
      </div>
      <textarea id="md" placeholder="Select a flagged page..."></textarea>
    </div>
  </div>
</div>
<script>
let cur=null, rot=0;
const $=id=>document.getElementById(id);
async function api(path,opts){
  const r=await fetch(path,opts);
  let d=null; try{d=await r.json();}catch(e){}
  if(!r.ok){throw new Error((d&&d.error)||('HTTP '+r.status));}
  return d;
}
async function loadPages(){
  const el=$('pagelist'); el.textContent='';
  let d;
  try{d=await api('/mdreview/api/pages');}
  catch(e){el.textContent='Could not load pages: '+e.message; return;}
  (d.pages||[]).forEach(p=>{
    const div=document.createElement('div');
    div.className='pageitem';
    if(p.has_review){
      const ok=document.createElement('span'); ok.className='done'; ok.textContent='\u2713 ';
      div.appendChild(ok);
    }
    div.appendChild(document.createTextNode(p.book+' \u2014 p'+p.page));
    div.addEventListener('click',()=>selectPage(p.book,p.page,div));
    el.appendChild(div);
  });
}
async function selectPage(book,page,div){
  document.querySelectorAll('.pageitem').forEach(x=>x.classList.remove('active'));
  if(div) div.classList.add('active');
  cur=null; rot=0;
  let d;
  try{d=await api('/mdreview/api/page?book='+encodeURIComponent(book)+'&page='+encodeURIComponent(page));}
  catch(e){$('savestatus').textContent='Load failed: '+e.message; return;}
  cur={book,page};
  const img=$('pageimg');
  img.style.transform='rotate(0deg)';
  if(d.image_b64){img.src='data:image/png;base64,'+d.image_b64;} else {img.removeAttribute('src');}
  $('imgstatus').textContent=d.image_b64?'':'(no image)';
  $('md').value=d.snippet||'';
  $('savestatus').textContent='';
}
function rotate(deg){
  rot=(rot+deg)%360;
  $('pageimg').style.transform='rotate('+rot+'deg)';
}
async function save(){
  if(!cur){return;}
  const s=$('savestatus');
  try{
    await api('/mdreview/api/save',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({book:cur.book,page:cur.page,markdown:$('md').value})});
    s.textContent='Saved \u2713'; loadPages();
  }catch(e){s.textContent='Save failed: '+e.message;}
}
$('rotl').addEventListener('click',()=>rotate(-90));
$('rotr').addEventListener('click',()=>rotate(90));
$('savebtn').addEventListener('click',save);
loadPages();
</script>
</body>
</html>"""
