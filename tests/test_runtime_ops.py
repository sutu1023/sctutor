"""Tests for PPTX external hyperlinks, cached digest, batched PDF policy, upgrade reuse, and ops helpers."""
import json
import re
import sqlite3
from pathlib import Path
from zipfile import ZipFile

import pymupdf
import pytest
from conftest import FakeModels, make_pptx

from sctutor import rendering
from sctutor.cli import backup_database
from sctutor.config import UserError
from sctutor.course_files import Materials, validate_pptx
from sctutor.policy import Policy, PolicyInput
from sctutor.rendering import Renderer, check_safe, digest
from sctutor.reporting import export_rows, format_timestamp
from sctutor.retrieval import Retriever
from sctutor.tutor import Tutor

ROOT = Path(__file__).resolve().parents[1]


def _make_valid_pptx(path, texts=("alpha", "beta")):
    make_pptx(path, texts)
    with ZipFile(path, "a") as z:
        z.writestr(
            "[Content_Types].xml",
            '<Types><Override ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/></Types>',
        )
    return path


def test_pptx_allows_web_hyperlinks_and_blocks_unsafe_external_rels(tmp_path):
    ok = _make_valid_pptx(tmp_path / "with-link.pptx")
    with ZipFile(ok, "a") as z:
        z.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            '<Relationships>'
            '<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" TargetMode="External" Target="https://example.com/docs"/>'
            '<Relationship Id="r2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" TargetMode="External" Target="mailto:ta@example.edu"/>'
            '</Relationships>',
        )
    validate_pptx(ok)
    check_safe(ok)

    for idx, rel_xml in enumerate([
        '<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" TargetMode="External" Target="https://evil.example/img.png"/>',
        '<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" TargetMode="External" Target="file:///etc/passwd"/>',
        '<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" TargetMode="External" Target="javascript:alert(1)"/>',
        '<Relationship Id="r1" TargetMode="external" Target="https://example.com"/>',
    ]):
        bad = _make_valid_pptx(tmp_path / f"bad-{idx}.pptx")
        with ZipFile(bad, "a") as z:
            z.writestr("ppt/slides/_rels/slide1.xml.rels", f"<Relationships>{rel_xml}</Relationships>")
        with pytest.raises(UserError):
            validate_pptx(bad)
        with pytest.raises(UserError):
            check_safe(bad)


def test_digest_streams_and_caches_by_stat(tmp_path, monkeypatch):
    rendering._DIGEST_CACHE.clear()
    sample = tmp_path / "deck.pptx"
    sample.write_bytes(b"first version content")
    opens = 0
    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        nonlocal opens
        mode = args[0] if args else kwargs.get("mode", "r")
        if self == sample.resolve() and "r" in mode:
            opens += 1
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    h1 = digest(sample)
    h2 = digest(sample)
    assert h1 == h2 and opens == 1

    sample.write_bytes(b"second longer version content")
    h3 = digest(sample)
    assert h3 != h1 and opens == 2


def test_materials_pdf_checks_policy_in_single_batch(store, corpus, monkeypatch):
    folder, _ = corpus
    source = folder / "sample.pptx"
    renderer = Renderer(store.path.parent)

    def export(copy, pdf):
        with pymupdf.open() as doc:
            for text in ["GitHub Copilot", "Python", "Empty"]:
                doc.new_page().insert_text((72, 72), text)
            doc.save(pdf)

    rendered = renderer.render(source, export)
    for p in store.query("SELECT * FROM pages"):
        store.execute(
            "INSERT INTO page_assets VALUES (?,?,?,?)",
            (p["id"], str(rendered["directory"] / f"page-{p['page']}.png"), "", "test"),
        )
    pid = store.query("SELECT id FROM pages WHERE page=1")[0]["id"]
    sid = store.new_session()["id"]
    t = store.reserve_turn(sid, "ask", "q", None)
    store.execute("UPDATE turns SET level=3 WHERE id=?", (t["id"],))
    store.finish(t["id"], "ok", [{"id": pid, "file": "sample.pptx", "page": 1}], "completed", 1)

    calls = []
    orig_assess = Policy.assess

    def spy_assess(self, text="", concept_ids=(), page_ids=()):
        calls.append(tuple(page_ids))
        return orig_assess(self, text=text, concept_ids=concept_ids, page_ids=page_ids)

    monkeypatch.setattr(Policy, "assess", spy_assess)
    pdf_path = Materials(store, renderer).pdf(pid, "turn:" + t["id"])
    assert pdf_path.name == "slides.pdf"
    # Anchor checks turn/citation; pdf() itself performs a single batched assess for all 3 pages.
    assert calls[-1] and len(calls[-1]) == 3
    assert sum(1 for c in calls if len(c) == 3) == 1


