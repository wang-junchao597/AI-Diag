"""数据入库：飞桨 OCR 结果/文本 → 语义切分 → 报警码抽取 → 写入数据库。

设计要点（决定 RAG 效果上限）：
1. 按页解析，保留页码，答案可溯源到「手册 + 版本 + 页码」。
2. 报警码表格单独抽成结构化记录（精确匹配远胜于向量模糊检索）。
3. 切分时按标题/空行优先断句，块之间保留重叠，避免切断完整维修步骤。

【PDF 处理策略：本模块不直接读 PDF】
已彻底弃用 PyMuPDF/pypdf 直读 PDF——实测直抽会产生大量空壳报警码，
维修场景宁缺毋滥。PDF 必须先经飞桨 PaddleOCR-VL 解析成 JSON/MD 放 data/ocr/，
再走 ingest-ocr（内容级）或 convert_paddleocr.py → import-csv（结构化）。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import store
from .config import CHUNK_OVERLAP, CHUNK_SIZE

def _read_plain(path: Path) -> list[tuple[int, str]]:
    """纯文本/Markdown 按 【第N页】 或 --- 分页标记切页，否则整篇记为第1页。"""
    text = path.read_text(encoding="utf-8", errors="ignore")
    if re.search(r"(?m)^#{0,3}\s*第\s*\d+\s*页", text) or "\n---\n" in text:
        parts = re.split(r"(?m)^#{0,3}\s*第\s*(\d+)\s*页.*$|\n---\n", text)
        pages: list[tuple[int, str]] = []
        current = 1
        i = 0
        while i < len(parts):
            token = parts[i]
            if token is None:
                i += 1
                continue
            if token.strip().isdigit():
                current = int(token.strip())
                i += 1
                continue
            if token.strip():
                pages.append((current, token.strip()))
            i += 1
        return pages or [(1, text)]
    return [(1, text)]


def load_pages(path: Path) -> list[tuple[int, str]]:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".markdown"}:
        return _read_plain(path)
    if suffix == ".json":
        return _read_paddleocr_json(path)
    if suffix == ".pdf":
        raise ValueError(
            "不直接解析 PDF。请先用飞桨 PaddleOCR-VL 转成 JSON/MD 放 data/ocr/，\n"
            "再执行 python main.py ingest-ocr \"data/ocr/xxx.json\""
        )
    raise ValueError(f"不支持的文件类型: {suffix}（支持飞桨 .json / .txt / .md）")


def _read_paddleocr_json(path: Path) -> list[tuple[int, str]]:
    """读取飞桨 PaddleOCR-VL 的 JSON：每页 markdown.text，保留真实页码。

    这是「路线 A 内容级入库」的核心——不解析报警码表格，只把版面识别后的
    纯文本按页取出来，任何厂家的格式都能直接切块入库供 RAG 检索。
    """
    import json

    data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    pages: list[tuple[int, str]] = []
    if isinstance(data, list):
        for i, item in enumerate(data):
            if not isinstance(item, dict):
                continue
            md = item.get("markdown") or {}
            text = md.get("text", "") if isinstance(md, dict) else str(md)
            if text and text.strip():
                pages.append((i + 1, text))
    elif isinstance(data, dict):
        # 兜底：某些版本 JSON 顶层是 {pages:[...]}
        for key in ("pages", "results", "data"):
            if isinstance(data.get(key), list):
                return _read_paddleocr_json_from_list(data[key])
        text = str(data.get("markdown", "") or data.get("text", ""))
        if text.strip():
            pages.append((1, text))
    if not pages:
        raise ValueError(f"JSON 中未找到可入库的文本: {path.name}")
    return pages


def _read_paddleocr_json_from_list(items: list) -> list[tuple[int, str]]:
    pages: list[tuple[int, str]] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        md = item.get("markdown") or {}
        text = md.get("text", "") if isinstance(md, dict) else str(md)
        if text and text.strip():
            pages.append((i + 1, text))
    return pages


def detect_scanned(pages: list[tuple[int, str]]) -> bool:
    """文本极少视为扫描版，需要 OCR。"""
    total = sum(len(t.strip()) for _, t in pages)
    return total < 50 * max(1, len(pages))


# ---------- 语义切分 ----------

def split_chunks(pages: list[tuple[int, str]], chunk_size: int = CHUNK_SIZE,
                 overlap: int = CHUNK_OVERLAP) -> list[dict[str, Any]]:
    """按页切分；页内优先按标题/空行分段，短段合并到目标长度，长段重叠滑窗。"""
    chunks: list[dict[str, Any]] = []
    for page_no, text in pages:
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n(?=#{1,4}\s|\d+[\.、]\s)", text) if p.strip()]
        buf = ""
        section = ""
        for para in paragraphs:
            head = re.match(r"^(#{1,4}\s*)?(\d+(?:\.\d+)*[\.、\s]*)?(.{2,30})$", para)
            if head and len(para) < 40:
                section = para.strip("# ")
            # 表格行独立成块：一个报警码一行，检索时能精确命中单条，而非整张大表
            lines = para.splitlines()
            if sum(1 for ln in lines if "|" in ln and _find_code(ln)) >= 2:
                if buf:
                    chunks.append(_make_chunk(page_no, section, buf))
                    buf = ""
                for ln in lines:
                    if ln.strip():
                        chunks.append(_make_chunk(page_no, section, ln.strip()))
                continue
            if len(buf) + len(para) + 1 <= chunk_size:
                buf = f"{buf}\n{para}".strip()
            else:
                if buf:
                    chunks.append(_make_chunk(page_no, section, buf))
                if len(para) > chunk_size:
                    for start in range(0, len(para), chunk_size - overlap):
                        part = para[start:start + chunk_size]
                        chunks.append(_make_chunk(page_no, section, part))
                        if start + chunk_size >= len(para):
                            break
                    buf = ""
                else:
                    buf = para
        if buf:
            chunks.append(_make_chunk(page_no, section, buf))
    return chunks


def _make_chunk(page: int, section: str, content: str) -> dict[str, Any]:
    return {"page": page, "section": section, "content": content.strip()}


# ---------- 对外入口 ----------

def ingest_file(path: str | Path, version: str = "", equipment: str = "") -> dict[str, int]:
    """导入单个文本文件（.txt/.md/.json）：只切块入库，不抽报警码。

    报警码精确匹配一律走飞桨 CSV → import-csv，避免朴素抽码产生空壳数据。
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(str(path))
    pages = load_pages(path)
    chunks = split_chunks(pages)
    doc_id = store.add_document(path.name, version, equipment, len(pages))
    n_chunks = store.add_chunks(doc_id, chunks)
    return {"pages": len(pages), "chunks": n_chunks, "codes": 0}


