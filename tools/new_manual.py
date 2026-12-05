"""新手册处理向导：把 A→B→C 流程固化，逐步给出命令与确认点。

设计原则：
- A（内容级入库）自动做完——零风险，保证手册立刻可查
- B（结构化）先做识别预览，把决定权留给你（看质量再决定是否入库）
- C（兜底）不预装，提示何时用

用法：
  python tools/new_manual.py "data/ocr/新厂家报警.json"
  python tools/new_manual.py "data/ocr/新厂家报警.json" --equipment "厂家型号"
  python tools/new_manual.py "data/ocr/新厂家报警.json" --skip-a   # 已导过A，只看B预览
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fault_diag import ingest, store  # noqa: E402
from tools.convert_paddleocr import convert  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="新手册处理向导：A入库 → B预览 → C提示")
    ap.add_argument("path", help="飞桨 JSON/MD 文件")
    ap.add_argument("--equipment", default="", help="设备型号，默认用文件名推断")
    ap.add_argument("--skip-a", action="store_true", help="跳过A（已入库过）")
    args = ap.parse_args()

    src = Path(args.path)
    if not src.exists():
        ap.error(f"文件不存在: {src}")

    # 从文件名推断设备名：去掉 _by_PaddleOCR... 后缀
    equipment = args.equipment or src.name.split("_by_PaddleOCR")[0].replace("报警代码列表", "未知设备")
    csv_name = src.name.split("_by_PaddleOCR")[0] + "_报警码.csv"
    name = equipment + "报警代码表(飞桨)"

    print("=" * 64)
    print(f"新手册处理：{src.name}")
    print(f"设备型号：{equipment}")
    print("=" * 64)

    # ---------- A 内容级入库 ----------
    if not args.skip_a:
        print("\n【步骤 A】内容级入库（通用保底，零解析）")
        store.init_db()
        try:
            r = ingest.ingest_ocr(src, equipment=equipment)
            print(f"  ✓ 已入库：{r['pages']} 页 / {r['chunks']} 知识块")
            print("  → 现在这份手册已可被语义检索，任何提问都能召回相关内容")
        except Exception as e:
            print(f"  ✗ A 步骤失败：{e}")
            print("    检查文件是否为飞桨 JSON/MD 格式")
    else:
        print("\n【步骤 A】已跳过（--skip-a）")

    # ---------- B 结构化预览 ----------
    print("\n【步骤 B】结构化识别预览（先看清质量，再决定是否入库）")
    try:
        records = convert(src, dedupe=True)
        codes = sorted({r["code"] for r in records})
        print(f"  识别出 {len(records)} 条记录 / {len(codes)} 个不同报警码")
        if records:
            for r in records[:5]:
                print(f"    {r['code']:12} | {r['meaning'][:26]:26} | 原因={r['cause'][:18]}")
            print("  → 质量判断：")
            print("     · 码值是否都是报警码（没有 F1/A5 这类按键名）？")
            print("     · 原因/对策是否对齐到同一条码？")
            print("     · 高比例的页码是否正确？")
            print("\n  确认质量OK后执行：")
            print(f'    python tools/convert_paddleocr.py --input "{src}" --out "data/processed/{csv_name}"')
            print('    python main.py import-csv "data/processed/' + csv_name + f'" --equipment "{equipment}" --name "{name}"')
            print("\n  若识别为 0 或质量差：可人工整理 CSV，或试 tools/ingest_any_format.py 初抽（需抽检）")
        else:
            print("  ✗ 未识别出报警码。可能是不支持的版式，建议：")
            print("     ① 人工整理成 CSV（code,meaning,cause,solution,page）后 import-csv")
            print("     ② 或试 tools/ingest_any_format.py（大模型兜底，需人工抽检）")
    except Exception as e:
        print(f"  ✗ B 预览失败：{e}")

    # ---------- C 提示 ----------
    print("\n【步骤 C】兜底（无需操作）")
    print("  库里没有的码会自动：从码前缀推断品牌 → 用通用知识给排查方向")
    print("  需要查公开资料时，在 Web 界面勾选「联网核查」或 CLI 加 --web")

    print("\n" + "=" * 64)
    print("流程完成。A 已让手册可查；B 由你判断质量后决定是否精确化。")
    print("=" * 64)


if __name__ == "__main__":
    main()
