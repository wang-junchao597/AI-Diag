"""检索层：只做两类精确召回，不做 RAG 原文检索。

本系统刻意不用 BM25/向量检索手册原文——实测这类检索常捞来别的品牌/系列的
无关片段，噪声比"没答案"更糟。维修场景宁缺毋滥。

保留两类召回：
  1. 结构化报警码：码值精确匹配，命中即本地权威答案（场景1）
  2. 诊断卡片：现象/别名/关联码匹配，专家审核过的经验（场景3）

问题里的码提取（extract_codes）用于混合提问判定：一次报多个码时，
命中的走本地、未命中的走 AI+搜索，两段答案分别返回。
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from . import store

STOP = set("的了和与或在是有及为对中上下请问一下这个那个帮我设备机器请问故障问题怎么处理如何为什么".strip())

# 泛词：出现在大量卡片里，不能作为"命中"依据（否则"母线电压"会误命中"电池电压"）
GENERIC = {
    "电压", "电流", "报警", "故障", "电机", "伺服", "机器", "设备", "过低", "过高",
    "异常", "错误", "过载", "发烫", "温升", "振动", "异响", "声音", "处理", "检查",
    "报警码", "代码", "驱动", "马达", "系统", "问题", "什么", "怎么",
}

# 报警码形态：
# - CODE_LIKE：宽松，判断问题里"是否含码"（含纯数字）
# - CODE_TOKEN：严格，提取具体码值（要求两侧非字母数字）
CODE_LIKE = re.compile(
    r"(?:^|[^A-Za-z0-9])[A-Za-z]{1,5}[._-]?\d{2,5}[A-Za-z]?(?:$|[^A-Za-z0-9])"
)
CODE_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:[A-Za-z]{1,8}[-_.]?\d{1,5}[A-Za-z]?|\d{2,5})"
    r"(?![A-Za-z0-9])"
)


def tokenize(text: str) -> list[str]:
    """轻量双语分词：英文/数字按词，中文按字符 2-gram。供诊断卡片召回用。"""
    parts = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text.lower())
    tokens: list[str] = []
    for p in parts:
        if re.match(r"[a-z0-9]", p):
            if len(p) >= 2 and p not in STOP:
                tokens.append(p)
        else:
            tokens.append(p)  # 单字，由后续 bigram 组合
    bigrams = [a + b for a, b in zip(tokens, tokens[1:])
               if re.match(r"[\u4e00-\u9fff]", a) and re.match(r"[\u4e00-\u9fff]", b)]
    return tokens + bigrams


def looks_like_code(question: str) -> bool:
    """问题里是否含报警码形态的符号。"""
    return bool(CODE_LIKE.search(question))


def extract_codes(question: str) -> list[str]:
    """提取问题中出现的所有报警码（去重、保序）。

    支持字母码（E101 / SRVO-001 / AL.05 / KSS15058）和纯数字码（0010 / 01）。
    排除年份（2024）和普通英文单词。
    """
    found: list[str] = []
    for m in CODE_TOKEN.finditer(question):
        t = m.group(0).upper()
        if re.fullmatch(r"(?:19|20)\d{2}", t):
            continue
        if t not in found:
            found.append(t)
    return found


class Retriever:
    def __init__(self) -> None:
        self.codes = store.all_alarm_codes()
        self.cards = store.all_diag_cards()

    def find_code(self, query: str) -> list[dict[str, Any]]:
        """报警码精确匹配。同一码多本手册都有时，完整度高的排前面。"""
        q = query.upper()
        hits = []
        for ac in self.codes:
            code = ac.get("code", "").upper()
            if not code:
                continue
            if re.search(rf"(?<![A-Z0-9]){re.escape(code)}(?![A-Z0-9])", q):
                item = dict(ac)
                item["score"] = 1.0
                richness = sum(len(str(item.get(k, "") or ""))
                               for k in ("cause", "solution", "meaning"))
                trusted = ("飞桨" in str(item.get("filename", ""))
                           or "报警代码表" in str(item.get("filename", "")))
                item["_rank"] = (1 if trusted else 0, richness)
                hits.append(item)
        hits.sort(key=lambda x: x["_rank"], reverse=True)
        for h in hits:
            h.pop("_rank", None)
        return hits

    def find_cards(self, query: str, top_k: int = 2) -> list[dict[str, Any]]:
        """诊断卡片召回——只在症状/别名/关联码的核心词命中时才返回。

        严格门槛：必须命中长度>=2的实词或关联码，避免"过载/发热"这类通用词
        把无关问题误召回。
        """
        if not self.cards:
            return []
        q_lower = query.lower()
        q_tokens = set(tokenize(query))
        scored: list[tuple[int, dict[str, Any]]] = []
        for card in self.cards:
            core_text = " ".join([
                card.get("symptom", ""), card.get("aliases", ""),
                card.get("related_codes", ""),
            ])
            core_tokens = [t for t in tokenize(core_text)
                           if len(t) >= 2 and t not in STOP and t not in GENERIC]
            overlap = [t for t in core_tokens if t in q_tokens and t not in GENERIC]
            code_hit = any(
                c.strip().lower() and c.strip().lower() in q_lower
                for c in card.get("related_codes", "").split(",")
            )
            if not overlap and not code_hit:
                continue
            item = dict(card)
            item["score"] = round(min(1.0, 0.7 + 0.1 * len(overlap)), 4)
            scored.append((len(overlap) + (2 if code_hit else 0), item))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [item for _, item in scored[:top_k]]
