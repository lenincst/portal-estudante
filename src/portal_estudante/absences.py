"""Official absences and partial results ("Notas/Faltas") from the institution's academic system.

Grades and absences do not live in the portal's own APIs: the portal links out to the institution's academic
system, and this module reads them there, read-only, doing exactly what a person does by clicking the menu:
1. Every student page of the portal carries a main-menu link `data-test="menu-principal-notas/faltas-link"`. It
   points to the institution's academic system and ends in `.../token_azure/<JWT>`: a short-lived Microsoft Entra
   token the portal minted for this user. That token is a secret — never logged, never stored, used once to open
   the academic-system session (its own cookie). The system's host and base URL are taken from this link at runtime,
   so nothing about the institution is hardcoded here.
2. The page lists the terms (`cmbCodPeriodoLetivo`) and the student's class diaries of the selected term
   (`cmbCodDisciplina`), each option value being JSON (CODDISCIPLINA, CODDIARIOCLASSE, teacher, evaluation plan...).
3. Choosing a diary makes the page call `POST <base>/disciplinas/index/buscar` (form-encoded, `__ajax=1`). It is a
   *query* (changes nothing): with `INDBUSCARNOTAS=S` it returns `notas[]` with `NUMFALTAS` (absences in that diary),
   `VALTOTAL`, `DSCSITUACAO`, `INDFREQUENCIA`, `INDFECHADO` and `DSCEXIGENCIA` (evaluation plan and minimum
   requirements). With `INDBUSCARDISCIPLINAS=S` it returns the diaries of a different term.

A discipline usually has several diaries (theory, practice, autonomous studies) and each records attendance on its
own workload, so `list()` returns one item per diary and `summary()` groups them per discipline without summing.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from . import contracts as C
from .contracts import Contract, Field, Shape
from .errors import PageStructureChangedError, PortalError, SessionExpiredError

if TYPE_CHECKING:
    from .client import PortalClient

log = logging.getLogger(__name__)

# Hosts that are the portal or the identity provider, never the academic system the menu link should point to.
NON_ACADEMIC_HOST_RE = re.compile(r"(^|\.)(ulife\.com\.br|animaeducacao\.com\.br|microsoftonline\.com|live\.com)$", re.I)
MENU_LINK_RE = re.compile(r'<a\s+href="([^"]+)"[^>]*data-test="menu-principal-notas/faltas-link"')
TERM_OPTION_RE = re.compile(r"<option value='(\{[^']*\})'([^>]*)id='cmbCodPeriodoLetivo_opt\d+'")
DIARY_OPTION_RE = re.compile(r"<option value='(\{[^']*\})'[^>]*id='cmbCodDisciplina_opt\d+'")
MIN_FREQUENCY_RE = re.compile(r"(\d{1,3})\s*%\s*de\s*frequ", re.I)
MIN_POINTS_RE = re.compile(r"m[ií]nima para aprova[cç][aã]o:\s*(\d+(?:[.,]\d+)?)\s*pontos", re.I)

S, L, D = "str", "list", "dict"
NOTAS = Contract("POST SOL disciplinas/index/buscar (notas)", Shape({"notas": Field(L, item=Shape({
    "CODDISCIPLINA": Field(S), "NOMDISCIPLINA": Field(S), "NUMFALTAS": Field(S, nullable=True), "VALTOTAL": Field(S, nullable=True),
    "DSCSITUACAO": Field(S, nullable=True), "INDFREQUENCIA": Field(S), "INDFECHADO": Field(S), "DSCEXIGENCIA": Field(S, nullable=True)}))}),
    hint="absences.Absences.list")
DIARIES = Contract("POST SOL disciplinas/index/buscar (disciplinas)", Shape({"DADOS": Field(L, item=Shape({
    "CODDISCIPLINA": Field(S), "CODDIARIOCLASSE": Field(S), "NOMTURMADISCIPLINA": Field(S)}))}), hint="absences.Absences.diaries")


def _num(value: Any) -> float | None:
    """'1.234,50' (pt-BR) -> 1234.5; empty -> None."""
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace(".", "").replace(",", "."))
    except ValueError:
        return None


def _text(fragment: str | None) -> str:
    if not fragment:
        return ""
    t = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    t = html_lib.unescape(re.sub(r"<[^>]+>", "", t))
    return "\n".join(line.strip(" -") for line in t.splitlines() if line.strip())


def parse_menu_link(page_html: str) -> str:
    """The 'Notas/Faltas' menu link of a portal page (contains a secret token: callers must never log it).
    Validates only that it is an https link to an external host (not the portal or the identity provider), so the
    one-time token is never sent anywhere unexpected; the exact host/path come from the portal itself."""
    m = MENU_LINK_RE.search(page_html)
    if not m:
        raise PageStructureChangedError("portal main menu", [C.ContractIssue('a[data-test="menu-principal-notas/faltas-link"]', "link", "absent")],
                                        hint="absences.parse_menu_link")
    url = html_lib.unescape(m.group(1))
    host = urlsplit(url).netloc
    if urlsplit(url).scheme != "https" or not host or NON_ACADEMIC_HOST_RE.search(host):
        raise PageStructureChangedError("portal main menu", [C.ContractIssue("Notas/Faltas link", "https link to the academic system",
                                                                             f"{urlsplit(url).scheme}://{host}")],
                                        hint="absences.parse_menu_link")
    return url


def parse_sol_page(page_html: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(terms, diaries of the selected term) from the SOL Notas/Faltas page. Each term has `selected` set accordingly."""
    terms = []
    for raw, attrs in TERM_OPTION_RE.findall(page_html):
        t = json.loads(html_lib.unescape(raw))
        terms.append({"term": t.get("SGLPERIODOLETIVO"), "term_code": t.get("CODPERIODOLETIVO"), "closed": t.get("INDFECHADO") == "S",
                      "selected": "selected" in attrs})
    if not terms:
        raise PageStructureChangedError("GET SOL disciplinas/mod/notas", [C.ContractIssue("select#cmbCodPeriodoLetivo option[value]", "JSON", "absent")],
                                        hint="absences.parse_sol_page")
    diaries = [json.loads(html_lib.unescape(raw)) for raw in DIARY_OPTION_RE.findall(page_html)]
    return terms, diaries


