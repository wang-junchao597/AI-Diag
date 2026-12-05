# AI 智能故障诊断助手

面向工厂现场的设备故障问答系统。输入报警码或故障现象，系统自动选择最合适的回答方式，并在每段答案上标注来源。

## 主要功能

- **报码秒查**：本地码表精确匹配，附手册名称与页码，完全离线可用。
- **未收录的码**：自动联网搜索并由 AI 整理，标注网络来源与免责声明。
- **现象描述**：结合专家诊断卡片给出排查路径，必要时联网补充。
- **混合提问**：一次问多个码时分段返回，本地答案与网络答案互不混淆。
- **反馈闭环**：可标记回答是否解决，专家修正经审核后可沉淀为诊断卡片。

## 运行客户端（推荐）

1. 进入 `dist/诊断助手/` 文件夹。
2. 双击 `AI-Diag.exe`。
3. 首次使用会自动打开配置页，填写 DeepSeek API Key 并保存。
4. 浏览器自动打开 `http://127.0.0.1:8765`，即可开始提问。

关闭黑色命令行窗口即停止服务。需要修改密钥时，双击 `重置API密钥.bat`。
本地码表查询不联网；未收录的报警码和现象描述需要密钥与网络连接。

> 请把 `dist/诊断助手/` 整个文件夹一起复制使用，不要单独移动 exe。
> 服务默认占用 8765 端口，被占用时会给出提示。

## 从源码运行（可选）

需要 Python 3.9+，无需安装第三方包。

```bash
python main.py init
python main.py import-csv data/sample/示例报警码.csv --equipment sample
python main.py import-cards data/processed/诊断卡片_种子.json
python main.py import-cards data/sample/示例诊断卡片.json
python main.py eval
python main.py serve
```

`data/sample/` 中的数据仅用于演示与回归测试。若要在源码模式下使用联网问答，
把 `.env.example` 复制为 `.env` 并填入 `DIAG_LLM_API_KEY`，或运行 `python launcher.py --setup` 打开配置向导。

## 知识库数据格式

系统使用 SQLite 数据库 `data/diag.db`，数据由以下文件导入：

- **飞桨 JSON**：每页含 `markdown.text` 的数组，用于保留真实页码。
- **Markdown / TXT**：使用 `# 第N页` 标记页码；没有标记时整篇记为第 1 页。
- **报警码 CSV**：列为 `code,meaning,cause,solution,page`，用于精确匹配。
- **诊断卡片 JSON**：包含现象、别名、原因、排查路径、关联码、安全提醒等字段。

系统不直接读取 PDF。PDF 需先经飞桨 PaddleOCR-VL 离线解析成 JSON/MD。
对格式不统一的文档，可运行 `python tools/normalize_customer_docs.py --input "文档.md" --convert`
生成标准格式与报警码候选；候选须人工确认后再导入。

## Web 接口

- `GET  /api/stats`：知识库统计
- `POST /api/ask`：提问，返回分段答案、来源与调用信息
- `POST /api/feedback`：提交反馈
- `POST /api/reindex`：重新加载码表与卡片

默认只监听本机地址。如需局域网访问，可显式指定 `--host 0.0.0.0`，并自行做好网络隔离。

## 安全与责任

- 网络检索结果仅供参考，系统统一附「结果来自网络，自行辨别真实性」提示。
- 涉及带电、拆防护罩、动力部件的操作，请以设备厂家手册为准，断电、挂牌、确认能源隔离。
- `.env` 中保存 API Key，请勿外发或提交到版本库。联网搜索会产生 API 费用。
- 请确认所导入的文档与数据你有权使用。

## 许可证

本项目采用 **Apache License 2.0**，详见 `LICENSE`；第三方服务、商标与数据声明见 `NOTICE`。
运行时代码仅使用 Python 标准库，不捆绑第三方库。
