"""FTS5 全文索引：只优化召回，不改记忆存储与保留策略。

索引里存的不是原文，而是 ``text.tokenize`` 切好的 token 串（英文整词、
中文 bigram）——FTS5 自带分词器切不了中文。源表增删改经触发器进脏队列，
后台（或检索前顺手）批量排空；查询只拿候选 id，正文与元数据回源表取，
源行已删/已封存则天然查不到，索引滞后不构成泄露。

封存（events/memories 的 sensitivity='sealed'）与被封流水
（raw_messages.entity_blocked=1）不进索引；用户清空在同一事务里同步清。
"""

from __future__ import annotations

import logging
import sqlite3

from .text import tokenize

logger = logging.getLogger(__name__)

# kind -> 源表名
_SOURCES = {"raw": "raw_messages", "event": "events", "memory": "memories"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_fts_map (
    kind      TEXT NOT NULL,
    ref_id    INTEGER NOT NULL,
    fts_rowid INTEGER NOT NULL,
    PRIMARY KEY (kind, ref_id)
);
CREATE TABLE IF NOT EXISTS memory_fts_dirty (
    kind   TEXT NOT NULL,
    ref_id INTEGER NOT NULL,
    PRIMARY KEY (kind, ref_id)
);
"""

_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_raw_ai AFTER INSERT ON raw_messages
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('raw', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_raw_au AFTER UPDATE ON raw_messages
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('raw', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_raw_ad AFTER DELETE ON raw_messages
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('raw', OLD.id); END;
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_event_ai AFTER INSERT ON events
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('event', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_event_au AFTER UPDATE ON events
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('event', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_event_ad AFTER DELETE ON events
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('event', OLD.id); END;
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_memory_ai AFTER INSERT ON memories
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('memory', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_memory_au AFTER UPDATE ON memories
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('memory', NEW.id); END;
CREATE TRIGGER IF NOT EXISTS memory_fts_dirty_memory_ad AFTER DELETE ON memories
BEGIN INSERT OR IGNORE INTO memory_fts_dirty VALUES ('memory', OLD.id); END;
"""


def ensure_schema(conn: sqlite3.Connection) -> bool:
    """建索引表与触发器；SQLite 没有 FTS5 时返回 False，调用方回退旧路径。"""
    conn.executescript(_SCHEMA)
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts "
            "USING fts5(kind UNINDEXED, ref_id UNINDEXED, body)"
        )
    except sqlite3.OperationalError as exc:
        logger.warning("SQLite 无 FTS5，记忆全文索引不可用：%s", exc)
        return False
    conn.executescript(_TRIGGERS)
    return True


def _source_text(conn: sqlite3.Connection, kind: str, ref_id: int) -> str | None:
    """源行当前可索引文本；不存在/封存/被封返回 None。"""
    if kind == "raw":
        row = conn.execute(
            "SELECT text, visual_text, sender_name, entity_blocked FROM raw_messages WHERE id=?",
            (ref_id,),
        ).fetchone()
        if row is None or row[3]:
            return None
        return " ".join(part for part in (row[0], row[1], row[2]) if part)
    if kind == "event":
        row = conn.execute(
            "SELECT summary, sensitivity FROM events WHERE id=?", (ref_id,)
        ).fetchone()
        if row is None or row[1] == "sealed":
            return None
        return row[0]
    row = conn.execute(
        "SELECT content, entity, sensitivity FROM memories WHERE id=?", (ref_id,)
    ).fetchone()
    if row is None or row[2] == "sealed":
        return None
    return " ".join(part for part in (row[0], row[1]) if part)


def _delete_indexed(conn: sqlite3.Connection, kind: str, ref_id: int) -> None:
    row = conn.execute(
        "SELECT fts_rowid FROM memory_fts_map WHERE kind=? AND ref_id=?", (kind, ref_id)
    ).fetchone()
    if row is not None:
        conn.execute("DELETE FROM memory_fts WHERE rowid=?", (row[0],))
        conn.execute(
            "DELETE FROM memory_fts_map WHERE kind=? AND ref_id=?", (kind, ref_id)
        )


def _sync_one(conn: sqlite3.Connection, kind: str, ref_id: int) -> None:
    text = _source_text(conn, kind, ref_id)
    tokens = tokenize(text) if text else []
    _delete_indexed(conn, kind, ref_id)
    if not tokens:
        return
    cur = conn.execute(
        "INSERT INTO memory_fts(kind, ref_id, body) VALUES (?, ?, ?)",
        (kind, ref_id, " ".join(tokens)),
    )
    conn.execute(
        "INSERT OR REPLACE INTO memory_fts_map(kind, ref_id, fts_rowid) VALUES (?, ?, ?)",
        (kind, ref_id, int(cur.lastrowid)),
    )


def drain(conn: sqlite3.Connection, *, limit: int = 500) -> int:
    """排空一批脏队列；返回处理条数。调用方负责锁与提交。"""
    rows = conn.execute(
        "SELECT kind, ref_id FROM memory_fts_dirty LIMIT ?", (max(1, limit),)
    ).fetchall()
    for kind, ref_id in rows:
        _sync_one(conn, kind, int(ref_id))
        conn.execute(
            "DELETE FROM memory_fts_dirty WHERE kind=? AND ref_id=?", (kind, ref_id)
        )
    return len(rows)


