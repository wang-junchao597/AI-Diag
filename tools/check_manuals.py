"""手册目录体检：扫描 data/raw，报告结构、可入库文件、排除项、疑似扫描版。

用法：
    python tools/check_manuals.py
    python tools/check_manuals.py --detail    # 列出每个文件
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path

# 支持直接 python tools/check_manuals.py 运行
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fault_diag import config
from fault_diag.ingest import EXCLUDE_DIR_KEYWORDS, is_excluded

SUPPORTED = {".pdf", ".txt", ".md", ".markdown"}


def main() -> None:
    ap = argparse.ArgumentParser(description="检查 data/raw 手册目录结构")
    ap.add_argument("--detail", action="store_true", help="列出每个文件")
    args = ap.parse_args()

    root = config.RAW_DIR
    if not root.exists():
        print(f"目录不存在: {root}")
        return

    by_brand: dict[str, dict[str, list[Path]]] = defaultdict(lambda: {"include": [], "exclude": []})
    total_include = total_exclude = 0

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        brand = p.relative_to(root).parts[0]
        is_pdf = p.suffix.lower() in SUPPORTED
        excluded = is_excluded(p) or "副本" in p.name or "copy" in p.name.lower()
        if is_pdf and not excluded:
            by_brand[brand]["include"].append(p)
            total_include += 1
        elif is_pdf:
            by_brand[brand]["exclude"].append(p)
            total_exclude += 1

    print("=" * 66)
    print("手册目录体检报告")
    print("=" * 66)
    print(f"扫描根目录: {root}")
    print(f"可入库手册: {total_include} 份  |  被排除: {total_exclude} 份")
    print()

    for brand in sorted(by_brand):
        inc = by_brand[brand]["include"]
        exc = by_brand[brand]["exclude"]
        print(f"【{brand}】 可入库 {len(inc)} 份" + (f"，排除 {len(exc)} 份" if exc else ""))
        if args.detail:
            for p in inc:
                print(f"    + {p.relative_to(root)}")
            for p in exc[:5]:
                print(f"    - {p.relative_to(root)}  (排除)")
            if len(exc) > 5:
                print(f"    ... 还有 {len(exc) - 5} 个被排除")
        else:
            # 抽样显示前5个文件名
            for p in inc[:5]:
                print(f"    · {p.name}")
            if len(inc) > 5:
                print(f"    ... 还有 {len(inc) - 5} 份")
        print()

    # 检查文件名可读性（FANUC 编号型文件名）
    unreadable = [p for d in by_brand.values() for p in d["include"]
                  if re.fullmatch(r"[A-Z]\d{5}[A-Z_0-9\-]*\.\w+", p.name, re.I)]
    if unreadable:
        print("=" * 66)
        print(f"提示: 有 {len(unreadable)} 个文件是编号型文件名（如 B-83284CM_07.PDF）")
        print("这类文件名无法从名称判断内容，建议用 --detail 查看并考虑重命名，")
        print("或在入库后用手册第一页标题作为设备/章节元数据。")
        print("  示例:", ", ".join(p.name for p in unreadable[:5]))

    print("=" * 66)
    print("排除规则（命中任一即跳过）:")
    for kw in EXCLUDE_DIR_KEYWORDS:
        print(f"    · 目录名含 '{kw}'")
    print("    · 文件名含 '副本' 或 'copy'")
    print("=" * 66)


if __name__ == "__main__":
    main()
