"""Answer an essay activity ("Atividade Dissertativa") with a file attachment, then publish it.

Flow mapped from the portal's own page (ContentPlayer): picking a file in its `input.inputFile` POSTs it to
apilr.ulife.com.br/Upload, then StudentCategoryOpenEnded/UploadFile attaches it to the answer (still a draft).
"PUBLICAR AGORA" + "CONFIRMAR PUBLICAÇÃO" POSTs StudentCategoryOpenEnded/Publish: only published answers count as
delivered, and a published answer can no longer be edited.

Both actions are writes: blocked unless `PortalClient(allow_writes=True)` and `confirm=True`; with `dry_run=True` they
return a preview and open nothing. While the browser runs, third-party trackers are always aborted and only POSTs to
*.ulife.com.br go out.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .errors import PortalError

READ_ONLY_POSTS = ("api.ulife.com.br/authentication/token", "/StudentCategory/StudentViewCategory")
TRACKERS = ("analytics", "google", "clarity", "helphero", "hotjar", "cdn-cgi")
PUBLISH_BUTTON = "PUBLICAR AGORA"
CONFIRM_BUTTON = "CONFIRMAR PUBLICAÇÃO"


def route_allowed(method: str, url: str) -> bool:
    """Network rule used while driving the activity page (writes already confirmed by the caller)."""
    if method in ("GET", "HEAD", "OPTIONS") or any(x in url for x in READ_ONLY_POSTS):
        return True
    if any(t in url for t in TRACKERS):
        return False
    return (urlsplit(url).hostname or "").endswith(".ulife.com.br")


def find_activity(client: Any, name_contains: str, discipline_contains: str = "") -> dict[str, Any]:
    """Exactly one pending evaluative activity whose name (and discipline) contains the given text."""
    hits = [a for a in client.services.evaluative_activities(tab=0)
            if name_contains.lower() in (a.get("LessonCategoryName") or "").lower()
            and discipline_contains.lower() in (a.get("DisciplineName") or "").lower()]
    if len(hits) != 1:
        raise PortalError(f"expected 1 pending activity matching {name_contains!r}, found {len(hits)}")
    return hits[0]


def _open_activity(pw: Any, client: Any, url: str, sent: list[dict[str, Any]]) -> tuple[Any, Any, Any]:
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context()
    ctx.add_cookies([{k: c[k] for k in ("name", "value", "domain", "path", "secure", "httpOnly", "expires", "sameSite")
                      if c.get(k) is not None} for c in client.http.session.cookies])
    page = ctx.new_page()

    def guard(route: Any) -> Any:
        r = route.request
        if not route_allowed(r.method, r.url):
            return route.abort()
        if r.method == "POST" and not any(x in r.url for x in READ_ONLY_POSTS):
            sent.append({"url": r.url.split("?")[0]})
        return route.continue_()

    def on_response(resp: Any) -> None:
        for item in sent:
            if item["url"] == resp.url.split("?")[0] and "status" not in item:
                item["status"] = resp.status
                break

    ctx.route("**/*", guard)
    page.on("response", on_response)
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(10000)
    return browser, ctx, page


def _page_text(page: Any) -> str:
    text = ""
    for f in page.frames:
        try:
            text += "\n" + f.inner_text("body")
        except Exception:  # noqa: BLE001 - frames without a body
            pass
    return " ".join(text.split())


def _check(sent: list[dict[str, Any]], endpoint: str) -> None:
    hit = [s for s in sent if s["url"].endswith(endpoint)]
    if not hit or "status" not in hit[-1] or hit[-1]["status"] >= 400:
        raise PortalError(f"portal did not confirm {endpoint}: {sent}")


def submit_activity_file(client: Any, activity: dict[str, Any], file: str | Path, *, confirm: bool = False,
                         screenshot: str | None = None) -> dict[str, Any]:
    """Attach `file` as the answer (any file type; the answer stays a draft until publish_activity)."""
    p = Path(file)
    if not p.is_file():
        raise FileNotFoundError(p)
    preview = {"activity": activity.get("LessonCategoryName"), "discipline": activity.get("DisciplineName"),
               "file": p.name, "bytes": p.stat().st_size}
    if not client._guard("submit_activity_file", confirm, preview):
        return client._preview("submit_activity_file", preview)
    from playwright.sync_api import sync_playwright

    sent: list[dict[str, Any]] = []
    with sync_playwright() as pw:
        browser, ctx, page = _open_activity(pw, client, activity["LessonCategoryURL"], sent)
        try:
            frames = [f for f in page.frames if f.locator("input.inputFile").count()]
            if not frames:
                raise PortalError("upload field not found (answer already published, or the page changed)")
            frames[0].set_input_files("input.inputFile", str(p))
            page.wait_for_timeout(25000)
            if screenshot:
                page.screenshot(path=screenshot, full_page=True)
            text = _page_text(page)
        finally:
            ctx.close()
            browser.close()
    _check(sent, "/Upload")
    _check(sent, "/StudentCategoryOpenEnded/UploadFile")
    return {"uploaded": True, "file": p.name, "requests": sent, "published": False, "page_text": text[:800]}


def publish_activity(client: Any, activity: dict[str, Any], *, confirm: bool = False,
                     screenshot: str | None = None) -> dict[str, Any]:
    """Publish the attached answer. Final: the portal does not allow editing a published answer."""
    preview = {"activity": activity.get("LessonCategoryName"), "discipline": activity.get("DisciplineName"),
               "action": f"{PUBLISH_BUTTON} -> {CONFIRM_BUTTON} (final, cannot be edited afterwards)"}
    if not client._guard("publish_activity", confirm, preview):
        return client._preview("publish_activity", preview)
    from playwright.sync_api import sync_playwright

    sent: list[dict[str, Any]] = []
    with sync_playwright() as pw:
        browser, ctx, page = _open_activity(pw, client, activity["LessonCategoryURL"], sent)
        try:
            buttons = [b for b in (f.get_by_text(PUBLISH_BUTTON, exact=True) for f in page.frames) if b.count()]
            if not buttons:
                raise PortalError("PUBLICAR AGORA not found (nothing attached, or already published)")
            buttons[0].first.click()
            page.wait_for_timeout(3000)
            confirms = [b for b in (f.get_by_text(CONFIRM_BUTTON, exact=True) for f in page.frames)
                        if b.count() and b.first.is_visible()]
            if not confirms:
                raise PortalError("confirmation dialog did not open")
            confirms[0].first.click()
            page.wait_for_timeout(10000)
            if screenshot:
                page.screenshot(path=screenshot, full_page=True)
            text = _page_text(page)
        finally:
            ctx.close()
            browser.close()
    _check(sent, "/StudentCategoryOpenEnded/Publish")
    return {"published": True, "requests": sent, "page_text": text[:800]}
