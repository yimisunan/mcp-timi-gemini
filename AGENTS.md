# gemini-mcp-dev —— 给 Gemini App 的开发工作区

这个目录是专门给 Gemini（通过 MCP 连接）修改本地文件 MCP 服务的**源码开发工作区**。

## 目录内容

```text
gemini-mcp-dev/
├── README.md                  ← 项目对外说明
├── AGENTS.md                  ← 本文件
├── server.py                  ← MCP 服务本体（文件工具 + 命令执行，原生兼容 Termux）
├── verify.py                  ← 文件层自检，60 项
├── verify_exec.py             ← 执行层自检，22 项
├── 一键同步.py                ← 从 GitHub 一键增量同步源码与可选原子部署脚本
├── 改动计划.md                ← 历史版本演进与验收记录
└── termux-kit/                ← Termux + Root + Watchdog 常驻套件（当前运行环境）
    ├── mcp.sh                 ← 启停/守护/热切/菜单脚本（start|stop|status|restart|url|logs|switch|bookmark|menu|test|watchdog|doctor）
    ├── tunnelctl.py           ← Tailscale Funnel 路由管理（userspace-networking）
    └── install_in_termux.sh   ← Termux 一键安装与精简桌面快捷脚本（MCP-控制台.sh / MCP-切工作区.sh）
```

**这里的文件是源码副本。** 当前主服务运行在 Termux 的 `~/gemini-mcp/`（即 `/data/data/com.termux/files/home/gemini-mcp`，文件工具无法直接读写），全局命令入口为 `$PREFIX/bin/mcp`。改完源码要走下面的部署流程。

## 硬规则

1. **别改 `MCP_PATH`**。那是 24 位随机路径，改了对面的连接地址就失效，得重填 Gemini App。
2. **别把 `WORKSPACE_DIR` 指向 `~/gemini-mcp`**。那是部署目录，暴露出去等于把服务、`.env` 和 Tailscale 密钥一起递出去。
3. **改 `server.py` 的 `resolve_path` 前想清楚**。它是所有文件工具的安全边界，放宽等于放开整个工作区之外的读写。
4. **改完必须跑自检**。`verify.py`（60/60）与 `verify_exec.py`（22/22）全绿才算改完；报红就回滚 `.bak`。注意在 `run_shell` 里执行 `verify_exec.py` 时，由于自身占用了 1 个 `running` 任务，`job_list` / `job_clean` 两项断言需在 Termux 终端直接跑 `mcp test` 验证 22/22。
5. **文件工具读不到 `~/gemini-mcp`**，这是安全设计如此。部署与诊断用 `run_shell`。

## 改 server.py / termux-kit/* / verify*.py

语法检查（在当前工作区直接跑）：

```bash
bash -n termux-kit/mcp.sh
bash -n termux-kit/install_in_termux.sh
python3 -m py_compile server.py verify.py verify_exec.py termux-kit/tunnelctl.py
```

部署 `server.py`（`run_shell`，需要重启，会断开当前连接）：

```bash
cp "$HOME/gemini-mcp/server.py" "$HOME/gemini-mcp/server.py.bak"
cp /storage/emulated/0/gemini-mcp-dev/server.py "$HOME/gemini-mcp/server.py"
mcp restart
```

部署 `termux-kit/mcp.sh` 或 `tunnelctl.py`（**原子替换**，避免覆盖正在运行的 Watchdog 脚本句柄）：

```bash
cp "$HOME/gemini-mcp/mcp.sh" "$HOME/gemini-mcp/mcp.sh.bak"
cp /storage/emulated/0/gemini-mcp-dev/termux-kit/mcp.sh "$HOME/gemini-mcp/mcp.sh.new"
chmod 755 "$HOME/gemini-mcp/mcp.sh.new"
mv -f "$HOME/gemini-mcp/mcp.sh.new" "$HOME/gemini-mcp/mcp.sh"
```

自检（推荐在 Termux 终端执行，默认本地闭环 60+22 项 + 公网 200 校验，传 `--public` 可全量走公网）：

```bash
mcp doctor
mcp test
```

**`mcp restart` 会断开当前这条 MCP 连接**，之后重连即可。

## GitHub 双向同步

- **本机推远端（Termux 中转补丁）**：在 Termux 中使用 `~/gemini-mcp/push_mcp.py`（`--check` / `--dry-run` / `--push -m "..."`），在临时目录按白名单稀疏推送指定文件，不污染源码目录 `.git`。
- **其他端改完拉回本机**：在本机源码目录运行 `python3 一键同步.py`（支持 `--dry-run`、`--deploy`、`--ssh`、`--rollback`）。

回滚（Termux 内回滚 `server.py`）：

```bash
cp "$HOME/gemini-mcp/server.py.bak" "$HOME/gemini-mcp/server.py" && mcp restart
```

## 当前状态

- 运行环境：Termux + Root 常驻（`~/gemini-mcp`，`termux-wake-lock` + Doze 白名单 + `oom_score_adj=-800`）
- 守护与通知：Watchdog 每 25s 严格校验 `HTTP 200`（异常自动重连）+ Termux:API 通知栏（装 APK 后自动启用）+ 桌面精简 2 图标（`MCP-控制台.sh` / `MCP-切工作区.sh`）
- 快捷切换：`mcp switch` 仅热重载 `server.py`（不动 `tailscaled` 隧道，1-2 秒生效），书签存于 `~/gemini-mcp/workspaces.conf`
- 服务入口：`https://<your-node>.<your-tailnet>.ts.net/s-<24位随机路径>/mcp`（真实地址仅保存在本地 `~/gemini-mcp/.env` 与 `~/gemini-mcp/run/public_url.txt`，通过 `mcp url` 查看）
- 工具：15 个 MCP 工具（10 文件/工作区 + 5 执行，已带 `annotations`：v2.1 新增 `read_multiple_files` / `move_file` / `delete_file`、增强 `patch_file` 批量与 diff、`list_dir` 紧凑树；v2.2 新增 `file_outline` / `workspace_info`，`search_text` 接入 `ripgrep` 与 `.gitignore`）
- 自检：文件层 60/60、执行层 22/22
- 隧道：Tailscale Funnel（`userspace-networking`），固定域名，重启不变