def enqueue_missing(
    conn: sqlite3.Connection, after: dict[str, int], *, limit: int = 1000
) -> tuple[int, dict[str, int]]:
    """把还没进索引的存量行排进脏队列（回填）。

    按 id 水位推进：封存/空文本行永远不进 map，靠水位越过它们，
    不会每轮重复排队。返回（本批排入条数，新水位）。
    """
    total = 0
    watermark = dict(after)
    for kind, table in _SOURCES.items():
        if total >= limit:
            break
        rows = conn.execute(
            f"""SELECT s.id FROM {table} s
                LEFT JOIN memory_fts_map m ON m.kind=? AND m.ref_id=s.id
                WHERE m.ref_id IS NULL AND s.id>? ORDER BY s.id LIMIT ?""",
            (kind, watermark.get(kind, 0), limit - total),
        ).fetchall()
        for (ref_id,) in rows:
            conn.execute(
                "INSERT OR IGNORE INTO memory_fts_dirty(kind, ref_id) VALUES (?, ?)",
                (kind, int(ref_id)),
            )
            watermark[kind] = int(ref_id)
        total += len(rows)
    return total, watermark


def purge_person(
    conn: sqlite3.Connection, person_id: str, platform: str, sender: str
) -> int:
    """清空某人时同步删其索引行；须在删源行之前、同一事务内调用。"""
    targets: list[tuple[str, int]] = []
    targets += [
        ("raw", int(r[0]))
        for r in conn.execute(
            "SELECT id FROM raw_messages WHERE platform=? AND sender_id=?",
            (platform, sender),
        )
    ]
    targets += [
        ("event", int(r[0]))
        for r in conn.execute("SELECT id FROM events WHERE person_id=?", (person_id,))
    ]
    targets += [
        ("memory", int(r[0]))
        for r in conn.execute("SELECT id FROM memories WHERE person_id=?", (person_id,))
    ]
    for kind, ref_id in targets:
        _delete_indexed(conn, kind, ref_id)
        conn.execute(
            "DELETE FROM memory_fts_dirty WHERE kind=? AND ref_id=?", (kind, ref_id)
        )
    return len(targets)


# 查询侧停用 bigram（2026-12-26 第二轮盲判：FTS 爱捞短词面碎片）。
# 只收功能词/指代/时间副词这类不承载话题的双字组合；人名、歌名、两字
# 话题词不在表内。只过滤查询侧、不动索引：全是停用词时返回空，
# 调用方回退旧路径，而不是拿碎片硬凑候选。
_STOP_BIGRAMS = {
    '我们', '你们', '他们', '她们', '它们', '这个', '那个', '这些', '那些',
    '什么', '怎么', '为什', '没有', '可以', '就是', '还是', '或者', '但是',
    '因为', '所以', '如果', '然后', '现在', '今天', '明天', '昨天', '已经',
    '觉得', '知道', '真的', '还有', '不是', '这样', '那样', '这里', '那里',
    '时候', '一下', '一点', '一些', '很多', '比较', '非常', '应该', '可能',
    '起来', '出来', '过来', '过去', '以后', '以前', '之后', '之前',
    '一个', '也是', '的话', '是的',
}


# 跨词界碎片（「我们今天怎么样」切出的 们今/天怎/么样）：含语气助词/
# 指代字的 bigram 基本不承载话题。刻意不含 我/你/他，保住「我爱你」
# 这类歌名与人名。
_STOP_FRAGMENT_CHARS = set('的了们吗呢吧啊呀哦嗯哈么什怎这那')


def query_tokens(query: str) -> list[str]:
    """查询 token：去重、去单字、去停用 bigram 与助词碎片，上限 32。"""
    return [t for t in dict.fromkeys(tokenize(query))
            if len(t) >= 2 and t not in _STOP_BIGRAMS
            and not (len(t) == 2 and any(c in _STOP_FRAGMENT_CHARS for c in t))][:32]


def match_expr(query: str) -> str | None:
    """把查询切成 FTS MATCH 表达式；无可用词（纯单字等）返回 None 走兜底。"""
    tokens = query_tokens(query)
    if not tokens:
        return None
    parts = []
    for token in tokens:
        quoted = '"' + token.replace('"', '""') + '"'
        # 英文词加前缀匹配，查一半的歌名/专名也能命中
        if token.isascii() and len(token) >= 3:
            quoted += "*"
        parts.append(quoted)
    return " OR ".join(parts)


def candidates(
    conn: sqlite3.Connection, expr: str, *, limit: int = 256
) -> list[tuple[str, int, float]]:
    """按 bm25 取候选 (kind, ref_id, bm25)；bm25 越小越相关。"""
    rows = conn.execute(
        """SELECT kind, ref_id, bm25(memory_fts) FROM memory_fts
           WHERE memory_fts MATCH ? ORDER BY bm25(memory_fts) LIMIT ?""",
        (expr, max(1, limit)),
    ).fetchall()
    return [(str(kind), int(ref_id), float(score)) for kind, ref_id, score in rows]
