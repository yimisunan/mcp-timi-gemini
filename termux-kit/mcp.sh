#!/usr/bin/env bash
# gemini-mcp Termux + Root 常驻管理脚本（含 Watchdog 自动守护、极速热切工作区与控制台菜单）
# 用法: mcp {start|stop|status|restart|url|logs|switch [target]|bookmark|menu|test|watchdog|doctor}

set -uo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$BASE_DIR" || exit 1

ENV_FILE="$BASE_DIR/.env"
BOOKMARKS_FILE="$BASE_DIR/workspaces.conf"
SERVER_PY="$BASE_DIR/server.py"
TUNNELCTL="$BASE_DIR/tunnelctl.py"
VERIFY_PY="$BASE_DIR/verify.py"
VERIFY_EXEC_PY="$BASE_DIR/verify_exec.py"

RUN_DIR="$BASE_DIR/run"
LOG_DIR="$BASE_DIR/logs"
SERVER_PID_FILE="$RUN_DIR/server.pid"
CF_PID_FILE="$RUN_DIR/cloudflared.pid"
WD_PID_FILE="$RUN_DIR/watchdog.pid"
WD_STATUS_FILE="$RUN_DIR/watchdog.status"
URL_FILE="$RUN_DIR/public_url.txt"

SERVER_LOG="$LOG_DIR/server.log"
CF_LOG="$LOG_DIR/cloudflared.log"
WD_LOG="$LOG_DIR/watchdog.log"
TS_LOG="$BASE_DIR/ts/tailscaled.log"
TS_PID_FILE="$BASE_DIR/ts/tailscaled.pid"
TS_SOCK_FILE="$BASE_DIR/ts/tailscaled.sock"

READY_TIMEOUT="${READY_TIMEOUT:-90}"
START_PROBE_TIMEOUT="${START_PROBE_TIMEOUT:-60}"
WATCHDOG_INTERVAL="${WATCHDOG_INTERVAL:-25}"
WATCHDOG_PUB_EVERY="${WATCHDOG_PUB_EVERY:-3}"
WATCHDOG_GRACE_SEC="${WATCHDOG_GRACE_SEC:-30}"
WATCHDOG_REBUILD_COOLDOWN="${WATCHDOG_REBUILD_COOLDOWN:-180}"
WATCHDOG_PUB_FAIL_LIMIT="${WATCHDOG_PUB_FAIL_LIMIT:-4}"
WATCHDOG_STALE_SEC="${WATCHDOG_STALE_SEC:-75}"
NOTIFY_HEARTBEAT_LOOPS="${NOTIFY_HEARTBEAT_LOOPS:-4}"
NOTIFY_ID="gemini-mcp-status"
MAX_LOG_BYTES=$((5 * 1024 * 1024))
MAX_WD_LOG_BYTES=$((2 * 1024 * 1024))

mkdir -p "$RUN_DIR" "$LOG_DIR"

C_RESET=$'\033[0m'; C_BOLD=$'\033[1m'; C_RED=$'\033[31m'
C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_CYAN=$'\033[36m'; C_DIM=$'\033[2m'

say()  { printf '%s\n' "$*"; }
ok()   { printf '%s[ OK ]%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '%s[WARN]%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
die()  { printf '%s[FAIL]%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; exit 1; }

# --------------------------------------------------------------------------- #
# 配置与基础工具
# --------------------------------------------------------------------------- #
load_env() {
  [ -f "$ENV_FILE" ] || die "缺少配置文件 $ENV_FILE"
  while IFS= read -r raw_line || [ -n "$raw_line" ]; do
    raw_line="${raw_line%$'\r'}"
    case "$raw_line" in
      ''|'#'*) continue ;;
      *=*)
        local k="${raw_line%%=*}"
        local v="${raw_line#*=}"
        k="${k//[[:space:]]/}"
        if [[ "$v" == \"*\" && "$v" == *\" ]] || [[ "$v" == \'*\' && "$v" == *\' ]]; then
          v="${v:1:${#v}-2}"
        fi
        case "$k" in
          WORKSPACE_DIR|MCP_PATH|HOST|PORT|TUNNEL_MODE|WATCHDOG_INTERVAL|WATCHDOG_PUB_EVERY|WATCHDOG_GRACE_SEC|WATCHDOG_REBUILD_COOLDOWN|WATCHDOG_PUB_FAIL_LIMIT|READY_TIMEOUT|START_PROBE_TIMEOUT|NOTIFY_HEARTBEAT_LOOPS)
            printf -v "$k" '%s' "$v"
            export "$k"
            ;;
        esac
        ;;
    esac
  done < "$ENV_FILE"

  [ -n "${WORKSPACE_DIR:-}" ] || die ".env 缺少 WORKSPACE_DIR"
  [ -n "${MCP_PATH:-}" ] || die ".env 缺少 MCP_PATH"
  HOST="${HOST:-127.0.0.1}"
  PORT="${PORT:-8765}"
  MCP_PATH="${MCP_PATH%/}"
  TUNNEL_MODE="${TUNNEL_MODE:-tailscale}"
  WATCHDOG_INTERVAL="${WATCHDOG_INTERVAL:-25}"
  WATCHDOG_PUB_EVERY="${WATCHDOG_PUB_EVERY:-3}"
  WATCHDOG_GRACE_SEC="${WATCHDOG_GRACE_SEC:-30}"
  WATCHDOG_REBUILD_COOLDOWN="${WATCHDOG_REBUILD_COOLDOWN:-180}"
  WATCHDOG_PUB_FAIL_LIMIT="${WATCHDOG_PUB_FAIL_LIMIT:-4}"
  START_PROBE_TIMEOUT="${START_PROBE_TIMEOUT:-60}"
}

pid_alive() {
  local pid="${1:-}" state=""
  [ -n "$pid" ] || return 1
  case "$pid" in *[!0-9]*) return 1 ;; esac
  kill -0 "$pid" 2>/dev/null || return 1
  if [ -r "/proc/$pid/stat" ]; then
    state="$(awk '{print $3}' "/proc/$pid/stat" 2>/dev/null || true)"
    [ "$state" != "Z" ] || return 1
  fi
  return 0
}

read_pid() {
  if [ -f "$1" ]; then
    tr -dc '0-9' < "$1" 2>/dev/null || true
  fi
}

rotate_log_file() {
  local path="$1" limit="${2:-$MAX_LOG_BYTES}" size=0
  [ -f "$path" ] || return 0
  size="$(wc -c < "$path" 2>/dev/null | tr -dc '0-9' || echo 0)"
  if [ "${size:-0}" -gt "$limit" ]; then
    mv -f "$path" "${path}.prev" 2>/dev/null || true
  fi
}

# 安全查找残留进程（兼容 Termux /proc hidepid 限制，不因 PermissionError 崩溃）
find_procs() {
  python3 - "$1" "$SERVER_PY" "$(command -v cloudflared 2>/dev/null || true)" "$BASE_DIR/mcp.sh" <<'PY'
import os
import sys

kind, server_py, cloudflared_bin, mcp_sh = sys.argv[1:5]

def exe_of(pid):
    try:
        return os.path.realpath(os.readlink("/proc/%s/exe" % pid))
    except OSError:
        return ""

def argv_of(pid):
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as handle:
            return [p.decode("utf-8", "replace") for p in handle.read().split(b"\0") if p]
    except OSError:
        return []

try:
    entries = [n for n in os.listdir("/proc") if n.isdigit()]
except OSError:
    sys.exit(0)

skip = {os.getpid(), os.getppid()}
real_server = os.path.realpath(server_py)
real_cf = os.path.realpath(cloudflared_bin) if cloudflared_bin else ""
real_mcp = os.path.realpath(mcp_sh)

for name in sorted(entries, key=int):
    pid = int(name)
    if pid in skip:
        continue
    argv = argv_of(name)
    if not argv:
        continue
    if kind == "server":
        base0 = os.path.basename(argv[0])
        if "python" in base0 and any(os.path.realpath(a) == real_server for a in argv[1:3]):
            print(name)
    elif kind == "cloudflared":
        if real_cf and exe_of(name) == real_cf:
            print(name)
    elif kind == "watchdog":
        if "watchdog-run" in argv and any(os.path.realpath(a) == real_mcp for a in argv[:3]):
            print(name)
PY
}

# 探测 HTTP 状态码，可选输出 "code latency_ms"
http_probe() {
  local url="$1" timeout="${2:-5}" out
  out="$(curl -s -o /dev/null -m "$timeout" -w '%{http_code} %{time_total}' \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' "$url" 2>/dev/null || true)"
  local code="${out%% *}"
  local sec="${out#* }"
  [ -n "$code" ] || code="000"
  local ms="0"
  if [ "$code" != "000" ] && [ -n "$sec" ] && [ "$sec" != "$code" ]; then
    ms="$(awk -v s="$sec" 'BEGIN{printf "%d", s*1000}' 2>/dev/null || echo 0)"
  fi
  printf '%s %s' "$code" "$ms"
}

curl_error_reason() {
  local rc="${1:-0}" timeout="${2:-15}"
  case "$rc" in
    0)  printf '' ;;
    6)  printf 'DNS解析失败' ;;
    7)  printf '连接被拒/不可达' ;;
    28) printf '超时(%ss)' "$timeout" ;;
    35) printf 'TLS握手失败' ;;
    52) printf '空响应' ;;
    55) printf '发送失败' ;;
    56) printf '连接被重置' ;;
    60) printf 'TLS证书校验失败' ;;
    *)  printf 'curl#%s' "$rc" ;;
  esac
}

# 带错误诊断的 HTTP 探测：输出 "code|latency_ms|curl_rc|reason"
http_probe_diag() {
  local url="$1" timeout="${2:-15}" err_file out rc=0 code sec ms="0" reason="" raw_err=""
  err_file="$(mktemp "$RUN_DIR/.curlerr.XXXXXX" 2>/dev/null || printf '%s/.curlerr_%s' "${TMPDIR:-$RUN_DIR}" "$$")"
  out="$(curl -sS -o /dev/null -m "$timeout" -w '%{http_code} %{time_total}' \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' "$url" 2>"$err_file")" || rc=$?
  code="${out%% *}"
  sec="${out#* }"
  [ -n "$code" ] || code="000"
  if [ "$code" != "000" ] && [ -n "$sec" ] && [ "$sec" != "$code" ]; then
    ms="$(awk -v s="$sec" 'BEGIN{printf "%d", s*1000}' 2>/dev/null || echo 0)"
  fi
  if [ "$rc" -ne 0 ]; then
    reason="$(curl_error_reason "$rc" "$timeout")"
    raw_err="$(tr '\r\n|' '   ' < "$err_file" 2>/dev/null | sed -E 's/curl: \([0-9]+\) //' | cut -c1-60 || true)"
    if [ -n "$raw_err" ] && [ "$rc" -ne 28 ]; then
      reason="${reason}: ${raw_err}"
    fi
  elif [ "$code" != "200" ]; then
    reason="HTTP $code"
  fi
  rm -f "$err_file" 2>/dev/null || true
  printf '%s|%s|%s|%s' "$code" "$ms" "$rc" "$reason"
}

http_code() {
  local res
  res="$(http_probe "$1" "${2:-5}")"
  printf '%s' "${res%% *}"
}

# 真实 MCP initialize 协议握手探测：输出 "code latency_ms ok|bad_body|fail"
mcp_handshake_probe() {
  local url="$1" timeout="${2:-10}" tmp_body out code sec ms flag="fail"
  tmp_body="$(mktemp "$RUN_DIR/.probe.XXXXXX" 2>/dev/null || printf '%s/.probe_%s' "${TMPDIR:-$RUN_DIR}" "$$")"
  out="$(curl -s -o "$tmp_body" -m "$timeout" -w '%{http_code} %{time_total}' \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"mcp-probe","version":"1.0"}}}' \
    "$url" 2>/dev/null || true)"
  code="${out%% *}"
  sec="${out#* }"
  [ -n "$code" ] || code="000"
  ms="0"
  if [ "$code" != "000" ] && [ -n "$sec" ] && [ "$sec" != "$code" ]; then
    ms="$(awk -v s="$sec" 'BEGIN{printf "%d", s*1000}' 2>/dev/null || echo 0)"
  fi
  if [ "$code" = "200" ]; then
    if grep -q '"serverInfo"' "$tmp_body" 2>/dev/null; then
      flag="ok"
    else
      flag="bad_body"
    fi
  fi
  rm -f "$tmp_body" 2>/dev/null || true
  printf '%s %s %s' "$code" "$ms" "$flag"
}

