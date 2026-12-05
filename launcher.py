"""桌面启动器：一键启动诊断服务并自动打开浏览器。

职责：
1. 确定 DIAG_HOME（打包后 = exe 所在目录；源码运行 = 本文件所在目录）
2. 检查 API Key：缺失时打开配置向导（本地网页），不直接启动服务
3. 启动 Web 服务（后台线程），等待端口就绪后自动打开浏览器
4. 保持窗口，按 Ctrl+C 退出；可选隐藏控制台

用法：
  python launcher.py              # 源码运行
  AI-Diag.exe                     # 打包后双击（客户唯一需要点的文件）
  python launcher.py --setup      # 只打开配置向导
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

# 打包后 exe 所在目录；源码运行时本文件所在目录
HOME = Path(getattr(sys, "frozen", False) and Path(sys.executable).parent or Path(__file__).resolve().parent)
os.environ["DIAG_HOME"] = str(HOME)
sys.path.insert(0, str(HOME))

# 顶层导入：PyInstaller 静态分析需要看到这些模块，打包进 exe
from web.server import main as serve  # noqa: E402

PORT = 8765
URL = f"http://127.0.0.1:{PORT}"


def has_api_key() -> bool:
    """检查 .env（可能在 config 导入前调用，故自己读一次）。"""
    if os.getenv("DIAG_LLM_API_KEY", "").strip():
        return True
    env_file = HOME / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            if line.strip().startswith("DIAG_LLM_API_KEY="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    os.environ["DIAG_LLM_API_KEY"] = val
                    return True
    return False


def setup_wizard() -> None:
    """配置向导：本地 HTTP 页面填写 Key，保存到 .env，无需命令行。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs

    env_path = HOME / ".env"

    class SetupHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # 静默
            pass

        def _page(self, msg: str = "", saved: bool = False) -> str:
            current = os.getenv("DIAG_LLM_API_KEY", "")
            masked = (current[:6] + "…" + current[-4:]) if len(current) > 12 else (current or "未配置")
            if saved:
                # 保存成功：轮询探测 8765，服务就绪后再跳转（固定延迟会撞上启动空窗，
                # 导致短暂 404/连接失败）。同时置位标志让启动器不再重复开浏览器。
                return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>配置完成</title><style>