async def test_upgrade_reuses_parent_slide_evidence_without_reembedding(store, corpus):
    model = FakeModels()
    tutor = Tutor(store, model, Retriever(store, model))
    sid = store.new_session()["id"]

    async def noop(event):
        pass

    t1 = store.reserve_turn(sid, "ask", "Copilot 是什么？", None, True)
    await tutor.run(t1, noop)
    done1 = store.turn(t1["id"])
    assert done1["status"] == "completed" and done1["level"] == 1 and done1["citations"]

    embeds_after_l1 = len(model.embed_calls)
    relevance_after_l1 = len([c for c in model.chats if c[0] == "relevance"])
    assert embeds_after_l1 == 1 and relevance_after_l1 == 1

    t2 = store.reserve_turn(sid, "upgrade", "", done1["id"])
    await tutor.run(t2, noop)
    done2 = store.turn(t2["id"])
    assert done2["status"] == "completed" and done2["level"] == 2
    assert len(model.embed_calls) == embeds_after_l1
    assert len([c for c in model.chats if c[0] == "relevance"]) == relevance_after_l1
    assert [c["id"] for c in done2["citations"]] == [c["id"] for c in done1["citations"]]
    assert len([c for c in model.chats if c[0] == "check"]) == 2

    # Policy changes after L1 still take effect on upgrade.
    Policy(store).save(PolicyInput(max_level=2))
    with pytest.raises(UserError):
        store.reserve_turn(sid, "upgrade", "", done2["id"])


async def test_upgrade_falls_back_to_retrieval_when_parent_pages_stale(store, corpus):
    model = FakeModels()
    tutor = Tutor(store, model, Retriever(store, model))
    sid = store.new_session()["id"]

    async def noop(event):
        pass

    t1 = store.reserve_turn(sid, "ask", "Copilot 是什么？", None, True)
    await tutor.run(t1, noop)
    done1 = store.turn(t1["id"])
    assert done1["status"] == "completed"

    # Simulate stale citation id from an older document version.
    stale_cits = [{"id": "deleted-page-id", "file": "old.pptx", "page": 1}]
    store.execute("UPDATE turns SET citations=? WHERE id=?", (json.dumps(stale_cits), done1["id"]))
    embeds_before = len(model.embed_calls)
    relevance_before = len([c for c in model.chats if c[0] == "relevance"])

    t2 = store.reserve_turn(sid, "upgrade", "", done1["id"])
    await tutor.run(t2, noop)
    done2 = store.turn(t2["id"])
    assert done2["status"] == "completed" and done2["level"] == 2
    assert len(model.embed_calls) == embeds_before + 1
    assert len([c for c in model.chats if c[0] == "relevance"]) == relevance_before + 1


async def test_upgrade_reuses_web_evidence_without_repeating_websearch(settings, store, corpus):
    settings.tavily_api_key = "configured"
    Policy(store).save(PolicyInput(web_search=True), settings)

    class WebModel(FakeModels):
        async def chat(self, system, payload, tid=None, purpose="chat"):
            if purpose == "relevance":
                self.chats.append((purpose, payload))
                return {"relevant_ids": []}
            return await super().chat(system, payload, tid, purpose)

    class SpyWeb:
        def __init__(self):
            self.calls = 0

        async def search(self, query, tid):
            self.calls += 1
            return [{"id": "web-1", "type": "web", "title": "Doc", "url": "https://example.com", "text": "web evidence", "retrieved": 1}]

    model = WebModel()
    web = SpyWeb()
    tutor = Tutor(store, model, Retriever(store, model), web)
    sid = store.new_session()["id"]

    async def noop(event):
        pass

    t1 = store.reserve_turn(sid, "ask", "外部概念是什么？", None, True)
    await tutor.run(t1, noop)
    done1 = store.turn(t1["id"])
    assert done1["status"] == "completed" and web.calls == 1

    embeds_after_l1 = len(model.embed_calls)
    t2 = store.reserve_turn(sid, "upgrade", "", done1["id"])
    await tutor.run(t2, noop)
    done2 = store.turn(t2["id"])
    assert done2["status"] == "completed" and done2["level"] == 2
    t3 = store.reserve_turn(sid, "upgrade", "", done2["id"])
    await tutor.run(t3, noop)
    done3 = store.turn(t3["id"])
    assert done3["status"] == "completed" and done3["level"] == 3
    assert web.calls == 1 and len(model.embed_calls) == embeds_after_l1
    assert store.citation(done3["id"], "web-1")["text"] == "web evidence"


