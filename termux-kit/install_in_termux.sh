#!/usr/bin/env bash
# 一键将 Gemini Local Files MCP 安装部署到 Termux（~/gemini-mcp）
# 用法：在 Termux 中执行
#   bash /sdcard/gemini-mcp-dev/termux-kit/install_in_termux.sh

set -euo pipefail

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEV_DIR="$(cd "$KIT_DIR/.." && pwd)"
TARGET_DIR="$HOME/gemini-mcp"

C_RESET=$'\033[0m'; C_BOLD=$'\033[1m'; C_RED=$'\033[31m'
C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_CYAN=$'\033[36m'

ok()   { printf '%s[ OK ]%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '%s[WARN]%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
die()  { printf '%s[FAIL]%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; exit 1; }

[ -n "${PREFIX:-}" ] || die "请在 Termux 终端中运行本脚本（未检测到 \$PREFIX）"
[ -r "$DEV_DIR/server.py" ] || die "无法读取 $DEV_DIR/server.py，请先在 Termux 执行 termux-setup-storage 授权存储"

# 1. 安装缺失依赖
MISSING=()
command -v python3 >/dev/null 2>&1 || MISSING+=(python)
command -v tailscaled >/dev/null 2>&1 || MISSING+=(tailscale)
command -v curl >/dev/null 2>&1 || MISSING+=(curl)
command -v awk >/dev/null 2>&1 || MISSING+=(gawk)
if [ "${#MISSING[@]}" -gt 0 ]; then
  printf '%s正在安装依赖: %s%s\n' "$C_CYAN" "${MISSING[*]}" "$C_RESET"
  pkg update -y
  pkg install -y "${MISSING[@]}"
fi
ok "基础依赖已就绪 (python3 / tailscale / curl)"

# 2. 部署程序文件到 ~/gemini-mcp
mkdir -p "$TARGET_DIR/run" "$TARGET_DIR/logs" "$TARGET_DIR/ts"
chmod 700 "$TARGET_DIR"

cp -f "$DEV_DIR/server.py" "$TARGET_DIR/server.py"
cp -f "$DEV_DIR/verify.py" "$TARGET_DIR/verify.py"
cp -f "$DEV_DIR/verify_exec.py" "$TARGET_DIR/verify_exec.py"
cp -f "$KIT_DIR/mcp.sh" "$TARGET_DIR/mcp.sh"
cp -f "$KIT_DIR/tunnelctl.py" "$TARGET_DIR/tunnelctl.py"
chmod 755 "$TARGET_DIR/mcp.sh" "$TARGET_DIR/tunnelctl.py" "$TARGET_DIR/server.py"
ok "已安装 Termux 版 server.py / mcp.sh / tunnelctl.py / verify*.py"

# 3. 初始化 .env（若已存在则完整保留现有配置与随机路径）
if [ -f "$TARGET_DIR/.env" ]; then
  ok "检测到 $TARGET_DIR/.env 已存在，保留现有配置与 Tailscale 状态"
else
  RAND_TOKEN="$(python3 -c 'import secrets,string; print("".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(24)))')"
  cat > "$TARGET_DIR/.env" <<EOF
WORKSPACE_DIR=$DEV_DIR
MCP_PATH=/s-${RAND_TOKEN}/mcp
HOST=127.0.0.1
PORT=8765
TUNNEL_MODE=tailscale
EOF
  chmod 600 "$TARGET_DIR/.env" 2>/dev/null || true
  ok "已生成初始配置 $TARGET_DIR/.env（含 24 位随机 MCP_PATH）"
fi

# 4. 初始化默认工作区书签（若尚未创建）
if [ ! -f "$TARGET_DIR/workspaces.conf" ]; then
  cat > "$TARGET_DIR/workspaces.conf" <<EOF
# Gemini MCP 常用工作区书签（格式：别名|绝对路径）
# 示例项目|/storage/emulated/0/my-project
MCP开发|$DEV_DIR
EOF
  chmod 600 "$TARGET_DIR/workspaces.conf" 2>/dev/null || true
  ok "已初始化默认工作区书签 ($TARGET_DIR/workspaces.conf)"
fi

# 5. 安装全局快捷命令 `mcp`
cat > "$PREFIX/bin/mcp" <<'SH'
#!/data/data/com.termux/files/usr/bin/bash
exec bash "$HOME/gemini-mcp/mcp.sh" "$@"
SH
chmod 755 "$PREFIX/bin/mcp"
ok "已安装全局命令: mcp（任意目录直接运行 mcp menu / switch / start / doctor / stop）"

# 6. 生成精简版 Termux:Widget 桌面快捷脚本（仅保留 2 个清爽图标）
mkdir -p "$HOME/.shortcuts"
rm -f \
  "$HOME/.shortcuts/MCP-启动.sh" \
  "$HOME/.shortcuts/MCP-状态.sh" \
  "$HOME/.shortcuts/MCP-重启.sh" \
  "$HOME/.shortcuts/MCP-停止.sh" \
  "$HOME/.shortcuts/MCP-诊断.sh" \
  "$HOME/.shortcuts/MCP-切MCP开发.sh"

cat > "$HOME/.shortcuts/MCP-控制台.sh" <<'SH'
#!/data/data/com.termux/files/usr/bin/bash
exec mcp menu
SH
cat > "$HOME/.shortcuts/MCP-切工作区.sh" <<'SH'
#!/data/data/com.termux/files/usr/bin/bash
mcp switch-gui
echo ""
read -r -t 2 -p "2 秒后自动关闭（按回车立即退出）..." _ || true
SH
chmod 755 \
  "$HOME/.shortcuts/MCP-控制台.sh" \
  "$HOME/.shortcuts/MCP-切工作区.sh"
ok "已精简 ~/.shortcuts/ 快捷脚本（仅留：MCP-控制台.sh / MCP-切工作区.sh）"

# 7. 检测 Root 授权情况（给出 15 秒等待首次弹窗确认）
SU_BIN=""
for cand in "$(command -v su 2>/dev/null || true)" /system/bin/su /sbin/su /su/bin/su /debug_ramdisk/su; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then
    SU_BIN="$cand"
    break
  fi
done
if [ -n "$SU_BIN" ] && [ "$(timeout 15 "$SU_BIN" -c 'id -u' 2>/dev/null | tr -dc '0-9' || true)" = "0" ]; then
  ok "Termux 已具备 Root 权限（启动时将自动写入 Doze 白名单与 oom_score_adj=-800）"
else
  warn "Termux 当前尚未获得 Root 授权：建议去 Root 管理器给 Termux 放行，防杀效果最好"
fi

printf '\n%s================ 安装完成 ================%s\n' "$C_BOLD$C_GREEN" "$C_RESET"
printf '接下来执行即可启动并验证：\n'
printf '  1. 启动与体检：%s mcp start && mcp doctor && mcp test %s\n' "$C_BOLD$C_CYAN" "$C_RESET"
printf '  2. 查看连接地址：%s mcp url %s（首次使用 Tailscale 按提示完成节点登录并在控制台开启 Funnel）\n' "$C_BOLD$C_CYAN" "$C_RESET"
printf '  3. 添加常用项目书签：%s mcp bookmark add <别名> <目录路径> %s\n' "$C_BOLD$C_CYAN" "$C_RESET"
printf '可选增强：若想在通知栏实时看绿/红状态，装上同源版 Termux:API App 并运行 pkg install termux-api\n\n'