def ingest_ocr(path: str | Path, version: str = "", equipment: str = "") -> dict[str, int]:
    """路线 A：飞桨 JSON/MD 内容级入库（ingest_file 的别名，保留命令兼容）。

    只做「文本 → 知识块」，任何厂家格式都能安全入库供 RAG 检索。
    结构化精确匹配是可选增强，走 convert_paddleocr.py → import-csv。
    """
    return ingest_file(path, version=version, equipment=equipment or "OCR解析")


# 入库时跳过的目录名（软件开发包、破解文件、示例代码等，不是设备手册）
EXCLUDE_DIR_KEYWORDS = (
    "motoplus", "破解", "crack", "samples", "sample_code", "dotnetfx",
    "windowsinstaller", "sentineldriver", "telnet", "安装包", "driver",
)


def is_excluded(path: Path) -> bool:
    """判断文件是否位于应排除的目录中。"""
    for parent in path.parents:
        name = parent.name.lower()
        if any(kw in name for kw in EXCLUDE_DIR_KEYWORDS):
            return True
    return False


def ingest_directory(dir_path: str | Path, version: str = "") -> dict[str, Any]:
    """批量导入目录下所有支持的文件，自动跳过非手册目录。"""
    root = Path(dir_path)
    files = sorted(
        p for p in root.rglob("*")
        if p.suffix.lower() in {".txt", ".md", ".markdown", ".json"}
        and not is_excluded(p)
        and "副本" not in p.name
        and "copy" not in p.name.lower()
    )
    total: dict[str, Any] = {"files": 0, "pages": 0, "chunks": 0, "codes": 0, "details": []}
    for f in files:
        try:
            r = ingest_file(f, version=version, equipment=f.parent.name)
            total["files"] += 1
            total["pages"] += r["pages"]
            total["chunks"] += r["chunks"]
            total["codes"] += r["codes"]
            total["details"].append({"file": f.name, **r})
        except Exception as e:  # 单文件失败不影响整批
            total["details"].append({"file": f.name, "error": str(e)})
    return total