format_age_sec() {
  local sec="${1:-0}"
  case "$sec" in ''|*[!0-9]*) printf '?s'; return ;; esac
  if [ "$sec" -lt 60 ]; then
    printf '%ss' "$sec"
  elif [ "$sec" -lt 3600 ]; then
    printf '%sm%ss' "$((sec / 60))" "$((sec % 60))"
  else
    printf '%sh%sm' "$((sec / 3600))" "$(((sec % 3600) / 60))"
  fi
}

# 极速隧道存活判定（不调用耗时 tailscale status，供菜单与实时看板使用）
tunnel_fast_alive() {
  if [ "${TUNNEL_MODE:-tailscale}" = "tailscale" ]; then
    local ts_pid=""
    ts_pid="$(read_pid "$TS_PID_FILE")"
    if pid_alive "$ts_pid" && [ -S "$TS_SOCK_FILE" ]; then
      return 0
    fi
    return 1
  else
    pid_alive "$(read_pid "$CF_PID_FILE")"
  fi
}

# 解析 server.log 提取最近一次真实 Gemini MCP 握手/工具调用（跳过 Watchdog ping）
gemini_activity_summary() {
  [ -f "$SERVER_LOG" ] || { printf '尚无日志'; return 0; }
  python3 - "$SERVER_LOG" <<'PY' 2>/dev/null || printf '解析跳过'
import os, re, sys, time
from datetime import datetime

path = sys.argv[1]
try:
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > 65536:
            f.seek(size - 65536)
        text = f.read().decode("utf-8", errors="replace")
except OSError:
    print("尚无日志")
    sys.exit(0)

lines = text.splitlines()
last_ready = None
last_evt = None
ts_re = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s+(.*)$")

for line in lines:
    m = ts_re.match(line)
    if not m:
        continue
    ts_str, msg = m.group(1), m.group(2)
    if "服务已就绪" in msg:
        last_ready = ts_str
        last_evt = None
        continue
    if "POST ping " in msg or "client closed the event stream" in msg:
        continue
    if any(k in msg for k in ("POST tools/call", "POST initialize", "POST tools/list", "event-stream (client opened")):
        last_evt = (ts_str, msg)

def fmt_age(ts_str):
    try:
        dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
        age = max(0, int(time.time() - dt.timestamp()))
        if age < 60:
            return f"{age}s 前"
        if age < 3600:
            return f"{age // 60}m{age % 60}s 前"
        return f"{age // 3600}h{(age % 3600) // 60}m 前"
    except Exception:
        return ts_str

if not last_evt:
    if last_ready:
        print(f"本轮启动后 ({last_ready[11:]}) 尚未收到 Gemini 握手")
    else:
        print("暂无 Gemini 握手记录")
    sys.exit(0)

ts_str, msg = last_evt
tag = msg
m_tool = re.search(r"tool=([A-Za-z0-9_.-]+)", msg)
if m_tool:
    tag = f"tools/call ({m_tool.group(1)})"
elif "POST initialize" in msg:
    tag = "initialize (握手成功)"
elif "POST tools/list" in msg:
    tag = "tools/list (拉取工具)"
elif "event-stream" in msg:
    tag = "SSE 通知通道已连"
print(f"{fmt_age(ts_str)} · {tag} [{ts_str[11:]}]")
PY
}

gemini_recent_events() {
  local limit="${1:-4}"
  [ -f "$SERVER_LOG" ] || return 0
  python3 - "$SERVER_LOG" "$limit" <<'PY' 2>/dev/null || true
import os, re, sys
path, limit = sys.argv[1], int(sys.argv[2])
try:
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > 65536:
            f.seek(size - 65536)
        text = f.read().decode("utf-8", errors="replace")
except OSError:
    sys.exit(0)
evts = []
for line in text.splitlines():
    if "POST ping " in line or "client closed the event stream" in line:
        continue
    if any(k in line for k in ("POST tools/call", "POST initialize", "POST tools/list", "服务已就绪")):
        evts.append(line)
for item in evts[-limit:]:
    print("  " + item)
PY
}

wait_http_ready() {
  local url="$1" timeout="${2:-3}" deadline=$(( $(date +%s) + READY_TIMEOUT ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    [ "$(http_code "$url" "$timeout")" = "200" ] && return 0
    sleep 1
  done
  return 1
}

SPAWNED_PID=""
spawn_detached() {
  local tmp_pid
  tmp_pid="$(mktemp "$RUN_DIR/.spawn.XXXXXX" 2>/dev/null || printf '%s/.spawn_%s' "${TMPDIR:-$RUN_DIR}" "$$")"
  if command -v setsid >/dev/null 2>&1; then
    ( setsid nohup "$@" < /dev/null & echo "$!" > "$tmp_pid" )
  else
    ( nohup "$@" < /dev/null & echo "$!" > "$tmp_pid" )
  fi
  SPAWNED_PID="$(tr -dc '0-9' < "$tmp_pid" 2>/dev/null || true)"
  rm -f "$tmp_pid" 2>/dev/null || true
  [ -n "$SPAWNED_PID" ]
}

# 本地快速读取 Tailscale 健康态（不走公网代理回环）
TS_H_DAEMON=""; TS_H_STATE=""; TS_H_ONLINE=""; TS_H_FUNNEL=""; TS_H_RELAY=""; TS_H_FQDN=""
tailscale_local_health() {
  TS_H_DAEMON="down"; TS_H_STATE="Unknown"; TS_H_ONLINE="false"; TS_H_FUNNEL="false"; TS_H_RELAY=""; TS_H_FQDN=""
  local out line k v
  out="$(python3 "$TUNNELCTL" health 2>/dev/null || true)"
  while IFS= read -r line; do
    case "$line" in
      *=*)
        k="${line%%=*}"
        v="${line#*=}"
        case "$k" in
          daemon)        TS_H_DAEMON="$v" ;;
          backend_state) TS_H_STATE="$v" ;;
          online)        TS_H_ONLINE="$v" ;;
          funnel)        TS_H_FUNNEL="$v" ;;
          relay)         TS_H_RELAY="$v" ;;
          fqdn)          TS_H_FQDN="$v" ;;
        esac
        ;;
    esac
  done <<< "$out"
  [ "$TS_H_DAEMON" = "up" ] && [ "$TS_H_STATE" = "Running" ] && [ "$TS_H_ONLINE" = "true" ] && [ "$TS_H_FUNNEL" = "true" ]
}

public_url() {
  local value
  [ -f "$URL_FILE" ] || return 1
  value="$(tr -d '[:space:]' < "$URL_FILE" 2>/dev/null || true)"
  [ -n "$value" ] || return 1
  printf '%s' "$value"
}

# --------------------------------------------------------------------------- #
# Root 防杀加固（Doze 白名单 + 后台权限 + oom_score_adj=-800）
# --------------------------------------------------------------------------- #
SU_BIN=""
ROOT_CHECKED=0
ROOT_OK=0

detect_root() {
  if [ "$ROOT_CHECKED" -eq 1 ]; then
    [ "$ROOT_OK" -eq 1 ]
    return $?
  fi
  ROOT_CHECKED=1
  local cand
  for cand in "$(command -v su 2>/dev/null || true)" /system/bin/su /sbin/su /su/bin/su /debug_ramdisk/su; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then
      SU_BIN="$cand"
      break
    fi
  done
  if [ -n "$SU_BIN" ]; then
    local uid
    uid="$(timeout 5 "$SU_BIN" -c 'id -u' 2>/dev/null | tr -dc '0-9' || true)"
    if [ "$uid" = "0" ]; then
      ROOT_OK=1
      return 0
    fi
  fi
  ROOT_OK=0
  return 1
}

apply_root_doze_whitelist() {
  detect_root || return 1
  timeout 8 "$SU_BIN" -c '
    dumpsys deviceidle whitelist +com.termux >/dev/null 2>&1 || true
    dumpsys deviceidle whitelist +com.termux.api >/dev/null 2>&1 || true
    cmd appops set com.termux RUN_IN_BACKGROUND allow >/dev/null 2>&1 || true
    cmd appops set com.termux RUN_ANY_IN_BACKGROUND allow >/dev/null 2>&1 || true
    cmd appops set com.termux.api RUN_IN_BACKGROUND allow >/dev/null 2>&1 || true
    cmd appops set com.termux.api RUN_ANY_IN_BACKGROUND allow >/dev/null 2>&1 || true
  ' >/dev/null 2>&1 || true
  return 0
}

protect_pids_oom() {
  detect_root || return 1
  local pids=() p cmd=""
  for p in "$@"; do
    if pid_alive "$p"; then
      pids+=("$p")
    fi
  done
  [ "${#pids[@]}" -gt 0 ] || return 0
  for p in "${pids[@]}"; do
    cmd+="if [ -w /proc/$p/oom_score_adj ]; then echo -800 > /proc/$p/oom_score_adj 2>/dev/null || true; fi; "
  done
  timeout 5 "$SU_BIN" -c "$cmd" >/dev/null 2>&1 || true
  return 0
}

protect_all_running() {
  local s_pid ts_pid wd_pid cf_pid
  s_pid="$(read_pid "$SERVER_PID_FILE")"
  wd_pid="$(read_pid "$WD_PID_FILE")"
  cf_pid="$(read_pid "$CF_PID_FILE")"
  ts_pid="$(python3 "$TUNNELCTL" pid 2>/dev/null | tr -dc '0-9' || true)"
  protect_pids_oom "$s_pid" "$ts_pid" "$wd_pid" "$cf_pid"
}

read_oom_adj() {
  local pid="${1:-}"
  pid_alive "$pid" || { printf 'N/A'; return; }
  if [ -r "/proc/$pid/oom_score_adj" ]; then
    cat "/proc/$pid/oom_score_adj" 2>/dev/null || printf '?'
  elif detect_root; then
    timeout 3 "$SU_BIN" -c "cat /proc/$pid/oom_score_adj 2>/dev/null" 2>/dev/null | tr -dc -- '-0-9' || printf '?'
  else
    printf '?'
  fi
}

# --------------------------------------------------------------------------- #
# 通知栏实时状态（双引擎：Termux:API 优先，未装 App 时自动降级 Root 原生通知）
# --------------------------------------------------------------------------- #
TERMUX_API_CHECKED=0
TERMUX_API_OK=0

termux_api_ready() {
  if [ "$TERMUX_API_CHECKED" -eq 1 ]; then
    [ "$TERMUX_API_OK" -eq 1 ]
    return $?
  fi
  TERMUX_API_CHECKED=1
  if ! command -v termux-notification >/dev/null 2>&1; then
    TERMUX_API_OK=0
    return 1
  fi
  # 通过 pm 核查配套 App (com.termux.api) 是否真实安装，避免仅装了 CLI 包时每次空等 5 秒超时
  if detect_root; then
    local pkg_hit
    pkg_hit="$(timeout 4 "$SU_BIN" -c 'pm list packages com.termux.api 2>/dev/null | grep -Fx "package:com.termux.api"' 2>/dev/null || true)"
    if [ -n "$pkg_hit" ]; then
      TERMUX_API_OK=1
      return 0
    else
      TERMUX_API_OK=0
      return 1
    fi
  fi
  # 无 Root 时通过快速调用探测
  if timeout 2 termux-battery-status >/dev/null 2>&1; then
    TERMUX_API_OK=1
    return 0
  fi
  TERMUX_API_OK=0
  return 1
}

notify_backend() {
  if termux_api_ready; then
    printf 'termux-api'
  elif detect_root; then
    printf 'root-cmd'
  else
    printf 'none'
  fi
}

