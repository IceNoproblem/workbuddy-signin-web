"""离线验证推送路由：异常必推、轮询去重、正常不刷屏。只用本地 mock 通道，不碰真实推送。"""
import json
import os
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path("/tmp/wbtest")

RECEIVED = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8", "replace")
        try:
            RECEIVED.append(json.loads(body))
        except Exception:
            RECEIVED.append({"raw": body})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


def main():
    shutil.rmtree(TMP, ignore_errors=True)
    (TMP / "data").mkdir(parents=True)
    cfg = {
        "password_hash": "", "secret_key": "test-secret",
        "schedule": {"daily_enabled": False, "daily_time": "00:05",
                     "poll_enabled": False, "poll_interval_hours": 4},
        "env": {},
        "notify": {"enabled": True, "push_poll": False, "push_manual": False,
                   "channels": {"webhook": {"enabled": True, "url": "http://127.0.0.1:19999/push"},
                                "serverchan": {"enabled": False, "sendkey": ""}}},
    }
    (TMP / "data" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    os.environ["DATA_DIR"] = str(TMP / "data")
    os.environ["APP_DIR"] = str(ROOT)

    srv = HTTPServer(("127.0.0.1", 19999), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    import app  # noqa: E402

    cases = [
        ("轮询首次遇到未登录", "schedule-poll", "silent-poll", "NO_SESSION", True, True),
        ("轮询同一异常再来一次", "schedule-poll", "silent-poll", "NO_SESSION", False, False),
        ("每日定时遇到未登录", "schedule-daily", "auto", "NO_SESSION", True, True),
        ("每日定时刚刚报过，轮询不重复", "schedule-poll", "silent-poll", "NO_SESSION", False, False),
        ("轮询正常空跑", "schedule-poll", "silent-poll", "OK", False, False),
        ("手动执行正常但没开手动推送", "manual", "auto", "OK", False, False),
        ("手动执行凭据被拒", "manual", "auto", "AUTH_REJECTED", True, True),
        ("轮询凭据过期", "schedule-poll", "silent-poll", "EXPIRED", True, True),
    ]
    failures = []
    for label, trigger, action, result, expect, reset in cases:
        if reset:
            app._clear_alert()
        before = len(RECEIVED)
        out = app.dispatch_notify(app.load_config(), trigger, action, result,
                                  "测试详情：%s" % result, {"remaining_credits": 1424.3})
        sent = len(RECEIVED) - before
        got = bool(out) and sent > 0
        mark = "通过" if got == expect else "失败"
        if got != expect:
            failures.append(label)
        print("[%s] %s 期望推送=%s 实际推送=%s 渠道返回=%s"
              % (mark, label, expect, got,
                 [(x["channel"], x["ok"]) for x in (out or [])]))
        if sent:
            last = RECEIVED[-1]
            print("      标题：%s" % last.get("title"))
            print("      正文首行：%s" % (last.get("content") or "").splitlines()[0])

    print("\n收到的推送共 %d 条" % len(RECEIVED))
    print("结论：%s" % ("全部符合预期" if not failures else "有问题 -> %s" % failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
