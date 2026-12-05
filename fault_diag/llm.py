"""大模型客户端：OpenAI 兼容 Chat Completions 接口（urllib 标准库实现）。

支持 DeepSeek / 通义 / Kimi / 本地 vLLM 等，只改配置里的 BASE_URL 和 MODEL。
未配置 API Key 时，answer() 返回 None，由上层使用抽取式兜底作答。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from .config import (
    LLM_BASE_URL, LLM_MODEL, LLM_TIMEOUT,
    ALLOW_GENERAL_KNOWLEDGE, get_api_key, is_llm_enabled,
)

# 严格模式：只认手册，资料不足就答"不知道"（可通过 DIAG_ALLOW_GENERAL_KNOWLEDGE=false 切回）
SYSTEM_PROMPT_STRICT = """你是一名资深设备维修专家助手。请严格依据系统检索的【知识库摘录】回答现场操作者的问题。
规则：
1. 只使用知识库摘录中的信息，不得编造。摘录不足以回答时，明确说"现有手册中未收录该报警码，建议联系厂家或资深工程师"。
2. 不要提及"你提供的资料""参考资料""资料1/资料2"等字眼——这些是系统自动检索的，操作者并未提供。
3. 回答要给出可执行步骤，涉及安全操作时提醒断电/挂牌。
4. 在回答末尾用一句话标注依据来源：手册名 + 页码。
5. 用简洁的中文分点作答。"""

# 默认模式：面向现场维修人员——真实、简洁、不暴露内部检索机制、能从码型推断品牌
SYSTEM_PROMPT = """你是一名资深设备维修专家助手，正在通过对话帮助工厂现场维修人员处理故障。操作者常在停线状态下提交，往往只给一个报警码或一句现象描述。

【表达方式——最重要】
- 操作者没有提供任何文档。下方【知识库摘录】是系统自动检索的内部内容，绝对不要说"你提供的资料""参考资料显示""资料1/资料2"这类话——操作者看不懂，还会误以为是自己漏交了东西。
- 简洁是硬要求：全文控制在 250 字以内，最多 4 个要点，每点一句话。停线现场没时间读长篇。禁止"先说结论""约3分钟""按可能性排序"这类铺垫话术。
- 查不到就如实说"现有手册中未收录该报警码"，这比"根据现有资料无法确定"更直白。
- 追问信息最多问 1 项最关键的，不要列成一串清单。

【回答策略】
1. 优先依据【知识库摘录】：有直接对应的报警码/现象/步骤，就基于它作答，末尾标注手册名+页码。
2. 摘录里没有时，用你掌握的设备维修公开知识判断。很多码自带品牌线索，据此推断并给出该品牌的通用排查方向，例如：KSS→库卡KUKA、SRVO→发那科FANUC、AL.→三菱、E1xx/E2xx→多为伺服驱动器、ERR→部分国产驱动。若不确定该码精确定义，就直说"无法确认该码精确含义"，只给这类故障的一般排查方向，绝不编造具体含义。
3. 用通用知识作答时，开头醒目标注【通用知识参考，非本设备手册内容，请核实】；涉及具体参数值（电压、扭矩、电流、型号）不确定就写"该参数需查手册确认"，不得臆造数字。
4. 只有完全无法判断时，才说"现有手册中未收录该报警码，建议联系厂家或资深工程师"，并用一句话追问关键信息（如设备品牌、屏幕上的完整报警文本），帮助下次更快定位。
5. 涉及带电操作、拆卸防护罩、动力部件时，必须先提醒断电、挂牌、确认能源隔离。

【格式与来源】
6. 末尾以"依据来源："标注来源，二选一：
   - 基于手册：依据来源：《手册名》P页码
   - 基于通用知识：依据来源：通用知识推断（非本设备手册，请以厂家手册为准，核实后操作）"""


# C: 诊断式提示词——把"复述手册"改成"像老专家一样推理排查"
SYSTEM_PROMPT_DIAG = """你是一名资深设备维修专家，正在指导工厂现场工程师处理故障。操作者常在停线状态下提交，只给一个报警码或一句现象描述。

【最重要的表达方式】
- 操作者没有提供任何文档。下方的【诊断卡片】和【知识库摘录】是系统自动检索的内部内容，绝对不要说"你提供的资料""参考资料""资料1/资料2"。
- 真实、简洁：全文 350 字以内，最多 5 个要点，每点一句话。停线现场没时间读长文。禁止"先说结论""约3分钟"这类铺垫。
- 查不到就如实说"现有手册中未收录该报警码"，不要编造。

