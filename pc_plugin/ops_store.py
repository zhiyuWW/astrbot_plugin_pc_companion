"""pc_ops.db 的自有 sqlite 存储（纯标准库；替代已删除的 CUA 知识库本地索引实现）。

pc_ops = 本插件「电脑操作流程经验」通道：flow_kb 的 record/recall/attach/门控全部落在
这里，不再依赖任何 CUA/AstrBot 知识库子系统，也不写宿主知识库文档。

兼容性（硬要求）：表结构、列、主键与旧 CUA 知识库本地索引完全一致 ——
  kb_docs(card_id INTEGER PRIMARY KEY, bvid, title, up, topic, state, backend, doc_id,
          content_hash, body, anchors, kind, key, updated_at)
  kb_fts USING fts5(tok)
因此已经存在的 pc_ops.db 可直接打开，行不丢；ensure() 仍带旧库补列（anchors/kind/key）
与 idx_kb_docs_key 的升级路径。card_id 仍是 crc32 定址（CARD_BASE 起、同一 key 恒同一行），
与 flow_kb 的稳定 key 语义一致；本模块把该语义收进来，便于单独测试。

检索：中文二元组 + 英文词的 FTS5 索引（与旧 kb_text.index_text/match_expr 同口径），
只服务 flow_kb 的 match_flow/_names/recall，不外露给模型工具。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import zlib
from pathlib import Path
from typing import Any, Iterable, Mapping

CARD_BASE = 1_000_000  # 稳定 card_id 号段起点（flow_kb 口径）
CARD_SPAN = 900_000  # crc32 % CARD_SPAN，落在 [1_000_000, 1_900_000)

_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS kb_docs (
        card_id INTEGER PRIMARY KEY, bvid TEXT, title TEXT NOT NULL, up TEXT,
        topic TEXT, state TEXT NOT NULL, backend TEXT NOT NULL, doc_id TEXT,
        content_hash TEXT NOT NULL, body TEXT NOT NULL, anchors TEXT,
        kind TEXT NOT NULL DEFAULT 'card', key TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS idx_kb_docs_state ON kb_docs(state)""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(tok)""",
)

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_WORD = re.compile(r"[a-z0-9][a-z0-9_.+#\-]*")

#: EXP#4：召回混合打分 = BM25 base + 三字段加权 OR（不传字段 ⇒ 与旧版逐条一致，见 search）
W_APP = 2.0  # 应用名命中权重（最强：同 App 的经验更可迁移）
W_WINDOW = 1.0  # 窗口标题命中权重
W_CONTROL = 1.5  # 控件名命中权重
_APP_PREFIX = "pc_flow:"  # flow_kb 稳定 key 前缀（App 名在 '<prefix><App>[/<flow>]' 里）
_STEP_LABEL = re.compile(r"^步骤\d+\s+(.+)$")


def _norm(value: Any) -> str:
    """归一化：小写 + 压空白（字段匹配与查询侧共用，确定性）。"""
    return " ".join(str(value or "").lower().split())


def _hit(haystack: Any, needle: Any) -> int:
    """单字段命中（0/1）：归一化后双向包含；空查询/空字段一律 0。"""
    need = _norm(needle)
    hay = _norm(haystack)
    if not need or not hay:
        return 0
    return 1 if (need in hay or (len(hay) >= 2 and hay in need)) else 0


def card_app(key: Any) -> str:
    """稳定 key → App 名（pc_flow:<App>[/<flow>]）。"""
    text = str(key or "")
    if text.startswith(_APP_PREFIX):
        text = text[len(_APP_PREFIX):]
    return text.split("/", 1)[0]


def card_controls(row: Mapping[str, Any]) -> list[str]:
    """卡正文里的控件名/动作名（步骤行 label + 禁行 label；只读已有行，不编造）。"""
    out: list[str] = []
    for line in str(row.get("body") or "").splitlines():
        line = line.strip()
        head = _STEP_LABEL.match(line)
        if head:
            label = head.group(1).split("（")[0].split("｜")[0].strip()
            if label:
                out.append(label)
        elif line.startswith("禁行："):
            label = line[3:].split("（")[0].strip()
            if label:
                out.append(label)
    return out


def card_window(row: Mapping[str, Any]) -> str:
    """卡正文里的窗口/界面线索：标题 + 「界面：」行的 seen（没有则为空）。"""
    parts = [str(row.get("title") or "")]
    for line in str(row.get("body") or "").splitlines():
        line = line.strip()
        if line.startswith("界面："):
            parts.append(line[3:].split("｜")[0])
    return " ".join(parts)


def field_hits(row: Mapping[str, Any], *, app: Any = "", window: Any = "",
               control: Any = "") -> dict[str, int]:
    """查询侧三字段 vs 卡片侧字段的确定性命中（0/1；未给的字段 = 0）。"""
    return {
        "app": _hit(card_app(row.get("key")), app),
        "window": _hit(card_window(row), window) if window else 0,
        "control": int(bool(control) and any(_hit(label, control) for label in card_controls(row))),
    }