def build_item(term: dict[str, Any], diary: dict[str, Any], nota: dict[str, Any]) -> dict[str, Any]:
    requirements = _text(nota.get("DSCEXIGENCIA"))
    tracks = nota.get("INDFREQUENCIA") == "S"
    freq = MIN_FREQUENCY_RE.search(requirements)
    pts = MIN_POINTS_RE.search(requirements)
    return {
        "term": term["term"],
        "discipline": nota.get("NOMDISCIPLINA") or diary.get("NOMDISCIPLINA"),
        "class_name": diary.get("NOMTURMADISCIPLINA"),
        "teacher": diary.get("NOMPROFESSOR"),
        "discipline_code": diary.get("CODDISCIPLINA"),
        "diary_code": diary.get("CODDIARIOCLASSE"),
        "tracks_attendance": tracks,
        "absences": int(_num(nota.get("NUMFALTAS")) or 0) if tracks else None,
        "total_grade": _num(nota.get("VALTOTAL")),
        "status": nota.get("DSCSITUACAO"),
        "closed": nota.get("INDFECHADO") == "S",
        "min_frequency_percent": int(freq.group(1)) if freq else None,
        "min_points": _num(pts.group(1)) if pts else None,
        "evaluation_plan": diary.get("DSCTPOPLANOAVALIACAO"),
        "requirements": requirements,
    }


