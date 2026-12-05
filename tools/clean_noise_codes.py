"""清理误抽的噪声/空壳报警码（可恢复）。

两种模式：
- 默认：清理明显不是报警码的记录（按键名 F1/A5、型号前缀 A02B、章节号、零件号）
- --empty：清理「非飞桨来源 且 无原因无对策」的空壳记录（PyMuPDF 粗抽的半成品）

安全设计：
- 飞桨导入的高质量数据永不删
- 删除前整行备份到 alarm_codes_trash 表，可用 --restore 回滚
- --preview 只统计抽样，不改动数据

用法：
  python tools/clean_noise_codes.py --preview             # 预览噪声码
  python tools/clean_noise_codes.py --empty --preview     # 预览空壳码
  python tools/clean_noise_codes.py --empty --execute     # 执行空壳清理
  python tools/clean_noise_codes.py --restore             # 回滚
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fault_diag import store  # noqa: E402

TRASH_TABLE = "alarm_codes_trash"

MODEL_PREFIXES = {"A02B", "A05B", "A08B", "A06B", "A03B", "A97L", "A98L", "A290", "A660"}


def is_paddleocr(filename: str) -> bool:
    return "飞桨" in filename or "报警代码表" in filename


def noise_reason(code: str, meaning: str, filename: str) -> str:
    """明显噪声码的删除理由；空字符串表示保留。"""
    code = code.strip()
    if is_paddleocr(filename):
        return ""
    if re.fullmatch(r"[A-Za-z]\d?", code):
        return "按键名/单字母"
    if code.upper() in MODEL_PREFIXES:
        return "型号/零件前缀"
    if re.fullmatch(r"[A-Za-z]\.\d+", code):
        return "章节编号"
    if re.fullmatch(r"\d{1,2}", code):
        return "纯数字序号"
    if re.fullmatch(r"[A-Za-z]\d{2,3}[A-Z]?", code) and re.match(r"^[\d\-#×#]+", meaning.strip()):
        return "零件号"
    return ""


def is_empty_hit(filename: str, cause: str, solution: str) -> bool:
    """空壳码：非飞桨来源、既无原因也无对策——对维修指导毫无价值。"""
    return (not is_paddleocr(filename)
            and "示例-" not in filename          # 示例手册是黄金测试集依据，保留
            and not (cause or "").strip()
            and not (solution or "").strip())


def is_junk_hit(code: str, meaning: str, filename: str) -> bool:
    """残余垃圾码：非飞桨、含义是无意义符号/纯数字，且不来自示例手册。"""
    if is_paddleocr(filename) or "示例-" in filename:
        return False
    m = (meaning or "").strip()
    # 含义为纯符号、单个数字、或与码本身相同 → 无维修价值
    if not m or re.fullmatch(r"[\s:/\\.,\-_0-9]+", m):
        return True
    if m == code.strip():
        return True
    return False


def ensure_trash_table() -> None:
    with store.session() as c:
        c.execute(f"""CREATE TABLE IF NOT EXISTS {TRASH_TABLE} AS
                      SELECT * FROM alarm_codes WHERE 0""")


def main() -> None:
    ap = argparse.ArgumentParser(description="清理误抽噪声/空壳报警码（可恢复）")
    ap.add_argument("--preview", action="store_true", help="只预览不改动")
    ap.add_argument("--execute", action="store_true", help="执行清理（自动备份）")
    ap.add_argument("--restore", action="store_true", help="从隔离表恢复")
    ap.add_argument("--empty", action="store_true", help="清理空壳码（非飞桨且无原因无对策）")
    ap.add_argument("--junk", action="store_true", help="清理残余垃圾码（含义为符号/纯数字）")
    args = ap.parse_args()
    if not (args.preview or args.execute or args.restore):
        ap.error("请指定 --preview / --execute / --restore")

    if args.restore:
        with store.session() as c:
            n = c.execute(f"SELECT COUNT(*) FROM {TRASH_TABLE}").fetchone()[0]
            c.execute(f"INSERT INTO alarm_codes SELECT * FROM {TRASH_TABLE}")
            c.execute(f"DELETE FROM {TRASH_TABLE}")
        print(f"[OK] 已从隔离表恢复 {n} 条报警码")
        return

    with store.session() as c:
        rows = c.execute("""SELECT a.id, a.code, a.meaning, a.cause, a.solution, d.filename
                            FROM alarm_codes a JOIN documents d ON a.doc_id=d.id""").fetchall()

    to_delete: list[tuple] = []
    reasons: Counter = Counter()
    for r in rows:
        fn = r["filename"]
        if args.empty:
            why = "空壳码(无原因无对策)" if is_empty_hit(fn, r["cause"], r["solution"]) else ""
        elif args.junk:
            why = "垃圾码(含义无意义)" if is_junk_hit(r["code"], r["meaning"] or "", fn) else ""
        else:
            why = noise_reason(r["code"], r["meaning"] or "", fn)
        if why:
            to_delete.append((r["id"], why, r["code"], r["meaning"] or "", fn))
            reasons[why] += 1

    mode = "垃圾码" if args.junk else ("空壳码" if args.empty else "噪声码")
    print(f"总报警码 {len(rows):,} 条，识别{mode} {len(to_delete):,} 条，保留 {len(rows)-len(to_delete):,} 条")
    print("\n删除理由分布：")
    for why, n in reasons.most_common():
        print(f"  {why:24} {n:>6,}")
    print("\n抽样（前 10 条）：")
    for _, why, code, meaning, fn in to_delete[:10]:
        print(f"  [{why:22}] {code:10} | {meaning[:24]:24} | {fn[:22]}")

    if args.preview:
        print("\n[预览模式] 未改动任何数据。确认后加 --execute 执行。")
        return

    ensure_trash_table()
    with store.session() as c:
        ids = [r[0] for r in to_delete]
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            marks = ",".join("?" for _ in batch)
            rows_backup = c.execute(
                f"SELECT * FROM alarm_codes WHERE id IN ({marks})", batch
            ).fetchall()
            cols = [d[1] for d in c.execute("PRAGMA table_info(alarm_codes)").fetchall()]
            col_str = ",".join(cols)
            placeholders = ",".join("?" for _ in cols)
            c.executemany(
                f"INSERT INTO {TRASH_TABLE}({col_str}) VALUES({placeholders})",
                [tuple(r[col] for col in cols) for r in rows_backup],
            )
            c.execute(f"DELETE FROM alarm_codes WHERE id IN ({marks})", batch)
    print(f"\n[OK] 已清理 {len(to_delete):,} 条{mode}，全部备份到 {TRASH_TABLE} 表")
    print("     如需回滚：python tools/clean_noise_codes.py --restore")
    print(f"     当前统计：{store.stats()}")


if __name__ == "__main__":
    main()