root_notify_post() {
  local title="$1" content="$2"
  detect_root || return 0
  local esc_title esc_content
  esc_title="${title//\'/\'\\\'\'}"
  esc_content="${content//\'/\'\\\'\'}"
  (
    timeout 5 "$SU_BIN" -c "cmd notification post -S bigtext -t '$esc_title' '$NOTIFY_ID' '$esc_content'" \
      < /dev/null >/dev/null 2>&1 || true
  ) &
}

notify_status() {
  local title="$1" content="$2" backend
  backend="$(notify_backend)"
  if [ "$backend" = "termux-api" ]; then
    local mcp_cmd=""
    if [ -n "${PREFIX:-}" ] && [ -x "$PREFIX/bin/mcp" ]; then
      mcp_cmd="$PREFIX/bin/mcp"
    else
      mcp_cmd="$BASE_DIR/mcp.sh"
    fi
    (
      timeout 5 termux-notification \
        --id "$NOTIFY_ID" \
        --ongoing \
        --alert-once \
        --priority low \
        --title "$title" \
        --content "$content" \
        --button1 "立即重启" \
        --button1-action "$mcp_cmd restart" \
        --button2 "停止服务" \
        --button2-action "$mcp_cmd stop" \
        < /dev/null >/dev/null 2>&1 || true
    ) &
  elif [ "$backend" = "root-cmd" ]; then
    root_notify_post "$title" "$content"
  fi
}

notify_clear() {
  local backend
  backend="$(notify_backend)"
  if [ "$backend" = "termux-api" ]; then
    timeout 5 termux-notification-remove "$NOTIFY_ID" < /dev/null >/dev/null 2>&1 || true
  elif [ "$backend" = "root-cmd" ]; then
    root_notify_post "Gemini MCP · ○ 已停止 $(date '+%H:%M')" "服务与隧道已全部停止"
  fi
}

toast_msg() {
  termux_api_ready || return 0
  command -v termux-toast >/dev/null 2>&1 || return 0
  timeout 3 termux-toast -s "$1" < /dev/null >/dev/null 2>&1 || true
}

# --------------------------------------------------------------------------- #
# 核心组件启停
# --------------------------------------------------------------------------- #
start_server_proc() {
  rotate_log_file "$SERVER_LOG" "$MAX_LOG_BYTES"
  spawn_detached python3 "$SERVER_PY" >> "$SERVER_LOG" 2>&1
  local pid="$SPAWNED_PID"
  echo "$pid" > "$SERVER_PID_FILE"
  chmod 600 "$SERVER_PID_FILE" 2>/dev/null || true
  wait_http_ready "http://$HOST:$PORT$MCP_PATH" 3
}

TUNNEL_DOMAIN=""
TUNNEL_PID=""
start_cf_tunnel() {
  local attempt=1 max_attempts="${TUNNEL_ATTEMPTS:-8}" pid domain backoff=15
  while [ "$attempt" -le "$max_attempts" ]; do
    [ "$attempt" -gt 1 ] && sleep "$backoff" && backoff=$(( backoff < 60 ? backoff + 10 : 60 ))
    rotate_log_file "$CF_LOG" "$MAX_LOG_BYTES"
    : > "$CF_LOG"
    rm -f "$CF_PID_FILE"
    spawn_detached cloudflared tunnel --no-autoupdate --url "http://$HOST:$PORT" >> "$CF_LOG" 2>&1
    pid="$SPAWNED_PID"
    echo "$pid" > "$CF_PID_FILE"

    domain=""
    local deadline=$(( $(date +%s) + 45 ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
      domain="$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$CF_LOG" 2>/dev/null | head -1 || true)"
      [ -n "$domain" ] && break
      pid_alive "$pid" || break
      sleep 1
    done
    if [ -n "$domain" ]; then
      TUNNEL_DOMAIN="$domain"
      TUNNEL_PID="$pid"
      return 0
    fi
    pid_alive "$pid" && kill -TERM "$pid" 2>/dev/null || true
    rm -f "$CF_PID_FILE"
    attempt=$((attempt + 1))
  done
  return 1
}

start_tunnel_layer() {
  local action="${1:-up}"
  if [ "$TUNNEL_MODE" = "tailscale" ]; then
    local out fqdn
    out="$(python3 "$TUNNELCTL" "$action" 2>&1)" || true
    case "$out" in
      *MODE=tailscale*) ;;
      *)
        warn "Tailscale Funnel ($action) 失败：$out"
        return 1
        ;;
    esac
    fqdn="$(printf '%s\n' "$out" | sed -n 's/^FQDN=//p' | head -1)"
    if [ -z "$fqdn" ]; then
      warn "取不到节点域名，请检查 MagicDNS / HTTPS Certificates 开关"
      return 1
    fi
    TUNNEL_DOMAIN="https://$fqdn"
    return 0
  else
    start_cf_tunnel
  fi
}

stop_watchdog_proc() {
  local wd_pid deadline
  wd_pid="$(read_pid "$WD_PID_FILE")"
  if pid_alive "$wd_pid"; then
    kill -TERM "$wd_pid" 2>/dev/null || true
    deadline=$(( $(date +%s) + 5 ))
    while pid_alive "$wd_pid" && [ "$(date +%s)" -lt "$deadline" ]; do sleep 0.3; done
    pid_alive "$wd_pid" && kill -KILL "$wd_pid" 2>/dev/null || true
    ok "watchdog 已停止 (PID $wd_pid)"
  fi
  local p
  while read -r p; do
    [ -n "$p" ] || continue
    if pid_alive "$p"; then
      kill -TERM "$p" 2>/dev/null || true
    fi
  done < <(find_procs watchdog)
  rm -f "$WD_PID_FILE" "$WD_STATUS_FILE"
}

# --------------------------------------------------------------------------- #
# Watchdog 守护主循环
# --------------------------------------------------------------------------- #
wd_log() {
  rotate_log_file "$WD_LOG" "$MAX_WD_LOG_BYTES"
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >> "$WD_LOG"
}

# 写入格式：state|unix_ts|HH:MM|detail（自动附加时间戳，杜绝假绿灯）
write_wd_status() {
  local raw="$1" st rest hm detail now_ts
  now_ts="$(date +%s)"
  st="${raw%%|*}"
  rest="${raw#*|}"
  hm="${rest%%|*}"
  detail="${rest#*|}"
  if [ "$hm" = "$rest" ]; then
    hm="$(date '+%H:%M')"
    detail="$rest"
  fi
  printf '%s|%s|%s|%s\n' "$st" "$now_ts" "$hm" "$detail" > "$WD_STATUS_FILE"
}

# 解析 watchdog.status（兼容新 4 段与旧 3 段格式），填充全局变量 WD_ST / WD_TS / WD_HM / WD_DETAIL / WD_AGE
WD_ST=""; WD_TS=""; WD_HM=""; WD_DETAIL=""; WD_AGE="-1"
read_wd_status_fields() {
  WD_ST=""; WD_TS=""; WD_HM=""; WD_DETAIL=""; WD_AGE="-1"
  [ -f "$WD_STATUS_FILE" ] || return 1
  local raw f1 f2 f3 f4 now_ts
  raw="$(cat "$WD_STATUS_FILE" 2>/dev/null || true)"
  [ -n "$raw" ] || return 1
  IFS='|' read -r f1 f2 f3 f4 <<< "$raw"
  WD_ST="$f1"
  case "$f2" in
    [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]*)
      WD_TS="$f2"
      WD_HM="$f3"
      WD_DETAIL="$f4"
      now_ts="$(date +%s)"
      WD_AGE=$(( now_ts - WD_TS ))
      [ "$WD_AGE" -lt 0 ] && WD_AGE=0
      ;;
    *)
      WD_HM="$f2"
      WD_DETAIL="$f3"
      WD_AGE="-1"
      ;;
  esac
  return 0
}

# 四维合成真实状态徽章（server + 隧道 + Watchdog + 状态新鲜度），彻底消除假绿灯
render_live_state_badge() {
  local s_pid wd_pid stale_limit
  s_pid="$(read_pid "$SERVER_PID_FILE")"
  wd_pid="$(read_pid "$WD_PID_FILE")"
  stale_limit="${WATCHDOG_STALE_SEC:-75}"
  local auto_limit=$(( ${WATCHDOG_INTERVAL:-25} * 3 ))
  [ "$auto_limit" -gt "$stale_limit" ] && stale_limit="$auto_limit"

  if ! pid_alive "$s_pid"; then
    if tunnel_fast_alive; then
      printf '%s● 服务已停止%s (隧道残留，建议执行重启或停止)' "$C_RED" "$C_RESET"
    else
      printf '%s● 已停止%s' "$C_RED" "$C_RESET"
    fi
    return 0
  fi

  if ! tunnel_fast_alive; then
    printf '%s● 隧道断开%s (server PID %s 存活，但 %s 未运行)' "$C_RED" "$C_RESET" "$s_pid" "$TUNNEL_MODE"
    return 0
  fi

  if ! pid_alive "$wd_pid"; then
    printf '%s● 守护停摆%s (server PID %s + 隧道存活，但 Watchdog 未运行)' "$C_YELLOW" "$C_RESET" "$s_pid"
    return 0
  fi

  if ! read_wd_status_fields; then
    printf '%s● 初始化中%s (PID %s，等待首轮公网巡检)' "$C_YELLOW" "$C_RESET" "$s_pid"
    return 0
  fi

  local age_tag=""
  if [ "$WD_AGE" -ge 0 ]; then
    age_tag="距上次巡检 $(format_age_sec "$WD_AGE")"
  else
    age_tag="$WD_HM"
  fi

  if [ "$WD_AGE" -gt "$stale_limit" ]; then
    printf '%s● 状态过期%s (PID %s | %s，疑似休眠或巡检卡住 | %s)' "$C_YELLOW" "$C_RESET" "$s_pid" "$age_tag" "$WD_DETAIL"
    return 0
  fi

  case "$WD_ST" in
    ok)
      printf '%s● 在线%s (PID %s | %s | %s)' "$C_GREEN" "$C_RESET" "$s_pid" "$WD_DETAIL" "$age_tag"
      ;;
    retrying|recovering|reconnecting)
      printf '%s● 异常重连中%s (PID %s | %s | %s)' "$C_YELLOW" "$C_RESET" "$s_pid" "$WD_DETAIL" "$age_tag"
      ;;
    waiting)
      printf '%s● 公网断连%s (PID %s | %s | %s)' "$C_RED" "$C_RESET" "$s_pid" "$WD_DETAIL" "$age_tag"
      ;;
    *)
      printf '%s● 未知状态%s (PID %s | %s | %s)' "$C_YELLOW" "$C_RESET" "$s_pid" "$WD_ST: $WD_DETAIL" "$age_tag"
      ;;
  esac
}

WD_SLEEP_PID=""
wd_sleep() {
  sleep "$1" &
  WD_SLEEP_PID=$!
  wait "$WD_SLEEP_PID" 2>/dev/null || true
  WD_SLEEP_PID=""
}

