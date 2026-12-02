"""WorkBuddy 自动签到 Web 控制台。

把 88lin/workbuddy-auto-signin 的全部命令行能力映射到浏览器：
登录态、签到与成长中心、多账号、日志、定时、通知与环境变量配置。
单进程常驻，数据全部落在 DATA_DIR，容器重启不丢。
"""

import base64
import hashlib
import hmac
import io
import json
import os
import pty
import re
import select
import signal
import smtplib
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr
from functools import wraps
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash

def local_now():
    """容器固定按北京时间运行，避免基础镜像缺 tzdata 导致调度落在 UTC。"""
    return datetime.utcnow() + timedelta(hours=8)


DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data"))
APP_DIR = Path(os.environ.get("APP_DIR", "/app"))
HUB_IMAGE = "icenoproblem/workbuddy-signin-web"
SIGNIN_PY = APP_DIR / "signin.py"
CLI_BIN = os.environ.get("CODEBUDDY_BIN", "/root/.local/bin/codebuddy")
STATIC_DIR = Path(__file__).resolve().parent / "static"

CONFIG_PATH = DATA_DIR / "config.json"
STATE_PATH = DATA_DIR / "state.json"
LOG_DIR = DATA_DIR / "logs"
AUTH_DIR = DATA_DIR / "auth"
XDG_DIR = DATA_DIR / "xdg"
ACCOUNTS_DIR = DATA_DIR / "accounts"
CLI_AUTH_DIR = XDG_DIR / "CodeBuddyExtension" / "Data" / "Public" / "auth"
CLI_AUTH_FILE = CLI_AUTH_DIR / "Tencent-Cloud.coding-copilot.info"

DEFAULT_CONFIG = {
    "password_hash": "",
    "secret_key": "",
    "notify_enabled": False,
    "schedule": {
        "daily_enabled": True,
        "daily_time": "00:05",
        "poll_enabled": True,
        "poll_interval_hours": 4,
    },
    "env": {
        "WORKBUDDY_SERVERCHAN_SENDKEY": "",
        "WORKBUDDY_CAMPAIGN_CODES": "",
        "WORKBUDDY_BUDGET_SECONDS": "",
        "WORKBUDDY_GROWTH_LOG_EMPTY": "",
        "WORKBUDDY_AUTH_FILE": "",
    },
    "notify": {
        "enabled": False,
        "push_poll": False,
        "push_manual": False,
        "channels": {
            "wecom": {"enabled": False, "webhook": ""},
            "email": {"enabled": False, "host": "", "port": 465, "ssl": True,
                      "user": "", "password": "", "to": ""},
            "serverchan": {"enabled": False, "sendkey": ""},
            "dingtalk": {"enabled": False, "webhook": "", "secret": ""},
            "bark": {"enabled": False, "url": "https://api.day.app", "key": ""},
            "telegram": {"enabled": False, "token": "", "chat_id": ""},
            "webhook": {"enabled": False, "url": ""},
        },
    },
}

ACTIONS = ("auto", "silent", "growth", "silent-poll", "silent-growth",
           "status", "doctor", "claim", "all")

CFG_LOCK = threading.Lock()
TASKS = {}
LOGIN_SESSIONS = {}


def ensure_dirs():
    for d in (DATA_DIR, LOG_DIR, AUTH_DIR, CLI_AUTH_DIR, ACCOUNTS_DIR,
              DATA_DIR / "codebuddy"):
        d.mkdir(parents=True, exist_ok=True)


def load_config():
    with CFG_LOCK:
        if not CONFIG_PATH.exists():
            cfg = json.loads(json.dumps(DEFAULT_CONFIG))
            cfg["secret_key"] = uuid.uuid4().hex + uuid.uuid4().hex
            save_config_unlocked(cfg)
            return cfg
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = json.loads(json.dumps(DEFAULT_CONFIG))
            cfg["secret_key"] = uuid.uuid4().hex + uuid.uuid4().hex
        merged = json.loads(json.dumps(DEFAULT_CONFIG))
        merged.update(cfg)
        merged["schedule"] = {**DEFAULT_CONFIG["schedule"], **(cfg.get("schedule") or {})}
        merged["env"] = {**DEFAULT_CONFIG["env"], **(cfg.get("env") or {})}
        ncfg = {**DEFAULT_CONFIG["notify"], **(cfg.get("notify") or {})}
        nch = {}
        for name, defaults in DEFAULT_CONFIG["notify"]["channels"].items():
            incoming = (cfg.get("notify") or {}).get("channels", {}).get(name) or {}
            nch[name] = {**defaults, **incoming}
        ncfg["channels"] = nch
        merged["notify"] = ncfg
        return merged


def save_config_unlocked(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(CONFIG_PATH, 0o600)


def save_config(cfg):
    with CFG_LOCK:
        save_config_unlocked(cfg)


def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"last_daily": "", "last_poll": 0, "runs": 0}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def log_path(day=None):
    day = day or local_now().strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(day)):
        day = local_now().strftime("%Y-%m-%d")
    return LOG_DIR / ("%s.jsonl" % day)


def normalize_result(parsed):
    """把 signin.py 的原始返回补成统一的 result + 中文 report。

    status / claim 这类调试命令只回 {"step","body"}，没有 result 字段，
    这里按接口数据补出状态，避免界面出现空白或英文码。
    """
    if not isinstance(parsed, dict) or parsed.get("result"):
        return parsed
    body = parsed.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    step = parsed.get("step") or ""
    if isinstance(data, dict):
        active = data.get("active")
        checked = data.get("today_checked_in")
        today = data.get("today_credit")
        streak = data.get("streak_days")
        total = data.get("total_credits")
        try:
            gain = int(today or 0)
            days = int(streak or 0)
            acc = int(total or 0)
        except (TypeError, ValueError):
            gain, days, acc = 0, 0, 0
        if active is False:
            return dict(parsed, result="INACTIVE", report="签到活动未开启，等官方下一期")
        if checked in (True, 1):
            return dict(parsed, result="ALREADY",
                        report="今日已签过（今日 +%d，连续 %d 天，累计 %d 积分）" % (gain, days, acc))
        if checked in (False, 0):
            return dict(parsed, result="PENDING",
                        report="今日还没签到（连续 %d 天，累计 %d 积分），点「立即签到 + 成长中心」领取" % (days, acc))
        if step:
            return dict(parsed, result="UNKNOWN", report="接口返回里没有可识别的签到状态")
    if step:
        http = parsed.get("http")
        return dict(parsed, result="UNKNOWN",
                    report="接口返回异常（HTTP %s）" % (http if http is not None else "未知"))
    return parsed


