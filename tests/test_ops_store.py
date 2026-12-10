# -*- coding: utf-8 -*-
"""pc_ops 自有 sqlite 存储自检（替代已删除的 CUA 知识库本地索引实现）。

覆盖：建库/写/读/同 key 覆盖 rev+1、crc32 稳定 card_id、旧表结构兼容、
落盘路径只看 pc_paths.data_root()（不跟 cwd）。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pc_plugin import flow_kb
from pc_plugin.ops_store import CARD_BASE, CARD_SPAN, OpsStore, card_id

LEGACY_DDL = [
    """CREATE TABLE IF NOT EXISTS kb_docs (
        card_id INTEGER PRIMARY KEY, bvid TEXT, title TEXT NOT NULL, up TEXT,
        topic TEXT, state TEXT NOT NULL, backend TEXT NOT NULL, doc_id TEXT,
        content_hash TEXT NOT NULL, body TEXT NOT NULL, anchors TEXT,
        kind TEXT NOT NULL DEFAULT 'card', key TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL)""",
    "CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(tok)",
]


def _put(store, key, body, rev=1):
    return store.put(card_id(key), bvid="", title="微信", up="pc_ops",
                     topic="电脑操作流程", state="pc_ops", backend="local",
                     doc_id=None, body=body, anchors=(), kind="pc_flow", key=key)


class OpsStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "pc_ops.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_and_same_key_overwrite_bumps_rev(self):
        store = OpsStore(self.db)
        key = "pc_flow:微信"
        cid = card_id(key)
        self.assertTrue(CARD_BASE <= cid < CARD_BASE + CARD_SPAN)
        self.assertEqual(cid, card_id(key), "同一 key 的 card_id 必须稳定")
        self.assertEqual(_put(store, key, "流程经验·微信（rev1，成功0/失败0）"), "inserted")
        row = store.get(cid)
        self.assertIsNotNone(row)
        self.assertIn("rev1", row["body"])
        self.assertEqual(row["kind"], "pc_flow")
        # 同内容幂等
        self.assertEqual(_put(store, key, "流程经验·微信（rev1，成功0/失败0）"), "skipped")
        # 同 key 覆盖：rev+1、仍是同一行
        self.assertEqual(_put(store, key, "流程经验·微信（rev2，成功1/失败0）"), "updated")
        row = store.get(cid)
        self.assertIn("rev2", row["body"])
        self.assertEqual(store.count(), 1, "同 key 覆盖不得新增行")
        self.assertEqual(store.by_key(key, kind="pc_flow")["card_id"], cid)

    def test_legacy_kb_docs_table_is_readable_without_row_loss(self):
        with sqlite3.connect(str(self.db)) as conn:
            for sql in LEGACY_DDL:
                conn.execute(sql)
            conn.execute(
                "INSERT INTO kb_docs(card_id,bvid,title,up,topic,state,backend,doc_id,"
                "content_hash,body,anchors,kind,key,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (1000001, "", "微信", "pc_ops", "电脑操作流程", "pc_ops", "host", "old-doc-1",
                 "h", "流程经验·微信（rev7，成功2/失败1）", "[]", "pc_flow", "pc_flow:微信", 1))
        store = OpsStore(self.db)  # 不重建、不丢行
        row = store.get(1000001)
        self.assertIsNotNone(row)
        self.assertIn("rev7", row["body"])
        self.assertEqual(row["doc_id"], "old-doc-1")
        self.assertEqual(store.count(), 1)

    def test_search_hits_chinese_bigram(self):
        store = OpsStore(self.db)
        _put(store, "pc_flow:网易云", "流程经验·网易云（rev1）\n触发：打开网易云音乐")
        hits = store.search("网易云", k=3)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["key"], "pc_flow:网易云")


class FlowKbOpsStoreIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = OpsStore(Path(self.tmp.name) / "pc_ops.db")
        flow_kb.bind(index=self.store)

    def tearDown(self):
        flow_kb.bind(index=None)
        self.tmp.cleanup()

    def test_record_success_reads_back_and_overwrites_rev(self):
        first = flow_kb.record_success("pc_flow:测试App", "打开设置", "pc_click(ok)")
        self.assertIsNotNone(first)
        second = flow_kb.record_success("pc_flow:测试App", "打开设置", "pc_click(ok)")
        self.assertEqual(int(second["rev"]), int(first["rev"]) + 1)
        self.assertEqual(self.store.count(), 1)
        got = flow_kb.get("pc_flow:测试App")
        self.assertEqual(got["rev"], second["rev"])
        self.assertIn("打开设置", got["body"])

    def test_db_path_follows_data_root_not_cwd(self):
        other = tempfile.TemporaryDirectory()
        old_cwd = os.getcwd()
        try:
            os.chdir(other.name)
            with mock.patch.dict(os.environ, {"PC_COMPANION_DATA_ROOT": self.tmp.name}):
                path = flow_kb._db_path()
            self.assertEqual(path, Path(self.tmp.name) / "pc_ops.db")
            self.assertNotEqual(path.parent, Path(other.name))
        finally:
            os.chdir(old_cwd)
            other.cleanup()


if __name__ == "__main__":
    unittest.main()