cmd_watchdog_run() {
  load_env
  echo "$$" > "$WD_PID_FILE"
  chmod 600 "$WD_PID_FILE" 2>/dev/null || true
  trap '[ -n "${WD_SLEEP_PID:-}" ] && kill "$WD_SLEEP_PID" 2>/dev/null || true; wd_log "收到退出信号，Watchdog 停止"; rm -f "$WD_PID_FILE" "$WD_STATUS_FILE"; exit 0' TERM INT

  local interval="$WATCHDOG_INTERVAL"
  local pub_every="${WATCHDOG_PUB_EVERY:-3}"
  local grace_sec="${WATCHDOG_GRACE_SEC:-30}"
  local rebuild_cooldown="${WATCHDOG_REBUILD_COOLDOWN:-180}"
  local pub_fail_limit="${WATCHDOG_PUB_FAIL_LIMIT:-4}"
  local notify_every="${NOTIFY_HEARTBEAT_LOOPS:-4}"
  case "$notify_every" in ''|*[!0-9]*|0) notify_every=4 ;; esac
  case "$pub_every" in ''|*[!0-9]*|0) pub_every=3 ;; esac
  case "$grace_sec" in ''|*[!0-9]*) grace_sec=30 ;; esac
  case "$rebuild_cooldown" in ''|*[!0-9]*) rebuild_cooldown=180 ;; esac
  case "$pub_fail_limit" in ''|*[!0-9]*|0|1) pub_fail_limit=4 ;; esac

  local start_ts last_rebuild_ts=0
  start_ts="$(date +%s)"
  local pub_fails=0
  local local_fails=0
  local ts_offline_fails=0
  local backoff=0
  local loop_count=0
  local pub_tick=0
  local last_notify_state=""
  local ok_notify_ticks=0
  local last_pub_summary="宽限期"
  local ws_name
  ws_name="$(basename "$WORKSPACE_DIR")"

  wd_log "Watchdog 启动 (PID $$, 本地间隔 ${interval}s, 公网每 ${pub_every} 轮, 宽限 ${grace_sec}s, 重建冷却 ${rebuild_cooldown}s, 模式 $TUNNEL_MODE, 工作区 $WORKSPACE_DIR)"
  protect_all_running || true

  while true; do
    local now_ts now_hm
    now_ts="$(date +%s)"
    now_hm="$(date '+%H:%M')"

    # 1. 检测本地 server.py（严格校验 HTTP 200）
    local s_pid local_res local_code local_ms
    s_pid="$(read_pid "$SERVER_PID_FILE")"
    local_res="$(http_probe "http://$HOST:$PORT$MCP_PATH" 5)"
    local_code="${local_res%% *}"
    local_ms="${local_res#* }"

    if ! pid_alive "$s_pid" || [ "$local_code" != "200" ]; then
      local_fails=$((local_fails + 1))
      wd_log "本地探测异常 (PID=${s_pid:-none}, HTTP=$local_code, 第${local_fails}次)"
      if ! pid_alive "$s_pid" || [ "$local_fails" -ge 2 ]; then
        last_notify_state="recovering"
        ok_notify_ticks=0
        write_wd_status "recovering|$now_hm|重启 server.py (HTTP $local_code)"
        notify_status "Gemini MCP · ● 异常重连中 $now_hm" "本地服务异常 (HTTP $local_code)，正在自动拉起 server.py..."
        if pid_alive "$s_pid"; then
          kill -TERM "$s_pid" 2>/dev/null || true
          wd_sleep 1
          pid_alive "$s_pid" && kill -KILL "$s_pid" 2>/dev/null || true
        fi
        if start_server_proc; then
          local_fails=0
          wd_log "server.py 已自动恢复 (PID $(read_pid "$SERVER_PID_FILE"))"
          protect_all_running || true
        else
          wd_log "server.py 自动拉起失败，10 秒后重试"
          wd_sleep 10
          continue
        fi
      fi
    else
      local_fails=0
    fi

    # 2. 本地优先检查 Tailscale 守护态（不走手机代理回环，避免误杀健康隧道）
    local ts_local_ok=1
    if [ "$TUNNEL_MODE" = "tailscale" ]; then
      if tailscale_local_health; then
        ts_offline_fails=0
        ts_local_ok=1
      else
        ts_local_ok=0
        if [ "$TS_H_DAEMON" = "up" ] && [ "$TS_H_STATE" = "Running" ] && [ "$TS_H_ONLINE" = "true" ] && [ "$TS_H_FUNNEL" != "true" ]; then
          # 仅 Funnel 规则丢失：轻量补齐，不重启 tailscaled
          wd_log "本地检测仅 Funnel 规则丢失 (relay=${TS_H_RELAY:-?})，轻量补齐规则"
          write_wd_status "recovering|$now_hm|补齐 Funnel 规则"
          if start_tunnel_layer ensure-funnel; then
            local ensured_url="${TUNNEL_DOMAIN}${MCP_PATH}"
            printf '%s\n' "$ensured_url" > "$URL_FILE"
            chmod 600 "$URL_FILE" 2>/dev/null || true
            wd_log "Funnel 规则已轻量补齐，未中断 tailscaled"
            ts_local_ok=1
            ts_offline_fails=0
          fi
        else
          ts_offline_fails=$((ts_offline_fails + 1))
          wd_log "本地 Tailscale 状态异常 (daemon=$TS_H_DAEMON, state=$TS_H_STATE, online=$TS_H_ONLINE, funnel=$TS_H_FUNNEL, 第${ts_offline_fails}次)"
          # 进程仍在但暂时离线时先给 Tailscale 自身 10 秒自动重连 DERP 的机会；进程彻底挂掉则立即拉起
          if [ "$TS_H_DAEMON" = "up" ] && [ "$ts_offline_fails" -eq 1 ]; then
            write_wd_status "retrying|$now_hm|Tailscale 离线 ($TS_H_STATE)，等待自恢复"
            wd_sleep 10
            continue
          fi
          last_notify_state="reconnecting"
          ok_notify_ticks=0
          write_wd_status "reconnecting|$now_hm|恢复 Tailscale (daemon=$TS_H_DAEMON, online=$TS_H_ONLINE)"
          notify_status "Gemini MCP · ● 断连重连中 $now_hm" "Tailscale 本地异常 ($TS_H_STATE)，正在平滑恢复..."
          if start_tunnel_layer recover; then
            local rec_url="${TUNNEL_DOMAIN}${MCP_PATH}"
            printf '%s\n' "$rec_url" > "$URL_FILE"
            chmod 600 "$URL_FILE" 2>/dev/null || true
            protect_all_running || true
            last_rebuild_ts="$(date +%s)"
            ts_offline_fails=0
            pub_fails=0
            backoff=0
            wd_log "Tailscale 已平滑恢复，等待 Ingress 收敛"
            write_wd_status "ok|$(date '+%H:%M')|Tailscale 已恢复 (relay=${TS_H_RELAY:-tok})"
            wd_sleep 8
            continue
          else
            if [ "$backoff" -eq 0 ]; then
              backoff=15
            elif [ "$backoff" -lt 60 ]; then
              backoff=$((backoff * 2))
              [ "$backoff" -gt 60 ] && backoff=60
            fi
            last_notify_state="waiting"
            write_wd_status "waiting|$now_hm|Tailscale 恢复失败，${backoff}s 后重试"
            wd_log "Tailscale 恢复失败，${backoff}s 后重试"
            wd_sleep "$backoff"
            continue
          fi
        fi
      fi
    fi

    # 3. 公网连通性低频探针（启动宽限期内跳过升级；Tailscale 本地健康时不盲拆隧道）
    local url elapsed_since_start
    url="$(public_url || true)"
    elapsed_since_start=$(( now_ts - start_ts ))

    local should_probe_public=0
    if [ -z "$url" ]; then
      should_probe_public=1
    elif [ "$elapsed_since_start" -lt "$grace_sec" ]; then
      should_probe_public=0
      last_pub_summary="宽限中(${elapsed_since_start}/${grace_sec}s)"
    elif [ "$pub_fails" -gt 0 ] || [ "$pub_tick" -eq 0 ]; then
      should_probe_public=1
    fi

    if [ "$should_probe_public" -eq 0 ]; then
      pub_tick=$(( (pub_tick + 1) % pub_every ))
      local detail_ok="本地正常"
      [ -n "$TS_H_RELAY" ] && detail_ok="${detail_ok} | relay=${TS_H_RELAY}"
      [ -n "$last_pub_summary" ] && detail_ok="${detail_ok} | ${last_pub_summary}"
      write_wd_status "ok|$now_hm|$detail_ok"
      loop_count=$((loop_count + 1))
      if [ $((loop_count % 12)) -eq 0 ]; then
        protect_all_running || true
      fi
      wd_sleep "$interval"
      continue
    fi

    local pub_diag pub_code="000" pub_ms="0" pub_rc="0" pub_reason="无公网URL"
    if [ -n "$url" ]; then
      pub_diag="$(http_probe_diag "$url" 15)"
      IFS='|' read -r pub_code pub_ms pub_rc pub_reason <<< "$pub_diag"
    fi

    if [ "$pub_code" = "200" ]; then
      if [ "$pub_fails" -gt 0 ]; then
        wd_log "公网连接已恢复 (HTTP $pub_code, ${pub_ms}ms)"
      fi
      pub_fails=0
      backoff=0
      pub_tick=$(( 1 % pub_every ))
      last_pub_summary="公网 ${pub_ms}ms"
      write_wd_status "ok|$now_hm|HTTP $pub_code (${pub_ms}ms)"
      if [ "$last_notify_state" != "ok" ] || { [ "$(notify_backend)" = "termux-api" ] && [ "$ok_notify_ticks" -eq 0 ]; }; then
        notify_status "Gemini MCP · ● 在线 $now_hm" "工作区: $ws_name | 公网 ${pub_ms}ms | 自动守护中"
        last_notify_state="ok"
      fi
      ok_notify_ticks=$(( (ok_notify_ticks + 1) % notify_every ))

      # 每 12 轮（约 5 分钟）复刷一次 Root oom_score_adj 防止漂移
      loop_count=$((loop_count + 1))
      if [ $((loop_count % 12)) -eq 0 ]; then
        protect_all_running || true
      fi
      wd_sleep "$interval"
    else
      pub_fails=$((pub_fails + 1))
      local err_desc="HTTP $pub_code"
      if [ -n "$pub_reason" ]; then
        err_desc="HTTP $pub_code (rc=$pub_rc $pub_reason)"
      elif [ "$pub_code" = "000" ]; then
        err_desc="HTTP 000/无响应"
      fi
      ok_notify_ticks=0

      # 再次确认本地 Tailscale 是否真的健康：若本地健康，优先视为代理回环波动，克制不盲拆
      if [ "$TUNNEL_MODE" = "tailscale" ]; then
        if tailscale_local_health; then
          ts_local_ok=1
        else
          ts_local_ok=0
        fi
      fi

      if [ "$TUNNEL_MODE" = "tailscale" ] && [ "$ts_local_ok" -eq 1 ] && [ "$pub_fails" -lt "$pub_fail_limit" ]; then
        local retry_wait=12
        [ "$pub_fails" -eq 2 ] && retry_wait=20
        [ "$pub_fails" -ge 3 ] && retry_wait=30
        last_notify_state="retrying"
        wd_log "公网探测异常 #$pub_fails/$pub_fail_limit ($err_desc)，但本地 Tailscale 在线 (relay=${TS_H_RELAY:-?})，疑似代理回环抖动；不拆隧道，${retry_wait}s 后复测"
        write_wd_status "retrying|$now_hm|代理/公网抖动 #$pub_fails ($err_desc)"
        if [ "$pub_fails" -eq 2 ]; then
          notify_status "Gemini MCP · ● 代理回环波动 $now_hm" "公网探针异常 ($err_desc)，Tailscale 本地仍在线，持续复测中..."
        fi
        wd_sleep "$retry_wait"
        continue
      fi

      if [ "$TUNNEL_MODE" != "tailscale" ] && [ "$pub_fails" -eq 1 ]; then
        last_notify_state="retrying"
        wd_log "公网首次探测异常 ($err_desc)，8 秒后二次复测"
        write_wd_status "retrying|$now_hm|首次异常 ($err_desc)，复测中"
        notify_status "Gemini MCP · ● 异常复测中 $now_hm" "公网 ping 异常 ($err_desc)，8 秒后二次确认..."
        wd_sleep 8
        continue
      fi

      # 冷却锁保护：避免连续拆建造成 Ingress 震荡死循环
      now_ts="$(date +%s)"
      local since_rebuild=$(( now_ts - last_rebuild_ts ))
      if [ "$last_rebuild_ts" -gt 0 ] && [ "$since_rebuild" -lt "$rebuild_cooldown" ] && [ "$ts_local_ok" -eq 1 ]; then
        local remain=$(( rebuild_cooldown - since_rebuild ))
        last_notify_state="waiting"
        wd_log "公网连续 $pub_fails 次异常 ($err_desc)，处于重建冷却期（剩余 ${remain}s）且本地 Tailscale 在线，跳过拆建，30s 后复测"
        write_wd_status "waiting|$now_hm|冷却期保活 (剩余 ${remain}s | $err_desc)"
        wd_sleep 30
        continue
      fi

      last_notify_state="reconnecting"
      wd_log "公网连续 $pub_fails 次异常 ($err_desc, local_ts_ok=$ts_local_ok)，开始平滑恢复隧道 ($TUNNEL_MODE)"
      write_wd_status "reconnecting|$now_hm|平滑恢复隧道第 ${pub_fails} 次 ($err_desc)"
      notify_status "Gemini MCP · ● 断连重连中 $now_hm" "隧道异常 ($err_desc)，正在平滑恢复 $TUNNEL_MODE..."

      if [ "$TUNNEL_MODE" = "tailscale" ]; then
        if start_tunnel_layer recover; then
          last_rebuild_ts="$(date +%s)"
          url="${TUNNEL_DOMAIN}${MCP_PATH}"
          printf '%s\n' "$url" > "$URL_FILE"
          chmod 600 "$URL_FILE" 2>/dev/null || true
          protect_all_running || true
          # 给 Tailscale Ingress 路由留 4 秒收敛时间再探公网
          wd_sleep 4
          local check_diag check_code="000" check_ms="0" check_rc="0" check_reason=""
          check_diag="$(http_probe_diag "$url" 15)"
          IFS='|' read -r check_code check_ms check_rc check_reason <<< "$check_diag"
          if [ "$check_code" = "200" ]; then
            wd_log "Tailscale Funnel 平滑恢复成功并打通公网 (HTTP $check_code, ${check_ms}ms)"
            pub_fails=0
            backoff=0
            pub_tick=$(( 1 % pub_every ))
            last_pub_summary="公网 ${check_ms}ms"
            now_hm="$(date '+%H:%M')"
            last_notify_state="ok"
            ok_notify_ticks=1
            write_wd_status "ok|$now_hm|重连成功 HTTP $check_code (${check_ms}ms)"
            notify_status "Gemini MCP · ● 正常 $now_hm" "已自动重连 | 工作区: $ws_name"
            wd_sleep "$interval"
            continue
          else
            wd_log "Tailscale Funnel 已恢复但公网暂未达 200 (HTTP $check_code, rc=$check_rc $check_reason)"
          fi
        fi
      else
        local cf_pid
        cf_pid="$(read_pid "$CF_PID_FILE")"
        pid_alive "$cf_pid" && kill -TERM "$cf_pid" 2>/dev/null || true
        rm -f "$CF_PID_FILE"
        if start_tunnel_layer up; then
          last_rebuild_ts="$(date +%s)"
          url="${TUNNEL_DOMAIN}${MCP_PATH}"
          printf '%s\n' "$url" > "$URL_FILE"
          chmod 600 "$URL_FILE" 2>/dev/null || true
          protect_all_running || true
          local check_code
          check_code="$(http_code "$url" 15)"
          if [ "$check_code" = "200" ]; then
            wd_log "Cloudflare 隧道已重建并恢复公网 (HTTP $check_code): $url"
            pub_fails=0
            backoff=0
            now_hm="$(date '+%H:%M')"
            last_notify_state="ok"
            ok_notify_ticks=1
            write_wd_status "ok|$now_hm|重连成功 HTTP $check_code"
            notify_status "Gemini MCP · ● 正常 $now_hm" "已自动重连 | 工作区: $ws_name"
            wd_sleep "$interval"
            continue
          fi
        fi
      fi

      # 重连未成功时退避等待（15 -> 30 -> 60s），避免无网时疯狂耗电
      if [ "$backoff" -eq 0 ]; then
        backoff=15
      elif [ "$backoff" -lt 60 ]; then
        backoff=$((backoff * 2))
        [ "$backoff" -gt 60 ] && backoff=60
      fi
      last_notify_state="waiting"
      write_wd_status "waiting|$now_hm|公网断连，${backoff}s 后重试"
      wd_log "重连暂未恢复，${backoff}s 后重试"
      notify_status "Gemini MCP · ● 公网断连 $now_hm" "重连失败，${backoff} 秒后自动重试..."
      wd_sleep "$backoff"
    fi
  done
}