def test_reporting_formats_human_readable_utc_timestamps():
    assert format_timestamp(None) == "暂无数据"
    assert format_timestamp(0) == "1970-01-01 00:00:00 UTC"
    rows = export_rows(
        {
            "summary": {
                "start": 1700000000,
                "end": 1700604800,
                "mastered": 1,
                "total": 2,
                "first_correct": 1,
                "attempted": 2,
                "accuracy": 0.5,
                "review_concepts": 1,
            },
            "concepts": [
                {
                    "name": "Copilot",
                    "probability": 0.8,
                    "observations": 2,
                    "last_practiced": 1700100000,
                    "asked_this_week": 1,
                    "reason": "定期复习",
                }
            ],
        },
        "report",
    )
    flat = [cell for row in rows for cell in row]
    assert "2023-11-14 22:13:20 UTC" in flat
    assert "2023-11-16 02:00:00 UTC" in flat


def test_backup_database_online_wal_and_safety(store, tmp_path):
    sid = store.new_session()["id"]
    t = store.reserve_turn(sid, "ask", "测试备份", None)
    store.finish(t["id"], "备份内容", [], "completed", 0.5)

    out = tmp_path / "snapshots" / "backup.sqlite3"
    result = backup_database(store.path, out)
    assert result["status"] == "ok" and result["integrity"] == "ok" and out.is_file()

    with sqlite3.connect(out) as conn:
        rows = conn.execute("SELECT answer FROM turns WHERE id=?", (t["id"],)).fetchall()
    assert rows == [("备份内容",)]

    with pytest.raises(UserError, match="已存在"):
        backup_database(store.path, out)
    result2 = backup_database(store.path, out, overwrite=True)
    assert result2["status"] == "ok"

    with pytest.raises(UserError, match="相同"):
        backup_database(store.path, store.path)


def test_dockerfile_and_compose_consistency():
    dockerfile = (ROOT / "Dockerfile").read_text()
    workflow = (ROOT / ".github/workflows/offline.yml").read_text()
    compose = (ROOT / "compose.yaml").read_text()
    # Compare Dockerfile and CI against each other instead of pinning a literal version.
    image = re.search(r"ghcr\.io/astral-sh/uv:([0-9][\w.]*)", dockerfile)
    ci = re.search(r"version:\s*['\"]([0-9][\w.]*)['\"]", workflow)
    assert image and ci and image.group(1) == ci.group(1)
    assert "LLM_ALLOW_LOCAL" in compose
    assert "EMBEDDING_ALLOW_LOCAL" in compose

def test_backup_without_hardlink_support_and_symlink_target(store, tmp_path, monkeypatch):
    import os

    def no_link(*args, **kwargs):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_link)
    out = tmp_path / "exfat" / "backup.sqlite3"
    assert backup_database(store.path, out)["status"] == "ok" and out.is_file()
    assert not list(out.parent.glob(".sctutor-backup-*"))
    with pytest.raises(UserError, match="已存在"):
        backup_database(store.path, out)

    real = tmp_path / "real.sqlite3"
    real.write_bytes(b"")
    link = tmp_path / "link.sqlite3"
    link.symlink_to(real)
    with pytest.raises(UserError, match="符号链接"):
        backup_database(store.path, link, overwrite=True)


def test_hyperlink_type_must_match_exactly(tmp_path):
    bad = _make_valid_pptx(tmp_path / "spoof.pptx")
    with ZipFile(bad, "a") as z:
        z.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            '<Relationships><Relationship Id="r1" Type="http://evil.example/x/hyperlink" '
            'TargetMode="External" Target="https://example.com"/></Relationships>',
        )
    with pytest.raises(UserError):
        validate_pptx(bad)
    with pytest.raises(UserError):
        check_safe(bad)
