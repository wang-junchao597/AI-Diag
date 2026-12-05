"""SQLite 存储层：知识块、结构化报警码、问答日志、反馈闭环。

表设计说明：
- documents  : 一次导入对应一条记录，记录手册来源与版本（出处可追溯的关键）
- chunks     : 切分后的文本块，带页码与章节，是向量/BM25检索的最小单元
- alarm_codes: 从表格中抽取的结构化报警码，支持精确查询（比向量检索更可靠）
- diag_cards : 诊断卡片「现象→可能原因→排查路径」，把手册操作说明升维为诊断经验
- qa_log     : 每次问答留痕，包含路由方式与置信度，用于后续评估与微调
- feedback   : 用户标注"是否解决"及修正答案，pending 的进入待审核队列
"""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from .config import DB_PATH


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def session() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    """建表（幂等）。"""
    with session() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS documents (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                filename    TEXT NOT NULL,
                version     TEXT DEFAULT '',
                equipment   TEXT DEFAULT '',
                page_count  INTEGER DEFAULT 0,
                created_at  TEXT DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS chunks (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id      INTEGER NOT NULL,
                page        INTEGER DEFAULT 0,
                section     TEXT DEFAULT '',
                content     TEXT NOT NULL,
                hash        TEXT NOT NULL,
                created_at  TEXT DEFAULT (datetime('now','localtime')),
                FOREIGN KEY(doc_id) REFERENCES documents(id)
            );
            CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
            CREATE TABLE IF NOT EXISTS alarm_codes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id      INTEGER NOT NULL,
                page        INTEGER DEFAULT 0,
                code        TEXT NOT NULL,
                equipment   TEXT DEFAULT '',
                meaning     TEXT DEFAULT '',
                cause       TEXT DEFAULT '',
                solution     TEXT DEFAULT '',
                raw_line    TEXT DEFAULT '',
                created_at  TEXT DEFAULT (datetime('now','localtime')),
                FOREIGN KEY(doc_id) REFERENCES documents(id)
            );
            CREATE INDEX IF NOT EXISTS idx_alarm_code ON alarm_codes(code);
            CREATE TABLE IF NOT EXISTS diag_cards (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                equipment    TEXT DEFAULT '',
                symptom      TEXT NOT NULL,
                aliases      TEXT DEFAULT '',
                causes       TEXT NOT NULL,
                procedures   TEXT NOT NULL,
                related_codes TEXT DEFAULT '',
                safety       TEXT DEFAULT '',
                sources      TEXT DEFAULT '',
                status       TEXT DEFAULT 'approved',
                created_at   TEXT DEFAULT (datetime('now','localtime'))
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_diag_card_unique
                ON diag_cards(equipment, symptom);
            CREATE TABLE IF NOT EXISTS qa_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                question    TEXT NOT NULL,
                answer      TEXT NOT NULL,
                route       TEXT NOT NULL,
                confidence  REAL DEFAULT 0,
                sources     TEXT DEFAULT '[]',
                created_at  TEXT DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS feedback (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                qa_id       INTEGER NOT NULL,
                resolved    INTEGER NOT NULL,
                corrected   TEXT DEFAULT '',
                note        TEXT DEFAULT '',
                status      TEXT DEFAULT 'pending',
                created_at  TEXT DEFAULT (datetime('now','localtime')),
                FOREIGN KEY(qa_id) REFERENCES qa_log(id)
            );
            """
        )


def _hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8", "ignore")).hexdigest()


def add_document(filename: str, version: str = "", equipment: str = "", page_count: int = 0) -> int:
    """新增一份手册记录，返回 doc_id。重复导入同一文件版本时先删除旧数据。"""
    with session() as c:
        old = c.execute(
            "SELECT id FROM documents WHERE filename=? AND version=?", (filename, version)
        ).fetchone()
        if old:
            doc_id = old["id"]
            c.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
            c.execute("DELETE FROM alarm_codes WHERE doc_id=?", (doc_id,))
            return doc_id
        cur = c.execute(
            "INSERT INTO documents(filename,version,equipment,page_count) VALUES(?,?,?,?)",
            (filename, version, equipment, page_count),
        )
        return int(cur.lastrowid)


def add_chunks(doc_id: int, chunks: list[dict[str, Any]]) -> int:
    """批量写入知识块，按 hash 去重。返回实际写入数量。"""
    rows = [
        (doc_id, ch.get("page", 0), ch.get("section", ""), ch["content"], _hash(ch["content"]))
        for ch in chunks
        if ch.get("content", "").strip()
    ]
    if not rows:
        return 0
    with session() as c:
        before = c.total_changes
        c.executemany(
            "INSERT OR IGNORE INTO chunks(doc_id,page,section,content,hash) VALUES(?,?,?,?,?)",
            rows,
        )
        return max(0, c.total_changes - before)


def add_alarm_codes(doc_id: int, codes: list[dict[str, Any]]) -> int:
    """批量写入结构化报警码。"""
    rows = [
        (
            doc_id,
            ac.get("page", 0),
            ac.get("code", ""),
            ac.get("equipment", ""),
            ac.get("meaning", ""),
            ac.get("cause", ""),
            ac.get("solution", ""),
            ac.get("raw_line", ""),
        )
        for ac in codes
        if ac.get("code", "").strip()
    ]
    if not rows:
        return 0
    with session() as c:
        c.executemany(
            """INSERT INTO alarm_codes
               (doc_id,page,code,equipment,meaning,cause,solution,raw_line)
               VALUES(?,?,?,?,?,?,?,?)""",
            rows,
        )
        return len(rows)


def add_diag_cards(cards: list[dict[str, Any]]) -> int:
    """批量写入诊断卡片。按 equipment+symptom 去重（重复则更新内容）。"""
    if not cards:
        return 0
    rows = [
        (
            c.get("equipment", ""), c.get("symptom", "").strip(),
            c.get("aliases", ""), c.get("causes", "").strip(),
            c.get("procedures", "").strip(), c.get("related_codes", ""),
            c.get("safety", ""), c.get("sources", ""), c.get("status", "approved"),
        )
        for c in cards if c.get("symptom", "").strip() and c.get("causes", "").strip()
    ]
    if not rows:
        return 0
    with session() as c:
        before = c.total_changes
        c.executemany(
            """INSERT INTO diag_cards
               (equipment,symptom,aliases,causes,procedures,related_codes,safety,sources,status)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT DO NOTHING""",
            rows,
        )
        return max(0, c.total_changes - before)


def all_diag_cards(include_pending: bool = False) -> list[dict[str, Any]]:
    with session() as c:
        sql = "SELECT * FROM diag_cards"
        if not include_pending:
            sql += " WHERE status='approved'"
        return [dict(r) for r in c.execute(sql).fetchall()]


def all_chunks() -> list[dict[str, Any]]:
    """读出全部知识块（原型阶段数据量小，全量加载即可）。"""
    with session() as c:
        rows = c.execute(
            """SELECT ch.id, ch.page, ch.section, ch.content,
                      d.filename, d.version, d.equipment
               FROM chunks ch JOIN documents d ON d.id=ch.doc_id"""
        ).fetchall()
    return [dict(r) for r in rows]


def all_alarm_codes() -> list[dict[str, Any]]:
    with session() as c:
        rows = c.execute(
            """SELECT ac.*, d.filename, d.version
               FROM alarm_codes ac JOIN documents d ON d.id=ac.doc_id"""
        ).fetchall()
    return [dict(r) for r in rows]


def log_qa(question: str, answer: str, route: str, confidence: float, sources: list[dict]) -> int:
    import json

    with session() as c:
        cur = c.execute(
            "INSERT INTO qa_log(question,answer,route,confidence,sources) VALUES(?,?,?,?,?)",
            (question, answer, route, confidence, json.dumps(sources, ensure_ascii=False)),
        )
        return int(cur.lastrowid)


def add_feedback(qa_id: int, resolved: bool, corrected: str = "", note: str = "") -> None:
    with session() as c:
        c.execute(
            "INSERT INTO feedback(qa_id,resolved,corrected,note) VALUES(?,?,?,?)",
            (qa_id, 1 if resolved else 0, corrected, note),
        )


def pending_reviews(limit: int = 50) -> list[dict[str, Any]]:
    """待审核队列：未解决 或 有人工修正 的记录。"""
    with session() as c:
        rows = c.execute(
            """SELECT f.id, f.qa_id, f.resolved, f.corrected, f.note, f.status,
                      COALESCE(q.question, '(原问题记录已清理)') AS question,
                      COALESCE(q.answer, '') AS answer,
                      COALESCE(q.route, '') AS route,
                      COALESCE(q.confidence, 0) AS confidence,
                      COALESCE(q.sources, '[]') AS sources, f.created_at
               FROM feedback f LEFT JOIN qa_log q ON q.id=f.qa_id
               WHERE f.status='pending' AND (f.resolved=0 OR COALESCE(f.corrected,'')<>'')
               ORDER BY f.id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_reviewed(feedback_id: int, promoted_card: str = "") -> None:
    """审核通过。promoted_card 记录该反馈被提升成了哪张诊断卡片。"""
    with session() as c:
        if promoted_card:
            c.execute(
                "UPDATE feedback SET status='approved', note=note||? WHERE id=?",
                (f"\n[已沉淀卡片] {promoted_card}", feedback_id),
            )
        else:
            c.execute("UPDATE feedback SET status='approved' WHERE id=?", (feedback_id,))


def feedback_to_card_draft(feedback_id: int) -> dict[str, Any] | None:
    """把一条「未解决+专家修正」的反馈转成诊断卡片草稿（不自动入库）。"""
    with session() as c:
        row = c.execute(
            """SELECT f.id, f.qa_id, f.corrected, f.note,
                      COALESCE(q.question, '(原问题记录已清理)') AS question,
                      COALESCE(q.answer, '') AS answer,
                      COALESCE(q.route, '') AS route
               FROM feedback f LEFT JOIN qa_log q ON q.id=f.qa_id WHERE f.id=?""",
            (feedback_id,),
        ).fetchone()
    if not row or not (row["corrected"] or "").strip():
        return None
    return {
        "equipment": "",
        "symptom": row["question"][:80],
        "aliases": "",
        "causes": "（由专家修正填写）",
        "procedures": row["corrected"].strip(),
        "related_codes": "",
        "safety": "（请专家确认是否需要断电/挂牌提醒）",
        "sources": f"专家现场经验（来自反馈#{feedback_id}，qa_id={row['qa_id']}）",
        "status": "pending",
        "_feedback_id": feedback_id,
    }


def stats() -> dict[str, int]:
    with session() as c:
        def n(table: str) -> int:
            return int(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        return {
            "documents": n("documents"),
            "chunks": n("chunks"),
            "alarm_codes": n("alarm_codes"),
            "diag_cards": n("diag_cards"),
            "qa_log": n("qa_log"),
            "pending_reviews": int(
                c.execute(
                    "SELECT COUNT(*) FROM feedback WHERE status='pending' AND (resolved=0 OR corrected<>'')"
                ).fetchone()[0]
            ),
        }