# --------------------------------------------------------------------------- #
# 子命令实现
# --------------------------------------------------------------------------- #
cmd_start() {
  load_env
  [ -f "$SERVER_PY" ] || die "缺少 $SERVER_PY"
  command -v python3 >/dev/null 2>&1 || die "未找到 python3（请执行 pkg install python）"
  command -v curl >/dev/null 2>&1 || die "未找到 curl（请执行 pkg install curl）"
  if [ "$TUNNEL_MODE" = "tailscale" ]; then
    command -v tailscale >/dev/null 2>&1 || die "未找到 tailscale（请执行 pkg install tailscale）"
    command -v tailscaled >/dev/null 2>&1 || die "未找到 tailscaled（请执行 pkg install tailscale）"
  else
    command -v cloudflared >/dev/null 2>&1 || die "未找到 cloudflared（请执行 pkg install cloudflared）"
  fi
  [ -d "$WORKSPACE_DIR" ] || die "WORKSPACE_DIR 不存在: $WORKSPACE_DIR"
  [ -w "$WORKSPACE_DIR" ] || die "WORKSPACE_DIR 不可写: $WORKSPACE_DIR（请先在 Termux 执行 termux-setup-storage）"

  if pid_alive "$(read_pid "$SERVER_PID_FILE")"; then
    warn "服务端已在运行 (PID $(read_pid "$SERVER_PID_FILE"))；如需重启请执行 mcp restart"
    return 1
  fi
  if [ "$TUNNEL_MODE" = "tailscale" ] && [ "$(python3 "$TUNNELCTL" probe 2>/dev/null | grep -c '^daemon=up' || true)" = "1" ]; then
    warn "tailscaled 已在运行，请先执行 mcp stop"
    return 1
  fi

  if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock && ok "已开启 termux-wake-lock（防休眠）"
  else
    warn "termux-wake-lock 不可用，跳过"
  fi

  if apply_root_doze_whitelist; then
    ok "已通过 Root 将 Termux 加入系统 Doze 白名单与后台豁免"
  else
    warn "未获取到 Root 权限（普通模式运行；在 Root 管理器放行 Termux 后可启用 oom_score_adj 防杀）"
  fi

  if ! start_server_proc; then
    warn "服务端未在 ${READY_TIMEOUT}s 内就绪，日志尾部："
    tail -n 20 "$SERVER_LOG" >&2
    cmd_stop >/dev/null 2>&1 || true
    return 1
  fi
  local server_pid
  server_pid="$(read_pid "$SERVER_PID_FILE")"
  ok "服务端就绪 http://$HOST:$PORT$MCP_PATH (PID $server_pid)"

  rm -f "$URL_FILE"
  if ! start_tunnel_layer; then
    cmd_stop >/dev/null 2>&1 || true
    return 1
  fi
  local url="${TUNNEL_DOMAIN}${MCP_PATH}"
  ok "隧道已建立 ($TUNNEL_MODE): $TUNNEL_DOMAIN"

  local probe_timeout="${START_PROBE_TIMEOUT:-60}"
  case "$probe_timeout" in ''|*[!0-9]*|0) probe_timeout=60 ;; esac
  local diag code="000" ms="0" rc="0" reason="" attempt=1 soft_pass=0
  local probe_start probe_deadline now_s elapsed wait_s remain_s
  probe_start="$(date +%s)"
  probe_deadline=$(( probe_start + probe_timeout ))

  diag="$(http_probe_diag "$url" 15)"
  IFS='|' read -r code ms rc reason <<< "$diag"
  while [ "$code" != "200" ]; do
    now_s="$(date +%s)"
    [ "$now_s" -ge "$probe_deadline" ] && break
    elapsed=$(( now_s - probe_start ))
    remain_s=$(( probe_deadline - now_s ))
    wait_s=3
    [ "$attempt" -ge 4 ] && wait_s=5
    [ "$wait_s" -gt "$remain_s" ] && wait_s="$remain_s"
    say "${C_DIM}[自检] 公网路由收敛中 (第 ${attempt} 次: HTTP ${code}, rc=${rc}${reason:+ $reason})，${wait_s}s 后复测 (${elapsed}/${probe_timeout}s)...${C_RESET}"
    sleep "$wait_s"
    attempt=$((attempt + 1))
    diag="$(http_probe_diag "$url" 15)"
    IFS='|' read -r code ms rc reason <<< "$diag"
  done

  if [ "$code" != "200" ]; then
    local local_ok=0 ts_ok=0
    [ "$(http_code "http://$HOST:$PORT$MCP_PATH" 5)" = "200" ] && local_ok=1
    if [ "$TUNNEL_MODE" = "tailscale" ] && tailscale_local_health; then
      ts_ok=1
    fi

    if [ "$TUNNEL_MODE" = "tailscale" ] && [ "$local_ok" -eq 1 ] && [ "$ts_ok" -eq 1 ]; then
      soft_pass=1
      warn "公网回环自检在 ${probe_timeout}s 内暂未返回 200 (HTTP $code, rc=$rc ${reason})"
      warn "但本地 server (HTTP 200) 与 Tailscale 均在线 (state=$TS_H_STATE, relay=${TS_H_RELAY:-?}, funnel=on)"
      warn "疑似手机代理回环抖动或边缘路由仍在收敛；跳过强制停止，直接交给 Watchdog 后台守护"
    else
      warn "公网自检失败（期望 HTTP 200，实际 HTTP $code, rc=$rc ${reason}），日志尾部："
      if [ "$TUNNEL_MODE" = "tailscale" ]; then
        tail -n 20 "$TS_LOG" >&2 2>/dev/null || true
      else
        tail -n 20 "$CF_LOG" >&2 2>/dev/null || true
      fi
      cmd_stop >/dev/null 2>&1 || true
      return 1
    fi
  else
    ok "公网自检通过 (ping -> HTTP $code, ${ms}ms)"
    local hs_res hs_code hs_ms hs_flag
    hs_res="$(mcp_handshake_probe "$url" 15)"
    hs_code="${hs_res%% *}"; hs_res="${hs_res#* }"
    hs_ms="${hs_res%% *}"; hs_flag="${hs_res#* }"
    if [ "$hs_flag" = "ok" ]; then
      ok "公网真实 MCP 握手通过 (initialize -> HTTP $hs_code, ${hs_ms}ms)"
    else
      warn "公网 MCP 握手告警 (HTTP $hs_code, ${hs_ms}ms, flag=$hs_flag)，服务已启动但建议执行 mcp doctor 排查"
    fi
  fi

  printf '%s\n' "$url" > "$URL_FILE"
  chmod 600 "$URL_FILE" 2>/dev/null || true

  # 启动 Watchdog 后台守护
  stop_watchdog_proc >/dev/null 2>&1 || true
  spawn_detached bash "$BASE_DIR/mcp.sh" watchdog-run >> "$WD_LOG" 2>&1
  local wd_pid="" wd_wait=0
  while [ "$wd_wait" -lt 15 ]; do
    wd_pid="$(read_pid "$WD_PID_FILE")"
    pid_alive "$wd_pid" && break
    sleep 0.2
    wd_wait=$((wd_wait + 1))
  done
  if pid_alive "$wd_pid"; then
    ok "Watchdog 自动守护已启动 (PID $wd_pid，每 ${WATCHDOG_INTERVAL}s 巡检)"
  else
    warn "Watchdog 未能启动，见 $WD_LOG"
  fi

  # Root 锁定关键进程优先级
  if protect_all_running; then
    ok "已通过 Root 锁定 server / tailscaled / watchdog 优先级 (oom_score_adj=-800)"
  fi

  local now_hm
  now_hm="$(date '+%H:%M')"
  if [ "$soft_pass" -eq 1 ]; then
    write_wd_status "retrying|$now_hm|本地与隧道在线，公网回环收敛中 (relay=${TS_H_RELAY:-?})"
    notify_status "Gemini MCP · ● 收敛中 $now_hm" "工作区: $(basename "$WORKSPACE_DIR") | 本地与隧道在线，Watchdog 后台复测中"
  else
    write_wd_status "ok|$now_hm|HTTP $code (${ms}ms)"
    notify_status "Gemini MCP · ● 正常 $now_hm" "工作区: $(basename "$WORKSPACE_DIR") | 自动守护中"
  fi

  say ""
  if [ "$soft_pass" -eq 1 ]; then
    say "${C_BOLD}${C_YELLOW}=========== Gemini MCP 已启动 (本地在线，公网收敛中) ===========${C_RESET}"
  else
    say "${C_BOLD}${C_GREEN}================= Gemini MCP 已就绪 (Termux) =================${C_RESET}"
  fi
  say "${C_BOLD}${C_CYAN}$url${C_RESET}"
  say "${C_BOLD}==============================================================${C_RESET}"
  say "工作区：$WORKSPACE_DIR"
  if [ "$soft_pass" -eq 1 ]; then
    say "提示：本地服务与 Tailscale 隧道均正常，十余秒后可执行 mcp probe 复测公网握手"
  fi
  say "常用命令：mcp menu | mcp switch | mcp doctor | mcp test | mcp stop"
  say ""
  return 0
}

