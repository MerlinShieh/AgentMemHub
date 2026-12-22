# -*- coding: utf-8 -*-
"""投喂素材状态机与字段落库的回归：converted 中间态、mirror_path、.doc 白名单。"""
from __future__ import annotations

from pathlib import Path

import pytest

from agentmemhub.feed import formats, service
from agentmemhub.feed.store import MaterialsDB, MaterialStore

FIX = Path(__file__).resolve().parent / "fixtures" / "feed"


class _FakeCfg:
    def __init__(self, root: Path):
        self.root = root
        self.paths = {"db": root / "materials.db",
                      "store": root / "store", "kb": root / "kb"}

    def feed_paths(self):
        return dict(self.paths)

    def feed(self):
        return {}


@pytest.fixture()
def cfg(tmp_path):
    return _FakeCfg(tmp_path)


def test_镜像路径落库且重复投喂也返回(tmp_path, cfg):
    src = tmp_path / "样本.docx"
    src.write_bytes((FIX / "sample.docx").read_bytes())
    r = service.ingest(str(src), config=cfg, log=lambda *_: None)
    assert r["ok"], r
    assert r["mirror_path"] == "mirror/%s" % r["doc_id"]
    assert (cfg.paths["store"] / r["mirror_path"]).is_dir()
    db = MaterialsDB(cfg.paths["db"])
    try:
        row = db.get(r["doc_id"])
    finally:
        db.close()
    assert row["mirror_path"] == r["mirror_path"]
    r2 = service.ingest(str(src), config=cfg, log=lambda *_: None)
    assert r2["skipped"] == "duplicate"
    assert r2["mirror_path"] == r["mirror_path"]


def test_无镜像的素材mirror_path为空(tmp_path, cfg):
    src = tmp_path / "笔记.md"
    src.write_text("# 标题\n\n正文内容。\n", encoding="utf-8")
    r = service.ingest(str(src), config=cfg, log=lambda *_: None)
    assert r["ok"] and r["mirror_path"] == ""
    db = MaterialsDB(cfg.paths["db"])
    try:
        assert db.get(r["doc_id"])["mirror_path"] == ""
    finally:
        db.close()


def test_发布前状态是converted且终态published(tmp_path, cfg, monkeypatch):
    src = tmp_path / "笔记.md"
    src.write_text("# 标题\n\n正文内容。\n", encoding="utf-8")
    seen: dict[str, str] = {}
    orig = MaterialStore.publish_kb

    def _spy(self, doc_id, text, title=""):
        db = MaterialsDB(cfg.paths["db"])
        try:
            seen["status"] = db.get(doc_id)["status"]
        finally:
            db.close()
        return orig(self, doc_id, text, title=title)

    monkeypatch.setattr(MaterialStore, "publish_kb", _spy)
    r = service.ingest(str(src), config=cfg, log=lambda *_: None)
    assert r["ok"], r
    assert seen["status"] == "converted"
    db = MaterialsDB(cfg.paths["db"])
    try:
        assert db.get(r["doc_id"])["status"] == "published"
    finally:
        db.close()


def test_doc不进白名单且给另存为指引(tmp_path, cfg):
    assert ".doc" not in formats.supported_exts()
    assert ".doc" not in formats.allowed_exts(cfg)
    assert formats.is_allowed("老文档.doc", config=cfg) is False
    p = tmp_path / "老文档.doc"
    p.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    r = service.ingest_any(source="path", value=str(p), config=cfg,
                           log=lambda *_: None)
    assert r["ok"] is False and r["error_kind"] == "unsupported_format"
    assert "另存为" in r["error"] and ".docx" in r["error"]
