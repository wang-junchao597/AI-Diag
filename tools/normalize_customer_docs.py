#!/usr/bin/env python3
"""客户文档标准化工具：任意 JSON/MD/TXT → 系统可直接入库的标准格式。

为什么需要它
------------
系统只接受两类"标准格式"：
  ① 带真实页码的飞桨 PaddleOCR-VL JSON（每页 markdown.text）
  ② 带 `# 第N页` 页码标记的 Markdown/TXT
客户给的文件常常是 AI 整理过的自由格式、缺页码、带带鉴权的外链图片、甚至混有密钥。
本工具把它们统一成标准格式，并做脱敏；**不自动把报警码写进数据库**（维修数据红线：
结构化报警码必须人工抽检后再 import-csv）。

输出（默认 data/processed/normalized/）
--------------------------------------
  <名称>.normalized.md    带 `# 第N页` 标记，供 main.py ingest-ocr 入库（路线 A）
  <名称>.normalized.json  飞桨兼容 JSON，供其它工具复用
  <名称>.报警码.csv        报警码候选（仅生成供人工审核，不自动入库）
  <名称>.report.json      页数/字符数/脱敏数/告警

用法
----
  python tools/normalize_customer_docs.py --input "客户文档.md" --equipment YRC1000
  python tools/normalize_customer_docs.py --input "客户目录/" --convert
  python tools/normalize_customer_docs.py --input "客户文档.json" --import
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PAGE_MARK = re.compile(r"(?m)^[ \t]*#{0,3}[ \t]*第[ \t]*(\d+)[ \t]*页[^\n]*$")
KEY_PAT = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")
MD_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
MD_LINK = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)]+)\)")
HTML_IMAGE = re.compile(r"<img\b[^>]*>", re.I | re.S)
DATA_URI = re.compile(r"data:[^;]{1,40};base64,[A-Za-z0-9+/=]{20,}")


def sanitize(text: str) -> tuple[str, int]:
    """去掉会过期/带鉴权的图片外链、内嵌数据、疑似密钥；返回 (文本, 脱敏处数)。"""
    removed = 0

    def _img(m: re.Match) -> str:
        nonlocal removed
        removed += 1
        return "[图片已移除]"

    def _link(m: re.Match) -> str:
        nonlocal removed
        label, url = m.group(1), m.group(2)
        if "?" in url or DATA_URI.search(url):
            removed += 1
            return label  # 保留说明文字，去掉可能带 token 的 URL
        return m.group(0)

    text = MD_IMAGE.sub(_img, text)
    text = HTML_IMAGE.sub("[图片已移除]", text)
    text = MD_LINK.sub(_link, text)
    text = DATA_URI.sub("[已移除内嵌数据]", text)
    text = KEY_PAT.sub("[已脱敏]", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)
    return text.strip(), removed


def _as_text(value: Any) -> str:
    """从各种 JSON 字段名里取出文本。"""
    if isinstance(value, dict):
        for key in ("text", "content", "markdown", "md", "body"):
            if key in value:
                return _as_text(value[key])
        return ""
    if isinstance(value, str):
        return value
    return ""


def extract_json_pages(data: Any) -> list[tuple[int, str]]:
    """兼容飞桨原版、AI 自由整理的 JSON 结构。"""
    pages: list[tuple[int, str]] = []
    if isinstance(data, list):
        for i, item in enumerate(data):
            if isinstance(item, dict):
                raw_page = (item.get("page") or item.get("page_no")
                            or item.get("page_number") or i + 1)
                try:
                    page = int(raw_page)
                except (TypeError, ValueError):
                    page = i + 1
                text = _as_text(item)
                if text.strip():
                    pages.append((page, text))
            elif isinstance(item, str) and item.strip():
                pages.append((i + 1, item))
    elif isinstance(data, dict):
        for key in ("pages", "results", "data", "items"):
            value = data.get(key)
            if isinstance(value, list):
                found = extract_json_pages(value)
                if found:
                    return found
        numeric = []
        for key, value in data.items():
            if str(key).isdigit():
                numeric.append((int(key), value))
        if numeric:
            for page, value in sorted(numeric):
                text = _as_text(value)
                if text.strip():
                    pages.append((page, text))
        if not pages:
            text = _as_text(data)
            if text.strip():
                pages.append((1, text))
    return pages


def extract_text_pages(text: str) -> list[tuple[int, str]]:
    """优先识别 `# 第N页` 标记；其次用 --- 分页；否则整篇记为第 1 页。"""
    marks = list(PAGE_MARK.finditer(text))
    if marks:
        pages: list[tuple[int, str]] = []
        prefix = text[:marks[0].start()].strip()
        if prefix:
            pages.append((1, prefix))
        for i, mark in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
            body = text[mark.end():end].strip()
            if body:
                pages.append((int(mark.group(1)), body))
        return pages
    parts = re.split(r"\n\s*---\s*\n", text)
    if len(parts) > 1:
        return [(i + 1, part.strip()) for i, part in enumerate(parts) if part.strip()]
    return [(1, text.strip())] if text.strip() else []


def normalize_file(path: Path) -> tuple[list[tuple[int, str]], int]:
    suffix = path.suffix.lower()
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    if suffix == ".json":
        pages = extract_json_pages(json.loads(raw))
    elif suffix in (".md", ".markdown", ".txt"):
        pages = extract_text_pages(raw)
    else:
        raise ValueError(f"不支持的格式: {suffix}（仅 .json/.md/.markdown/.txt）")

    cleaned: dict[int, str] = {}
    removed_total = 0
    for page, text in pages:
        text, removed = sanitize(text)
        removed_total += removed
        if text:
            cleaned[page] = (cleaned[page] + "\n\n" + text) if page in cleaned else text
    if not cleaned:
        raise ValueError("未提取到有效文本，可能是空文件或扫描版图片（需先 OCR）")
    return sorted(cleaned.items()), removed_total


def write_outputs(pages: list[tuple[int, str]], out_dir: Path, stem: str,
                  source: Path, removed: int) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []

    md_path = out_dir / f"{stem}.normalized.md"
    with md_path.open("w", encoding="utf-8", newline="\n") as f:
        for page, text in pages:
            f.write(f"# 第{page}页\n\n{text}\n\n")

    # 飞桨兼容 JSON：按页码顺序排列（converter 按数组下标取页码，故不补空页）
    json_path = out_dir / f"{stem}.normalized.json"
    with json_path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump([{"markdown": {"text": text}} for _, text in pages],
                  f, ensure_ascii=False, indent=1)

    total_chars = sum(len(text) for _, text in pages)
    avg = total_chars / max(1, len(pages))
    if avg < 50:
        warnings.append("每页平均文本不足 50 字，疑似扫描件未经 OCR，入库后无法问答")
    max_page = max(page for page, _ in pages)
    if max_page > len(pages) * 3:
        warnings.append(f"页码最大 {max_page} 但只有 {len(pages)} 页有文本，页码可能不连续，请人工核对")

    report = {
        "source": str(source),
        "pages": len(pages),
        "characters": total_chars,
        "chars_per_page": round(avg, 1),
        "sanitized_spots": removed,
        "warnings": warnings,
        "outputs": {"markdown": str(md_path), "json": str(json_path)},
    }
    (out_dir / f"{stem}.report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def convert_candidates(pages: list[tuple[int, str]], out_dir: Path, stem: str) -> tuple[Path, int]:
    """复用冻结版转换器的三种解析器，但保留真实页码，输出供人工审核的 CSV。"""
    from tools.convert_paddleocr import parse_headings, parse_heading_table, parse_tables

    records: list[dict[str, Any]] = []
    for page, text in pages:
        candidates = [
            parse_tables(text, page),
            parse_headings(text, page),
            parse_heading_table(text, page),
        ]
        records.extend(max(candidates, key=len))

    seen: set[tuple[str, str, str, int]] = set()
    unique: list[dict[str, Any]] = []
    for rec in records:
        key = (rec["code"], rec["cause"], rec["solution"], rec["page"])
        if key not in seen:
            seen.add(key)
            unique.append(rec)

    csv_path = out_dir / f"{stem}.报警码.csv"
    fields = ["code", "meaning", "cause", "solution", "subcode", "page", "raw_line"]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(unique)
    return csv_path, len(unique)


def import_content(md_path: Path, equipment: str, version: str) -> None:
    cmd = [sys.executable, str(ROOT / "main.py"), "ingest-ocr", str(md_path)]
    if equipment:
        cmd += ["--equipment", equipment]
    if version:
        cmd += ["--version", version]
    print("\n[入库] " + " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="客户 JSON/MD/TXT → 标准入库格式（不自动写报警码）")
    ap.add_argument("--input", required=True, help="文件或目录（目录下递归处理 .json/.md/.txt）")
    ap.add_argument("--out-dir", default="data/processed/normalized", help="输出目录")
    ap.add_argument("--equipment", default="", help="设备型号，--import 时写入 documents")
    ap.add_argument("--version", default="", help="手册版本，--import 时写入 documents")
    ap.add_argument("--convert", action="store_true", help="同时生成报警码候选 CSV（供人工审核）")
    ap.add_argument("--import", dest="do_import", action="store_true",
                    help="把标准化 MD 内容级入库（路线 A）；报警码仍不自动入库")
    args = ap.parse_args()

    root = Path(args.input)
    if not root.exists():
        ap.error(f"路径不存在: {root}")
    files = sorted(root.rglob("*")) if root.is_dir() else [root]
    files = [f for f in files if f.suffix.lower() in (".json", ".md", ".markdown", ".txt")]
    if not files:
        ap.error("未找到 .json/.md/.txt 文件")

    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir

    for path in files:
        print(f"\n=== {path.name} ===")
        try:
            pages, removed = normalize_file(path)
        except (ValueError, json.JSONDecodeError, OSError) as e:
            print(f"  [跳过] {e}")
            continue
        report = write_outputs(pages, out_dir, path.stem, path, removed)
        print(f"  规范化：{report['pages']} 页 / {report['characters']:,} 字 / 脱敏 {removed} 处")
        for warning in report["warnings"]:
            print(f"  [警告] {warning}")
        print(f"  MD  -> {report['outputs']['markdown']}")
        print(f"  JSON-> {report['outputs']['json']}")

        if args.convert:
            csv_path, n = convert_candidates(pages, out_dir, path.stem)
            print(f"  报警码候选 {n} 条 -> {csv_path}（必须人工抽检后再 import-csv）")

        if args.do_import:
            import_content(Path(report["outputs"]["markdown"]), args.equipment, args.version)

    print("\n[完成] 所有文件已标准化。下一步：人工检查报告与 CSV，再决定 import-csv。")


if __name__ == "__main__":
    main()