cmd_stop() {
  local stopped=0 pair file label pid deadline

  # 1. 必须先停 Watchdog，防止它重新拉起服务
  if pid_alive "$(read_pid "$WD_PID_FILE")" || [ -n "$(find_procs watchdog)" ]; then
    stop_watchdog_proc
    stopped=$((stopped + 1))
  else
    rm -f "$WD_PID_FILE" "$WD_STATUS_FILE"
  fi

  # 2. 停 cloudflared 和 server.py
  for pair in "$CF_PID_FILE|cloudflared" "$SERVER_PID_FILE|server.py"; do
    file="${pair%%|*}"
    label="${pair##*|}"
    pid="$(read_pid "$file")"
    if pid_alive "$pid"; then
      kill -TERM "$pid" 2>/dev/null || true
      deadline=$(( $(date +%s) + 8 ))
      while pid_alive "$pid" && [ "$(date +%s)" -lt "$deadline" ]; do sleep 0.5; done
      if pid_alive "$pid"; then
        kill -KILL "$pid" 2>/dev/null || true
        warn "$label 强制结束 (PID $pid)"
      fi
      ok "$label 已停止 (PID $pid)"
      stopped=$((stopped + 1))
    fi
    rm -f "$file"
  done
  rm -f "$URL_FILE"

  # 3. 停 Tailscale
  if [ "$(python3 "$TUNNELCTL" probe 2>/dev/null | grep -c '^daemon=up' || true)" = "1" ] || [ -n "$(python3 "$TUNNELCTL" pid 2>/dev/null || true)" ]; then
    python3 "$TUNNELCTL" down >/dev/null 2>&1 && ok "Tailscale 隧道已停止"
    stopped=$((stopped + 1))
  fi

  # 4. 兜底清理残留进程
  while read -r pid; do
    [ -n "$pid" ] || continue
    if pid_alive "$pid"; then
      kill -TERM "$pid" 2>/dev/null || true
      ok "清理残留进程 $pid"
      stopped=$((stopped + 1))
    fi
  done < <( { find_procs server; find_procs cloudflared; } | sort -u )

  notify_clear

  if command -v termux-wake-unlock >/dev/null 2>&1; then
    termux-wake-unlock >/dev/null 2>&1 && ok "已释放 termux-wake-lock"
  fi

  if [ "$stopped" -gt 0 ]; then
    ok "全部进程已清理"
  else
    say "没有正在运行的进程"
  fi
  return 0
}

cmd_status() {
  load_env
  local server_pid cf_pid wd_pid ts_pid url ok_all=1
  server_pid="$(read_pid "$SERVER_PID_FILE")"
  cf_pid="$(read_pid "$CF_PID_FILE")"
  wd_pid="$(read_pid "$WD_PID_FILE")"
  ts_pid="$(python3 "$TUNNELCTL" pid 2>/dev/null | tr -dc '0-9' || true)"

  # Server
  if pid_alive "$server_pid"; then
    local lres lcode lms
    lres="$(http_probe "http://$HOST:$PORT$MCP_PATH" 5)"
    lcode="${lres%% *}"; lms="${lres#* }"
    if [ "$lcode" = "200" ]; then
      ok "服务端存活 (PID $server_pid, oom=$(read_oom_adj "$server_pid"))  本地 ping: HTTP $lcode (${lms}ms)"
    else
      warn "服务端存活但本地探测异常 (PID $server_pid, HTTP $lcode，期望 200)"
      ok_all=0
    fi
  else
    say "${C_RED}服务端：未运行${C_RESET}"
    ok_all=0
  fi

  # Tunnel
  if [ "$TUNNEL_MODE" = "tailscale" ]; then
    local probe
    probe="$(python3 "$TUNNELCTL" probe 2>/dev/null || true)"
    case "$probe" in
      *daemon=up*)
        ok "tailscaled 存活 (PID ${ts_pid:-?}, oom=$(read_oom_adj "$ts_pid"))  模式: tailscale/Funnel"
        ;;
      *)
        say "${C_RED}tailscaled：未运行${C_RESET}"
        ok_all=0
        ;;
    esac
  else
    if pid_alive "$cf_pid"; then
      ok "cloudflared 存活 (PID $cf_pid, oom=$(read_oom_adj "$cf_pid"))"
    else
      say "${C_RED}cloudflared：未运行${C_RESET}"
      ok_all=0
    fi
  fi

  # Watchdog
  if pid_alive "$wd_pid"; then
    local wd_info=""
    if read_wd_status_fields; then
      if [ "$WD_AGE" -ge 0 ]; then
        wd_info=" [$WD_ST | $WD_DETAIL | 距今 $(format_age_sec "$WD_AGE")]"
      else
        wd_info=" [$WD_ST | $WD_HM | $WD_DETAIL]"
      fi
    fi
    ok "Watchdog 存活 (PID $wd_pid, oom=$(read_oom_adj "$wd_pid"))$wd_info"
  else
    warn "Watchdog：未运行"
    ok_all=0
  fi

  # Root 状态
  if detect_root; then
    ok "Root 防杀：已启用 (su=$SU_BIN)"
  else
    say "${C_DIM}Root 防杀：未授权（可在 Root 管理器给 Termux 放行）${C_RESET}"
  fi

  # Public URL & real MCP initialize handshake
  if url="$(public_url)"; then
    local hs_res hs_code hs_ms hs_flag
    hs_res="$(mcp_handshake_probe "$url" 15)"
    hs_code="${hs_res%% *}"; hs_res="${hs_res#* }"
    hs_ms="${hs_res%% *}"; hs_flag="${hs_res#* }"
    say "公网 MCP URL: ${C_BOLD}${C_CYAN}$url${C_RESET}"
    if [ "$hs_flag" = "ok" ]; then
      ok "公网真实握手 (initialize): HTTP $hs_code (${hs_ms}ms)"
    else
      warn "公网真实握手异常 (HTTP $hs_code, ${hs_ms}ms, flag=$hs_flag，期望 HTTP 200 + serverInfo)"
      ok_all=0
    fi
  else
    say "公网 MCP URL：无（未启动）"
    ok_all=0
  fi

  say "Gemini 最近活动：${C_CYAN}$(gemini_activity_summary)${C_RESET}"
  say "工作区：$WORKSPACE_DIR"
  [ "$ok_all" -eq 1 ] && return 0 || return 1
}

# --------------------------------------------------------------------------- #
# 工作区书签与极速热切换（仅重载 server.py，不动 tailscaled 隧道，1-2 秒生效）
# --------------------------------------------------------------------------- #
ensure_bookmarks_file() {
  if [ ! -f "$BOOKMARKS_FILE" ]; then
    cat > "$BOOKMARKS_FILE" <<'EOF'
# Gemini MCP 常用工作区书签（格式：别名|绝对路径）
# 示例项目|/storage/emulated/0/my-project
MCP开发|/storage/emulated/0/gemini-mcp-dev
EOF
    chmod 600 "$BOOKMARKS_FILE" 2>/dev/null || true
  fi
}

workspace_label_of() {
  local target_path="$1" name path
  ensure_bookmarks_file
  while IFS='|' read -r name path; do
    case "$name" in ''|'#'*) continue ;; esac
    if [ "$path" = "$target_path" ]; then
      printf '%s (%s)' "$name" "$path"
      return 0
    fi
  done < "$BOOKMARKS_FILE"
  printf '%s' "$target_path"
}

hot_reload_server() {
  load_env
  local t0 t1 elapsed old_pid deadline new_pid wd_pid="" wd_wait=0
  t0="$(date +%s)"

  # 1. 先暂停 Watchdog，避免换进程瞬间被误判拉起
  stop_watchdog_proc >/dev/null 2>&1 || true

  # 2. 仅重启 server.py（不动 tailscaled 与 Funnel 隧道）
  old_pid="$(read_pid "$SERVER_PID_FILE")"
  if pid_alive "$old_pid"; then
    kill -TERM "$old_pid" 2>/dev/null || true
    deadline=$(( $(date +%s) + 5 ))
    while pid_alive "$old_pid" && [ "$(date +%s)" -lt "$deadline" ]; do sleep 0.2; done
    pid_alive "$old_pid" && kill -KILL "$old_pid" 2>/dev/null || true
  fi
  rm -f "$SERVER_PID_FILE"

  if ! start_server_proc; then
    warn "server.py 热重启失败，日志尾部："
    tail -n 15 "$SERVER_LOG" >&2 2>/dev/null || true
    return 1
  fi
  new_pid="$(read_pid "$SERVER_PID_FILE")"

  # 3. 恢复 Watchdog 并重新锁定 oom_score_adj=-800
  spawn_detached bash "$BASE_DIR/mcp.sh" watchdog-run >> "$WD_LOG" 2>&1
  while [ "$wd_wait" -lt 15 ]; do
    wd_pid="$(read_pid "$WD_PID_FILE")"
    pid_alive "$wd_pid" && break
    sleep 0.2
    wd_wait=$((wd_wait + 1))
  done
  protect_all_running || true

  t1="$(date +%s)"
  elapsed=$((t1 - t0))
  [ "$elapsed" -lt 1 ] && elapsed=1
  local now_hm ws_name
  now_hm="$(date '+%H:%M')"
  ws_name="$(basename "$WORKSPACE_DIR")"
  write_wd_status "ok|$now_hm|热切工作区 ($ws_name)"
  notify_status "Gemini MCP · ● 正常 $now_hm" "工作区: $ws_name | 已极速切换 (${elapsed}s)"
  ok "热切换生效 (server PID $new_pid，隧道未中断，用时 ~${elapsed}s)"
  toast_msg "MCP 工作区已切至: $ws_name"
  return 0
}

