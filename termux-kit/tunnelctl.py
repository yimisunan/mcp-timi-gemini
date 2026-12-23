#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gemini-mcp 隧道路由层（Termux 原生版）。

负责 Tailscale Funnel（固定域名，userspace-networking 不冲突手机代理/VPN）
与 Cloudflare quick tunnel（备用）。

用法：
  tunnelctl.py up             按 .env 的 TUNNEL_MODE 起隧道
  tunnelctl.py down           停隧道（仅停进程，保留热态 Funnel 配置以加速下次启动）
  tunnelctl.py recover        平滑恢复隧道（不执行 tailscale down/funnel off，减少 Ingress 抖动）
  tunnelctl.py ensure-funnel  仅补齐 Funnel 规则（不重启 tailscaled）
  tunnelctl.py health         本地快速健康探测（daemon/state/online/funnel/relay/fqdn）
  tunnelctl.py probe          打印节点状态
  tunnelctl.py pid            打印 tailscaled PID（未运行时输出空）
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BASE_DIR, "ts")
SOCK = os.path.join(STATE_DIR, "tailscaled.sock")
STATE = os.path.join(STATE_DIR, "tailscaled.state")
STATEDIR = os.path.join(STATE_DIR, "statedir")
LOG = os.path.join(STATE_DIR, "tailscaled.log")
PID_FILE = os.path.join(STATE_DIR, "tailscaled.pid")
MAX_LOG_BYTES = 5 * 1024 * 1024


def find_bin(name):
    found = shutil.which(name)
    if found:
        return found
    prefix = os.environ.get("PREFIX", "")
    if prefix:
        candidate = os.path.join(prefix, "bin", name)
        if os.path.isfile(candidate):
            return candidate
    for base in ("/usr/sbin", "/usr/bin", "/sbin", "/bin"):
        candidate = os.path.join(base, name)
        if os.path.isfile(candidate):
            return candidate
    return name


TAILSCALE_BIN = find_bin("tailscale")
TAILSCALED_BIN = find_bin("tailscaled")


def load_env():
    env = {}
    path = os.path.join(BASE_DIR, ".env")
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip("'\"")
    return env