def append_log(record):
    record = dict(record)
    record.setdefault("ts", local_now().strftime("%Y-%m-%d %H:%M:%S"))
    p = log_path()
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_logs(day=None, limit=200, keyword=""):
    p = log_path(day)
    if not p.exists():
        return []
    lines = []
    try:
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if keyword and keyword not in json.dumps(item, ensure_ascii=False):
                    continue
                lines.append(item)
    except Exception:
        return []
    return lines[-limit:][::-1]


CHECKIN_ACTIONS = ("auto", "silent", "claim", "all", "silent-poll", "silent-growth", "status")


def latest_checkin():
    """今日签到状态只认签到类命令，别被纯成长中心那轮覆盖。"""
    for item in read_logs(limit=80):
        if item.get("action") in CHECKIN_ACTIONS and item.get("result"):
            return item
    return {}


def parse_growth_text(text):
    """从成长中心那句话里解析能量、成长连签、积分余额。"""
    out = {}
    if not text:
        return out
    m = re.search(r"能量\s*(\d+)", text)
    if m:
        out["energy"] = int(m.group(1))
    m = re.search(r"连签\s*(\d+)\s*天", text)
    if m:
        out["growth_streak"] = int(m.group(1))
    m = re.search(r"余额\s*([\d.]+)\s*积分", text)
    if m:
        out["credits"] = float(m.group(1))
    return out


def latest_growth():
    """取最近一次带成长中心数据的运行，整理成界面直接可读的字段。"""
    for item in read_logs(limit=60):
        detail = item.get("detail")
        if not isinstance(detail, dict):
            continue
        if "energy" not in detail and "pending_activities" not in detail:
            continue
        growth_text = detail.get("growth") or ""
        parsed = parse_growth_text(growth_text)
        tasks = []
        for t in detail.get("pending_activities") or []:
            if isinstance(t, dict):
                tasks.append({"title": t.get("title") or t.get("task_code") or "未命名任务",
                              "reward": t.get("reward_credit") or 0})
        energy = detail.get("energy")
        if energy is None:
            energy = parsed.get("energy")
        streak = parsed.get("growth_streak")
        if streak is None:
            streak = detail.get("growth_streak")
        credits = detail.get("remaining_credits")
        if credits is None:
            credits = parsed.get("credits")
        return {
            "ts": item.get("ts", ""),
            "action": item.get("action", ""),
            "report": growth_text or detail.get("report") or item.get("report") or "",
            "energy": energy,
            "streak_days": streak,
            "remaining_credits": credits,
            "credits_gained": detail.get("credits_gained"),
            "pending_activities": tasks,
        }
    return {}


def find_auth():
    legacy_dir = DATA_DIR / ".local" / "share" / "CodeBuddyExtension" / "Data" / "Public" / "auth"
    candidates = [CLI_AUTH_FILE, legacy_dir / "Tencent-Cloud.coding-copilot.info"]
    if legacy_dir.is_dir():
        candidates += sorted(legacy_dir.glob("*.info"))
    candidates += sorted(AUTH_DIR.glob("*.info"))
    for p in candidates:
        if p.is_file():
            return p
    override = load_config()["env"].get("WORKBUDDY_AUTH_FILE", "")
    if override and Path(override).is_file():
        return Path(override)
    return None


def auth_summary():
    p = find_auth()
    if not p:
        return {"present": False, "path": "", "uid": "", "format": "", "size": 0}
    info = {"present": True, "path": str(p), "uid": "", "format": "",
            "size": p.stat().st_size, "expires_at": "", "refresh_expires_at": "",
            "days_left": None}
    try:
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
        info["format"] = "加密文件" if "wbEncrypted" in raw[:2000] else "命令行明文凭据"
        node = data.get("auth") or {}
        if isinstance(node, dict):
            uid = node.get("uid") or node.get("userId") or ""
            info["uid"] = str(uid)[:8]
            for key, field in (("expiresAt", "expires_at"), ("refreshExpiresAt", "refresh_expires_at")):
                ms = node.get(key)
                if ms:
                    try:
                        stamp = datetime(1970, 1, 1) + timedelta(milliseconds=int(ms)) + timedelta(hours=8)
                        info[field] = stamp.strftime("%Y-%m-%d %H:%M")
                        if field == "expires_at":
                            info["days_left"] = (stamp.date() - local_now().date()).days
                    except (TypeError, ValueError, OSError):
                        pass
    except Exception as e:
        info["format"] = "解析失败: %s" % type(e).__name__
    return info


NOTIFY_RESULT_CN = {
    "OK": "签到成功", "ALREADY": "今日已签", "PENDING": "今日未签",
    "GROWTH": "成长中心完成", "CLAIMED": "奖励已领", "INACTIVE": "暂无活动",
    "NO_AUTH": "未登录", "AUTH_ERROR": "登录失效", "AUTH_REJECTED": "凭据被拒",
    "NO_SESSION": "未登录（本机没有登录凭据）", "EXPIRED": "登录凭据已过期",
    "FORBIDDEN": "无权限", "TIMEOUT": "执行超时", "NETWORK": "网络异常",
    "ERROR": "执行失败", "UNKNOWN": "结果未知", "MISSING": "凭据缺失",
    "OK_NO_OUTPUT": "执行完成",
}

# 与 signin.py 的 needs_attention 判定保持一致，缺一个就会漏报
ATTENTION_RESULTS = frozenset((
    "ERROR", "UNKNOWN", "NETWORK", "TIMEOUT", "NO_AUTH", "NO_SESSION",
    "AUTH_ERROR", "AUTH_REJECTED", "FORBIDDEN", "MISSING", "EXPIRED",
))

# 同一个异常在轮询里反复出现时，间隔多少小时才再提醒一次。
# 取 12 小时是为了守住 Server酱 的免费额度：每天只有 5 条，异常刷屏会把额度用光。
ALERT_QUIET_HOURS = 12

CONSOLE_URL = (os.environ.get("CONSOLE_URL") or "").strip()

CHANNEL_NAMES = {
    "wecom": "企业微信", "email": "邮箱", "serverchan": "Server酱",
    "dingtalk": "钉钉", "bark": "Bark", "telegram": "Telegram", "webhook": "自定义 Webhook",
}


