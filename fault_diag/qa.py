"""问答编排：三路架构（完全抛弃 RAG 原文检索）。

设计原则——答案必须纯净，只来自三类可信来源：
  场景1 本地码表：问题含报警码且库里有 → 直接返回结构化条目，绝不联网
  场景2 AI+搜索：问题含报警码但库里没有 → 强制联网 + 模型，纯知识回答
  场景3 卡片+AI+搜索：口语化现象 → 有卡片则卡片答案 + 联网补充；无卡片则纯联网

为什么不用 RAG（BM25 检索手册原文）：
  实测检索常捞来别的品牌/系列的无关片段，这种噪声比"没答案"更糟。
  维修场景宁缺毋滥——要么本地权威答案，要么纯 AI+搜索，要么卡片+AI+搜索。

混合提问（多个码，部分命中）会同时返回多段答案，每段标注来源。
"""
from __future__ import annotations

import time
from typing import Any

from . import llm, store, websearch
from .config import WEB_DISCLAIMER
from .retrieve import Retriever, looks_like_code, extract_codes


def _source_of(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "filename": item.get("filename", ""),
        "version": item.get("version", ""),
        "page": item.get("page", 0),
        "code": item.get("code", ""),
        "score": item.get("score", 0),
    }


def _sources_tail(items: list[dict[str, Any]]) -> str:
    """本地码表答案的出处尾注。"""
    srcs = []
    for it in items:
        srcs.append(
            f"{it.get('filename','')} P{it.get('page',0)}（报警码 {it['code']}）"
            if it.get("code") else f"{it.get('filename','')} P{it.get('page',0)}"
        )
    return "\n\n> 依据来源（本地手册）：" + "；".join(dict.fromkeys(srcs))


def _local_code_block(code_hits: list[dict]) -> dict[str, Any]:
    """场景1：本地码表答案块。"""
    lines = []
    for ac in code_hits[:5]:
        lines.append(
            f"**报警码 {ac['code']}**"
            + (f"｜含义：{ac['meaning']}" if ac.get("meaning") else "")
            + (f"\n- 可能原因：{ac['cause']}" if ac.get("cause") else "")
            + (f"\n- 处理方案：{ac['solution']}" if ac.get("solution") else "")
        )
    return {
        "origin": "local",
        "origin_label": "本地手册 · 精确码表",
        "content": "\n".join(lines) + _sources_tail(code_hits[:5]),
        "sources": [_source_of(x) for x in code_hits[:5]],
    }


def _card_block(card_hits: list[dict]) -> dict[str, Any]:
    """场景3的本地卡片答案块——直接展示专家经验，不喂给模型改写。"""
    lines = ["【诊断卡片 · 专家经验】"]
    for cd in card_hits[:2]:
        lines.append(
            f"**{cd.get('symptom','')}**"
            + (f"\n- 可能原因：{cd.get('causes','')}" if cd.get("causes") else "")
            + (f"\n- 排查路径：{cd.get('procedures','')}" if cd.get("procedures") else "")
            + (f"\n- 安全提醒：{cd.get('safety','')}" if cd.get("safety") else "")
        )
    return {
        "origin": "card",
        "origin_label": "本地 · 专家诊断卡片",
        "content": "\n".join(lines),
        "sources": [{"filename": cd.get("sources", "诊断卡片"), "page": 0,
                     "code": cd.get("related_codes", ""), "score": cd.get("score", 0)}
                    for cd in card_hits[:2]],
    }