def ts(*args, timeout=90):
    return subprocess.run(
        [TAILSCALE_BIN, "--socket=" + SOCK] + list(args),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def pid_alive(pid):
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    stat_path = "/proc/%d/stat" % pid
    try:
        with open(stat_path, "r", encoding="utf-8", errors="replace") as handle:
            parts = handle.read().split()
            if len(parts) > 2 and parts[2] == "Z":
                return False
    except OSError:
        pass
    return True


def read_pid_file():
    try:
        with open(PID_FILE, "r", encoding="utf-8") as handle:
            raw = handle.read().strip()
            return int(raw) if raw.isdigit() else None
    except OSError:
        return None


def find_daemon_pids():
    pids = set()
    recorded = read_pid_file()
    if recorded and pid_alive(recorded):
        pids.add(recorded)

    try:
        entries = os.listdir("/proc")
    except OSError:
        entries = []

    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as handle:
                cmdline = handle.read().decode("utf-8", "replace")
            if "tailscaled" in cmdline and SOCK in cmdline:
                pids.add(pid)
        except OSError:
            continue
    return sorted(pids)


def daemon_alive():
    if not os.path.exists(SOCK):
        return False
    try:
        return ts("status", timeout=15).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def funnel_active(port="8765"):
    """检查本地 tailscaled 是否已开启指向指定端口的 Funnel 规则。"""
    try:
        res = ts("funnel", "status", timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return False
    if res.returncode != 0:
        return False
    out = res.stdout or ""
    low = out.lower()
    if "funnel on" not in low:
        return False
    if port and (":%s" % port) not in out:
        return False
    return True


def ensure_funnel_rule(port="8765"):
    """确保 Funnel 规则指向本地端口，避免不必要的 off -> on 路由抖动。"""
    if funnel_active(port):
        return True, ""
    try:
        result = ts("funnel", "--bg", str(port), timeout=120)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, "funnel 下发超时或异常: %s" % exc
    combined = (result.stderr or "") + (result.stdout or "")
    if result.returncode == 0 or "already" in combined.lower():
        return True, ""
    # 首次直接下发失败时再尝试清空重配
    try:
        ts("funnel", "--https=443", "off", timeout=60)
        result = ts("funnel", "--bg", str(port), timeout=120)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, "funnel 重配超时或异常: %s" % exc
    combined = (result.stderr or "") + (result.stdout or "")
    if result.returncode != 0 and "already" not in combined.lower():
        return False, "funnel 下发失败: " + combined.strip()
    return True, ""


def rotate_log():
    try:
        if os.path.isfile(LOG) and os.path.getsize(LOG) > MAX_LOG_BYTES:
            prev = LOG + ".prev"
            if os.path.exists(prev):
                os.unlink(prev)
            os.replace(LOG, prev)
    except OSError:
        pass


def kill_daemon():
    pids = find_daemon_pids()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.time() + 8
    while time.time() < deadline:
        if not any(pid_alive(pid) for pid in pids) and not os.path.exists(SOCK):
            break
        time.sleep(0.3)

    for pid in pids:
        if pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    for path in (SOCK, PID_FILE):
        if os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass


def node_fqdn(retries=20):
    for _ in range(retries):
        try:
            result = ts("status", "--json", timeout=20)
        except (subprocess.TimeoutExpired, OSError):
            time.sleep(1)
            continue
        if result.returncode == 0:
            try:
                data = json.loads(result.stdout)
            except json.JSONDecodeError:
                data = {}
            name = (data.get("Self") or {}).get("DNSName") or ""
            if name.rstrip("."):
                return name.rstrip(".")
        time.sleep(1)
    return None


def start_daemon():
    if daemon_alive():
        return True

    os.makedirs(STATEDIR, exist_ok=True)
    try:
        os.chmod(STATE_DIR, 0o700)
    except OSError:
        pass

    kill_daemon()
    rotate_log()

    with open(LOG, "ab") as log_handle:
        proc = subprocess.Popen(
            [
                TAILSCALED_BIN,
                "--tun=userspace-networking",
                "--state=" + STATE,
                "--statedir=" + STATEDIR,
                "--socket=" + SOCK,
                "--port=41641",
            ],
            stdout=log_handle,
            stderr=log_handle,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    try:
        with open(PID_FILE, "w", encoding="utf-8") as handle:
            handle.write("%d\n" % proc.pid)
    except OSError:
        pass

    for _ in range(40):
        if os.path.exists(SOCK):
            break
        if proc.poll() is not None:
            return False
        time.sleep(0.5)
    if not os.path.exists(SOCK):
        return False

    for _ in range(40):
        try:
            result = ts("status", timeout=15)
            out = (result.stdout or "") + (result.stderr or "")
            if "NoState" not in out:
                break
        except (subprocess.TimeoutExpired, OSError):
            pass
        time.sleep(0.5)

    try:
        status_out = ts("status", timeout=20).stdout
    except (subprocess.TimeoutExpired, OSError):
        return False

    if "Logged out" in status_out:
        print("FAIL 节点未登录，请执行: tailscale --socket=%s up" % SOCK, file=sys.stderr)
        return False

    if "Tailscale is stopped" in status_out or "Stopped" in status_out:
        try:
            up = ts(
                "up",
                "--accept-dns=false",
                "--hostname=gemini-mcp",
                "--reset",
                timeout=60,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            print("FAIL tailscale up 超时或异常: %s" % exc, file=sys.stderr)
            return False
        if up.returncode != 0:
            print(
                "FAIL tailscale up 失败: " + (up.stderr.strip() or up.stdout.strip()),
                file=sys.stderr,
            )
            return False
        node_fqdn(retries=20)

    return True


def wait_online(timeout_sec=20):
    """等待 tailscaled 进入 Running 且 Online 状态（DERP 已连通），超时不报错仅返回 False。"""
    deadline = time.time() + max(1, int(timeout_sec))
    while time.time() < deadline:
        try:
            res = ts("status", "--json", timeout=10)
            if res.returncode == 0:
                data = json.loads(res.stdout or "{}")
                backend_state = str(data.get("BackendState") or "")
                online = bool((data.get("Self") or {}).get("Online"))
                if backend_state == "Running" and online:
                    return True
        except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
            pass
        time.sleep(1)
    return False


def cmd_up():
    env = load_env()
    mode = (env.get("TUNNEL_MODE") or "tailscale").strip().lower()

    if mode == "cloudflare":
        print("MODE=cloudflare")
        return 0

    port = env.get("PORT") or "8765"

    if not start_daemon():
        print("FAIL tailscaled 未能启动，见 " + LOG, file=sys.stderr)
        return 1

    if "Logged out" in ts("status", timeout=15).stdout:
        print("FAIL 节点未登录，请执行: tailscale --socket=%s up" % SOCK, file=sys.stderr)
        return 1

    fqdn = node_fqdn()
    if not fqdn:
        print("FAIL 取不到节点 MagicDNS 名称（admin console 需开启 MagicDNS）", file=sys.stderr)
        return 1

    ok_funnel, err_msg = ensure_funnel_rule(port)
    if not ok_funnel:
        print("FAIL " + err_msg, file=sys.stderr)
        return 1

    # 等待 DERP 连通与 Online 就绪，避免尚未连上中继就开始公网探测
    wait_online(timeout_sec=20)

    print("MODE=tailscale")
    print("FQDN=" + fqdn)
    return 0


def cmd_ensure_funnel():
    env = load_env()
    mode = (env.get("TUNNEL_MODE") or "tailscale").strip().lower()
    if mode != "tailscale":
        print("MODE=" + mode)
        return 0
    port = env.get("PORT") or "8765"
    if not daemon_alive():
        print("FAIL tailscaled 未运行", file=sys.stderr)
        return 1
    fqdn = node_fqdn(retries=5)
    if not fqdn:
        print("FAIL 取不到节点 MagicDNS 名称", file=sys.stderr)
        return 1
    ok_funnel, err_msg = ensure_funnel_rule(port)
    if not ok_funnel:
        print("FAIL " + err_msg, file=sys.stderr)
        return 1
    print("MODE=tailscale")
    print("FQDN=" + fqdn)
    return 0


def cmd_recover():
    """平滑恢复隧道：直接重启 tailscaled 进程，不主动下发 funnel off / tailscale down。"""
    env = load_env()
    mode = (env.get("TUNNEL_MODE") or "tailscale").strip().lower()
    if mode == "cloudflare":
        print("MODE=cloudflare")
        return 0
    kill_daemon()
    time.sleep(1)
    return cmd_up()


def cmd_health():
    """本地快速诊断 tailscaled 运行态、在线状态与 Funnel 规则（不走公网回环）。"""
    env = load_env()
    port = env.get("PORT") or "8765"
    if not os.path.exists(SOCK):
        print("daemon=down")
        print("backend_state=Down")
        print("online=false")
        print("funnel=false")
        print("relay=")
        print("fqdn=")
        return 1
    try:
        res = ts("status", "--json", timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        print("daemon=down")
        print("backend_state=Timeout")
        print("online=false")
        print("funnel=false")
        print("relay=")
        print("fqdn=")
        return 1
    if res.returncode != 0:
        print("daemon=down")
        print("backend_state=Error")
        print("online=false")
        print("funnel=false")
        print("relay=")
        print("fqdn=")
        return 1
    try:
        data = json.loads(res.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    backend_state = str(data.get("BackendState") or "Unknown")
    self_node = data.get("Self") or {}
    online = bool(self_node.get("Online"))
    relay = str(self_node.get("Relay") or "")
    fqdn = str(self_node.get("DNSName") or "").rstrip(".")
    has_funnel = funnel_active(port) if backend_state == "Running" else False

    print("daemon=up")
    print("backend_state=" + backend_state)
    print("online=" + ("true" if online else "false"))
    print("funnel=" + ("true" if has_funnel else "false"))
    print("relay=" + relay)
    print("fqdn=" + fqdn)
    return 0 if (backend_state == "Running" and online and has_funnel) else 1


def cmd_down():
    """仅安全停止 tailscaled 进程，不主动注销云端 Funnel 路由与 WantRunning 状态。

    进程停止后外部流量已无法访问本地服务，同时保留热态配置可避免下次启动触发
    Ingress 路由冷启动收敛延迟（20-45s）。
    """
    kill_daemon()
    print("tailscale 已停止（保留热态 Funnel 配置）")
    return 0


def cmd_probe():
    if not daemon_alive():
        print("daemon=down")
        return 0
    try:
        status = ts("status", timeout=15).stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        print("daemon=down")
        return 0
    print("daemon=up")
    print("status=" + (status.splitlines()[0] if status else ""))
    fqdn = node_fqdn(retries=3)
    print("fqdn=" + (fqdn or ""))
    return 0


def cmd_pid():
    pids = find_daemon_pids()
    if pids:
        print(pids[0])
    return 0


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "probe"
    handlers = {
        "up": cmd_up,
        "down": cmd_down,
        "recover": cmd_recover,
        "ensure-funnel": cmd_ensure_funnel,
        "health": cmd_health,
        "probe": cmd_probe,
        "pid": cmd_pid,
    }
    if action not in handlers:
        print("用法: tunnelctl.py {up|down|recover|ensure-funnel|health|probe|pid}", file=sys.stderr)
        return 2
    return handlers[action]()


if __name__ == "__main__":
    sys.exit(main())
