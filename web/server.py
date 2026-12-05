"""轻量 Web 服务：对话 API + 单页界面。

- /api/ask      POST 问答
- /api/feedback POST 反馈（进入数据闭环）
- /api/stats    GET 统计
- /            对话页面

使用标准库 http.server，可被后期小程序/APP 直接调用同一套 API。
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from fault_diag import config, qa, store
from fault_diag.retrieve import Retriever

_retriever: Retriever | None = None

ROUTE_LABEL = {
    "local_code": "场景1 · 本地码表",
    "ai_search": "场景2 · 纯AI+搜索",
    "card+ai_search": "场景3 · 卡片+AI+搜索",
    "local_code+ai_search": "场景1+2 · 混合查询",
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print(f"[Web] {fmt % args}")

    def _send(self, data: object, code: int = 200, ctype: str = "application/json; charset=utf-8") -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8") if ctype.startswith("application/json") else data.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # 允许配置页（8766）轮询探测本服务是否就绪（就绪后再跳转，避免空窗 404）
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/stats":
            self._send(store.stats())
        elif path in {"/", "/index.html"}:
            html = (config.WEB_DIR / "index.html").read_text(encoding="utf-8")
            self._send(html, ctype="text/html; charset=utf-8")
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        body = self._body()
        global _retriever
        if path == "/api/ask":
            if _retriever is None:
                _retriever = Retriever()
            result = qa.ask(body.get("question", ""), _retriever)
            result["route_label"] = ROUTE_LABEL.get(result.get("route", ""), result.get("route", ""))
            self._send(result)
        elif path == "/api/feedback":
            qa.feedback(int(body.get("qa_id", 0)), bool(body.get("resolved")),
                        body.get("corrected", ""), body.get("note", ""))
            self._send({"ok": True})
        elif path == "/api/reindex":
            _retriever = Retriever()
            self._send({"ok": True, "stats": store.stats()})
        else:
            self._send({"error": "not found"}, 404)


def main(host: str = "127.0.0.1", port: int = 8765) -> None:
    store.init_db()
    global _retriever
    _retriever = Retriever()
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"[OK] Web 界面已启动: http://{host}:{port}")
    print("     手机/平板同网段访问需把 --host 设为 0.0.0.0 并用本机 IP")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        srv.shutdown()