def _http_post(url, data, headers=None, timeout=12):
    body = None
    hdrs = {"User-Agent": "WorkBuddy-Signin/1.0"}
    if isinstance(data, dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    else:
        body = data
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, resp.read(600).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return False, "HTTP %s %s" % (e.code, e.read(300).decode("utf-8", "replace"))
    except Exception as e:
        return False, type(e).__name__


def send_wecom(conf, title, content):
    url = (conf.get("webhook") or "").strip()
    if not url:
        return False, "未填写 Webhook 地址"
    ok, text = _http_post(url, {"msgtype": "markdown",
                                "markdown": {"content": "**%s**\n%s" % (title, content)}})
    if ok and '"errcode":0' in text.replace(" ", ""):
        return True, "已发送"
    return False, text or "发送失败"


def send_serverchan(conf, title, content):
    key = (conf.get("sendkey") or "").strip()
    if not key:
        return False, "未填写 SendKey"
    if key.lower().startswith("sctp"):
        uid = key[4:].split("t")[0] if "t" in key[4:] else ""
        if not uid:
            return False, "SendKey 格式不对，应为 sctp{uid}t{token}"
        url = "https://%s.push.ft07.com/send/%s.send" % (uid, key)
        payload = {"title": title, "desp": content, "tags": "WorkBuddy"}
        ok, text = _http_post(url, payload)
        return (True, "已发送") if ok and '"code":0' in text.replace(" ", "") else (False, text)
    url = "https://sctapi.ftqq.com/%s.send" % key
    ok, text = _http_post(url, {"title": title, "desp": content})
    return (True, "已发送") if ok and '"code":0' in text.replace(" ", "") else (False, text)


def send_dingtalk(conf, title, content):
    url = (conf.get("webhook") or "").strip()
    secret = (conf.get("secret") or "").strip()
    if not url:
        return False, "未填写 Webhook 地址"
    if secret:
        ts = str(int(time.time() * 1000))
        sign_raw = "%s\n%s" % (ts, secret)
        digest = hmac.new(secret.encode("utf-8"), sign_raw.encode("utf-8"), hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(digest))
        url = url + ("&" if "?" in url else "?") + "timestamp=%s&sign=%s" % (ts, sign)
    ok, text = _http_post(url, {"msgtype": "text", "text": {"content": "%s\n%s" % (title, content)}})
    return (True, "已发送") if ok and '"errcode":0' in text.replace(" ", "") else (False, text)


def send_bark(conf, title, content):
    base = (conf.get("url") or "https://api.day.app").rstrip("/")
    key = (conf.get("key") or "").strip()
    if not key:
        return False, "未填写设备 Key"
    ok, text = _http_post("%s/%s" % (base, key), {"title": title, "body": content, "group": "WorkBuddy"})
    return (True, "已发送") if ok and '"code":200' in text.replace(" ", "") else (False, text)


def send_telegram(conf, title, content):
    token = (conf.get("token") or "").strip()
    chat = (conf.get("chat_id") or "").strip()
    if not token or not chat:
        return False, "未填写 Token 或 Chat ID"
    ok, text = _http_post("https://api.telegram.org/bot%s/sendMessage" % token,
                          {"chat_id": chat, "text": "%s\n%s" % (title, content)})
    return (True, "已发送") if ok and '"ok":true' in text.replace(" ", "") else (False, text)


def send_webhook(conf, title, content):
    url = (conf.get("url") or "").strip()
    if not url:
        return False, "未填写地址"
    ok, text = _http_post(url, {"title": title, "content": content})
    return (True, "已发送") if ok else (False, text)


def send_email(conf, title, content):
    host = (conf.get("host") or "").strip()
    user = (conf.get("user") or "").strip()
    password = conf.get("password") or ""
    to = (conf.get("to") or "").strip()
    if not host or not to:
        return False, "服务器或收件人未填"
    try:
        port = int(conf.get("port") or (465 if conf.get("ssl") else 587))
    except (TypeError, ValueError):
        port = 465
    sender = user or "workbuddy@localhost"
    msg = MIMEText(content, "plain", "utf-8")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = formataddr((str(Header("WorkBuddy 签到", "utf-8")), sender))
    msg["To"] = to
    try:
        if conf.get("ssl", True):
            server = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            if port in (587, 25) and conf.get("starttls"):
                server.starttls()
        if user and password:
            server.login(user, password)
        server.sendmail(sender, [x.strip() for x in to.split(",") if x.strip()], msg.as_string())
        server.quit()
        return True, "已发送"
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:120])


SENDERS = {
    "wecom": send_wecom, "serverchan": send_serverchan, "dingtalk": send_dingtalk,
    "bark": send_bark, "telegram": send_telegram, "webhook": send_webhook, "email": send_email,
}


def build_message(action, result, report, detail, attention=False):
    stamp = local_now().strftime("%Y-%m-%d %H:%M")
    day = local_now().strftime("%m-%d")
    if attention:
        title = "WorkBuddy 签到异常 %s" % day
    else:
        title = "WorkBuddy 签到日报 %s" % day
    lines = ["%s结果：%s" % ("【需要处理】" if attention else "",
                          NOTIFY_RESULT_CN.get(result, result or "未知")),
             "详情：%s" % (report or "无")]
    if attention:
        if CONSOLE_URL:
            lines.append("处理：打开控制台 %s 查看「登录与凭据」" % CONSOLE_URL)
        else:
            lines.append("处理：打开控制台「登录与凭据」重新登录")
        lines.append("说明：凭据未恢复前，定时任务每次都会重试并失败")
    if isinstance(detail, dict):
        bits = []
        if detail.get("remaining_credits") is not None:
            bits.append("积分余额 %s" % detail.get("remaining_credits"))
        if detail.get("energy") is not None:
            bits.append("能量 %s" % detail.get("energy"))
        if detail.get("streak_days") is not None:
            bits.append("连签 %s 天" % detail.get("streak_days"))
        if bits:
            lines.append("成长中心：" + " / ".join(bits))
        pending = detail.get("pending_activities") or []
        if pending:
            lines.append("待完成活动：" + "、".join(
                (p.get("title") or "") for p in pending if isinstance(p, dict)))
    try:
        info = auth_summary()
        left = info.get("days_left")
        if info.get("present") and left is not None and left <= 7:
            lines.append("注意：登录凭据还剩 %s 天到期，请到控制台重新扫码登录" % left)
    except Exception:
        pass
    lines.append("时间：%s" % stamp)
    return title, "\n".join(lines)


def _alert_suppressed(result):
    """轮询里同一异常短时间内只提醒一次，避免一天刷六遍。"""
    try:
        last = (load_state().get("last_alert") or {})
        if last.get("result") != result:
            return False
        return time.time() - float(last.get("ts") or 0) < ALERT_QUIET_HOURS * 3600
    except Exception:
        return False


