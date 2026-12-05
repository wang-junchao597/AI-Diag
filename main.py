#!/usr/bin/env python3
"""AI 智能故障诊断 - 阶段1原型 命令行入口。

用法：
  python main.py init                     # 初始化数据库
  python main.py ingest                   # 导入 data/raw 与 data/sample 下的手册
  python main.py import-csv data/processed/YRC1000_报警码_飞桨.csv --equipment YRC1000
                                          # 导入飞桨转换的结构化报警码
  python main.py ask "伺服报E101怎么处理"  # 单次问答
  python main.py chat                     # 交互式对话
  python main.py review                   # 查看待审核队列（数据闭环）
  python main.py eval                     # 跑黄金测试集
  python main.py stats                    # 查看统计
  python main.py serve                    # 启动 Web 对话界面
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fault_diag import config, ingest, qa, store
from fault_diag.retrieve import Retriever


def cmd_init(_args: argparse.Namespace) -> None:
    store.init_db()
    print(f"[OK] 数据库已初始化: {config.DB_PATH}")


def cmd_import_csv(args: argparse.Namespace) -> None:
    """把飞桨转换得到的结构化报警码 CSV 导入知识库。"""
    import csv

    store.init_db()
    path = Path(args.csv)
    if not path.exists():
        print(f"[错误] 文件不存在: {path}")
        return

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    # 按 CSV 聚合列对齐：code/meaning/cause/solution/page 是核心字段
    codes: list[dict[str, Any]] = []
    pages: set[int] = set()
    for r in rows:
        code = (r.get("code") or "").strip()
        if not code:
            continue
        try:
            page = int(float(r.get("page") or 0))
        except ValueError:
            page = 0
        pages.add(page)
        meaning = (r.get("meaning") or "").strip()
        cause = (r.get("cause") or "").strip()
        solution = (r.get("solution") or "").strip()
        codes.append({
            "code": code,
            "meaning": meaning,
            "cause": cause,
            "solution": solution,
            "page": page,
            "equipment": args.equipment,
            "raw_line": f"{code} | {meaning} | {cause} | {solution}"[:500],
        })

    doc_name = args.name or path.stem
    doc_id = store.add_document(doc_name, version=args.version,
                                equipment=args.equipment, page_count=max(pages) if pages else 0)
    n_codes = store.add_alarm_codes(doc_id, codes)

    # 报警码全文同时作为知识块入库，让 RAG 语义检索也能命中
    chunks: list[dict[str, Any]] = []
    by_page: dict[int, list[str]] = {}
    for c in codes:
        text = f"{c['code']} | {c['meaning']} | {c['cause']} | {c['solution']}"
        by_page.setdefault(c["page"], []).append(text)
    for page, lines in by_page.items():
        # 每页合并成一个块，避免产生上万个碎块
        chunks.append({
            "page": page,
            "section": "结构化报警码表",
            "content": "\n".join(lines)[:4000],
        })
    n_chunks = store.add_chunks(doc_id, chunks)

    print(f"[OK] CSV 导入完成: {doc_name}")
    print(f"     报警码 {n_codes:,} 条 / 知识块 {n_chunks:,} 个 / 覆盖 {len(pages)} 页")


def cmd_import_cards(args: argparse.Namespace) -> None:
    """导入诊断卡片 JSON（现象→原因→排查路径）。"""
    store.init_db()
    path = Path(args.json)
    if not path.exists():
        print(f"[错误] 文件不存在: {path}")
        return
    try:
        cards = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        print(f"[错误] 读取 JSON 失败: {e}")
        return
    if not isinstance(cards, list):
        print("[错误] JSON 顶层必须是数组")
        return
    n = store.add_diag_cards(cards)
    print(f"[OK] 诊断卡片导入完成: 新增 {n} 张 / 文件 {path.name}")
    print(f"     当前卡片总数: {store.stats().get('diag_cards', 0)}")


def cmd_ingest(args: argparse.Namespace) -> None:
    store.init_db()
    targets: list[Path] = []
    if args.file:
        targets.append(Path(args.file))
    else:
        targets = [config.RAW_DIR, config.SAMPLE_DIR]
    total = {"pages": 0, "chunks": 0, "codes": 0, "files": 0}
    for t in targets:
        if t.is_dir():
            r = ingest.ingest_directory(t, version=args.version)
            for d in r["details"]:
                if "error" in d:
                    print(f"  [跳过] {d['file']}: {d['error']}")
                else:
                    print(f"  [入库] {d['file']}: {d['pages']}页 / {d['chunks']}块 / {d['codes']}条报警码")
            for k in ("files", "pages", "chunks", "codes"):
                total[k] += r[k]
        else:
            try:
                r = ingest.ingest_file(t, version=args.version)
            except ValueError as e:
                print(f"[错误] {e}")
                continue
            print(f"  [入库] {t.name}: {r}")
            total["files"] += 1
            for k in ("pages", "chunks", "codes"):
                total[k] += r[k]
    print(f"[OK] 共导入 {total['files']} 个文件，{total['chunks']} 个知识块，{total['codes']} 条报警码")


def cmd_ingest_ocr(args: argparse.Namespace) -> None:
    """路线 A：把飞桨 JSON/MD 按页切块直接入库（不解析格式，不抽报警码）。"""
    from fault_diag import ingest

    store.init_db()
    target = Path(args.path)
    if not target.exists():
        print(f"[错误] 路径不存在: {target}")
        return

    files: list[Path] = []
    if target.is_dir():
        files = sorted(
            p for p in target.rglob("*")
            if p.suffix.lower() in {".json", ".md", ".markdown"}
            and "副本" not in p.name and "copy" not in p.name.lower()
        )
    else:
        files = [target]

    total_files = total_pages = total_chunks = 0
    for f in files:
        try:
            r = ingest.ingest_ocr(f, version=args.version, equipment=args.equipment or f.parent.name)
            total_files += 1
            total_pages += r["pages"]
            total_chunks += r["chunks"]
            print(f"  [入库] {f.name}: {r['pages']}页 / {r['chunks']}块")
        except Exception as e:
            print(f"  [跳过] {f.name}: {e}")
    print(f"[OK] 共导入 {total_files} 个文件，{total_pages} 页，{total_chunks} 个知识块")
    print("     提示：这是内容级入库，RAG 语义检索可用；如需报警码精确匹配，再做 CSV 结构化导入。")


def _show_result(result: dict) -> None:
    route_map = {
        "local_code": "场景1 · 本地码表",
        "ai_search": "场景2 · 纯AI+搜索",
        "card+ai_search": "场景3 · 卡片+AI+搜索",
        "local_code+ai_search": "场景1+2 · 本地码表+AI搜索",
    }
    print(f"\n[路由] {route_map.get(result['route'], result['route'])} "
          f"| 置信度 {result['confidence']:.2f} | qa_id={result['qa_id']}")
    for info in result.get("calls", []):
        if info.get("called"):
            print(f"[AI+搜索] {info['model']} | 耗时 {info['seconds']}秒")
        elif info.get("error"):
            print(f"[AI+搜索] 调用失败：{info['error']}")
    print("-" * 60)
    # 分段展示，每段标注来源
    for b in result.get("blocks", []):
        print(f"【{b['origin_label']}】")
        print(b["content"])
        print()
    if not result.get("blocks"):
        print(result["answer"])
    print("-" * 60)


def cmd_ask(args: argparse.Namespace) -> None:
    store.init_db()
    retriever = Retriever()
    result = qa.ask(args.question, retriever)
    if "error" in result:
        print(result["error"])
        return
    _show_result(result)
    if args.feedback:
        resolved = input("该回答是否解决了你的问题？(y/n): ").strip().lower() == "y"
        corrected = "" if resolved else input("请输入正确答案（可留空）: ").strip()
        qa.feedback(result["qa_id"], resolved, corrected)
        print("[OK] 反馈已记录")


def cmd_chat(_args: argparse.Namespace) -> None:
    store.init_db()
    retriever = Retriever()
    print("AI 智能故障诊断助手（输入 exit 退出，输入 feedback 反馈上一条）")
    last_id: int | None = None
    while True:
        try:
            line = input("\n工程师> ").strip()
        except EOFError:
            break
        if not line:
            continue
        if line.lower() in {"exit", "quit"}:
            break
        if line.lower() == "feedback" and last_id:
            resolved = input("是否解决？(y/n): ").strip().lower() == "y"
            corrected = "" if resolved else input("正确答案（可留空）: ").strip()
            qa.feedback(last_id, resolved, corrected)
            print("[OK] 已记录反馈")
            continue
        result = qa.ask(line, retriever)
        if "error" not in result:
            last_id = result["qa_id"]
            _show_result(result)


def cmd_review(args: argparse.Namespace) -> None:
    store.init_db()
    # --promote ID：把某条已审核的专家修正提升为诊断卡片草稿
    if getattr(args, "promote", None):
        draft = store.feedback_to_card_draft(args.promote)
        if not draft:
            print(f"[错误] 反馈 #{args.promote} 不存在或没有专家修正内容")
            return
        fid = draft.pop("_feedback_id")
        out = config.DATA_DIR / "processed" / "诊断卡片_专家沉淀.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        cards = []
        if out.exists():
            try:
                cards = json.loads(out.read_text(encoding="utf-8"))
            except ValueError:
                cards = []
        cards.append(draft)
        out.write_text(json.dumps(cards, ensure_ascii=False, indent=2), encoding="utf-8")
        store.mark_reviewed(fid, promoted_card=draft["symptom"][:40])
        print(f"[OK] 已生成卡片草稿 → {out}")
        print("     请人工补全 设备/别名/原因/安全提醒，并把 status 改为 approved 后 import-cards 入库")
        return

    items = store.pending_reviews()
    if not items:
        print("[OK] 暂无待审核记录")
        return
    for it in items:
        print(f"\n#{it['id']} (qa_id={it['qa_id']}) 路由={it['route']} 置信度={it['confidence']:.2f}")
        print(f"  问题: {it['question']}")
        print(f"  原答案: {it['answer'][:200]}")
        if it["corrected"]:
            print(f"  人工修正: {it['corrected'][:200]}")
        print(f"  备注: {it['note']}")
    print("\n→ 审核通过后，把专家修正沉淀为卡片草稿：")
    print("  python main.py review --promote <反馈ID>")


def cmd_eval(_args: argparse.Namespace) -> None:
    store.init_db()
    retriever = Retriever()
    path = config.GOLDEN_DIR / "黄金测试集.md"
    if not path.exists():
        # DIAG_HOME 指向打包目录时没有测试集；开发机上回退到源码目录
        path = Path(__file__).resolve().parent / "data" / "golden" / "黄金测试集.md"
    if not path.exists():
        print(f"[错误] 找不到黄金测试集: {path}")
        return
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if "||" in line and not line.startswith("#"):
            q, expect = [x.strip() for x in line.split("||", 1)]
            cases.append((q, expect))
    if not cases:
        print("[错误] 黄金测试集为空")
        return
    hit = 0
    for q, expect in cases:
        result = qa.ask(q, retriever)
        text = result.get("answer", "")
        ok = expect.lower() in text.lower() or any(
            expect.lower() in s.get("code", "").lower() for s in result.get("sources", [])
        )
        hit += int(ok)
        print(f"  {'PASS' if ok else 'FAIL'} | {q[:30]:<32} | 路由={result.get('route')}")
    print(f"[结果] 命中 {hit}/{len(cases)} = {hit / len(cases):.0%}")


def cmd_stats(_args: argparse.Namespace) -> None:
    store.init_db()
    print(json.dumps(store.stats(), ensure_ascii=False, indent=2))
    if config.LLM_ENABLED:
        print(f"大模型: 已启用 ({config.LLM_MODEL})")
    else:
        print("大模型: 未配置 API Key，当前使用本地抽取式作答")
        print("  启用方式: 把 .env.example 复制为 .env 填入 DIAG_LLM_API_KEY，或运行 launcher.py --setup")


def cmd_serve(args: argparse.Namespace) -> None:
    from web.server import main as serve
    serve(args.host, args.port)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="AI 智能故障诊断 · 阶段1原型")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化数据库").set_defaults(func=cmd_init)

    pi = sub.add_parser("ingest", help="导入手册到知识库")
    pi.add_argument("--file", help="单个文件路径")
    pi.add_argument("--version", default="", help="手册版本号")
    pi.set_defaults(func=cmd_ingest)

    po = sub.add_parser("ingest-ocr", help="飞桨JSON/MD直接切块入库（通用，无需解析格式）")
    po.add_argument("path", help="飞桨 JSON/MD 文件，或包含它们的目录")
    po.add_argument("--equipment", default="", help="设备型号，默认用父目录名")
    po.add_argument("--version", default="", help="手册版本号")
    po.set_defaults(func=cmd_ingest_ocr)

    pc = sub.add_parser("import-csv", help="导入飞桨转换的结构化报警码CSV")
    pc.add_argument("csv", help="CSV 文件路径")
    pc.add_argument("--name", default="", help="入库文档名，默认用 CSV 文件名")
    pc.add_argument("--equipment", default="", help="设备型号，如 YRC1000")
    pc.add_argument("--version", default="", help="手册版本号")
    pc.set_defaults(func=cmd_import_csv)

    pcard = sub.add_parser("import-cards", help="导入诊断卡片JSON")
    pcard.add_argument("json", help="诊断卡片 JSON 文件路径")
    pcard.set_defaults(func=cmd_import_cards)

    pa = sub.add_parser("ask", help="单次问答")
    pa.add_argument("question", help="故障描述或报警码")
    # threshold 参数已移除：联网策略完全由后端按场景决定
    pa.add_argument("--feedback", action="store_true", help="问答后收集反馈")
    # 联网策略已完全由后端按场景自动决定，不再提供 --web 开关
    pa.set_defaults(func=cmd_ask)

    sub.add_parser("chat", help="交互式对话").set_defaults(func=cmd_chat)
    pr = sub.add_parser("review", help="查看待审核队列")
    pr.add_argument("--promote", type=int, help="把指定反馈ID的专家修正提升为卡片草稿")
    pr.set_defaults(func=cmd_review)
    sub.add_parser("eval", help="运行黄金测试集").set_defaults(func=cmd_eval)
    sub.add_parser("stats", help="查看统计").set_defaults(func=cmd_stats)

    ps = sub.add_parser("serve", help="启动 Web 对话界面")
    ps.add_argument("--host", default="127.0.0.1")
    ps.add_argument("--port", type=int, default=8765)
    ps.set_defaults(func=cmd_serve)
    return p


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
