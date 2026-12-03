"""Offline tests for activity submission/publishing: write guards, previews and the network rule (no browser)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from portal_estudante.activities import find_activity, publish_activity, route_allowed, submit_activity_file
from portal_estudante.client import PortalClient
from portal_estudante.errors import PortalError, WriteBlockedError

ACTIVITY = {"LessonCategoryName": "Relatório Final", "DisciplineName": "Inteligência artificial",
            "LessonCategoryURL": "https://student.ulife.com.br/ContentPlayer/Index?cd=x"}


class FakeServices:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items

    def evaluative_activities(self, tab: int = 0) -> list[dict[str, Any]]:
        return self.items


def client(**kw: Any) -> PortalClient:
    c = PortalClient.__new__(PortalClient)
    c.allow_writes = kw.get("allow_writes", False)
    c.dry_run = kw.get("dry_run", False)
    return c


def test_submit_is_blocked_without_both_switches(tmp_path: Path) -> None:
    f = tmp_path / "trabalho.zip"
    f.write_bytes(b"PK")
    with pytest.raises(WriteBlockedError):
        submit_activity_file(client(), ACTIVITY, f, confirm=True)
    with pytest.raises(WriteBlockedError):
        submit_activity_file(client(allow_writes=True), ACTIVITY, f)


def test_dry_run_previews_without_opening_anything(tmp_path: Path) -> None:
    f = tmp_path / "trabalho.zip"
    f.write_bytes(b"PK123")
    out = submit_activity_file(client(dry_run=True), ACTIVITY, f, confirm=True)
    assert out["dry_run"] and out["would_send"]["file"] == "trabalho.zip" and out["would_send"]["bytes"] == 5
    pub = publish_activity(client(dry_run=True), ACTIVITY, confirm=True)
    assert pub["dry_run"] and "final" in pub["would_send"]["action"]


def test_publish_is_blocked_without_confirm() -> None:
    with pytest.raises(WriteBlockedError):
        publish_activity(client(allow_writes=True), ACTIVITY)


def test_missing_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        submit_activity_file(client(dry_run=True), ACTIVITY, tmp_path / "nope.zip")


def test_find_activity_needs_exactly_one_match() -> None:
    class FakeClient:
        services = FakeServices([ACTIVITY, {"LessonCategoryName": "Relatório Parcial", "DisciplineName": "Redes"}])

    c = FakeClient()
    assert find_activity(c, "relatório final") is ACTIVITY
    assert find_activity(c, "relatório", "intelig") is ACTIVITY
    with pytest.raises(PortalError):
        find_activity(c, "relatório")


@pytest.mark.parametrize(("method", "url", "allowed"), [
    ("GET", "https://anything.example/page", True),
    ("POST", "https://api.ulife.com.br/authentication/token", True),
    ("POST", "https://apilr.ulife.com.br/Upload", True),
    ("POST", "https://apistudent.ulife.com.br/StudentCategoryOpenEnded/Publish", True),
    ("POST", "https://student.ulife.com.br/analytics/ga/g/c", False),
    ("POST", "https://l.clarity.ms/collect", False),
    ("POST", "https://app.helphero.co/client/x/visitor", False),
    ("POST", "https://evil.example/Upload", False),
])
def test_network_rule(method: str, url: str, allowed: bool) -> None:
    assert route_allowed(method, url) is allowed