def _mark_alert(result):
    try:
        st = load_state()
        st["last_alert"] = {"result": result, "ts": time.time(),
                            "at": local_now().strftime("%Y-%m-%d %H:%M:%S")}
        save_state(st)
    except Exception:
        pass


def _clear_alert():
    try:
        st = load_state()
        if st.pop("last_alert", None) is not None:
            save_state(st)
    except Exception:
        pass


def dispatch_notify(cfg, trigger, action, result, report, detail=None):
    ncfg = cfg.get("notify") or {}
    if not ncfg.get("enabled"):
        return []
    attention = result in ATTENTION_RESULTS
    poll = action in ("silent-poll", "silent-growth")
    if not attention:
        _clear_alert()
    if poll and not ncfg.get("push_poll") and not attention:
        return []
    # 出异常时必须推，不受"手动执行也要推送"开关的限制
    if trigger == "manual" and not ncfg.get("push_manual") and not attention:
        return []
    # 每日定时是当天的主汇报，不做抑制
    if attention and poll and trigger != "schedule-daily" and _alert_suppressed(result):
        append_log({"action": "notify", "trigger": trigger, "result": "OK",
                    "report": "同类异常 %s 小时内已提醒过，本次跳过" % ALERT_QUIET_HOURS,
                    "exit_code": 0, "detail": {"suppressed": result}})
        return []
    title, content = build_message(action, result, report, detail, attention)
    out = []
    for name, sender in SENDERS.items():
        conf = (ncfg.get("channels") or {}).get(name) or {}
        if not conf.get("enabled"):
            continue
        try:
            ok, msg = sender(conf, title, content)
        except Exception as e:
            ok, msg = False, type(e).__name__
        out.append({"channel": name, "name": CHANNEL_NAMES.get(name, name), "ok": ok, "message": msg})
        append_log({"action": "notify", "trigger": trigger, "result": "OK" if ok else "ERROR",
                    "report": "%s：%s" % (CHANNEL_NAMES.get(name, name), msg),
                    "exit_code": 0, "detail": {"channel": name}})
    if attention and out:
        _mark_alert(result)
    try:
        st = load_state()
        st["last_notify"] = {"ts": local_now().strftime("%Y-%m-%d %H:%M:%S"),
                             "title": title, "attention": attention, "items": out}
        save_state(st)
    except Exception:
        pass
    return out


def build_env(with_notify=True):
    cfg = load_config()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["XDG_DATA_HOME"] = str(XDG_DIR)
    env["WORKBUDDY_ACCOUNTS_DIR"] = str(ACCOUNTS_DIR)
    env["WORKBUDDY_SIGNIN_LOG"] = str(DATA_DIR / "signin.log")
    env.pop("WORKBUDDY_AUTH_FILE", None)
    env.pop("WORKBUDDY_SERVERCHAN_SENDKEY", None)
    for key, value in (cfg.get("env") or {}).items():
        value = (value or "").strip()
        if key == "WORKBUDDY_SERVERCHAN_SENDKEY":
            # 推送统一由控制台的多渠道通知负责，避免脚本和网页各发一份
            continue
        if value:
            env[key] = value
    p = find_auth()
    if p and not env.get("WORKBUDDY_AUTH_FILE"):
        env["WORKBUDDY_AUTH_FILE"] = str(p)
    return env


def run_signin(action, account=None, trigger="manual", with_notify=True):
    """后台执行一次 signin.py，结果写入 TASKS 与日志。"""
    if action not in ACTIONS:
        return None
    task_id = uuid.uuid4().hex[:12]
    task = {"id": task_id, "action": action, "account": account or "",
            "trigger": trigger, "status": "running",
            "started": local_now().strftime("%Y-%m-%d %H:%M:%S"),
            "finished": "", "exit_code": None, "report": "", "raw": None,
            "stdout": "", "stderr": ""}
    TASKS[task_id] = task

    def worker():
        cmd = [sys.executable, str(SIGNIN_PY), action]
        if account:
            cmd += ["--account", account]
        try:
            proc = subprocess.run(cmd, cwd=str(APP_DIR), env=build_env(with_notify),
                                  capture_output=True, text=True, timeout=600)
            task["exit_code"] = proc.returncode
            task["stdout"] = (proc.stdout or "").strip()
            task["stderr"] = (proc.stderr or "").strip()
            lines = [x for x in (proc.stdout or "").strip().splitlines() if x.strip()]
            parsed = None
            if lines:
                try:
                    parsed = json.loads(lines[-1])
                except Exception:
                    pass
            if parsed is None and action.startswith("silent"):
                try:
                    slog = DATA_DIR / "signin.log"
                    if slog.exists():
                        entries = [x.strip() for x in slog.read_text(encoding="utf-8").splitlines() if x.strip()]
                        for entry in reversed(entries[-5:]):
                            m = re.search(r"(\{.*\})\s*$", entry)
                            if m:
                                parsed = json.loads(m.group(1))
                                break
                except Exception:
                    pass
            if parsed is None:
                fallback = (proc.stdout or proc.stderr or "").strip()
                parsed = {"result": "OK_NO_OUTPUT" if proc.returncode == 0 else "UNKNOWN",
                          "report": fallback[:1000] or "静默模式执行完成，结果已写入 signin.log"}
            task["raw"] = normalize_result(parsed) if isinstance(parsed, dict) else parsed
            parsed = task["raw"]
            task["report"] = parsed.get("report", "") if isinstance(parsed, dict) else ""
        except subprocess.TimeoutExpired:
            task["exit_code"] = -9
            task["report"] = "执行超时（600 秒）"
            task["raw"] = {"result": "TIMEOUT", "report": task["report"]}
        except Exception as e:
            task["exit_code"] = -1
            task["report"] = "执行异常: %s" % type(e).__name__
            task["raw"] = {"result": "ERROR", "report": task["report"]}
        task["status"] = "done"
        task["finished"] = local_now().strftime("%Y-%m-%d %H:%M:%S")
        append_log({
            "action": action, "account": account or "", "trigger": trigger,
            "result": (task["raw"] or {}).get("result"),
            "report": task["report"], "exit_code": task["exit_code"],
            "needs_attention": (task["raw"] or {}).get("needs_attention", False),
            "detail": task["raw"],
        })
        st = load_state()
        st["runs"] = st.get("runs", 0) + 1
        st["last_result"] = task["report"]
        st["last_run"] = task["finished"]
        save_state(st)
        try:
            dispatch_notify(load_config(), trigger, action,
                            (task["raw"] or {}).get("result"), task["report"], task["raw"])
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()
    return task_id


