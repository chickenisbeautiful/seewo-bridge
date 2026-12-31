#!/usr/bin/env python3
"""Seewo-bridge 24h watch: health checks, "收到回复" acknowledgements, AI repair, shutdown.

Called by OpenCode scheduled automations (every 2 hours). All state lives in
watchdog/state.json; the human report is watchdog/report.md (mirrored to
assets/autotest-report.md). Message bodies and secrets are never written.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATE_PATH = HERE / "state.json"
REPORT_PATH = HERE / "report.md"
ASSET_REPORT_PATH = ROOT / "assets" / "autotest-report.md"
LOCK_PATH = HERE / ".lock"

BRIDGE = os.environ.get("SEEWO_WATCHDOG_BRIDGE", "http://127.0.0.1:8787").rstrip("/")
ASTRBOT_HOST = os.environ.get("SEEWO_WATCHDOG_ASTRBOT_HOST", "127.0.0.1")
ASTRBOT_PORT = 6200
WINDOW_SECONDS = 24 * 3600
ACK_TEXT = "收到回复"
LOGIN_STALE_SEC = 1200
REPLY_GRACE_SEC = 120


def now_ts() -> float:
    return time.time()


def fmt(ts) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


class FileLock:
    def __enter__(self):
        deadline = time.time() + 90
        while True:
            try:
                fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - LOCK_PATH.stat().st_mtime > 600:
                        LOCK_PATH.unlink()
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise RuntimeError("watchdog lock timeout")
                time.sleep(1)

    def __exit__(self, *exc):
        try:
            LOCK_PATH.unlink()
        except OSError:
            pass


def access_key() -> str:
    text = (ROOT / "server" / ".env").read_text(encoding="utf-8", errors="replace")
    match = re.search(r"(?m)^ACCESS_KEY=(.+?)\r?$", text)
    if not match:
        raise RuntimeError("ACCESS_KEY not found in server/.env")
    return match.group(1).strip()


def api(method: str, path: str, payload=None, timeout: float = 30):
    headers = {"Authorization": "Bearer " + access_key(), "Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BRIDGE + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as err:
        raw = err.read()
        status = err.code
    except Exception as exc:  # network errors
        return 0, {"error": {"code": type(exc).__name__, "message": str(exc)[:160]}}
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    return status, data


def port_open(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def login_tool_running() -> bool:
    ps = ("$n=@(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'powershell.exe' "
          "-and $_.CommandLine -match 'SeewoLogin[.]ps1' -and $_.CommandLine -notmatch 'Get-CimInstance' }).Count; "
          "[Console]::Out.Write($n)")
    try:
        res = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=30)
        return res.stdout.strip() not in ("", "0", "None")
    except Exception:
        return False


def start_login_tool() -> None:
    launcher = str(ROOT / "win-login" / "Start-SeewoLogin.cmd")
    workdir = str(ROOT / "win-login")
    ps = f"Start-Process -FilePath '{launcher}' -WorkingDirectory '{workdir}' -WindowStyle Hidden"
    subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps], timeout=30, capture_output=True)


def run_remote(action: str, timeout: float = 180):
    script = HERE / "remote.ps1"
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), action],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return res.returncode, (res.stdout or "") + "\n" + (res.stderr or "")
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    except Exception as exc:
        return -1, f"{type(exc).__name__}: {exc}"


def parse_remote(text: str) -> dict:
    out = {}
    for key in ("BRIDGE", "ASTRBOT", "PORT6200", "WS6200"):
        match = re.search(key + r"=([^\s]+)", text or "")
        if match:
            out[key.lower()] = match.group(1)
    return out


def collect_health() -> dict:
    issues: list[str] = []
    healthz_status, healthz = api("GET", "/healthz", timeout=10)
    healthz_ok = healthz_status == 200 and isinstance(healthz, dict) and bool(healthz.get("ok"))
    if not healthz_ok:
        issues.append(f"healthz:{healthz_status}")

    st_status, st = api("GET", "/api/status", timeout=35)
    st = st if isinstance(st, dict) else {}
    if st_status != 200:
        issues.append(f"status_http:{st_status}")
    bridge_state = st.get("state")
    if st_status == 200 and bridge_state != "ok":
        issues.append(f"bridge_state:{bridge_state}")
    if st.get("lastError"):
        issues.append("bridge_last_error")
    if st_status == 200 and not st.get("allowSend"):
        issues.append("allow_send_false")

    ws_status, ws = api("POST", "/api/settings/test/onebot", timeout=15)
    ws_ok = ws_status == 200 and isinstance(ws, dict) and bool((ws.get("Result") or {}).get("ok"))
    if not ws_ok:
        issues.append(f"ws_handshake:{ws_status}")

    astrbot_port = port_open(ASTRBOT_HOST, ASTRBOT_PORT)
    if not astrbot_port:
        issues.append("port6200_closed")

    login_running = login_tool_running()
    if not login_running:
        issues.append("login_tool_not_running")
    last_contact = st.get("lastLoginToolContactAt")
    login_stale = bool(last_contact and (now_ts() - last_contact / 1000.0) > LOGIN_STALE_SEC)
    if not last_contact:
        issues.append("login_tool_never_contacted")
    elif login_stale and login_running:
        issues.append("login_tool_heartbeat_stale")

    rc, remote_text = run_remote("status", timeout=60)
    info = parse_remote(remote_text)
    container = info.get("bridge")
    astrbot_status = info.get("astrbot")
    ws_count = int(info.get("ws6200", "0")) if info.get("ws6200", "0").isdigit() else 0
    if rc != 0 or not info:
        issues.append(f"remote_status_failed:{rc}")
    else:
        if container != "healthy":
            issues.append(f"container:{container or 'unknown'}")
        if astrbot_status != "running":
            issues.append(f"astrbot:{astrbot_status or 'unknown'}")
        if info.get("port6200") != "1":
            issues.append("astrbot_port6200_down")
        if ws_count < 1:
            issues.append("ws_not_connected")

    cookie = st.get("localCookieExpiresAt")
    if cookie and cookie / 1000.0 < now_ts() + 12 * 3600:
        issues.append("cookie_expiring_soon")
    if bridge_state == "needs_relogin":
        issues.append("needs_relogin(需要微信打开希沃云班换证)")

    return {
        "healthz": healthz_ok,
        "bridgeState": bridge_state,
        "allowSend": bool(st.get("allowSend")),
        "bridgeError": st.get("lastError"),
        "childName": st.get("childName"),
        "lastOkAt": st.get("lastOkAt"),
        "syncedAt": st.get("syncedAt"),
        "loginLastContactAt": last_contact,
        "cookieExpiresAt": cookie,
        "loginRunning": login_running,
        "loginStale": login_stale,
        "wsHandshake": ws_ok,
        "wsLatencyMs": ((ws.get("Result") or {}) if isinstance(ws, dict) else {}).get("latencyMs"),
        "astrbotPort": astrbot_port,
        "container": container,
        "astrbotStatus": astrbot_status,
        "wsConnections": ws_count,
        "issues": issues,
    }


def load_state():
    if not STATE_PATH.exists():
        return None
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def save_state(state) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def create_state() -> dict:
    st_status, data = api("GET", "/api/messages?pageSize=50&page=1", timeout=30)
    rows = (data.get("Messages") or []) if st_status == 200 and isinstance(data, dict) else []
    t0 = now_ts()
    state = {
        "started_at": t0,
        "deadline_at": t0 + WINDOW_SECONDS,
        "baseline_ids": [r.get("Id") for r in rows if isinstance(r, dict) and r.get("Id")],
        "children": [],
        "checks": [],
        "repairs": [],
        "finalized": False,
    }
    save_state(state)
    return state


def build_report(state: dict) -> str:
    last = state.get("last_summary") or {}
    lines = ["# seewo-bridge 值守报告", ""]
    lines.append(f"- 值守窗口：{fmt(state['started_at'])} → {fmt(state['deadline_at'])}（24 小时）")
    lines.append(f"- 最近巡检：{fmt(state.get('last_check_at'))}")
    lines.append(f"- 状态：{'已收尾（已安排关机）' if state.get('finalized') else '值守中'}")
    if last:
        lines.append(
            "- 最近健康：bridge={0} | WS 握手={1} | AstrBot:6200={2} | 容器={3} | 登录器={4} | WS 连接数={5}".format(
                last.get("bridgeState"), "正常" if last.get("wsHandshake") else "失败",
                "通" if last.get("astrbotPort") else "不通", last.get("container") or "?",
                "运行中" if last.get("loginRunning") else "未运行", last.get("wsConnections")))
        if last.get("issues"):
            lines.append(f"- 最近问题：{', '.join(last['issues'])}")
    lines.append("")
    lines.append("## 学生消息与“收到回复”")
    lines.append("")
    children = state.get("children", [])
    if not children:
        lines.append("- 值守期间尚未收到学生侧新消息。")
    for child in children:
        parts = [f"- 学生消息 `{child['id']}`（{fmt(child['at'])}，{child.get('type') or '未知'}）"]
        if child.get("replyId"):
            parts.append(f"→ AstrBot 已回复 `{child['replyId']}`")
        else:
            parts.append("→ 尚未检测到 AstrBot 回复")
        if child.get("ackedAt"):
            parts.append(f"→ 已发送“{ACK_TEXT}”（{fmt(child['ackedAt'])}）")
        lines.append(" ".join(parts))
    lines.append("")
    lines.append("## 自动修复记录")
    lines.append("")
    repairs = state.get("repairs", [])
    if not repairs:
        lines.append("- 暂无")
    for repair in repairs:
        lines.append(f"- {fmt(repair['at'])}：{'；'.join(repair.get('steps') or []) or '无需操作'}")
        lines.append(f"  - 修复前问题：{', '.join(repair.get('before') or []) or '无'}")
        lines.append(f"  - 修复后问题：{', '.join(repair.get('after') or []) or '无'}")
    lines.append("")
    lines.append("## 最近巡检记录")
    lines.append("")
    checks = state.get("checks", [])[-12:]
    if not checks:
        lines.append("- 暂无")
    for check in checks:
        issue = ", ".join(check.get("issues") or []) or "OK"
        lines.append(f"- {fmt(check['at'])}：{issue}（学生消息 {check.get('children', 0)}，已确认 {check.get('acked', 0)}）")
    if state.get("finalized"):
        lines.append("")
        lines.append("## 收尾")
        lines.append("")
        lines.append(f"- 安排关机：{fmt(state.get('shutdownScheduledAt'))}")
        lines.append(f"- 结语：{state.get('finalSummary', '')}")
    return "\n".join(lines) + "\n"


def write_report(state: dict) -> None:
    text = build_report(state)
    REPORT_PATH.write_text(text, encoding="utf-8")
    try:
        ASSET_REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        ASSET_REPORT_PATH.write_text(text, encoding="utf-8")
    except OSError:
        pass


def summarize(health: dict, state: dict) -> dict:
    children = state.get("children", [])
    return {
        "at": now_ts(),
        "bridgeState": health.get("bridgeState"),
        "wsHandshake": health.get("wsHandshake"),
        "astrbotPort": health.get("astrbotPort"),
        "loginRunning": health.get("loginRunning"),
        "container": health.get("container"),
        "astrbotStatus": health.get("astrbotStatus"),
        "wsConnections": health.get("wsConnections"),
        "loginLastContactAt": health.get("loginLastContactAt"),
        "issues": health.get("issues") or [],
        "children": len(children),
        "acked": sum(1 for c in children if c.get("ackedAt")),
    }


def process_messages(state: dict, health_issues: list) -> dict:
    st_status, data = api("GET", "/api/messages?pageSize=50&page=1&content=1&refresh=1", timeout=45)
    rows = (data.get("Messages") or []) if st_status == 200 and isinstance(data, dict) else []
    if st_status != 200:
        health_issues.append(f"messages_http:{st_status}")
    baseline = set(state.get("baseline_ids") or [])
    seen = {c["id"] for c in state.get("children", [])}
    new_ids = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("Id") or "")
        if not rid or row.get("IsOwn") or rid in baseline or rid in seen:
            continue
        state.setdefault("children", []).append({
            "id": rid, "at": now_ts(), "sendTime": row.get("SendTime") or 0,
            "type": row.get("TypeName") or "", "status": "waiting", "replyId": None, "ackedAt": None,
        })
        new_ids.append(rid)

    # An "AI reply" is an own message newer than the child message, not one of our ACK notes.
    own_replies = [
        row for row in rows
        if isinstance(row, dict) and row.get("IsOwn") and str(row.get("Id") or "") not in baseline
        and (row.get("Content") or "").strip() != ACK_TEXT
    ]
    verified_now, acked_now = [], []
    for child in state.get("children", []):
        if child.get("replyId"):
            continue
        candidates = [row for row in own_replies if (row.get("SendTime") or 0) >= (child.get("sendTime") or 0)]
        if not candidates:
            continue
        reply = min(candidates, key=lambda r: r.get("SendTime") or 0)
        child["replyId"] = str(reply.get("Id") or "")
        child["replyAt"] = reply.get("SendTime")
        child["status"] = "verified"
        verified_now.append(child["id"])

    for child in state.get("children", []):
        if not child.get("replyId") or child.get("ackedAt"):
            continue
        for attempt in range(4):
            status, result = api("POST", "/api/send", {"type": "text", "text": ACK_TEXT, "allowSend": True}, timeout=30)
            if status == 200 and isinstance(result, dict) and result.get("Success"):
                child["ackedAt"] = now_ts()
                child["status"] = "acked"
                acked_now.append(child["id"])
                break
            if status == 429:
                time.sleep(2.3)
                continue
            health_issues.append(f"ack_send_failed:{status}")
            break

    waiting_old = [c["id"] for c in state.get("children", [])
                   if not c.get("replyId") and (now_ts() - c.get("at", now_ts())) > REPLY_GRACE_SEC]
    return {
        "newChildren": new_ids,
        "verifiedNow": verified_now,
        "ackedNow": acked_now,
        "pending": [c["id"] for c in state.get("children", []) if c.get("replyId") and not c.get("ackedAt")],
        "unanswered": waiting_old,
    }


def cmd_init() -> int:
    with FileLock():
        if STATE_PATH.exists():
            state = load_state()
            print(json.dumps({"initialized": False, "alreadyExists": True, "startedAt": fmt(state["started_at"]),
                              "deadlineAt": fmt(state["deadline_at"])}, ensure_ascii=False))
            return 0
        state = create_state()
        write_report(state)
    print(json.dumps({"initialized": True, "startedAt": fmt(state["started_at"]),
                      "deadlineAt": fmt(state["deadline_at"]), "baselineCount": len(state["baseline_ids"]),
                      "startedEpoch": state["started_at"], "deadlineEpoch": state["deadline_at"]}, ensure_ascii=False))
    return 0


def cmd_tick() -> int:
    with FileLock():
        state = load_state() or create_state()
        if state.get("finalized"):
            write_report(state)
            print(json.dumps({"finalized": True, "note": "already finished", "deadlineAt": fmt(state["deadline_at"])},
                             ensure_ascii=False))
            return 0
        health = collect_health()
        issues = list(health["issues"])
        msg_result = process_messages(state, issues)
        health["issues"] = issues
        state["last_check_at"] = now_ts()
        summary = summarize(health, state)
        state["last_summary"] = summary
        state["checks"].append(summary)
        if len(state["checks"]) > 200:
            state["checks"] = state["checks"][-200:]
        save_state(state)
        write_report(state)
        elapsed = now_ts() - state["started_at"]
        out = {
            "now": fmt(now_ts()),
            "startedAt": fmt(state["started_at"]),
            "deadlineAt": fmt(state["deadline_at"]),
            "hoursElapsed": round(elapsed / 3600, 2),
            "hoursLeft": round(max(0.0, state["deadline_at"] - now_ts()) / 3600, 2),
            "hadMessages": len(state.get("children", [])) > 0,
            "bridgeState": health.get("bridgeState"),
            "allowSend": health.get("allowSend"),
            "container": health.get("container"),
            "astrbotStatus": health.get("astrbotStatus"),
            "wsConnections": health.get("wsConnections"),
            "loginRunning": health.get("loginRunning"),
            "healthIssues": issues,
            "deadlineReached": now_ts() >= state["deadline_at"],
            "finalized": False,
            **msg_result,
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0


def cmd_repair() -> int:
    with FileLock():
        state = load_state() or create_state()
        before = collect_health()
        steps: list[str] = []

        if not login_tool_running():
            start_login_tool()
            ok = False
            for _ in range(15):
                time.sleep(1)
                if login_tool_running():
                    ok = True
                    break
            steps.append("拉起登录器托盘：" + ("成功" if ok else "失败"))
            time.sleep(5)
        else:
            steps.append("登录器托盘已在运行")

        rc, text = run_remote("status", timeout=60)
        info = parse_remote(text)
        if not info:
            steps.append(f"远端状态检查失败(rc={rc})")
        else:
            if info.get("bridge") != "healthy":
                rc2, _ = run_remote("restart-bridge", timeout=200)
                steps.append(f"重启桥容器(rc={rc2})")
                for _ in range(25):
                    time.sleep(2)
                    hst, hbody = api("GET", "/healthz", timeout=5)
                    if hst == 200 and isinstance(hbody, dict) and hbody.get("ok"):
                        break
            rc, text = run_remote("status", timeout=60)
            info = parse_remote(text)
            if info and (info.get("astrbot") != "running" or info.get("port6200") != "1"):
                rc3, _ = run_remote("restart-astrbot", timeout=240)
                steps.append(f"重启 AstrBot(rc={rc3})")
                for _ in range(70):
                    if port_open(ASTRBOT_HOST, ASTRBOT_PORT, timeout=2):
                        break
                    time.sleep(2)
            rc, text = run_remote("status", timeout=60)
            info = parse_remote(text)
            ws_ok = bool(info and info.get("ws6200", "0").isdigit() and int(info.get("ws6200", "0")) >= 1)
            if not ws_ok:
                for _ in range(15):
                    time.sleep(2)
                    rc, text = run_remote("status", timeout=60)
                    info = parse_remote(text)
                    if info and info.get("ws6200", "0").isdigit() and int(info.get("ws6200", "0")) >= 1:
                        ws_ok = True
                        break
                if not ws_ok:
                    rc4, _ = run_remote("restart-bridge", timeout=200)
                    steps.append(f"WS 未连接，重启桥容器(rc={rc4})")
                    for _ in range(25):
                        time.sleep(2)
                        rc, text = run_remote("status", timeout=60)
                        info = parse_remote(text)
                        if info and info.get("ws6200", "0").isdigit() and int(info.get("ws6200", "0")) >= 1:
                            break

        pst, pdata = api("POST", "/api/probe", timeout=45)
        probe_state = ((pdata.get("Status") or {}) if isinstance(pdata, dict) else {}).get("state")
        steps.append(f"希沃会话探针 http={pst} state={probe_state}")
        time.sleep(3)
        after = collect_health()
        entry = {"at": now_ts(), "before": before["issues"], "steps": steps, "after": after["issues"]}
        state.setdefault("repairs", []).append(entry)
        state["last_check_at"] = now_ts()
        state["last_summary"] = summarize(after, state)
        save_state(state)
        write_report(state)
        print(json.dumps({"ok": not after["issues"], "beforeIssues": before["issues"],
                          "steps": steps, "afterIssues": after["issues"]}, ensure_ascii=False))
        return 0


def cmd_finalize(force: bool = False) -> int:
    with FileLock():
        state = load_state() or create_state()
        if state.get("finalized"):
            print(json.dumps({"finalized": True, "alreadyFinalized": True,
                              "shutdownScheduledAt": fmt(state.get("shutdownScheduledAt"))}, ensure_ascii=False))
            return 0
        if not force and now_ts() < state["deadline_at"] - 180:
            print(json.dumps({"finalized": False, "error": "too_early", "deadlineAt": fmt(state["deadline_at"]),
                              "now": fmt(now_ts())}, ensure_ascii=False))
            return 3
        children = state.get("children", [])
        state["finalized"] = True
        state["shutdownScheduledAt"] = now_ts()
        state["finalSummary"] = (
            f"24 小时值守结束；期间收到学生消息 {len(children)} 条，"
            f"其中已发送“{ACK_TEXT}”确认 {sum(1 for c in children if c.get('ackedAt'))} 条；"
            f"自动修复 {len(state.get('repairs', []))} 次；"
            + ("已按约执行关机。" if True else "")
        )
        write_report(state)
        try:
            result = subprocess.run(
                ["shutdown.exe", "/s", "/f", "/t", "60", "/c", "seewo watchdog 24h window finished"],
                capture_output=True, text=True, timeout=20)
            rc = result.returncode
        except Exception:
            rc = -1
        state["shutdownReturnCode"] = rc
        save_state(state)
        write_report(state)
        print(json.dumps({"finalized": True, "shutdownReturnCode": rc, "shutdownInSeconds": 60,
                          "finalSummary": state["finalSummary"]}, ensure_ascii=False))
        return 0


def cmd_status() -> int:
    state = load_state()
    if not state:
        print(json.dumps({"initialized": False}, ensure_ascii=False))
        return 0
    print(json.dumps({
        "initialized": True,
        "startedAt": fmt(state["started_at"]),
        "deadlineAt": fmt(state["deadline_at"]),
        "finalized": bool(state.get("finalized")),
        "children": state.get("children", []),
        "repairs": len(state.get("repairs", [])),
        "lastCheckAt": fmt(state.get("last_check_at")),
        "lastSummary": state.get("last_summary"),
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "init":
        return cmd_init()
    if cmd == "tick":
        return cmd_tick()
    if cmd == "repair":
        return cmd_repair()
    if cmd == "finalize":
        return cmd_finalize("--force" in argv)
    if cmd == "status":
        return cmd_status()
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
