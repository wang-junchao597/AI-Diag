"""联网核查：DeepSeek Search API（默认关闭，操作者显式开启才调用）。

与"联网工具"的区别：
- 联网工具：模型自己决定搜不搜、带引用回答，但客户端难以插入免责声明、无法限定域名
- Search API：客户端先搜，自己审核来源，再把结果喂给模型，可精确控制提示词和免责声明 ← 本模块采用

流程：问题 → Search API 拿结构化结果 → 过滤权威来源 → 让模型综合（带本地知识） → 附网络来源+免责声明
计费：5 元 / 1000 次成功请求（无结果不计费）
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import llm
from .config import (
    SEARCH_BASE_URL, SEARCH_COUNT, SEARCH_TIMEOUT,
    WEB_DISCLAIMER, get_api_key, is_llm_enabled,
)

MIN_RERANK_SCORE = 1.0  # 低于此分的结果丢弃，减少论坛噪声

# 最近一次搜索的失败原因（供上层展示具体错误，而非笼统的"未找到结果"）
last_error: str = ""


def search(query: str, count: int = SEARCH_COUNT, site: str = "") -> list[dict]:
    """调用 DeepSeek Search API，返回清洗后的结果列表。失败返回空列表（不抛异常）。"""
    global last_error
    last_error = ""
    api_key = get_api_key()
    if not api_key:
        last_error = "未配置 API Key，请双击「重置API密钥.bat」填写"
        return []
    q = query[:128]
    if site:
        q = f"{q} site:{site}"
    payload = {
        "query": q,
        "count": count,
        "need_content": False,
        "ori_question": query[:128],
    }
    url = SEARCH_BASE_URL.rstrip("/") + "/tools/search"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=SEARCH_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        results = data.get("results", [])
    except urllib.error.HTTPError as e:
        detail = "API Key 无效或额度不足" if e.code in (401, 402, 403) else f"HTTP {e.code}"
        last_error = f"联网搜索失败：{detail}"
        print(f"[联网搜索失败] {last_error}")
        return []
    except (urllib.error.URLError, KeyError, ValueError, TimeoutError) as e:
        last_error = f"联网搜索失败：{e}"
        print(f"[联网搜索失败] {last_error}")
        return []

    cleaned = []
    for r in results:
        try:
            score = float(r.get("rerank_score", 0))
        except (TypeError, ValueError):
            score = 0.0
        if score < MIN_RERANK_SCORE:
            continue
        cleaned.append({
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "summary": r.get("summary", "") or r.get("snippet", ""),
            "site": r.get("site_name", "") or "",
            "authority": r.get("authority", 0),
            "score": score,
        })
    return cleaned


NET_SYSTEM_PROMPT = """你是设备维修专家。现在有两类信息：系统检索的本地手册内容，以及刚刚从网络检索到的公开资料。

规则：
1. 本地手册优先；网络资料只作为补充或交叉验证。
2. 网络资料质量参差，只采用其中明确、可交叉印证的内容；矛盾或不确定的地方要指出。
3. 回答开头写：【联网核查结果】，简洁分点，最多 5 点。
4. 涉及带电/拆防护罩/动力部件，必须提醒断电挂牌。
5. 不要说"你提供的资料"——操作者只提交了一个问题，资料都是系统检索的。
6. 末尾列出采用的网络来源（序号+站点名），不要编造 URL。"""


def answer_with_search(question: str, local_contexts: list[str],
                       card_contexts: list[str] | None = None) -> dict:
    """联网核查主入口：搜索 → 组装 → 模型综合 → 附来源与免责声明。

    返回 dict: {answer, sources, search_results, called, model, seconds, error}
    """
    import time

    out: dict = {
        "answer": "", "sources": [], "search_results": [],
        "called": False, "model": "", "seconds": 0.0, "error": "",
    }
    results = search(question)
    out["search_results"] = results
    if not results:
        reason = last_error or "联网未返回有效结果"
        out["error"] = reason
        out["answer"] = f"联网核查失败：{reason}。请检查 API Key 是否有效、网络是否通畅。" + WEB_DISCLAIMER
        return out

    if not is_llm_enabled():
        # 没配大模型时，直接把网络摘要列出来（仍带免责声明）
        lines = ["【联网核查结果】"]
        for i, r in enumerate(results[:3], 1):
            lines.append(f"{i}. {r['title']}（{r['site']}）：{r['summary'][:200]}")
        lines += ["", WEB_DISCLAIMER]
        out["answer"] = "\n".join(lines)
        out["sources"] = [{"title": r["title"], "url": r["url"], "site": r["site"]} for r in results[:3]]
        return out

    net_blocks = "\n\n".join(
        f"[网络{i + 1}] {r['title']}（{r['site']}，权威性{r['authority']}）\n{r['summary']}"
        for i, r in enumerate(results)
    )
    local_blocks = "\n\n".join(f"[手册片段{i + 1}]\n{c}" for i, c in enumerate(local_contexts[:3]))
    card_blocks = "\n\n".join(card_contexts or [])
    user = (
        "【本地手册内容】\n" + (local_blocks or "（无）")
        + "\n\n【诊断卡片】\n" + (card_blocks or "（无）")
        + "\n\n【网络检索结果】\n" + net_blocks
        + "\n\n【操作者问题】\n" + question
    )
    t0 = time.time()
    generated = llm._chat([
        {"role": "system", "content": NET_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ], temperature=0.1)
    out["seconds"] = round(time.time() - t0, 2)
    out["model"] = llm.LLM_MODEL
    out["called"] = generated is not None
    if generated:
        answer = generated
        if "依据来源" not in answer:
            src_lines = [f"{i}. {r['site'] or r['title']}" for i, r in enumerate(results[:3], 1)]
            answer += "\n\n依据来源（网络）：" + "；".join(src_lines)
        answer += "\n\n" + WEB_DISCLAIMER
        out["answer"] = answer
    else:
        out["error"] = "大模型调用失败，仅展示网络摘要"
        lines = ["【联网核查结果】"]
        for i, r in enumerate(results[:3], 1):
            lines.append(f"{i}. {r['title']}（{r['site']}）：{r['summary'][:200]}")
        out["answer"] = "\n".join(lines) + "\n\n" + WEB_DISCLAIMER
    out["sources"] = [{"title": r["title"], "url": r["url"], "site": r["site"]} for r in results[:3]]
    return out