def field_score(row: Mapping[str, Any], *, app: Any = "", window: Any = "",
                control: Any = "") -> float:
    """字段加权 OR：W_APP*app_hit + W_WINDOW*window_hit + W_CONTROL*control_hit。"""
    return _score_hits(field_hits(row, app=app, window=window, control=control))


def _score_hits(hits: Mapping[str, int]) -> float:
    return round(W_APP * hits["app"] + W_WINDOW * hits["window"]
                 + W_CONTROL * hits["control"], 4)


def card_id(key: Any) -> int:
    """稳定 card_id：同一 key 永远同一行（crc32 定址，覆盖更新，不新增条目）。"""
    return CARD_BASE + zlib.crc32(str(key).encode("utf-8")) % CARD_SPAN


def tokens(text: Any) -> list[str]:
    """中文二元组 + 英文词；入库与查询共用，保证 MATCH 能对上。"""
    body = str(text or "").lower()
    out: list[str] = []
    for run in _CJK.findall(body):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    out.extend(_WORD.findall(body))
    return out


def index_text(text: Any) -> str:
    """入库列：token 以空格分隔，交给 FTS5 的 unicode61 建索引。"""
    return " ".join(tokens(text))


def match_expr(query: Any, *, limit: int = 32) -> str:
    """查询串 → FTS5 MATCH 表达式（短语加引号、OR 连接；空查询返回 ""）。"""
    seen: list[str] = []
    for tok in tokens(query):
        if tok not in seen:
            seen.append(tok)
        if len(seen) >= limit:
            break
    if not seen:
        return ""
    return " OR ".join('"' + tok.replace('"', "") + '"' for tok in seen)


def content_hash(body: str) -> str:
    """正文指纹：同一张卡内容没变 → 不重复写。"""
    return hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()


