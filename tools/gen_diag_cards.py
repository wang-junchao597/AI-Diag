"""从手册正文半自动生成诊断卡片草稿（⚠️ 必须人工审核后才入库）。

思路：
  1. 从 SQLite 里按"常见问题/故障排除/异常处理"等章节筛选候选块
  2. 让大模型把每个候选块整理成"现象→原因→排查路径"卡片
  3. 输出 JSON 草稿到 data/processed/，status=pending
  4. 人工审核/修改后，把 status 改成 approved，再用 main.py import-cards 入库

用法：
  python tools/gen_diag_cards.py --limit 10 --out data/processed/诊断卡片_草稿.json
  python tools/gen_diag_cards.py --keyword "异常声音" --limit 5
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fault_diag import store  # noqa: E402
from fault_diag.llm import raw_chat  # noqa: E402

SECTION_HINTS = ("常见问题", "故障排除", "异常处理", "故障处理", "troubleshooting", "诊断")
GENERATE_PROMPT = """你是设备维修知识工程师。把下面的手册片段整理成一张诊断卡片，用于帮助现场维修人员。

要求：
- symptom：故障现象，用现场口语化说法，如"机器人运行时有异响"
- aliases：现场可能用的其他叫法，逗号分隔
- causes：可能原因，按可能性排序，用①②③分点
- procedures：排查步骤，编号列出，每步一句话，必须可执行
- safety：涉及的安全提醒（断电/挂牌/防护等）
- related_codes：片段中出现的报警码，逗号分隔；没有就空字符串
- sources：手册名+页码（从下方标注提取）

只输出 JSON 对象，不要其他文字。字段齐全：
{"symptom":"","aliases":"","causes":"","procedures":"","safety":"","related_codes":"","sources":""}

【手册片段】
"""


def collect_candidates(keyword: str = "", limit: int = 10) -> list[dict]:
    """从知识库挑出像'故障处理'章节的块，按设备聚合避免重复。"""
    chunks = store.all_chunks()
    picked: list[dict] = []
    seen_sources: set[str] = set()
    for ch in chunks:
        section = ch.get("section", "")
        content = ch.get("content", "")
        if not any(h in section for h in SECTION_HINTS):
            continue
        if keyword and keyword not in content:
            continue
        if len(content) < 60:
            continue
        key = f"{ch['filename']}:{ch['page']}"
        if key in seen_sources:
            continue
        seen_sources.add(key)
        picked.append({
            "text": content[:1500],
            "source": f"{ch['filename']} P{ch['page']}",
            "equipment": ch.get("equipment", ""),
        })
        if len(picked) >= limit:
            break
    return picked


def main() -> None:
    ap = argparse.ArgumentParser(description="从手册半自动生成诊断卡片草稿")
    ap.add_argument("--keyword", default="", help="只处理含该关键词的片段")
    ap.add_argument("--limit", type=int, default=10, help="最多处理多少个片段")
    ap.add_argument("--out", default="data/processed/诊断卡片_草稿.json")
    args = ap.parse_args()

    candidates = collect_candidates(args.keyword, args.limit)
    if not candidates:
        print("[提示] 没找到候选片段。可试试 --keyword 指定关键词，或用 --limit 放宽。")
        return
    print(f"[信息] 找到 {len(candidates)} 个候选片段，开始调用大模型整理…")

    cards = []
    for i, cand in enumerate(candidates, 1):
        print(f"  [{i}/{len(candidates)}] {cand['source']}")
        raw = raw_chat(GENERATE_PROMPT + f"出处：{cand['source']}\n\n{cand['text']}")
        if not raw:
            print("     ⚠ 模型调用失败，跳过")
            continue
        try:
            cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
            card = json.loads(cleaned)
        except ValueError:
            print("     ⚠ 返回不是合法 JSON，跳过")
            continue
        card["equipment"] = cand["equipment"]
        card["status"] = "pending"
        cards.append(card)

    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(cards, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[OK] 草稿已保存: {out}")
    print("     ⚠ 这些是模型初稿，必须人工审核修改后，把 status 改为 approved 再入库！")


if __name__ == "__main__":
    main()
