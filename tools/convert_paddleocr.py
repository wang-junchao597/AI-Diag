"""把飞桨 PaddleOCR-VL 的 JSON/MD 输出转成结构化报警码 CSV。

【维护策略：解析器已冻结，不再为新厂家版式新增解析函数】
已覆盖三种版式（表格型/标题型/标题+表格型），足以应对常见品牌。
新厂家出现新格式时，不再往本文件加解析器——代码会越来越臃肿且难维护。
正确做法见 docs/知识库建设与数据导入手册.md：
  ① 路线 A（ingest-ocr）内容级入库保底——任何格式都能吃
  ② 值得精确匹配的手册，人工整理 CSV 后 import-csv（质量最高）
  ③ 实在没辙才用 tools/ingest_any_format.py 大模型初抽 + 人工抽检
只有某版式高频出现且人工成本明显过高时，才考虑新增解析器。

设计目标：
- 通用：支持三种飞桨版式（表格型/标题型/标题+表格型），自动检测产出最多的那种。
- 保真：合并单元格（报警号只在首行）向下填充，每个"原因-对策"子行独立成条。
- 溯源：优先从 JSON 取页码；只有 MD 时用行号附近线索兜底。
- 零依赖：标准库 html.parser 解析表格，不需要 pandas/bs4。

用法：
  python tools/convert_paddleocr.py --input "xxx.json" --out data/processed/yyy.csv
  python tools/convert_paddleocr.py --input "xxx.md"   --out data/processed/yyy.csv
  python tools/convert_paddleocr.py --input "xxx.json" --preview 20   # 只预览不落盘
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 表头同义词：命中任一词即认为是"报警码表"
# 注意：台达用"异警"代替"报警"，三菱用"异常"，都收进来
CODE_HEADERS = ("报警编号", "报警代码", "报警码", "故障代码", "故障码", "错误代码",
                "异警代码", "异警编号", "异常代码", "异常代号",
                "error code", "alarm code", "alarm no", "code")
MEANING_HEADERS = ("报警名称", "报警内容", "故障名称", "异警名称", "异警内容",
                   "名称", "内容", "description", "meaning")
CAUSE_HEADERS = ("原因", "可能原因", "异警原因", "异常原因", "cause", "reason")
SOLUTION_HEADERS = ("对策", "处理", "处理措施", "排除方法", "措施",
                    "异警处置", "异警检查", "处置", "排除", "solution", "action", "remedy")
SUBCODE_HEADERS = ("子代码", "子码", "subcode")


class TableParser(HTMLParser):
    """解析 <table> 为二维文本网格。"""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._table: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            text = re.sub(r"\s+", " ", html.unescape("".join(self._cell))).strip()
            self._row.append(text)
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            if any(c for c in self._row):
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            if self._table:
                self.tables.append(self._table)
            self._table = None


def _match(header: str, keywords: tuple[str, ...]) -> bool:
    h = header.strip().lower()
    return any(k in h for k in keywords)


def _classify_header(row: list[str]) -> dict[str, int] | None:
    """识别表头行，返回 {字段名: 列索引}。"""
    mapping: dict[str, int] = {}
    for i, cell in enumerate(row):
        if not cell:
            continue
        groups = (
            ("code", CODE_HEADERS),
            ("meaning", MEANING_HEADERS),
            ("cause", CAUSE_HEADERS),
            ("solution", SOLUTION_HEADERS),
            ("subcode", SUBCODE_HEADERS),
        )
        for name, keys in groups:
            if name not in mapping and _match(cell, keys):
                mapping[name] = i
                break
    if "code" not in mapping:
        return None
    # 至少要有"含义"或"对策"之一，避免把普通表格当报警码表
    if not ({"meaning", "solution"} & set(mapping)):
        return None
    return mapping


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


def parse_tables(text: str, page: int = 0) -> list[dict[str, Any]]:
    """从一段文本（含 HTML table）中抽取报警码记录。"""
    parser = TableParser()
    parser.feed(text)
    records: list[dict[str, Any]] = []
    for table in parser.tables:
        if not table:
            continue
        mapping = _classify_header(table[0])
        if not mapping:
            continue
        col_code = mapping["code"]
        col_mean = mapping.get("meaning")
        col_cause = mapping.get("cause")
        col_sol = mapping.get("solution")
        col_sub = mapping.get("subcode")
        width = max(len(r) for r in table)

        # 合并单元格向下填充：报警号/名称/内容/子代码
        fill_cols = [c for c in (col_code, col_mean, col_sub) if c is not None]
        last: dict[int, str] = {}
        for row in table[1:]:
            row = row + [""] * (width - len(row))
            for c in fill_cols:
                if row[c]:
                    last[c] = row[c]
                else:
                    row[c] = last.get(c, "")

            code = _clean(row[col_code])
            cause = _clean(row[col_cause]) if col_cause is not None else ""
            solution = _clean(row[col_sol]) if col_sol is not None else ""
            meaning = _clean(row[col_mean]) if col_mean is not None else ""
            subcode = _clean(row[col_sub]) if col_sub is not None else ""

            # 跳过表头重复行与完全空行
            if not code or _match(code, CODE_HEADERS):
                continue
            # 码值合法性：2~8 位字母数字（可含 . - _ / :），排除超长说明文本。
            # 真实报警码：0010 / SRVO-001 / AL.10 / E101 / SEW 的两位码 01 / 17-24。
            # 注意：能走到这里说明表头已被 _classify_header 判定为报警码表，
            # 所以两位纯数字（SEW 的 00~99）是合法码，不再一律过滤。
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,7}", code):
                continue
            # 排除明显是中文说明/动作词被误当码的情况（如列错位导致的"立即关停"）
            if re.search(r"[\u4e00-\u9fff]", code):
                continue
            # 一个报警号下可能有多个"原因-对策"子行；每条都产出，
            # 但要求原因或对策至少一个非空，避免生成空壳记录。
            if not cause and not solution:
                continue
            records.append({
                "code": code,
                "meaning": meaning,
                "cause": cause,
                "solution": solution,
                "subcode": subcode,
                "page": page,
                "raw_line": (meaning + " | " + cause + " | " + solution)[:500],
            })
    return records


# 标题式报警码：#### SRVO-001 操作面盘紧急停止 / #### INTP-100 系统错误
HEADING_CODE = re.compile(r"^#{3,6}\s+([A-Za-z]{2,8}-\d{2,4})\b\s*(.*)$")
CAUSE_MARK = re.compile(r"^\[原因\]\s*(.*)$")
SOLUTION_MARK = re.compile(r"^\[对策\]\s*(.*)$")


def parse_headings(text: str, page: int = 0) -> list[dict[str, Any]]:
    """解析标题式报警码条目（FANUC 版式）。

    格式：
        #### SRVO-001 操作面盘紧急停止
        [原因] ...
        [对策] ...
    一个标题开启一条记录，遇到下一个标题或普通章节标题时结束。
    """
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    mode = ""
    for raw in text.splitlines():
        line = raw.strip()
        m = HEADING_CODE.match(line)
        if m:
            if current and (current.get("cause") or current.get("solution")):
                records.append(current)
            current = {
                "code": m.group(1),
                "meaning": _clean(m.group(2)),
                "cause": "", "solution": "", "subcode": "", "page": page,
            }
            mode = ""
            continue
        if current is None:
            continue
        # 遇到新的（非报警码）标题，结束当前条目
        if line.startswith("#"):
            if current.get("cause") or current.get("solution"):
                records.append(current)
            current, mode = None, ""
            continue
        cm = CAUSE_MARK.match(line)
        sm = SOLUTION_MARK.match(line)
        if cm:
            current["cause"] = _clean(cm.group(1))
            mode = "cause"
        elif sm:
            current["solution"] = _clean(sm.group(1))
            mode = "solution"
        elif line and mode:
            # 续行：拼到当前字段（限制长度避免把后续章节吞进来）
            key = "cause" if mode == "cause" else "solution"
            if len(current[key]) < 600:
                current[key] = (current[key] + " " + _clean(line))[:600]
    if current and (current.get("cause") or current.get("solution")):
        records.append(current)
    for r in records:
        r["raw_line"] = (r["meaning"] + " | " + r["cause"] + " | " + r["solution"])[:500]
    return records


# 标题+表格混合版式（台达 ASDA-A2）：
#   ##### AL002：过电压
#   <table><tr><td>异警原因</td><td>异警检查</td><td>异警处置</td></tr>...</table>
HEADING_ALARM = re.compile(r"^#{2,6}\s*([A-Za-z]{1,4}\d{2,5})\s*[：:]\s*(.*)$")
DIV_ALARM = re.compile(r"([A-Za-z]{1,4}\d{2,5})\s*[：:]\s*([^<]{1,60})")


def parse_heading_table(text: str, page: int = 0) -> list[dict[str, Any]]:
    """解析「报警码标题 + 紧随表格」版式（台达 ASDA 系列）。

    每个标题开启一个报警码，标题后的第一个表格按列抽取：
    - 原因列 = 异警原因 / 原因
    - 对策列 = 异警处置 / 处置（有"异警检查"列时并入原因，因为它是排查线索）
    表格的每一行产出一条记录（一个码可能有多条原因-对策）。
    """
    lines = text.splitlines()
    records: list[dict[str, Any]] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        m = HEADING_ALARM.match(line) or DIV_ALARM.search(line)
        if not m:
            i += 1
            continue
        code, meaning = m.group(1), _clean(m.group(2))
        # 从当前行往后找最近的 <table>...</table>（限定在下一个码标题之前）
        j = i + 1
        table_html = ""
        while j < len(lines) and j < i + 30:
            nxt = lines[j].strip()
            if nxt.startswith("#") and HEADING_ALARM.match(nxt):
                break
            if "<table" in nxt:
                # 表格可能跨多行，收集到 </table>
                buf = []
                while j < len(lines) and j < i + 40:
                    buf.append(lines[j])
                    if "</table>" in lines[j]:
                        break
                    j += 1
                table_html = "\n".join(buf)
                break
            j += 1
        if table_html:
            parser = TableParser()
            parser.feed(table_html)
            for table in parser.tables:
                if len(table) < 2:
                    continue
                head = table[0]
                col_cause = next((k for k, h in enumerate(head) if _match(h, CAUSE_HEADERS)), None)
                col_sol = next((k for k, h in enumerate(head)
                                if any(x in h for x in ("处置", "处理措施", "solution", "remedy"))), None)
                col_check = next((k for k, h in enumerate(head) if "检查" in h), None)
                if col_cause is None and col_sol is None:
                    continue
                for row in table[1:]:
                    cause = _clean(row[col_cause]) if col_cause is not None and col_cause < len(row) else ""
                    solution = _clean(row[col_sol]) if col_sol is not None and col_sol < len(row) else ""
                    check = _clean(row[col_check]) if col_check is not None and col_check < len(row) else ""
                    if check:
                        cause = (cause + "；检查：" + check).strip("；")[:400]
                    if not cause and not solution:
                        continue
                    records.append({
                        "code": code, "meaning": meaning, "cause": cause,
                        "solution": solution, "subcode": "", "page": page,
                        "raw_line": (meaning + " | " + cause + " | " + solution)[:500],
                    })
            i = j + 1
        else:
            i += 1
    return records


def load_pages(path: Path) -> list[tuple[int, str]]:
    """统一载入为 [(页码, 文本)]。JSON 取每页 markdown.text，MD 整体作为第 0 页。"""
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        pages: list[tuple[int, str]] = []
        if isinstance(data, list):
            for i, item in enumerate(data):
                if not isinstance(item, dict):
                    continue
                md = item.get("markdown") or {}
                text = md.get("text", "") if isinstance(md, dict) else str(md)
                if text:
                    pages.append((i + 1, text))
        return pages
    if path.suffix.lower() in (".md", ".markdown", ".txt"):
        return [(0, path.read_text(encoding="utf-8", errors="ignore"))]
    raise ValueError(f"不支持的格式: {path.suffix}（仅 .json/.md/.txt）")


def convert(path: Path, dedupe: bool = True) -> list[dict[str, Any]]:
    all_records: list[dict[str, Any]] = []
    for page, text in load_pages(path):
        # 同一页里多种版式可能并存：各抽一次，取产出最多的那种（避免噪声混入）
        # ①普通表格型 ②标题段落型(FANUC) ③标题+表格型(台达ASDA)
        candidates = [
            parse_tables(text, page),
            parse_headings(text, page),
            parse_heading_table(text, page),
        ]
        all_records.extend(max(candidates, key=len))
    if dedupe:
        seen: set[tuple[str, str, str, int]] = set()
        unique: list[dict[str, Any]] = []
        for r in all_records:
            key = (r["code"], r["cause"], r["solution"], r["page"])
            if key in seen:
                continue
            seen.add(key)
            unique.append(r)
        all_records = unique
    return all_records


def main() -> None:
    ap = argparse.ArgumentParser(description="飞桨 PaddleOCR-VL 输出 → 结构化报警码 CSV")
    ap.add_argument("--input", required=True, help="PaddleOCR 输出的 .json 或 .md")
    ap.add_argument("--out", help="输出 CSV 路径，默认 data/processed/同名.csv")
    ap.add_argument("--preview", type=int, default=0, help="只预览前 N 条，不写文件")
    ap.add_argument("--no-dedupe", action="store_true", help="不去重")
    args = ap.parse_args()

    src = Path(args.input)
    if not src.exists():
        ap.error(f"文件不存在: {src}")

    records = convert(src, dedupe=not args.no_dedupe)
    print(f"[OK] 识别报警码记录 {len(records)} 条（来源 {src.name}）")
    if records:
        codes = sorted({r["code"] for r in records})
        print(f"     不同报警码 {len(codes)} 个，示例: {codes[:12]}")

    if args.preview:
        for r in records[:args.preview]:
            print(f"  P{r['page']:>3} {r['code']:10} | {r['meaning'][:22]:22} "
                  f"| 原因={r['cause'][:20]:20} | 对策={r['solution'][:24]}")
        return

    out = Path(args.out) if args.out else ROOT / "data" / "processed" / (src.stem + "_报警码.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    fields = ["code", "meaning", "cause", "solution", "subcode", "page", "raw_line"]
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(records)
    print(f"[OK] 已写入 {out} ({out.stat().st_size / 1024:.1f} KB)")


if __name__ == "__main__":
    main()
