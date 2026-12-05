#!/usr/bin/env python3
"""开源发布前检查：扫描密钥、个人路径、客户运行痕迹与受版权保护的数据。

用法：
  python tools/release_check.py                 # 只检查并打印报告
  python tools/release_check.py --strict        # 有问题时退出码 1（适合 CI）
  python tools/release_check.py --clean-dist    # 额外清理交付目录里的 .env 与启动日志
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PATTERNS = {
    "API 密钥": re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    "个人用户目录": re.compile(r"(?:C:[/\\]Users[/\\])[^/\s\\\"']+", re.I),
    "开发机绝对路径": re.compile(r"D:[/\\]AI智能故障诊断"),
    "邮箱": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "手机号": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "带签名的外链": re.compile(r"https?://[^\s)\"']+\?(?:[^&\s]*)(?:token|key|sign|auth)=[^\s)\"']+", re.I),
}
SKIP_DIRS = ("data/raw", "data/ocr", "build", "dist/诊断助手/_internal", "__pycache__")
SKIP_SUFFIX = {".db", ".pdf", ".pyc", ".exe", ".dll", ".zip", ".png", ".jpg", ".jpeg", ".gif"}
FORBIDDEN_FILES = (
    "data/diag.db",
    "dist/诊断助手/.env",
    "dist/诊断助手/启动日志.txt",
    ".idea",
)


def masked(pattern_name: str, text: str) -> str:
    if pattern_name == "API 密钥":
        return re.sub(r"sk-([A-Za-z0-9_-]{4})[A-Za-z0-9_-]*", r"sk-\1***", text)
    if pattern_name == "手机号":
        return re.sub(r"(1[3-9]\d)\d+", r"\1****", text)
    return text


def scan() -> dict[str, list[tuple[str, int, str]]]:
    hits: dict[str, list[tuple[str, int, str]]] = {name: [] for name in PATTERNS}
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT).as_posix()
        if any(rel.startswith(d + "/") for d in SKIP_DIRS):
            continue
        if path.suffix.lower() in SKIP_SUFFIX:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pattern in PATTERNS.items():
                if pattern.search(line):
                    hits[name].append((rel, lineno, masked(name, line.strip()[:160])))
    return hits


def clean_dist() -> None:
    for rel in ("dist/诊断助手/.env", "dist/诊断助手/启动日志.txt"):
        path = ROOT / rel
        if path.exists():
            path.unlink()
            print(f"  [清理] 已删除 {rel}")


def main() -> None:
    ap = argparse.ArgumentParser(description="开源发布前敏感信息检查")
    ap.add_argument("--strict", action="store_true", help="发现问题时退出码 1")
    ap.add_argument("--clean-dist", action="store_true", help="清理交付目录中的密钥与日志")
    args = ap.parse_args()

    if args.clean_dist:
        print("=== 清理交付目录 ===")
        clean_dist()

    print("=== 敏感内容扫描 ===")
    hits = scan()
    total = 0
    for name, items in hits.items():
        print(f"{name}: {len(items)} 处")
        for rel, lineno, line in items[:20]:
            print(f"  {rel}:{lineno}: {line}")
        if len(items) > 20:
            print(f"  ... 另有 {len(items) - 20} 处")
        total += len(items)

    print("\n=== 不应出现在开源仓库的文件 ===")
    for rel in FORBIDDEN_FILES:
        path = ROOT / rel
        state = "存在（需处理）" if path.exists() else "不存在（OK）"
        print(f"  {rel}: {state}")

    print(f"\n==> 共发现 {total} 处敏感内容。")
    if args.strict and (total or any((ROOT / r).exists() for r in FORBIDDEN_FILES)):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
