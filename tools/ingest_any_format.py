"""通用结构化：让大模型读任意格式的飞桨 MD，输出统一的报警码 JSON。

这是「没有万能脚本」问题的答案：不写死任何表头/标题规则，让大模型理解版式。
- 输入：飞桨输出的 MD（或 JSON 提取的文本）
- 输出：统一的 {code, meaning, cause, solution} JSON → 人工抽检 → import-csv
- 不联网搜索：只调用你已配置的 DeepSeek chat API（需要 API Key）

⚠️ 大模型会幻觉，本工具只产出「草稿」，必须人工抽检后才能入库。
   适合格式陌生、不值得写专门解析器的手册；高频重点手册还是写解析器更准更省。

用法：
  python tools/ingest_any_format.py --input "data/ocr/某厂家报警.md" \
      --out data/processed/某厂家_报警码_大模型.json --preview
  python tools/ingest_any_format.py --input "..." --out "..." --max-chars 30000
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fault_diag import llm  # noqa: E402

EXTRACT_SYSTEM = """你是工业手册结构化专家。我会给你一段报警码手册文本，版式可能是表格、标题段落、编号列表或任何形式。
请从中提取所有报警码条目，输出统一 JSON 数组。

每条格式：
{"code":"报警码原样（如 SRVO-003 / E101 / AL.10 / 0010）","meaning":"报警含义/名称","cause":"原因","solution":"对策/处理步骤"}

严格要求：
1. 只提取文本中真实存在的报警码，绝不编造。不确定的字段留空字符串，不要猜。
2. code 必须是文本里出现的原样码值，长度 2~12 字符。
3. 原因、对策对齐到同一条码，不要串到别的码上。
4. 只输出 JSON 数组，不要任何解释文字、不要 markdown 代码块标记。
"""

BATCH_PROMPT = """下面是报警码手册的一段原文，请提取其中所有报警码条目：

---
{text}
---

输出 JSON 数组："""


def load_text(path: Path) -> str:
    if path.suffix.lower() == ".json":
        from fault_diag.ingest import _read_paddleocr_json
        pages = _read_paddleocr_json(path)
        return "\n\n".join(t for _, t in pages)
    return path.read_text(encoding="utf-8", errors="ignore")


def extract_batch(text: str) -> list[dict]:
    raw = llm.raw_chat(
        BATCH_PROMPT.format(text=text[:30000]),
        system=EXTRACT_SYSTEM,
    )
    if not raw:
        return []
    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    try:
        data = json.loads(cleaned)
    except ValueError:
        # 尝试截取数组部分
        m = re.search(r"\[.*\]", cleaned, re.S)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code", "")).strip()
        if not code or len(code) > 12:
            continue
        out.append({
            "code": code,
            "meaning": str(item.get("meaning", "")).strip()[:200],
            "cause": str(item.get("cause", "")).strip()[:500],
            "solution": str(item.get("solution", "")).strip()[:500],
        })
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="用大模型从任意格式手册提取报警码（输出草稿需人工审核）")
    ap.add_argument("--input", required=True, help="飞桨 MD 或 JSON 文件")
    ap.add_argument("--out", help="输出 JSON 路径")
    ap.add_argument("--preview", action="store_true", help="只预览，不写文件")
    ap.add_argument("--batches", type=int, default=3, help="处理前 N 个文本批次（每批约3万字）")
    args = ap.parse_args()

    src = Path(args.input)
    if not src.exists():
        ap.error(f"文件不存在: {src}")
    if not llm.LLM_ENABLED:
        ap.error("未配置 API Key，无法调用大模型。请在 .env 填 DIAG_LLM_API_KEY")

    text = load_text(src)
    print(f"[信息] 文本总长 {len(text):,} 字符，将分批处理前 {args.batches} 批")
    all_codes: list[dict] = []
    batch_size = 25000
    for i in range(args.batches):
        chunk = text[i * batch_size:(i + 1) * batch_size]
        if not chunk.strip():
            break
        print(f"  批次 {i + 1}/{args.batches}…")
        codes = extract_batch(chunk)
        print(f"    提取 {len(codes)} 条")
        all_codes.extend(codes)

    # 按码去重（保留信息最全的一条）
    merged: dict[str, dict] = {}
    for c in all_codes:
        old = merged.get(c["code"])
        if not old or sum(len(v) for v in c.values()) > sum(len(v) for v in old.values()):
            merged[c["code"]] = c
    results = list(merged.values())

    print(f"\n[OK] 去重后 {len(results)} 个报警码")
    for c in results[:10]:
        print(f"  {c['code']:12} | {c['meaning'][:28]:28} | 原因={c['cause'][:20]}")

    if args.preview:
        print("\n[预览模式] 未写文件。")
        return

    out = Path(args.out) if args.out else ROOT / "data" / "processed" / (src.stem + "_大模型提取.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[OK] 草稿已写入: {out}")
    print("     ⚠️ 大模型可能幻觉，务必人工抽检；转成 CSV 后可用 import-csv 入库")


if __name__ == "__main__":
    main()