def strip_ansi(text):
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    text = re.sub(r"\x1b\][^\x07]*\x07", "", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    return text


def make_qr(url):
    try:
        import segno
        qr = segno.make(url, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=5)
        return buf.getvalue().decode("utf-8")
    except Exception:
        return None


def login_worker(sid):
    """用伪终端驱动 CodeBuddy CLI 登录，抓取授权链接。"""
    st = LOGIN_SESSIONS[sid]
    try:
        if not Path(CLI_BIN).exists():
            st["status"] = "error"
            st["message"] = ("当前镜像没有内置 CodeBuddy CLI，无法在容器内扫码登录。"
                            "请在「登录与凭据」里导入凭据文件，或改用完整版镜像 %s:latest" % HUB_IMAGE)
            return
        master, slave = pty.openpty()
        env = build_env(with_notify=False)
        env["HOME"] = str(DATA_DIR)
        env["CODEBUDDY_CONFIG_DIR"] = str(DATA_DIR / "codebuddy")
        env["TERM"] = "xterm-256color"
        proc = subprocess.Popen([CLI_BIN], stdin=slave, stdout=slave, stderr=slave,
                                cwd=str(DATA_DIR), env=env, start_new_session=True)
        os.close(slave)
        st["pid"] = proc.pid
        tail = ""
        start = time.time()
        flags = {"trust": False, "method": False, "fallback": False}
        deadline = start + 300
        while time.time() < deadline and st["status"] != "cancelled":
            ready, _, _ = select.select([master], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(master, 8192)
                except OSError:
                    break
                if not chunk:
                    break
                tail += chunk.decode("utf-8", "replace")
                tail = tail[-30000:]
            elapsed = time.time() - start
            clean = strip_ansi(tail)
            if "Do you trust the files in this folder" in clean and not flags["trust"]:
                try:
                    os.write(master, b"\r")
                except OSError:
                    pass
                flags["trust"] = True
            if "Select login method" in clean and not flags["method"]:
                try:
                    os.write(master, b"\r")
                except OSError:
                    pass
                flags["method"] = True
            if elapsed > 9 and not flags["method"] and not flags["fallback"]:
                try:
                    os.write(master, b"\r")
                except OSError:
                    pass
                flags["fallback"] = True
            if not st.get("url"):
                compact = re.sub(r"\s+", "", clean)
                m = re.search(r"https://copilot\.tencent\.com/login\?platform=CLI&state=([A-Za-z0-9\-]+)&version=([0-9.]+)", compact)
                if m:
                    url = m.group(0)
                    st["url"] = url
                    st["qr"] = make_qr(url)
                    st["status"] = "waiting"
                    st["message"] = "请用手机或浏览器打开链接完成登录"
            if find_auth() and st.get("url"):
                try:
                    content = find_auth().read_text(encoding="utf-8")
                    if "accessToken" in content or "auth" in content:
                        st["status"] = "success"
                        st["message"] = "登录成功，凭据已写入"
                        break
                except Exception:
                    pass
            if proc.poll() is not None:
                break
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            pass
        try:
            os.close(master)
        except Exception:
            pass
        if st["status"] in ("starting", "waiting"):
            st["status"] = "success" if find_auth() else "expired"
            st["message"] = "登录成功，凭据已写入" if find_auth() else "授权等待已结束，请重新发起登录"
    except Exception as e:
        st["status"] = "error"
        st["message"] = "登录流程异常: %s" % type(e).__name__


def start_login():
    sid = uuid.uuid4().hex[:12]
    LOGIN_SESSIONS[sid] = {
        "id": sid, "status": "starting", "url": "", "qr": "",
        "message": "正在启动 CodeBuddy CLI 登录", "started": time.time(), "pid": None,
    }
    threading.Thread(target=login_worker, args=(sid,), daemon=True).start()
    return sid


def cancel_login(sid):
    st = LOGIN_SESSIONS.get(sid)
    if not st:
        return False
    st["status"] = "cancelled"
    st["message"] = "已取消"
    if st.get("pid"):
        try:
            os.killpg(st["pid"], signal.SIGTERM)
        except Exception:
            pass
    return True


def scheduler_worker():
    last_cleanup = ""
    # 让启动横幅先打印完，日志顺序才看得懂
    time.sleep(3)
    while True:
        try:
            cfg = load_config()
            sch = cfg.get("schedule") or {}
            now = local_now()
            state = load_state()
            # 每天清一次过期日志，避免数据卷无限增长
            today = now.strftime("%Y-%m-%d")
            if last_cleanup != today:
                dropped = cleanup_logs()
                if dropped:
                    print("[定时] 清理过期日志 %d 份" % dropped, flush=True)
                last_cleanup = today
            # 还没有任何凭据时定时任务没有意义，等用户在页面登录后再开始
            if not find_auth():
                time.sleep(20)
                continue
            if sch.get("daily_enabled") and state.get("last_daily") != now.strftime("%Y-%m-%d"):
                hh, mm = (sch.get("daily_time") or "00:05").split(":")
                if (now.hour, now.minute) >= (int(hh), int(mm)):
                    print("[定时] 每日签到触发 %s" % now.strftime("%Y-%m-%d %H:%M:%S"), flush=True)
                    run_signin("auto", trigger="schedule-daily",
                               with_notify=bool((cfg.get("notify") or {}).get("enabled")))
                    state["last_daily"] = now.strftime("%Y-%m-%d")
                    # 刚跑完完整签到，轮询没意义，顺带把轮询计时也推后
                    state["last_poll"] = time.time()
                    save_state(state)
            interval = max(1, int(sch.get("poll_interval_hours") or 4))
            if sch.get("poll_enabled") and time.time() - state.get("last_poll", 0) >= interval * 3600:
                print("[定时] 轮询补签触发 %s" % now.strftime("%Y-%m-%d %H:%M:%S"), flush=True)
                # 交给 dispatch_notify 判断：正常空跑不推，出现未登录之类的异常必须推
                run_signin("silent-poll", trigger="schedule-poll",
                           with_notify=bool((cfg.get("notify") or {}).get("enabled")))
                state["last_poll"] = time.time()
                save_state(state)
        except Exception as exc:
            print("[定时] 调度异常 %s: %s" % (type(exc).__name__, exc), flush=True)
        time.sleep(20)


ensure_dirs()
CFG = load_config()
APP_VERSION = "1.5.0"
app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
app.secret_key = CFG["secret_key"]
app.config.update(
    JSON_AS_ASCII=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,  # 导入凭据用不到更大的请求体
)

# 登录失败限速：同一来源 5 分钟内失败 5 次就先挡住，避免密码被穷举
LOGIN_FAILS = {}
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_SECONDS = 300
LOGIN_LOCK = threading.Lock()

# 日志保留天数，0 表示不清理
LOG_RETENTION_DAYS = int(os.environ.get("LOG_RETENTION_DAYS", "30") or 30)


def client_ip():
    """反代后面拿真实来源 IP，直接暴露时用 socket 对端地址。"""
    addr = request.remote_addr or ""
    if addr.startswith(("127.", "10.", "192.168.", "172.16.", "172.17.",
                        "172.18.", "172.19.", "172.2", "172.30.", "172.31.", "::1")):
        forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return addr


def login_blocked():
    ip = client_ip()
    now = time.time()
    with LOGIN_LOCK:
        hits = [t for t in LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW_SECONDS]
        LOGIN_FAILS[ip] = hits
        return len(hits) >= LOGIN_MAX_FAILS


def login_failed():
    ip = client_ip()
    with LOGIN_LOCK:
        LOGIN_FAILS.setdefault(ip, []).append(time.time())


def login_succeeded():
    with LOGIN_LOCK:
        LOGIN_FAILS.pop(client_ip(), None)


def cleanup_logs(keep_days=None):
    """按天切分的 jsonl 日志长期不清理会一直涨，启动和每天调度各清一次。"""
    days = LOG_RETENTION_DAYS if keep_days is None else keep_days
    if days <= 0:
        return 0
    cutoff = local_now() - timedelta(days=days)
    removed = 0
    try:
        for p in LOG_DIR.glob("*.jsonl"):
            m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.jsonl", p.name)
            if not m:
                continue
            try:
                stamp = datetime.strptime(m.group(1), "%Y-%m-%d")
            except ValueError:
                continue
            if stamp < cutoff:
                p.unlink(missing_ok=True)
                removed += 1
    except Exception:
        pass
    return removed


def need_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("ok"):
            return jsonify({"error": "unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper


@app.after_request


@app.after_request
def no_cache(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/")
def index():
    return send_from_directory(str(STATIC_DIR), "index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "version": APP_VERSION,
                    "auth": find_auth() is not None,
                    "time": local_now().strftime("%Y-%m-%d %H:%M:%S")})


@app.get("/api/setup/status")
def setup_status():
    return jsonify({"need_setup": not bool(load_config().get("password_hash"))})


@app.post("/api/setup")
def setup():
    data = request.get_json(silent=True) or {}
    password = (data.get("password") or "").strip()
    if len(password) < 6:
        return jsonify({"error": "密码至少 6 位"}), 400
    if load_config().get("password_hash"):
        return jsonify({"error": "密码已设置"}), 400
    cfg = load_config()
    cfg["password_hash"] = generate_password_hash(password)
    save_config(cfg)
    session.permanent = True
    session["ok"] = True
    return jsonify({"ok": True})


@app.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    password = data.get("password") or ""
    cfg = load_config()
    if not cfg.get("password_hash"):
        return jsonify({"error": "尚未设置密码"}), 400
    if login_blocked():
        return jsonify({"error": "密码错误次数过多，请 5 分钟后再试"}), 429
    if not check_password_hash(cfg["password_hash"], password):
        login_failed()
        return jsonify({"error": "密码不正确"}), 403
    login_succeeded()
    session.permanent = True
    session["ok"] = True
    return jsonify({"ok": True})


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.post("/api/password")
@need_auth
def change_password():
    data = request.get_json(silent=True) or {}
    old, new = (data.get("old") or ""), (data.get("new") or "").strip()
    cfg = load_config()
    if not check_password_hash(cfg["password_hash"], old):
        return jsonify({"error": "原密码不正确"}), 403
    if len(new) < 6:
        return jsonify({"error": "新密码至少 6 位"}), 400
    cfg["password_hash"] = generate_password_hash(new)
    save_config(cfg)
    return jsonify({"ok": True})


@app.get("/api/state")
@need_auth
def state():
    cfg = load_config()
    st = load_state()
    latest = {}
    for item in read_logs(limit=20):
        if item.get("action") in ACTIONS:
            latest = item
            break
    growth = latest_growth()
    sch = cfg.get("schedule") or {}
    nxt = ""
    if sch.get("daily_enabled"):
        nxt = "每日 %s" % (sch.get("daily_time") or "00:05")
    if sch.get("poll_enabled"):
        nxt += " + 每 %s 小时轮询" % sch.get("poll_interval_hours", 4)
    return jsonify({
        "auth": auth_summary(),
        "config_ok": bool(cfg.get("password_hash")),
        "schedule": sch,
        "notify_enabled": bool((cfg.get("notify") or {}).get("enabled")),
        "next_schedule": nxt or "未启用",
        "runs": st.get("runs", 0),
        "last_run": st.get("last_run", ""),
        "last_result": st.get("last_result", ""),
        "latest": latest,
        "checkin": latest_checkin(),
        "growth": growth,
        "server_time": local_now().strftime("%Y-%m-%d %H:%M:%S"),
        "signin_exists": SIGNIN_PY.is_file(),
        "cli_exists": Path(CLI_BIN).is_file(),
    })


@app.post("/api/run")
@need_auth
def api_run():
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "auto").strip()
    account = (data.get("account") or "").strip()
    if action not in ACTIONS:
        return jsonify({"error": "不支持的命令: %s" % action}), 400
    running = [t for t in TASKS.values() if t["status"] == "running"]
    if running:
        return jsonify({"error": "已有任务在执行中，请稍候", "task_id": running[0]["id"]}), 409
    tid = run_signin(action, account=account, trigger="manual",
                     with_notify=bool(load_config().get("notify_enabled")))
    return jsonify({"task_id": tid})


@app.get("/api/task/<tid>")
@need_auth
def api_task(tid):
    task = TASKS.get(tid)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify(task)


@app.get("/api/logs")
@need_auth
def api_logs():
    day = request.args.get("date") or None
    if day and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        day = None
    keyword = request.args.get("keyword") or ""
    try:
        limit = min(1000, max(1, int(request.args.get("limit") or 200)))
    except ValueError:
        limit = 200
    items = read_logs(day=day, limit=limit, keyword=keyword)
    days = sorted([p.stem for p in LOG_DIR.glob("*.jsonl")], reverse=True)[:30]
    return jsonify({"items": items, "days": days, "date": day or local_now().strftime("%Y-%m-%d")})


@app.get("/api/logs/download")
@need_auth
def api_logs_download():
    day = request.args.get("date") or local_now().strftime("%Y-%m-%d")
    p = log_path(day)
    if not p.exists():
        return jsonify({"error": "无此日期日志"}), 404
    from flask import Response
    return Response(p.read_text(encoding="utf-8"), mimetype="text/plain",
                    headers={"Content-Disposition": "attachment; filename=signin-%s.jsonl" % day})


@app.delete("/api/logs")
@need_auth
def api_logs_clear():
    day = request.args.get("date") or local_now().strftime("%Y-%m-%d")
    p = log_path(day)
    if p.exists():
        p.unlink()
    return jsonify({"ok": True})


@app.route("/api/schedule", methods=["GET", "POST"])
@need_auth
def api_schedule():
    cfg = load_config()
    if request.method == "GET":
        return jsonify({"schedule": cfg["schedule"], "state": load_state()})
    data = request.get_json(silent=True) or {}
    sch = cfg["schedule"]
    sch["daily_enabled"] = bool(data.get("daily_enabled"))
    sch["poll_enabled"] = bool(data.get("poll_enabled"))
    t = (data.get("daily_time") or "00:05").strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        return jsonify({"error": "时间格式应为 HH:MM"}), 400
    sch["daily_time"] = t
    try:
        hours = int(data.get("poll_interval_hours") or 4)
    except (TypeError, ValueError):
        hours = 4
    sch["poll_interval_hours"] = max(1, min(24, hours))
    save_config(cfg)
    return jsonify({"ok": True, "schedule": sch})


@app.route("/api/settings", methods=["GET", "POST"])
@need_auth
def api_settings():
    cfg = load_config()
    if request.method == "GET":
        env = dict(cfg["env"])
        key = env.get("WORKBUDDY_SERVERCHAN_SENDKEY", "")
        env["WORKBUDDY_SERVERCHAN_SENDKEY"] = ("*" * 8 + key[-4:]) if key else ""
        return jsonify({"env": env, "notify_enabled": bool((cfg.get("notify") or {}).get("enabled")),
                        "notify_stage": "本阶段不启用通知，配置仅保存"})
    data = request.get_json(silent=True) or {}
    incoming = data.get("env") or {}
    for k in DEFAULT_CONFIG["env"]:
        if k in incoming:
            value = str(incoming[k] or "").strip()
            if value.startswith("*"):
                continue
            cfg["env"][k] = value
    if "notify_enabled" in data:
        cfg["notify_enabled"] = False
    save_config(cfg)
    return jsonify({"ok": True, "notify_enabled": False})


def _mask(value, keep=4):
    value = value or ""
    if not value:
        return ""
    if len(value) <= keep:
        return "*" * len(value)
    return "*" * 6 + value[-keep:]


def masked_notify(ncfg):
    out = {"enabled": bool(ncfg.get("enabled")), "push_poll": bool(ncfg.get("push_poll")),
           "push_manual": bool(ncfg.get("push_manual")), "channels": {}}
    for name, conf in (ncfg.get("channels") or {}).items():
        item = dict(conf)
        for secret in ("webhook", "sendkey", "password", "token"):
            if secret in item and item[secret]:
                item[secret] = _mask(str(item[secret]))
        out["channels"][name] = item
    return out


@app.route("/api/notify", methods=["GET", "POST"])
@need_auth
def api_notify():
    cfg = load_config()
    ncfg = cfg["notify"]
    if request.method == "GET":
        return jsonify(masked_notify(ncfg))
    data = request.get_json(silent=True) or {}
    ncfg["enabled"] = bool(data.get("enabled"))
    ncfg["push_poll"] = bool(data.get("push_poll"))
    ncfg["push_manual"] = bool(data.get("push_manual"))
    incoming = data.get("channels") or {}
    for name, defaults in DEFAULT_CONFIG["notify"]["channels"].items():
        conf = ncfg["channels"].setdefault(name, dict(defaults))
        src = incoming.get(name) or {}
        if "enabled" in src:
            conf["enabled"] = bool(src.get("enabled"))
        for key in defaults:
            if key == "enabled" or key not in src:
                continue
            value = src.get(key)
            if key == "port":
                try:
                    conf["port"] = int(value or defaults[key])
                except (TypeError, ValueError):
                    conf["port"] = defaults[key]
                continue
            if key == "ssl":
                conf["ssl"] = bool(value)
                continue
            text = str(value or "").strip()
            if text.startswith("*") and conf.get(key):
                continue
            conf[key] = text
    save_config(cfg)
    return jsonify({"ok": True, "notify": masked_notify(ncfg)})


@app.post("/api/notify/test")
@need_auth
def api_notify_test():
    data = request.get_json(silent=True) or {}
    only = (data.get("channel") or "").strip()
    cfg = load_config()
    title = "WorkBuddy 测试推送"
    content = "这是一条测试消息，收到说明通道配置正确。\n时间：%s" % local_now().strftime("%Y-%m-%d %H:%M:%S")
    results = []
    for name, sender in SENDERS.items():
        if only and name != only:
            continue
        conf = (cfg["notify"].get("channels") or {}).get(name) or {}
        if not only and not conf.get("enabled"):
            continue
        try:
            ok, msg = sender(conf, title, content)
        except Exception as e:
            ok, msg = False, type(e).__name__
        results.append({"channel": name, "name": CHANNEL_NAMES.get(name, name), "ok": ok, "message": msg})
    if not results:
        return jsonify({"ok": False, "message": "没有可用的通道，先启用至少一个并保存", "items": []})
    return jsonify({"ok": all(x["ok"] for x in results), "items": results})


@app.get("/api/accounts")
@need_auth
def api_accounts():
    try:
        proc = subprocess.run([sys.executable, str(SIGNIN_PY), "accounts"],
                              cwd=str(APP_DIR), env=build_env(with_notify=False),
                              capture_output=True, text=True, timeout=60)
        return jsonify({"ok": proc.returncode == 0, "output": (proc.stdout or "").strip(),
                        "error": (proc.stderr or "").strip()})
    except Exception as e:
        return jsonify({"ok": False, "output": "", "error": type(e).__name__}), 500


@app.post("/api/accounts/action")
@need_auth
def api_accounts_action():
    data = request.get_json(silent=True) or {}
    op = (data.get("op") or "").strip()
    name = (data.get("name") or "").strip()
    if op not in ("bind", "use", "unbind"):
        return jsonify({"error": "不支持的账号操作"}), 400
    if op != "use" and not re.fullmatch(r"[\w.\-一-龥]{1,32}", name):
        return jsonify({"error": "账号名不合法"}), 400
    cmd = [sys.executable, str(SIGNIN_PY), op]
    if name:
        cmd.append(name)
    try:
        proc = subprocess.run(cmd, cwd=str(APP_DIR), env=build_env(with_notify=False),
                              capture_output=True, text=True, timeout=120)
        return jsonify({"ok": proc.returncode == 0, "output": (proc.stdout or "").strip(),
                        "error": (proc.stderr or "").strip()})
    except Exception as e:
        return jsonify({"ok": False, "output": "", "error": type(e).__name__}), 500


@app.get("/api/auth/status")
@need_auth
def api_auth_status():
    return jsonify({"auth": auth_summary(), "cli_exists": Path(CLI_BIN).is_file(),
                    "cli_path": CLI_BIN})


@app.post("/api/auth/login/start")
@need_auth
def api_auth_login_start():
    for sid, st in list(LOGIN_SESSIONS.items()):
        if st["status"] in ("starting", "waiting"):
            cancel_login(sid)
    return jsonify({"id": start_login()})


@app.get("/api/auth/login/poll")
@need_auth
def api_auth_login_poll():
    sid = request.args.get("id") or ""
    st = LOGIN_SESSIONS.get(sid)
    if not st:
        return jsonify({"error": "登录会话不存在"}), 404
    return jsonify({k: v for k, v in st.items() if k != "pid"})


@app.post("/api/auth/login/cancel")
@need_auth
def api_auth_login_cancel():
    data = request.get_json(silent=True) or {}
    return jsonify({"ok": cancel_login(data.get("id") or "")})


@app.post("/api/auth/import")
@need_auth
def api_auth_import():
    data = request.get_json(silent=True) or {}
    text = (data.get("content") or "").strip()
    if not text:
        return jsonify({"error": "凭据内容为空"}), 400
    try:
        parsed = json.loads(text)
    except Exception:
        return jsonify({"error": "不是合法 JSON"}), 400
    if not isinstance(parsed, dict) or not any(k in parsed for k in ("auth", "accessToken", "account")):
        return jsonify({"error": "缺少 auth / accessToken 字段，不像是登录凭据"}), 400
    target = AUTH_DIR / ("imported-%s.info" % local_now().strftime("%Y%m%d%H%M%S"))
    target.write_text(json.dumps(parsed, ensure_ascii=False), encoding="utf-8")
    os.chmod(target, 0o600)
    return jsonify({"ok": True, "file": target.name})


@app.delete("/api/auth")
@need_auth
def api_auth_delete():
    removed = []
    for p in [CLI_AUTH_FILE] + sorted(AUTH_DIR.glob("*.info")):
        if p.is_file():
            p.unlink()
            removed.append(p.name)
    return jsonify({"ok": True, "removed": removed})


@app.get("/api/doctor")
@need_auth
def api_doctor():
    try:
        proc = subprocess.run([sys.executable, str(SIGNIN_PY), "doctor"],
                              cwd=str(APP_DIR), env=build_env(with_notify=False),
                              capture_output=True, text=True, timeout=60)
        return jsonify({"ok": proc.returncode == 0, "output": (proc.stdout or "").strip(),
                        "error": (proc.stderr or "").strip()})
    except Exception as e:
        return jsonify({"ok": False, "output": "", "error": type(e).__name__}), 500


@app.get("/api/capabilities")
@need_auth
def api_capabilities():
    return jsonify({"actions": [
        {"cmd": "auto", "title": "签到 + 成长中心", "desc": "今天的签到、礼物、补登、连登兑换、抽奖、Buddy 一次做完"},
        {"cmd": "silent", "title": "静默签到 + 成长中心", "desc": "同上，结果只写日志，适合定时任务"},
        {"cmd": "growth", "title": "只跑成长中心", "desc": "不动签到，只处理礼物、任务、Buddy、抽奖"},
        {"cmd": "silent-poll", "title": "轮询补签", "desc": "没签才补签，顺带成长中心，空跑不写日志"},
        {"cmd": "silent-growth", "title": "轮询补签（旧命令）", "desc": "与轮询补签行为一致，保留兼容"},
        {"cmd": "status", "title": "查签到状态", "desc": "只看今天签没签，不做任何领取"},
        {"cmd": "doctor", "title": "离线自检", "desc": "检查凭据格式和运行环境，不联网"},
        {"cmd": "claim", "title": "只领签到", "desc": "仅领取今日签到积分，重复执行无副作用"},
        {"cmd": "all", "title": "查状态并领取", "desc": "先查状态，没签就领，跳过成长中心"},
    ]})


threading.Thread(target=scheduler_worker, daemon=True).start()


def startup_banner():
    cfg = load_config()
    sch = cfg.get("schedule") or {}
    ncfg = cfg.get("notify") or {}
    auth_ok = bool(find_auth())
    enabled_ch = [CHANNEL_NAMES.get(k, k) for k, v in (ncfg.get("channels") or {}).items() if v.get("enabled")]
    print("=" * 52, flush=True)
    print("WorkBuddy 签到控制台已启动", flush=True)
    print("数据目录：%s" % DATA_DIR, flush=True)
    print("登录凭据：%s" % ("已就绪" if auth_ok else "缺失，请在网页完成登录"), flush=True)
    print("访问密码：%s" % ("已设置" if cfg.get("password_hash") else "未设置，首次访问需初始化"), flush=True)
    print("定时任务：每日 %s %s，轮询 %s 小时 %s" % (
        sch.get("daily_time", "00:05"), "开启" if sch.get("daily_enabled") else "关闭",
        sch.get("poll_interval_hours", 4), "开启" if sch.get("poll_enabled") else "关闭"), flush=True)
    print("通知推送：%s，已启用通道 %s" % (
        "开启" if ncfg.get("enabled") else "关闭",
        "、".join(enabled_ch) if enabled_ch else "无"), flush=True)
    print("监听端口：%s" % os.environ.get("WEB_PORT", "8080"), flush=True)
    print("日志保留：%s" % ("%d 天" % LOG_RETENTION_DAYS if LOG_RETENTION_DAYS > 0 else "不清理"), flush=True)
    print("=" * 52, flush=True)


cleanup_logs()
startup_banner()

if __name__ == "__main__":
    from waitress import serve
    serve(app, host="0.0.0.0", port=int(os.environ.get("WEB_PORT", "8080")), threads=8)
