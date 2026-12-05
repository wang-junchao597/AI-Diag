"""全局配置：路径、检索参数、大模型接口。

配置优先级：① 系统环境变量 > ② 项目根目录 .env 文件 > ③ 代码默认值。
把 .env.example 复制为 .env 并填入密钥即可，无需设置系统环境变量。
"""
from __future__ import annotations

import os
from pathlib import Path

# ---------- 路径 ----------
def _detect_root() -> Path:
    """定位项目根目录。

    - 源码运行：取本文件的上两级（fault_diag/config.py → 项目根）
    - 打包运行：PyInstaller 会把 __file__ 指向临时解压目录，此时用
      DIAG_HOME（启动器设置为 exe 所在目录），保证 data/web/.env 外置可改。
    """
    env_home = os.getenv("DIAG_HOME")
    if env_home:
        return Path(env_home).resolve()
    return Path(__file__).resolve().parent.parent


ROOT = _detect_root()


def _load_dotenv(path: Path) -> None:
    """极简 .env 解析（零依赖）：KEY=VALUE 形式，# 开头为注释，不覆盖已有环境变量。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


_load_dotenv(ROOT / ".env")
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"           # 原始 PDF / 文本手册
SAMPLE_DIR = DATA_DIR / "sample"     # 示例数据
GOLDEN_DIR = DATA_DIR / "golden"     # 黄金测试集
DB_PATH = DATA_DIR / "diag.db"       # SQLite 数据库
WEB_DIR = ROOT / "web"

# 只自动创建运行时必需的目录。
# raw/sample/golden 仅供开发命令（ingest/eval）使用，客户端不需要——
# 让那些命令自己按需创建，避免客户交付目录出现无用的空文件夹。
for _d in (DATA_DIR, WEB_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ---------- 切分参数 ----------
CHUNK_SIZE = 500        # 每个知识块目标字符数
CHUNK_OVERLAP = 80      # 相邻块重叠字符数，避免切断语义

# ---------- 大模型（OpenAI 兼容接口，DeepSeek / 通义 / 本地 vLLM 均可） ----------
LLM_BASE_URL = os.getenv("DIAG_LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_API_KEY = os.getenv("DIAG_LLM_API_KEY", "")
LLM_MODEL = os.getenv("DIAG_LLM_MODEL", "deepseek-chat")
LLM_TIMEOUT = int(os.getenv("DIAG_LLM_TIMEOUT", "60"))
# 无 API Key 时使用内置的"抽取式作答"，保证原型离线可跑
LLM_ENABLED = bool(LLM_API_KEY)


def get_api_key() -> str:
    """动态读取当前 API Key。

    打包后首次运行：web.server 在配置向导填 Key 之前就已导入，
    模块级 LLM_API_KEY 会是空串快照。配置向导保存 Key 到 os.environ 后，
    这里每次调用都读最新值，避免"Key 明明填了却不调用模型"的问题。
    """
    return os.getenv("DIAG_LLM_API_KEY", LLM_API_KEY).strip()


def is_llm_enabled() -> bool:
    """动态判断是否已启用大模型（配合 get_api_key）。"""
    return bool(get_api_key())


# 资料不足时，是否允许大模型用自身通用知识给出参考性回答
# true  = 允许（回答会醒目标注"非本手册内容、需核实"，防幻觉护栏仍在）
# false = 严格模式：只用参考资料，资料没有就回答"不知道"
ALLOW_GENERAL_KNOWLEDGE = os.getenv(
    "DIAG_ALLOW_GENERAL_KNOWLEDGE", "true"
).strip().lower() in ("1", "true", "yes", "on")
# ---------- 联网核查（由后端按场景自动开启，无前端开关） ----------
# 场景1（库里有码）：永不联网；场景2（码未命中）：强制联网；场景3（口语化）：卡片+联网。
# 使用 DeepSeek Search API：客户端搜索 → 结果喂模型 → 附来源与免责声明
SEARCH_BASE_URL = os.getenv("DIAG_SEARCH_BASE_URL", "https://api.deepseek.com/v1")
SEARCH_COUNT = int(os.getenv("DIAG_SEARCH_COUNT", "5"))
SEARCH_TIMEOUT = int(os.getenv("DIAG_SEARCH_TIMEOUT", "20"))
WEB_DISCLAIMER = "⚠️ 结果来自网络，自行辨别真实性；涉及具体操作请以厂家手册为准。"