body{{font-family:"Microsoft YaHei",sans-serif;max-width:560px;margin:80px auto;padding:0 20px;color:#1f2937;text-align:center;line-height:1.9}}
.ok{{color:#059669;font-size:18px}} .note{{font-size:13px;color:#6b7280}}
a{{color:#2563eb}} .spin{{display:inline-block;animation:rot 1s linear infinite}}
@keyframes rot{{to{{transform:rotate(360deg)}}}}
</style></head><body>
<p class="ok">配置已保存，正在启动诊断服务…</p>
<p class="note"><span class="spin">◌</span> 服务就绪后会自动进入界面，请勿关闭窗口</p>
<p class="note">当前密钥：{masked}</p>
<p class="note">如长时间未跳转，请<a href="http://127.0.0.1:8765/">点击这里</a></p>
<script>
(function(){{
  var tries = 0;
  function check(){{
    tries++;
    fetch('http://127.0.0.1:8765/api/stats', {{cache:'no-store'}})
      .then(function(r){{ return r.ok; }})
      .then(function(ok){{
        if (ok) {{ window.location.href = 'http://127.0.0.1:8765/'; }}
        else if (tries < 120) {{ setTimeout(check, 500); }}
      }})
      .catch(function(){{ if (tries < 120) setTimeout(check, 500); }});
  }}
  setTimeout(check, 500);
}})();
</script>
</body></html>"""
            return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>诊断助手 · 初始配置</title><style>
body{{font-family:"Microsoft YaHei",sans-serif;max-width:560px;margin:60px auto;padding:0 20px;color:#1f2937}}
h1{{font-size:20px}} label{{display:block;margin:18px 0 6px;font-size:14px}}
input{{width:100%;padding:10px;border:1px solid #d1d5db;border-radius:8px;font-size:14px;box-sizing:border-box}}
button{{margin-top:18px;padding:10px 24px;background:#2563eb;color:#fff;border:0;border-radius:8px;font-size:14px;cursor:pointer}}
.note{{font-size:12px;color:#6b7280;line-height:1.7}} .ok{{color:#059669}} .warn{{color:#b45309}}
</style></head><body>
<h1>AI 智能故障诊断助手 · 初始配置</h1>
<p class="note">当前状态：{f'<span class="ok">已配置 {masked}</span>' if current else '<span class="warn">尚未配置</span>'}</p>
{f'<p class="ok">{msg}</p>' if msg else ''}
<form method="POST" action="/save">
<label>DeepSeek API Key</label>
<input name="key" placeholder="sk-..." value="" autocomplete="off">
<p class="note">密钥只保存在本机 .env 文件，不会上传到任何第三方。可在 platform.deepseek.com 获取。</p>
<button type="submit">保存并启动</button>
</form></body></html>"""

        def do_GET(self):
            body = self._page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            data = parse_qs(self.rfile.read(length).decode("utf-8"))
            key = data.get("key", [""])[0].strip()
            if key:
                env_path.write_text(
                    "# 由配置向导生成\nDIAG_LLM_API_KEY=" + key + "\n",
                    encoding="utf-8",
                )
                os.environ["DIAG_LLM_API_KEY"] = key
                # 配置页会自己跳转到 8765，启动器无需再开浏览器（避免双标签）
                os.environ["DIAG_BROWSER_OPENED"] = "1"
                body = self._page(saved=True).encode("utf-8")
            else:
                body = self._page("未填写密钥，请重试。").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            if key:
                # 延迟 3 秒再关闭配置服务，确保浏览器已完成 meta refresh 跳转
                threading.Thread(
                    target=lambda: (time.sleep(3), self.server.shutdown()), daemon=True
                ).start()

    srv = ThreadingHTTPServer(("127.0.0.1", 8766), SetupHandler)
    print("[配置向导] 请在浏览器中填写 API Key：http://127.0.0.1:8766")
    webbrowser.open("http://127.0.0.1:8766")
    srv.serve_forever()


def wait_ready(timeout: int = 30) -> bool:
    for _ in range(timeout):
        try:
            urllib.request.urlopen(URL + "/api/stats", timeout=1)
            return True
        except Exception:
            time.sleep(1)
    return False


def _log(msg: str) -> None:
    """同时输出到控制台和日志文件（打包后便于排查启动问题）。"""
    print(msg, flush=True)
    try:
        with (HOME / "启动日志.txt").open("a", encoding="utf-8") as f:
            f.write(time.strftime("[%H:%M:%S] ") + msg + "\n")
    except Exception:
        pass


def _port_in_use(port: int) -> bool:
    """检测端口是否已被占用（用于防止重复启动产生多个进程/控制台）。"""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> None:
    # 单实例保护：避免重复双击开出多个进程/控制台
    if _port_in_use(PORT):
        if "--setup" in sys.argv:
            print("[提示] 诊断服务正在运行。请先关闭它的黑色窗口，再修改密钥。", flush=True)
            time.sleep(4)
            return
        print(f"[提示] 诊断服务已在运行（{URL}），不再重复启动。", flush=True)
        try:
            webbrowser.open(URL)
        except Exception:
            pass
        time.sleep(3)  # 让提示停留片刻，双击时用户能看到
        return

    _log("[启动] 程序开始运行")
    if "--setup" in sys.argv or not has_api_key():
        _log("[启动] 未配置Key，打开配置向导")
        setup_wizard()

    _log(f"[启动] 诊断服务目录：{HOME}")

    def _serve():
        try:
            serve("127.0.0.1", PORT)
        except Exception as e:
            _log(f"[错误] 服务启动失败：{type(e).__name__}: {e}")

    threading.Thread(target=_serve, daemon=True).start()

    if wait_ready():
        if os.getenv("DIAG_BROWSER_OPENED") == "1":
            # 配置向导已让页面自行跳转到 8765，不再重复打开
            print(f"[OK] 服务已就绪：{URL}（浏览器已由配置页打开）", flush=True)
        else:
            print(f"[OK] 服务已就绪，正在打开浏览器：{URL}", flush=True)
            try:
                webbrowser.open(URL)
            except Exception as e:
                print(f"[提示] 自动打开浏览器失败，请手动访问 {URL}（{e}）", flush=True)
        print("[提示] 关闭此窗口即停止服务。", flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            print("\n[退出] 服务已停止。")
    else:
        print(f"[错误] 服务启动失败，请检查端口 {PORT} 是否被占用。")
        input("按回车退出…")


if __name__ == "__main__":
    main()