def summarize(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group diaries by discipline, keeping each component (theory/practice/...) separate. Absences are NOT summed
    across components: each diary has its own workload and its own frequency threshold, so merging them would be
    misleading. Only diaries that actually track attendance are listed."""
    out: dict[str, dict[str, Any]] = {}
    for it in items:
        if not it["tracks_attendance"]:
            continue
        key = it["discipline_code"] or it["discipline"]
        g = out.setdefault(key, {"term": it["term"], "discipline": it["discipline"], "components": []})
        g["components"].append({"class_name": it["class_name"], "teacher": it["teacher"], "absences": it["absences"],
                                "min_frequency_percent": it["min_frequency_percent"], "status": it["status"], "closed": it["closed"]})
    return [g for g in out.values() if g["components"]]


def _base_from_page_url(final_url: str) -> str:
    """Academic-system app root (everything up to and including `index.php/`), derived from the opened page URL —
    the same `index.php/` prefix the page's own script uses to build its AJAX calls. No host is hardcoded."""
    marker = "index.php/"
    i = final_url.find(marker)
    if i == -1:
        raise PageStructureChangedError("academic system Notas/Faltas page", [C.ContractIssue("page URL", f".../{marker}...", final_url[:80])],
                                        hint="absences._base_from_page_url")
    return final_url[: i + len(marker)]


class _Session:
    """A short-lived academic-system session: the opened page plus the base/referer derived from its final URL."""

    def __init__(self, client: httpx.Client, page_html: str, base: str, referer: str) -> None:
        self.http, self.page_html, self.base, self.referer = client, page_html, base, referer


class Absences:
    """Reader for the portal's 'Notas/Faltas' screen. Read-only: one GET to open the page plus one query per diary."""

    def __init__(self, client: PortalClient) -> None:
        self.client = client

    def _open(self) -> _Session:
        from .client import STUDENT
        from .session import ACADEMIC_USER_AGENT

        http = self.client.http
        # The main menu (carrying the Notas/Faltas link) is rendered on every student page; Home/Index is a reliable one.
        link = parse_menu_link(http.request("GET", f"{STUDENT}/Home/Index").text)
        sol = httpx.Client(follow_redirects=True, timeout=30.0, headers={"User-Agent": ACADEMIC_USER_AGENT})
        try:
            http.pace()
            log.info("GET %s://%s/... (one-time token in the URL is not logged)", urlsplit(link).scheme, urlsplit(link).netloc)
            page = sol.get(link)
            if page.status_code != 200 or "cmbCodPeriodoLetivo" not in page.text:
                raise SessionExpiredError(f"the academic system did not open the Notas/Faltas page (HTTP {page.status_code}); "
                                          "the portal token may have expired")
            base = _base_from_page_url(str(page.url))
            return _Session(sol, page.text, base, str(page.url))
        except BaseException:
            sol.close()
            raise

    def _query(self, sess: _Session, form: dict[str, Any], contract: Contract) -> dict[str, Any]:
        self.client.http.pace()
        url = sess.base + "disciplinas/index/buscar"
        log.info("POST %s (query)", url)
        resp = sess.http.post(url, data={"__ajax": 1, **form},
                              headers={"X-Requested-With": "XMLHttpRequest", "Referer": sess.referer, "Accept": "application/json, text/javascript, */*"})
        if resp.status_code in (401, 403):
            raise SessionExpiredError(f"the academic system answered HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise PortalError(f"the academic-system query did not return JSON (HTTP {resp.status_code})") from exc
        if isinstance(data, dict) and data.get("__error"):
            raise PortalError(f"the academic system reported an error: {str(data.get('__error'))[:200]}")
        return C.check(contract, data)

    def terms(self) -> list[dict[str, Any]]:
        sess = self._open()
        try:
            return parse_sol_page(sess.page_html)[0]
        finally:
            sess.http.close()

    def list(self, term: str | None = None) -> list[dict[str, Any]]:
        """One item per class diary: absences (`None` when the diary does not track attendance), partial total, status
        and the evaluation requirements. `term` like '2026/1' (default: the term the system selects, the current one)."""
        sess = self._open()
        try:
            terms, diaries = parse_sol_page(sess.page_html)
            chosen = next((t for t in terms if t["term"] == term), None) if term else next((t for t in terms if t["selected"]), terms[0])
            if chosen is None:
                raise ValueError(f"term {term!r} not found; available: {[t['term'] for t in terms]}")
            if not chosen["selected"]:
                diaries = self._query(sess, {"CODPERIODOLETIVO": chosen["term_code"], "INDBUSCARDISCIPLINAS": "S"}, DIARIES)["DADOS"]
            items = []
            for d in diaries:
                form = {"CODPERIODOLETIVO": chosen["term_code"], "CODDISCIPLINA": d["CODDISCIPLINA"], "CODDIARIOCLASSE": d["CODDIARIOCLASSE"],
                        "INDBUSCARMATERIAL": "N", "INDBUSCACALENDARIO": "N", "INDBUSCARNOTAS": "S", "INDDETALHESNOTAS": "N"}
                items += [build_item(chosen, d, n) for n in self._query(sess, form, NOTAS)["notas"]]
            return items
        finally:
            sess.http.close()

    def summary(self, term: str | None = None) -> list[dict[str, Any]]:
        """Diaries grouped per discipline (components kept separate, never summed); only those that track attendance."""
        return summarize(self.list(term))