apply_switch_target() {
  load_env
  local target="$1"
  [ -d "$target" ] || { warn "目标目录不存在：$target"; return 1; }
  [ -w "$target" ] || { warn "目标目录不可写：$target"; return 1; }

  local real_target real_base real_current
  real_target="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$target")"
  real_base="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$BASE_DIR")"
  real_current="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$WORKSPACE_DIR")"
  case "$real_target" in
    "$real_base"|"$real_base"/*|/root/gemini-mcp|/root/gemini-mcp/*)
      warn "禁止将工作区指向部署目录（避免暴露 .env 与私钥）"
      return 1
      ;;
  esac

  if [ "$real_target" = "$real_current" ]; then
    ok "当前已是该工作区：$real_target（无需重启）"
    toast_msg "已在工作区: $(basename "$real_target")"
    return 0
  fi

  cp "$ENV_FILE" "${ENV_FILE}.bak.$(date +%s)"
  python3 - "$ENV_FILE" "$real_target" <<'PY'
import sys
env_path, new_dir = sys.argv[1], sys.argv[2]
lines = []
replaced = False
with open(env_path, "r", encoding="utf-8") as f:
    for line in f:
        if line.lstrip().startswith("WORKSPACE_DIR="):
            lines.append("WORKSPACE_DIR=%s\n" % new_dir)
            replaced = True
        else:
            lines.append(line)
if not replaced:
    lines.insert(0, "WORKSPACE_DIR=%s\n" % new_dir)
with open(env_path, "w", encoding="utf-8") as f:
    f.writelines(lines)
PY
  chmod 600 "$ENV_FILE" 2>/dev/null || true
  ok "工作区配置已更新：$real_target（MCP_PATH 不变）"

  if pid_alive "$(read_pid "$SERVER_PID_FILE")"; then
    hot_reload_server
  else
    say "服务当前未运行，执行 mcp start 即可生效。"
  fi
}

resolve_switch_arg() {
  local arg="$1" idx=0 name path
  ensure_bookmarks_file
  # 按序号或别名查书签
  while IFS='|' read -r name path; do
    case "$name" in ''|'#'*) continue ;; esac
    idx=$((idx + 1))
    if [ "$arg" = "$idx" ] || [ "$arg" = "$name" ]; then
      printf '%s' "$path"
      return 0
    fi
  done < "$BOOKMARKS_FILE"
  printf '%s' "$arg"
}

cmd_switch() {
  load_env
  ensure_bookmarks_file
  local arg="${1:-}"

  if [ -n "$arg" ]; then
    local resolved
    resolved="$(resolve_switch_arg "$arg")"
    apply_switch_target "$resolved"
    return $?
  fi

  # 交互式编号选单（无参调用）
  local names=() paths=() name path idx=0 mark
  while IFS='|' read -r name path; do
    case "$name" in ''|'#'*) continue ;; esac
    names+=("$name")
    paths+=("$path")
  done < "$BOOKMARKS_FILE"

  say "${C_BOLD}================ 极速切换 MCP 工作区 ================${C_RESET}"
  say "当前工作区：${C_CYAN}$(workspace_label_of "$WORKSPACE_DIR")${C_RESET}"
  say ""
  for idx in "${!names[@]}"; do
    mark=" "
    [ "${paths[$idx]}" = "$WORKSPACE_DIR" ] && mark="${C_GREEN}★${C_RESET}"
    printf '  %b %s%d)%s %s  %s%s%s\n' \
      "$mark" "$C_BOLD" "$((idx + 1))" "$C_RESET" "${names[$idx]}" "$C_DIM" "${paths[$idx]}" "$C_RESET"
  done
  say ""
  say "  m) 手动输入其他目录路径    0) 返回/取消"
  say ""
  local choice=""
  read -r -p "请选择序号 [1-${#names[@]}/m/0]: " choice || return 0
  case "$choice" in
    ''|0|q|Q)
      say "已取消。"
      return 0
      ;;
    m|M)
      local custom_path=""
      read -r -p "输入绝对路径（如 /sdcard/我的项目）: " custom_path || return 0
      [ -n "$custom_path" ] || { say "已取消。"; return 0; }
      apply_switch_target "$custom_path"
      return $?
      ;;
    *[!0-9]*)
      # 允许直接输入别名或路径
      apply_switch_target "$(resolve_switch_arg "$choice")"
      return $?
      ;;
    *)
      if [ "$choice" -ge 1 ] && [ "$choice" -le "${#paths[@]}" ]; then
        apply_switch_target "${paths[$((choice - 1))]}"
        return $?
      else
        warn "无效序号：$choice"
        return 1
      fi
      ;;
  esac
}

cmd_switch_gui() {
  load_env
  ensure_bookmarks_file

  # 若装有 Termux:API App，优先弹原生底部选项表，手指一点秒切
  if termux_api_ready && command -v termux-dialog >/dev/null 2>&1; then
    local items="" name path mark label
    local -a map_paths=()
    while IFS='|' read -r name path; do
      case "$name" in ''|'#'*) continue ;; esac
      mark=""
      [ "$path" = "$WORKSPACE_DIR" ] && mark="★ "
      label="${mark}${name}"
      [ -n "$items" ] && items+=","
      items+="$label"
      map_paths+=("$path")
    done < "$BOOKMARKS_FILE"
    [ -n "$items" ] && items+=","
    items+="手动输入路径..."

    local resp sel_idx
    resp="$(termux-dialog sheet -t "切换 MCP 工作区" -v "$items" 2>/dev/null || true)"
    sel_idx="$(python3 -c 'import sys,json
try:
    d=json.loads(sys.stdin.read())
    print(d.get("index", -1) if d.get("code") == 0 else -1)
except Exception:
    print(-1)' <<<"$resp")"
    if [ "${sel_idx:- -1}" -ge 0 ] && [ "$sel_idx" -lt "${#map_paths[@]}" ]; then
      apply_switch_target "${map_paths[$sel_idx]}"
      return $?
    elif [ "${sel_idx:- -1}" -eq "${#map_paths[@]}" ]; then
      local text_resp custom_path
      text_resp="$(termux-dialog text -t "输入目录绝对路径" -i "/storage/emulated/0/" 2>/dev/null || true)"
      custom_path="$(python3 -c 'import sys,json
try:
    d=json.loads(sys.stdin.read())
    print(d.get("text","").strip() if d.get("code") == -1 else "")
except Exception:
    print("")' <<<"$text_resp")"
      if [ -n "$custom_path" ]; then
        apply_switch_target "$custom_path"
        return $?
      fi
    fi
    return 0
  fi

  # 未装 Termux:API App 时优雅降级为清爽编号选单
  cmd_switch ""
}

cmd_bookmark() {
  ensure_bookmarks_file
  local sub="${1:-list}"
  case "$sub" in
    list|ls)
      load_env >/dev/null 2>&1 || WORKSPACE_DIR=""
      say "${C_BOLD}已保存的工作区书签 ($BOOKMARKS_FILE)：${C_RESET}"
      local idx=0 name path mark
      while IFS='|' read -r name path; do
        case "$name" in ''|'#'*) continue ;; esac
        idx=$((idx + 1))
        mark=" "
        [ "$path" = "${WORKSPACE_DIR:-}" ] && mark="${C_GREEN}★${C_RESET}"
        printf '  %b %d) %s  ->  %s\n' "$mark" "$idx" "$name" "$path"
      done < "$BOOKMARKS_FILE"
      [ "$idx" -eq 0 ] && say "  （空）"
      return 0
      ;;
    add)
      local bname="${2:-}" bpath="${3:-}"
      [ -n "$bname" ] && [ -n "$bpath" ] || die "用法：mcp bookmark add <别名> <目录路径>"
      case "$bname" in *'|'*) die "别名不能包含 |" ;; esac
      [ -d "$bpath" ] || die "目录不存在：$bpath"
      local real_p real_base
      real_p="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$bpath")"
      real_base="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$BASE_DIR")"
      case "$real_p" in
        "$real_base"|"$real_base"/*|/root/gemini-mcp|/root/gemini-mcp/*)
          die "禁止将部署目录加入书签"
          ;;
      esac
      python3 - "$BOOKMARKS_FILE" "$bname" "$real_p" <<'PY'
import sys
p, name, path = sys.argv[1:4]
lines = []
updated = False
with open(p, "r", encoding="utf-8") as f:
    for raw in f:
        s = raw.strip()
        if s and not s.startswith("#") and "|" in s and s.split("|", 1)[0] == name:
            lines.append("%s|%s\n" % (name, path))
            updated = True
        else:
            lines.append(raw)
if not updated:
    lines.append("%s|%s\n" % (name, path))
with open(p, "w", encoding="utf-8") as f:
    f.writelines(lines)
PY
      ok "书签已保存：$bname -> $real_p"
      ;;
    rm|del|remove)
      local key="${2:-}"
      [ -n "$key" ] || die "用法：mcp bookmark rm <别名或序号>"
      python3 - "$BOOKMARKS_FILE" "$key" <<'PY'
import sys
p, key = sys.argv[1:3]
out = []
idx = 0
removed = None
with open(p, "r", encoding="utf-8") as f:
    for raw in f:
        s = raw.strip()
        if s and not s.startswith("#") and "|" in s:
            idx += 1
            name, path = s.split("|", 1)
            if key == name or (key.isdigit() and int(key) == idx):
                removed = (name, path)
                continue
        out.append(raw)
if not removed:
    print("NOT_FOUND")
    sys.exit(1)
with open(p, "w", encoding="utf-8") as f:
    f.writelines(out)
print("REMOVED:%s|%s" % removed)
PY
      local rc=$?
      [ "$rc" -eq 0 ] && ok "已移除书签：$key" || warn "未找到书签：$key"
      return "$rc"
      ;;
    *)
      say "用法: mcp bookmark {list|add <别名> <路径>|rm <别名或序号>}"
      exit 2
      ;;
  esac
}

cmd_probe() {
  load_env
  local url hs_res hs_code hs_ms hs_flag
  url="$(public_url)" || { warn "当前没有可用公网 URL（服务未启动）"; return 1; }
  say "正在对公网地址执行真实 MCP initialize 握手探测..."
  say "${C_DIM}$url${C_RESET}"
  hs_res="$(mcp_handshake_probe "$url" 15)"
  hs_code="${hs_res%% *}"; hs_res="${hs_res#* }"
  hs_ms="${hs_res%% *}"; hs_flag="${hs_res#* }"
  if [ "$hs_flag" = "ok" ]; then
    ok "公网真实握手通过！HTTP $hs_code (${hs_ms}ms) — Gemini 网关当前可直接连入"
    return 0
  else
    warn "公网真实握手失败！HTTP $hs_code (${hs_ms}ms, flag=$hs_flag) — 建议重启服务或检查网络/Tailscale"
    return 1
  fi
}

cmd_watch() {
  load_env
  local refresh="${1:-3}"
  case "$refresh" in ''|*[!0-9]*|0) refresh=3 ;; esac
  local last_probe_line=""

  while true; do
    load_env
    printf '\033[2J\033[H'
    local now_hms s_pid wd_pid ts_pid backend_label
    now_hms="$(date '+%H:%M:%S')"
    s_pid="$(read_pid "$SERVER_PID_FILE")"
    wd_pid="$(read_pid "$WD_PID_FILE")"
    ts_pid="$(read_pid "$TS_PID_FILE")"
    case "$(notify_backend)" in
      termux-api) backend_label="Termux:API 常驻通知" ;;
      root-cmd)   backend_label="Root 原生通知 (状态变更即推)" ;;
      *)          backend_label="未启用" ;;
    esac

    say "${C_BOLD}============ Gemini MCP 实时状态看板 ($now_hms) ============${C_RESET}"
    say "综合状态：$(render_live_state_badge)"
    say "工作区  ：${C_CYAN}$(workspace_label_of "$WORKSPACE_DIR")${C_RESET}"
    say "通知通道：${C_DIM}$backend_label${C_RESET}"
    say "------------------------------------------------------------"

    # 四组件明细
    if pid_alive "$s_pid"; then
      say "  server.py  : ${C_GREEN}存活${C_RESET} (PID $s_pid, oom=$(read_oom_adj "$s_pid"))"
    else
      say "  server.py  : ${C_RED}未运行${C_RESET}"
    fi
    if tunnel_fast_alive; then
      if [ "$TUNNEL_MODE" = "tailscale" ]; then
        say "  隧道层     : ${C_GREEN}存活${C_RESET} (tailscaled PID ${ts_pid:-?}, oom=$(read_oom_adj "$ts_pid"))"
      else
        local cf_p
        cf_p="$(read_pid "$CF_PID_FILE")"
        say "  隧道层     : ${C_GREEN}存活${C_RESET} (cloudflared PID ${cf_p:-?})"
      fi
    else
      say "  隧道层     : ${C_RED}断开 ($TUNNEL_MODE)${C_RESET}"
    fi
    if pid_alive "$wd_pid"; then
      if read_wd_status_fields && [ "$WD_AGE" -ge 0 ]; then
        say "  Watchdog   : ${C_GREEN}存活${C_RESET} (PID $wd_pid | 上次巡检 $(format_age_sec "$WD_AGE") 前 | $WD_DETAIL)"
      else
        say "  Watchdog   : ${C_GREEN}存活${C_RESET} (PID $wd_pid)"
      fi
    else
      say "  Watchdog   : ${C_YELLOW}未运行${C_RESET}"
    fi

    say "------------------------------------------------------------"
    say "Gemini 最近活动：${C_CYAN}$(gemini_activity_summary)${C_RESET}"
    local recents
    recents="$(gemini_recent_events 3)"
    if [ -n "$recents" ]; then
      printf '%s\n' "$recents"
    fi

    if [ -f "$WD_LOG" ]; then
      local wd_warns
      wd_warns="$(tail -n 30 "$WD_LOG" 2>/dev/null | grep -E '异常|重建|失败|重连|恢复' | tail -n 3 || true)"
      say "------------------------------------------------------------"
      if [ -n "$wd_warns" ]; then
        say "${C_BOLD}近期守护事件：${C_RESET}"
        printf '%s\n' "$wd_warns"
      else
        say "${C_DIM}近期守护事件：运行平稳，无异常波动${C_RESET}"
      fi
    fi

    if [ -n "$last_probe_line" ]; then
      say "------------------------------------------------------------"
      say "$last_probe_line"
    fi

    say "------------------------------------------------------------"
    say "${C_DIM}[每 ${refresh}s 自动刷新]  p: 立即实测公网握手  |  r: 重启服务  |  q: 退出看板${C_RESET}"

    local key=""
    if read -r -t "$refresh" -n 1 key 2>/dev/null; then
      case "$key" in
        q|Q)
          say ""
          break
          ;;
        p|P)
          say ""
          local u hs c m f
          u="$(public_url || true)"
          if [ -n "$u" ]; then
            hs="$(mcp_handshake_probe "$u" 12)"
            c="${hs%% *}"; hs="${hs#* }"
            m="${hs%% *}"; f="${hs#* }"
            if [ "$f" = "ok" ]; then
              last_probe_line="${C_GREEN}[$(date '+%H:%M:%S') 实测握手通过]${C_RESET} HTTP $c (${m}ms)"
            else
              last_probe_line="${C_RED}[$(date '+%H:%M:%S') 实测握手失败]${C_RESET} HTTP $c (${m}ms, flag=$f)"
            fi
          else
            last_probe_line="${C_RED}[$(date '+%H:%M:%S') 无可用公网 URL]${C_RESET}"
          fi
          ;;
        r|R)
          say ""
          cmd_stop >/dev/null 2>&1 || true
          sleep 1
          cmd_start || true
          last_probe_line="${C_CYAN}[$(date '+%H:%M:%S') 已触发手动重启]${C_RESET}"
          sleep 1
          ;;
      esac
    fi
  done
}

cmd_menu() {
  while true; do
    load_env
    local state_badge g_act nb_label
    state_badge="$(render_live_state_badge)"
    g_act="$(gemini_activity_summary)"
    case "$(notify_backend)" in
      termux-api) nb_label="Termux:API" ;;
      root-cmd)   nb_label="Root 原生通知" ;;
      *)          nb_label="未启用" ;;
    esac

    say ""
    say "${C_BOLD}================ Gemini MCP 控制台 ================${C_RESET}"
    say "状态  ：$state_badge"
    say "Gemini：${C_CYAN}$g_act${C_RESET}"
    say "工作区：${C_CYAN}$(workspace_label_of "$WORKSPACE_DIR")${C_RESET}  ${C_DIM}[通知:$nb_label]${C_RESET}"
    say "---------------------------------------------------"
    say "  ${C_BOLD}1)${C_RESET} 启动服务         ${C_BOLD}2)${C_RESET} 极速切换工作区"
    say "  ${C_BOLD}3)${C_RESET} 详细状态与诊断   ${C_BOLD}4)${C_RESET} 重启服务"
    say "  ${C_BOLD}5)${C_RESET} 停止服务         ${C_BOLD}6)${C_RESET} 管理工作区书签"
    say "  ${C_BOLD}7)${C_RESET} 查看最近日志     ${C_BOLD}8)${C_RESET} 实时状态看板"
    say "  ${C_BOLD}9)${C_RESET} 实测公网握手     ${C_BOLD}0)${C_RESET} 退出（直接回车=刷新状态）"
    say ""
    local choice=""
    read -r -p "输入序号 [0-9/回车刷新]: " choice || break
    say ""
    case "$choice" in
      '') continue ;;
      1) cmd_start || true ;;
      2) cmd_switch "" || true ;;
      3) cmd_doctor || true ;;
      4) cmd_stop >/dev/null; sleep 1; cmd_start || true ;;
      5) cmd_stop || true ;;
      6)
        cmd_bookmark list
        say ""
        say "提示：添加书签请执行 mcp bookmark add <别名> <目录>"
        say "      删除书签请执行 mcp bookmark rm <别名或序号>"
        ;;
      7) cmd_logs || true ;;
      8) cmd_watch 3 || true; continue ;;
      9) cmd_probe || true ;;
      0|q|Q) break ;;
      *) warn "无效选项：$choice" ;;
    esac
    say ""
    read -r -p "按回车返回控制台（输入 q 退出）: " choice || break
    case "$choice" in q|Q|0) break ;; esac
  done
}

cmd_test() {
  load_env
  local mode="${1:-local}" pub_url target_url
  pub_url="$(public_url)" || die "服务未运行或没有可用 URL，请先执行 mcp start"
  [ -f "$VERIFY_PY" ] || die "缺少 $VERIFY_PY"
  [ -f "$VERIFY_EXEC_PY" ] || die "缺少 $VERIFY_EXEC_PY"

  if [ "$mode" = "--public" ] || [ "$mode" = "public" ]; then
    target_url="$pub_url"
    say "${C_DIM}自检目标：公网 URL ($target_url)${C_RESET}"
  else
    target_url="http://$HOST:$PORT$MCP_PATH"
    say "${C_DIM}自检目标：本地闭环 ($target_url) + 公网端到端 ping（传 --public 可全量走公网）${C_RESET}"
  fi

  rm -rf "$WORKSPACE_DIR/_mcp_verify" 2>/dev/null || true
  say "${C_BOLD}==> 1/3 文件层自检 (verify.py)${C_RESET}"
  python3 "$VERIFY_PY" "$target_url" || return 1
  rm -rf "$WORKSPACE_DIR/_mcp_verify" 2>/dev/null || true
  say ""
  say "${C_BOLD}==> 2/3 执行层自检 (verify_exec.py)${C_RESET}"
  python3 "$VERIFY_EXEC_PY" "$target_url" || return 1
  say ""
  say "${C_BOLD}==> 3/3 公网端到端连通性校验${C_RESET}"
  local pres pcode pms
  pres="$(http_probe "$pub_url" 15)"
  pcode="${pres%% *}"; pms="${pres#* }"
  if [ "$pcode" = "200" ]; then
    ok "公网 ping 通过 (HTTP $pcode, ${pms}ms)"
  else
    warn "公网 ping 异常 (HTTP $pcode，期望 200)"
    return 1
  fi
  say ""
  ok "全部自检通过！"
}

cmd_url() {
  local url
  if url="$(public_url)"; then
    printf '%s\n' "$url"
  else
    die "当前没有可用 URL，请先执行 mcp start"
  fi
}

cmd_logs() {
  say "${C_BOLD}== Watchdog ($WD_LOG, tail 30)${C_RESET}"
  tail -n 30 "$WD_LOG" 2>/dev/null || say "(空)"
  say ""
  say "${C_BOLD}== Server ($SERVER_LOG, tail 30)${C_RESET}"
  tail -n 30 "$SERVER_LOG" 2>/dev/null || say "(空)"
  say ""
  if [ -f "$TS_LOG" ]; then
    say "${C_BOLD}== Tailscale ($TS_LOG, tail 30)${C_RESET}"
    tail -n 30 "$TS_LOG" 2>/dev/null || say "(空)"
  elif [ -f "$CF_LOG" ]; then
    say "${C_BOLD}== Cloudflared ($CF_LOG, tail 30)${C_RESET}"
    tail -n 30 "$CF_LOG" 2>/dev/null || say "(空)"
  fi
}

cmd_doctor() {
  load_env
  say "${C_BOLD}================ Gemini MCP 环境与健康诊断 ================${C_RESET}"
  say "运行目录：$BASE_DIR"
  say "PREFIX：${PREFIX:-未设置（非 Termux 环境）}"
  say "工具链：python3=$(command -v python3 2>/dev/null || echo 缺失) | tailscale=$(command -v tailscale 2>/dev/null || echo 缺失) | curl=$(command -v curl 2>/dev/null || echo 缺失)"
  if termux_api_ready; then
    ok "通知栏推送：Termux:API（常驻通知 + 快捷操作按钮 + 原生弹窗）"
  elif detect_root; then
    ok "通知栏推送：Root 原生系统通知（断线/重连/恢复即时提醒；安装同源 Termux:API App 后可升级带按钮常驻通知）"
  else
    say "${C_DIM}通知栏推送：未启用（安装 Termux:API App 或授权 Root 后自动生效）${C_RESET}"
  fi

  if detect_root; then
    local wl
    wl="$(timeout 5 "$SU_BIN" -c 'dumpsys deviceidle whitelist 2>/dev/null | grep -E "com\.termux(,|$)"' 2>/dev/null || true)"
    if [ -n "$wl" ]; then
      ok "Doze 白名单：已生效 ($wl)"
    else
      warn "Doze 白名单：未检测到 com.termux（执行 mcp start 将自动写入）"
    fi
  fi

  say ""
  cmd_status || true

  if [ "$TUNNEL_MODE" = "tailscale" ]; then
    say ""
    if tailscale_local_health; then
      ok "Tailscale 本地健康态：state=$TS_H_STATE | online=$TS_H_ONLINE | funnel=$TS_H_FUNNEL | relay=${TS_H_RELAY:-?}"
    else
      warn "Tailscale 本地健康态异常：daemon=$TS_H_DAEMON | state=$TS_H_STATE | online=$TS_H_ONLINE | funnel=$TS_H_FUNNEL | relay=${TS_H_RELAY:-?}"
    fi
    say "守护防抖参数：本地 ${WATCHDOG_INTERVAL}s | 公网每 ${WATCHDOG_PUB_EVERY} 轮 | 宽限 ${WATCHDOG_GRACE_SEC}s | 冷却 ${WATCHDOG_REBUILD_COOLDOWN}s | 连续失败上限 ${WATCHDOG_PUB_FAIL_LIMIT} 次"
  fi

  if [ -f "$TS_LOG" ]; then
    say ""
    local err_cnt
    err_cnt="$(tail -n 300 "$TS_LOG" 2>/dev/null | grep -Ec 'permission denied|netlinkrib|invalid argument' || true)"
    if [ "${err_cnt:-0}" -gt 0 ]; then
      warn "tailscaled.log 最近 300 行检测到 $err_cnt 条路由/权限报错（若持续刷屏可切换 Root 启动 userspace tailscaled）"
      tail -n 300 "$TS_LOG" 2>/dev/null | grep -E 'permission denied|netlinkrib|invalid argument' | tail -n 5 || true
    else
      ok "tailscaled.log 最近 300 行无路由/netlink 权限报错"
    fi
  fi

  if [ -f "$WD_LOG" ]; then
    say ""
    say "${C_BOLD}== Watchdog 最近 8 条记录 ==${C_RESET}"
    tail -n 8 "$WD_LOG" 2>/dev/null || true
  fi
  return 0
}

case "${1:-}" in
  start)        cmd_start ;;
  stop)         cmd_stop ;;
  status)       cmd_status ;;
  restart)      cmd_stop >/dev/null; sleep 1; cmd_start ;;
  url)          cmd_url ;;
  logs)         cmd_logs ;;
  switch)       shift; cmd_switch "${1:-}" ;;
  switch-gui)   cmd_switch_gui ;;
  bookmark)     shift; cmd_bookmark "$@" ;;
  menu)         cmd_menu ;;
  test)         shift; cmd_test "${1:-}" ;;
  doctor)       cmd_doctor ;;
  probe)        cmd_probe ;;
  watch)        shift; cmd_watch "${1:-3}" ;;
  watchdog-run) cmd_watchdog_run ;;
  watchdog)
    if pid_alive "$(read_pid "$WD_PID_FILE")"; then
      ok "Watchdog 运行中 (PID $(read_pid "$WD_PID_FILE")) [$(cat "$WD_STATUS_FILE" 2>/dev/null || echo 'running')]"
      tail -n 15 "$WD_LOG" 2>/dev/null || true
    else
      say "Watchdog 未运行"
      exit 1
    fi
    ;;
  *)
    say "用法: mcp {start|stop|status|restart|url|logs|switch [序号|别名|目录]|bookmark|menu|test|watchdog|doctor}"
    exit 2
    ;;
esac