def _ai_search_block(question: str, card_contexts: list[str] | None = None,
                     detail: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    """场景2/3：联网搜索 + 模型回答块。返回 (答案块, 调用信息)。

    detail 用于说明本块是"纯AI+搜索"还是"卡片基础上补充"，便于答案标注来源。
    """
    result = websearch.answer_with_search(question, [], card_contexts)
    info = {
        "called": result["called"], "model": result["model"],
        "seconds": result["seconds"], "error": result["error"], "web": True,
    }
    prefix = ""
    if detail:
        prefix = f"【{detail}】\n"
    block = {
        "origin": "ai_search",
        "origin_label": "AI + 联网搜索",
        "content": prefix + result["answer"],
        "sources": result["sources"],
        "web_results": result["search_results"],
    }
    return block, info


def ask(question: str, retriever: Retriever) -> dict[str, Any]:
    """主入口。返回 answer（合并文本）/ blocks（分段来源）/ route / calls 等。

    联网不再由调用方控制，完全按场景自动决定：
    - 场景1（有码且命中）：不联网
    - 场景2（有码未命中）：强制联网
    - 场景3（无码口语化）：有卡片则卡片+联网，无卡片则纯联网
    """
    if not question.strip():
        return {"error": "问题为空"}

    t_start = time.time()
    calls: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    web_results: list[dict] = []

    # 提取问题里所有报警码（支持混合提问）
    codes = extract_codes(question)
    code_hits_by_code: dict[str, dict] = {}
    for code in codes:
        hits = retriever.find_code(code)
        if hits:
            code_hits_by_code[code] = hits[0]  # 完整度最高的那条

    has_code = bool(codes)
    matched = list(code_hits_by_code.values())
    unmatched = [c for c in codes if c not in code_hits_by_code]

    route = ""
    confidence = 0.0

    if has_code:
        # ===== 场景 1 / 2：报码 =====
        if matched:
            # 场景1：有命中的码 → 本地答案（永不联网）
            blocks.append(_local_code_block(matched))
            sources.extend(_source_of(x) for x in matched[:5])
            confidence = 1.0
            route = "local_code"
        if unmatched:
            # 场景2：未命中的码 → 强制联网 AI+搜索
            # 混合提问时把未命中的码单独作为查询，避免被已命中部分干扰
            sub_q = "、".join(unmatched) + " 报警代码 含义 原因 处理"
            block, info = _ai_search_block(sub_q)
            blocks.append(block)
            sources.extend(block["sources"])
            web_results.extend(block.get("web_results", []))
            calls.append(info)
            confidence = 0.0 if not matched else min(confidence, 0.0)
            route = "local_code+ai_search" if matched else "ai_search"
    else:
        # ===== 场景 3：无码口语化现象 =====
        card_hits = retriever.find_cards(question)
        if card_hits:
            # 有卡片 → 卡片答案 + 联网补充建议
            blocks.append(_card_block(card_hits))
            sources.extend(blocks[-1]["sources"])
            card_contexts = [
                f"【诊断卡片】{cd.get('symptom','')}\n"
                f"可能原因：{cd.get('causes','')}\n排查路径：{cd.get('procedures','')}"
                for cd in card_hits[:2]
            ]
            block, info = _ai_search_block(question, card_contexts,
                                           detail="AI + 联网搜索（基于专家卡片的补充建议）")
            blocks.append(block)
            sources.extend(block["sources"])
            web_results.extend(block.get("web_results", []))
            calls.append(info)
            route = "card+ai_search"
            confidence = 0.85
        else:
            # 无卡片 → 纯联网 AI+搜索
            block, info = _ai_search_block(question)
            blocks.append(block)
            sources.extend(block["sources"])
            web_results.extend(block.get("web_results", []))
            calls.append(info)
            route = "ai_search"
            confidence = 0.0

    # 合并成单一 answer 文本（供 CLI/log 使用），每段明确标注来源
    answer_parts = []
    for b in blocks:
        answer_parts.append(f"【{b['origin_label']}】\n{b['content']}")
    answer_text = "\n\n---\n\n".join(answer_parts)

    qa_id = store.log_qa(question, answer_text, route, confidence, sources)
    return {
        "qa_id": qa_id,
        "question": question,
        "answer": answer_text,
        "blocks": blocks,           # 前端分段渲染，每段带来源标注
        "route": route,
        "confidence": confidence,
        "sources": sources,
        "llm_call": calls[0] if calls else {"called": False, "model": "", "seconds": 0.0, "error": ""},
        "calls": calls,
        "web_results": web_results,
        "seconds_total": round(time.time() - t_start, 2),
    }


def feedback(qa_id: int, resolved: bool, corrected: str = "", note: str = "") -> None:
    """记录反馈。未解决或有修正 → 进入待审核队列，供知识库更新与下轮微调。"""
    store.add_feedback(qa_id, resolved, corrected, note)