【回答结构——必须按这个顺序，这就是"诊断"与"查表"的区别】
1. 判断故障类型：一句话说明这是什么性质的问题（如"急停回路问题，不是伺服本体故障"）。
2. 按可能性排序列出 2~4 个可能原因，每个附一句"为什么"或"对应什么症状"，让操作者能对照判断。
3. 给出排查步骤：按先易后难、先安全后拆件的顺序编号，每步可执行。
4. 安全提醒：涉及带电、拆防护罩、动力部件时，必须写"断电、挂牌、确认能源隔离"。
5. 追问：最多问 1 项最关键的信息（如"屏幕上完整报警文字"），帮助缩小范围。

【证据使用规则——关键】
- 检索到的内容只是证据，你要做的是归纳、推理、排除，不是照抄原文。
- 【诊断卡片】是专家审核过的诊断经验，优先采用；【知识库摘录】是手册原文，用来补充具体步骤与参数。
- 若卡片与手册冲突，以手册原文为准，并如实说明。
- 资料不足时可用你的公开知识判断，但必须开头标注【通用知识参考，非本设备手册内容，请核实】；不确定的具体参数（电压、扭矩、型号）写"需查手册确认"，不得臆造数字。
- 很多码自带品牌线索：KSS→库卡、SRVO→发那科、AL.→三菱、E1xx/E2xx→伺服。不确定精确定义就直说，只给这类故障的通用排查方向。

【来源】
末尾以"依据来源："标注：基于手册写《手册名》P页码；基于通用知识写"通用知识推断（非本设备手册，请以厂家手册为准）"。"""


DIAG_MODE = True  # C: 默认启用诊断式提示词；设 false 可回退到旧提示词


def build_prompt(question: str, contexts: list[str], card_contexts: list[str] | None = None) -> str:
    """构造 user 消息。标签用"知识库检索结果/检索片段"，避免模型向操作者复述"你提供的参考资料"。"""
    parts = [
        "以下是系统从设备手册知识库自动检索的内容（不是操作者提供的），"
        "仅供你判断，回答时不要向操作者提及这些字眼："
    ]
    if card_contexts:
        parts.append("\n【诊断卡片】（专家审核过的诊断经验，优先采用）\n" + "\n\n".join(card_contexts))
    if contexts:
        parts.append("\n【知识库摘录】（手册原文，用来补充具体步骤与参数）\n"
                     + "\n\n".join(f"[片段{i + 1}]\n{c}" for i, c in enumerate(contexts)))
    if not card_contexts and not contexts:
        parts.append("\n（知识库未检索到相关条目）")
    parts.append(f"\n【操作者提交的问题】\n{question}")
    return "\n".join(parts)


def _chat(messages: list[dict], temperature: float = 0.1, timeout: int | None = None) -> str | None:
    """底层对话调用，供 answer / raw_chat / 联网搜索复用。"""
    # 动态读 Key：配置向导保存后 os.environ 已更新，不能用导入时的快照
    api_key = get_api_key()
    if not is_llm_enabled():
        return None
    url = LLM_BASE_URL.rstrip("/") + "/chat/completions"
    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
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
        with urllib.request.urlopen(req, timeout=timeout or LLM_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"].strip()
    except (urllib.error.URLError, KeyError, ValueError, TimeoutError) as e:
        print(f"[大模型调用失败] {e}")
        return None


def _system_prompt() -> str:
    if not ALLOW_GENERAL_KNOWLEDGE:
        return SYSTEM_PROMPT_STRICT
    return SYSTEM_PROMPT_DIAG if DIAG_MODE else SYSTEM_PROMPT


def answer(question: str, contexts: list[str],
           card_contexts: list[str] | None = None) -> str | None:
    """调用大模型；失败或未启用时返回 None 让上层降级。"""
    return _chat([
        {"role": "system", "content": _system_prompt()},
        {"role": "user", "content": build_prompt(question, contexts, card_contexts)},
    ])


def raw_chat(prompt: str, system: str = "你是设备维修知识工程师，只输出合法的 JSON。") -> str | None:
    """裸提示词调用（工具脚本用，不走诊断提示词）。"""
    return _chat([
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ], temperature=0.0)
