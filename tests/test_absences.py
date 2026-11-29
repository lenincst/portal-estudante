"""Offline tests for the official absences reader (the portal's 'Notas/Faltas' screen). Synthetic data only;
no network, no real ids, names or codes."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from portal_estudante import config, contracts
from portal_estudante.absences import build_item, parse_menu_link, parse_sol_page, summarize
from portal_estudante.client import PortalClient
from portal_estudante.errors import PageStructureChangedError
from test_offline import make_http  # type: ignore[import-not-found]

LINK = "https://academico.example/app/aluno/index.php/disciplinas/dev/mod/notas/token_azure/FAKE.TOKEN.VALUE"
QUERY = "https://academico.example/app/aluno/index.php/disciplinas/index/buscar"
MENU_HTML = f'<ul><li><a href="{LINK}" target="_blank" data-test="menu-principal-notas/faltas-link" class="menu-link">Notas/Faltas</a></li></ul>'

SOL_HTML = """
<select id='cmbCodPeriodoLetivo' name="cmbCodPeriodoLetivo">
<option value=' '> Selecione </option>
<option value='{"SGLPERIODOLETIVO":"2026\\/2","CODPERIODOLETIVO":"700001","INDFECHADO":"N"}' selected id='cmbCodPeriodoLetivo_opt0'>2026/2</option>
<option value='{"SGLPERIODOLETIVO":"2026\\/1","CODPERIODOLETIVO":"700002","INDFECHADO":"S"}' id='cmbCodPeriodoLetivo_opt1'>2026/1</option>
</select>
<select id='cmbCodDisciplina' name="cmbCodDisciplina">
<option value=' ' selected> Escolha </option>
<option value='{"CODDISCIPLINA":"900001","CODDIARIOCLASSE":"800001","NOMTURMADISCIPLINA":"Componente Exemplo - Teorica","NOMPROFESSOR":"Prof A","DSCTPOPLANOAVALIACAO":"Avalia\\u00e7\\u00e3o e Frequ\\u00eancia"}' id='cmbCodDisciplina_opt0'>Componente Exemplo - Teorica</option>
<option value='{"CODDISCIPLINA":"900001","CODDIARIOCLASSE":"800002","NOMTURMADISCIPLINA":"Componente Exemplo - Pratica","NOMPROFESSOR":"Prof B","DSCTPOPLANOAVALIACAO":"Avalia\\u00e7\\u00e3o e Frequ\\u00eancia"}' id='cmbCodDisciplina_opt1'>Componente Exemplo - Pratica</option>
<option value='{"CODDISCIPLINA":"900002","CODDIARIOCLASSE":"800003","NOMTURMADISCIPLINA":"Extensao Exemplo","NOMPROFESSOR":"Prof C","DSCTPOPLANOAVALIACAO":"Avalia\\u00e7\\u00e3o de EAD"}' id='cmbCodDisciplina_opt2'>Extensao Exemplo</option>
</select>
"""

REQ_FREQ = "<div class='x'>- Plano de Avaliação: A1 30pts<BR>- Exigência mínima para aprovação: 70 pontos e 75% de frequência</div>"


def _notas(num_faltas: str, ind_freq: str = "S", total: str = "0,00", req: str = REQ_FREQ) -> dict:
    return {"notas": [{"CODDISCIPLINA": "900001", "NOMDISCIPLINA": "Componente Exemplo", "NUMFALTAS": num_faltas,
                       "VALTOTAL": total, "DSCSITUACAO": "A Divulgar", "INDFREQUENCIA": ind_freq, "INDFECHADO": "N",
                       "DSCEXIGENCIA": req}]}


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(contracts, "_baseline", None)
    import portal_estudante.session as session_mod
    monkeypatch.setattr(session_mod.time, "sleep", lambda s: None)


def test_parse_menu_link_ok() -> None:
    assert parse_menu_link(MENU_HTML) == LINK


def test_parse_menu_link_absent_is_structure_change() -> None:
    with pytest.raises(PageStructureChangedError):
        parse_menu_link("<ul><li>no link here</li></ul>")


def test_parse_menu_link_rejects_portal_and_idp_hosts() -> None:
    for host in ("student.ulife.com.br", "login.microsoftonline.com"):
        bad = f'<a href="https://{host}/x/token_azure/y" data-test="menu-principal-notas/faltas-link">x</a>'
        with pytest.raises(PageStructureChangedError):
            parse_menu_link(bad)


def test_parse_menu_link_rejects_non_https() -> None:
    bad = '<a href="http://academico.example/index.php/x" data-test="menu-principal-notas/faltas-link">x</a>'
    with pytest.raises(PageStructureChangedError):
        parse_menu_link(bad)


def test_parse_sol_page_terms_and_diaries() -> None:
    terms, diaries = parse_sol_page(SOL_HTML)
    assert [t["term"] for t in terms] == ["2026/2", "2026/1"]
    assert terms[0]["selected"] is True and terms[1]["selected"] is False
    assert terms[1]["closed"] is True
    assert [d["CODDIARIOCLASSE"] for d in diaries] == ["800001", "800002", "800003"]


def test_build_item_parses_absences_and_threshold() -> None:
    diary = {"NOMTURMADISCIPLINA": "Componente Exemplo - Teorica", "NOMPROFESSOR": "Prof A", "CODDISCIPLINA": "900001",
             "CODDIARIOCLASSE": "800001", "DSCTPOPLANOAVALIACAO": "Avaliação e Frequência"}
    item = build_item({"term": "2026/2"}, diary, _notas("9")["notas"][0])
    assert item["absences"] == 9 and item["tracks_attendance"] is True
    assert item["min_frequency_percent"] == 75 and item["min_points"] == 70.0


def test_build_item_without_frequency_control() -> None:
    item = build_item({"term": "2026/2"}, {"NOMTURMADISCIPLINA": "Extensao Exemplo"}, _notas("0", ind_freq="N", req="")["notas"][0])
    assert item["tracks_attendance"] is False and item["absences"] is None


def test_summarize_keeps_components_separate_and_skips_no_frequency() -> None:
    items = [
        build_item({"term": "2026/2"}, {"NOMTURMADISCIPLINA": "Comp - Teorica", "CODDISCIPLINA": "900001"}, _notas("33")["notas"][0]),
        build_item({"term": "2026/2"}, {"NOMTURMADISCIPLINA": "Comp - Pratica", "CODDISCIPLINA": "900001"}, _notas("9")["notas"][0]),
        build_item({"term": "2026/2"}, {"NOMTURMADISCIPLINA": "Ext", "CODDISCIPLINA": "900002"}, _notas("0", ind_freq="N", req="")["notas"][0]),
    ]
    groups = summarize(items)
    assert len(groups) == 1  # extension (no frequency control) is dropped
    comp = groups[0]["components"]
    assert [c["absences"] for c in comp] == [33, 9]  # kept separate, never summed to 42


@respx.mock
def test_list_end_to_end_queries_each_diary() -> None:
    respx.get("https://student.ulife.com.br/Home/Index").mock(return_value=httpx.Response(200, text=MENU_HTML))
    respx.get(LINK).mock(return_value=httpx.Response(200, text=SOL_HTML))
    faltas = iter(["33", "9", "0"])
    respx.post(QUERY).mock(
        side_effect=lambda req: httpx.Response(200, json=_notas(next(faltas), ind_freq="N" if b"900002" in req.content else "S")))
    items = PortalClient(http=make_http()).absences.list()
    assert [it["absences"] for it in items] == [33, 9, None]
    assert items[0]["min_frequency_percent"] == 75
