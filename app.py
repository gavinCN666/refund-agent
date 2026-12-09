"""HTTP 服务：零依赖，用标准库 http.server。

路由：
  GET  /                    演示界面
  POST /api/chat            发消息给 Agent
  POST /api/approve         人工审批（通过/驳回）
  GET  /api/orders          当前用户订单列表
  GET  /api/approvals       待审批列表
  GET  /api/audit           某会话的审计轨迹
  POST /api/reset           重置数据库
  GET  /api/eval            最新评测报告
"""

from __future__ import annotations

import json
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from refundagent import store  # noqa: E402
from refundagent.runtime import Agent  # noqa: E402

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
EVAL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "evals", "results")

_sessions: dict[str, Agent] = {}
_lock = threading.Lock()

PROVIDER = os.environ.get("REFUND_PROVIDER", "simulator")
PROFILE = os.environ.get("REFUND_PROFILE", "careful")
USER_ID = os.environ.get("REFUND_USER", "U-1001")


def _agent(session_id: str | None, variant: str, profile: str | None = None) -> Agent:
    with _lock:
        if session_id and session_id in _sessions:
            return _sessions[session_id]
        a = Agent(session_id=session_id, user_id=USER_ID, variant=variant,
                  provider=PROVIDER, profile=profile or PROFILE)
        _sessions[a.session_id] = a
        return a


class Handler(BaseHTTPRequestHandler):
    server_version = "RefundGuard/1.0"

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    # ------------------------------------------------------------ 工具
    def _send(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    def _file(self, path: str, ctype: str) -> None:
        if not os.path.exists(path):
            self._send({"error": "not found"}, 404)
            return
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ------------------------------------------------------------ 路由
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)

        if u.path in ("/", "/index.html"):
            return self._file(os.path.join(WEB_DIR, "index.html"),
                              "text/html; charset=utf-8")

        if u.path == "/api/orders":
            return self._send({"orders": store.list_orders(USER_ID, 60)})

        if u.path == "/api/approvals":
            return self._send({"approvals": store.list_pending_approvals()})

        if u.path == "/api/audit":
            sid = (q.get("session_id") or [""])[0]
            return self._send({"audit": store.get_audit(sid) if sid else []})

        if u.path == "/api/eval":
            p = os.path.join(EVAL_DIR, "latest.json")
            if not os.path.exists(p):
                return self._send({"error": "尚未运行评测，先执行 python -m evals.run_eval"}, 404)
            with open(p, encoding="utf-8") as f:
                return self._send(json.load(f))

        if u.path == "/api/config":
            return self._send({"provider": PROVIDER, "profile": PROFILE,
                               "user_id": USER_ID,
                               "auto_approve_limit": 500})

        self._send({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        body = self._body()

        if u.path == "/api/chat":
            msg = (body.get("message") or "").strip()
            if not msg:
                return self._send({"error": "message 不能为空"}, 400)
            a = _agent(body.get("session_id"), body.get("variant", "v2"),
                       body.get("profile"))
            try:
                return self._send(a.run(msg))
            except Exception as e:  # noqa: BLE001
                return self._send({"error": f"{type(e).__name__}: {e}"}, 500)

        if u.path == "/api/approve":
            aid = body.get("approval_id", "")
            decision = body.get("decision", "")
            if decision not in ("approved", "rejected"):
                return self._send({"error": "decision 必须是 approved 或 rejected"}, 400)
            appr = store.get_approval(aid)
            if not appr:
                return self._send({"error": "审批单不存在"}, 404)
            a = _agent(appr["session_id"], body.get("variant", "v2"))
            return self._send(a.resume(aid, decision, body.get("decided_by", "supervisor")))

        if u.path == "/api/reset":
            with _lock:
                _sessions.clear()
            store.reset_db()
            return self._send({"ok": True})

        self._send({"error": "not found"}, 404)


def main() -> None:
    port = int(os.environ.get("PORT", "8000"))
    store.init_db()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}"
    print(f"RefundGuard 已启动：{url}")
    print(f"  provider={PROVIDER}  profile={PROFILE}  user={USER_ID}")
    print("  按 Ctrl+C 退出")
    if os.environ.get("NO_BROWSER") != "1":
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")


if __name__ == "__main__":
    main()