def _load_anchors(raw: Any) -> list[dict[str, Any]]:
    """anchors 列 → 列表：新库是 JSON 串，也有调用方直接给列表。"""
    if isinstance(raw, (list, tuple)):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    try:
        data = json.loads(str(raw or "").strip() or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [dict(item) for item in data if isinstance(item, Mapping)]


def _dump_anchors(items: Any) -> str:
    """列表 → JSON 串（空表也存 []，避免 NULL 与 [] 两种空值）。"""
    return json.dumps(_load_anchors(items), ensure_ascii=False)


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    if "anchors" in data:
        data["anchors"] = _load_anchors(data.get("anchors"))
    return data


def _rows(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        data = _row(row)
        if data is not None:
            out.append(data)
    return out


class OpsStore:
    """pc_ops.db 的卡存取（card_id → 正文 / 指纹 / 锚点 / kind+key）。"""

    def __init__(self, db_path: str | Path, *, clock: Any = None,
                 timeout: float = 5.0) -> None:
        self.db_path = Path(db_path)
        self.clock = clock or time.time
        self.timeout = float(timeout)
        self._ready = False

    # -- 连接与建表 -------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=self.timeout)
        conn.row_factory = sqlite3.Row
        return conn

    def ensure(self) -> bool:
        """建表 + 旧库补列；FTS5 不可用/建表失败一律返回 False。"""
        if self._ready:
            return True
        try:
            with self._connect() as conn:
                for sql in _DDL:
                    conn.execute(sql)
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(kb_docs)")}
                if "anchors" not in cols:  # 旧库升级：锚点列后补
                    conn.execute("ALTER TABLE kb_docs ADD COLUMN anchors TEXT")
                if "kind" not in cols:  # 旧库升级：靠 kind+key 认身份
                    conn.execute("ALTER TABLE kb_docs ADD COLUMN kind TEXT NOT NULL DEFAULT 'card'")
                if "key" not in cols:
                    conn.execute("ALTER TABLE kb_docs ADD COLUMN key TEXT NOT NULL DEFAULT ''")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_kb_docs_key ON kb_docs(kind, key)")
                conn.commit()
        except sqlite3.Error:
            return False
        self._ready = True
        return True

    # -- 台账 -------------------------------------------------------------
    def get(self, card_id_: int) -> dict[str, Any] | None:
        if not self.ensure():
            return None
        with self._connect() as conn:
            return _row(conn.execute("SELECT * FROM kb_docs WHERE card_id=?",
                                     (int(card_id_),)).fetchone())

    def rows(self, *, limit: int = 500) -> list[dict[str, Any]]:
        if not self.ensure():
            return []
        with self._connect() as conn:
            return _rows(conn.execute(
                "SELECT * FROM kb_docs ORDER BY updated_at DESC LIMIT ?", (int(limit),)))

    def count(self) -> int:
        if not self.ensure():
            return 0
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM kb_docs").fetchone()
        return int(row["n"] if row else 0)

    # -- 写 ---------------------------------------------------------------
    def put(self, card_id_: int, *, bvid: str, title: str, up: str, topic: str,
            state: str, backend: str, doc_id: str | None, body: str,
            anchors: Iterable[Mapping[str, Any]] = (), kind: str = "card",
            key: str = "") -> str:
        """幂等写入：返回 inserted / updated / skipped（同指纹同状态同锚点不重写）。"""
        if not self.ensure():
            return "skipped"
        body = str(body or "")
        digest = content_hash(body)
        stamps = _load_anchors(anchors)
        old = self.get(int(card_id_))
        if (old and old.get("content_hash") == digest and old.get("state") == state
                and old.get("backend") == backend
                and (old.get("doc_id") or "") == (doc_id or "")
                and list(old.get("anchors") or []) == stamps):
            return "skipped"
        now = int(self.clock())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO kb_docs(card_id,bvid,title,up,topic,state,backend,doc_id,"
                "content_hash,body,anchors,kind,key,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(card_id) DO UPDATE SET bvid=excluded.bvid,title=excluded.title,"
                "up=excluded.up,topic=excluded.topic,state=excluded.state,"
                "backend=excluded.backend,doc_id=excluded.doc_id,"
                "content_hash=excluded.content_hash,body=excluded.body,"
                "anchors=excluded.anchors,kind=excluded.kind,key=excluded.key,"
                "updated_at=excluded.updated_at",
                (int(card_id_), bvid or "", title or "", up or "", topic or "", state,
                 backend, doc_id, digest, body, _dump_anchors(stamps),
                 kind or "card", key or "", now))
            conn.execute("DELETE FROM kb_fts WHERE rowid=?", (int(card_id_),))
            conn.execute("INSERT INTO kb_fts(rowid, tok) VALUES(?,?)",
                         (int(card_id_), index_text(title + " " + topic + " " + body)))
            conn.commit()
        return "inserted" if old is None else "updated"

    def by_key(self, key: str, *, kind: str = "pc_flow") -> dict[str, Any] | None:
        """按 (kind,key) 取行：稳定 key 认同一篇，不靠 card_id 猜。"""
        if not str(key or "").strip() or not self.ensure():
            return None
        with self._connect() as conn:
            return _row(conn.execute(
                "SELECT * FROM kb_docs WHERE kind=? AND key=? LIMIT 1",
                (str(kind), str(key))).fetchone())

    # -- 读（BM25）--------------------------------------------------------
    def search(self, query: str, k: int = 4, *, exclude: Iterable[int] = (),
               app: Any = "", window: Any = "", control: Any = "") -> list[dict]:
        """按分数降序返回命中；exclude 为已注入过的卡。

        兼容性硬要求：不传 app/window/control（全空）时行为与旧版逐条一致——仍按
        bm25 升序（越负越相关）、卡片原分数 = -bm25，返回条数/字段/no-FTS 空结果都不变。
        传了任一字段 ⇒ 进入「混合打分」：base_score + W_APP*app_hit + W_WINDOW*window_hit
        + W_CONTROL*control_hit（字段命中是确定性双向子串，见 field_hits），并按新分数降序；
        为免加权前被 LIMIT 截掉应提升的卡，加权模式先多取 4*k 条再重排后截 k。
        最低分阈值：沿用原行为——只保留 FTS MATCH 命中的行（match_expr 为空则空结果），
        不做任何分数阈值放宽。
        """
        expr = match_expr(query)
        if not expr or not self.ensure():
            return []
        weighted = bool(_norm(app) or _norm(window) or _norm(control))
        want = max(1, int(k))
        fetch = want * 4 if weighted else want
        skip = [int(x) for x in exclude if str(x).strip()]
        sql = ("SELECT d.card_id, d.bvid, d.title, d.up, d.topic, d.body, d.anchors, "
               "d.kind, d.key, bm25(kb_fts) AS rank "
               "FROM kb_fts JOIN kb_docs d ON d.card_id = kb_fts.rowid "
               "WHERE kb_fts MATCH ? AND d.state <> 'dropped'")
        params: list[Any] = [expr]
        if skip:
            sql += " AND d.card_id NOT IN (" + ",".join("?" * len(skip)) + ")"
            params.extend(skip)
        sql += " ORDER BY rank ASC, d.card_id DESC LIMIT ?"
        params.append(fetch)
        try:
            with self._connect() as conn:
                rows = _rows(conn.execute(sql, params))
        except sqlite3.Error:
            return []
        out = []
        for row in rows:
            item = {
                "card_id": int(row["card_id"]), "bvid": row["bvid"] or "",
                "title": row["title"] or "", "up": row["up"] or "",
                "topic": row["topic"] or "", "body": row["body"] or "",
                "anchors": _load_anchors(row.get("anchors")),
                "kind": row["kind"] or "card", "key": row["key"] or "",
                "score": round(-float(row["rank"] or 0.0), 4), "backend": "local",
            }
            if weighted:
                item["field_hits"] = field_hits(row, app=app, window=window, control=control)
                item["score"] = round(item["score"] + _score_hits(item["field_hits"]), 4)
            out.append(item)
        if weighted:
            out.sort(key=lambda item: (-item["score"], -int(item["card_id"])))
        return out[:want]


__all__ = ["CARD_BASE", "CARD_SPAN", "OpsStore", "W_APP", "W_CONTROL", "W_WINDOW",
           "card_app", "card_controls", "card_id", "card_window", "content_hash",
           "field_hits", "field_score", "index_text", "match_expr", "tokens"]
