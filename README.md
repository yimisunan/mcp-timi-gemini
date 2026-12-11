# mcp-timi-gemini (`gemini-local-files`)

面向 **Android Termux** 的零依赖本地文件与命令执行 **MCP (Model Context Protocol)** 服务（`v2.2.0`，Streamable HTTP，兼容协议 `2025-06-18`）。  
通过 **Tailscale Funnel**（`userspace-networking`）暴露固定 HTTPS 入口，配合 Watchdog 守护、Root 防杀与极速工作区热切换，让 Gemini App 可直接安全地读取、编辑本地项目并执行开发命令。

---

## 核心特性

- **零第三方依赖**：`server.py` 仅使用 Python 3 标准库，无需 `fastmcp` / `uvicorn` / `starlette`，轻量易迁移。
- **15 个内置工具**：覆盖文件读写、批量补丁、软删除、代码结构大纲、`ripgrep` 极速搜索、工作区状态感知及异步 Shell 任务执行。
- **沙箱与安全边界**：
  - 所有文件操作经 `os.path.realpath` 校验锁死在 `WORKSPACE_DIR` 内（含符号链接逃逸拦截）。
  - 硬拒绝读写与搜索 `.git/`、`.env`（仅放行 `.env.example` / `.env.sample` / `.env.template`）、`*.key`、`*.pem`、`*secret*`。
  - 仅监听 `127.0.0.1:8765`，公网路径使用 24 位随机前缀 `MCP_PATH`。
  - `delete_file` 采用软删除（移入工作区 `.mcp-trash/<时间戳>/`），可随时恢复。
- **Termux 原生常驻套件（`termux-kit/`）**：
  - **Tailscale Funnel 固定域名**：`userspace-networking` 模式，不冲突手机代理/VPN，重启域名不变（支持 Cloudflare Quick Tunnel 备用）。
  - **Watchdog + 防杀保活**：每 25 秒校验公网 `HTTP 200` 并在异常时自动重连；Root 环境下自动配置 Doze 白名单、`termux-wake-lock` 与 `oom_score_adj=-800`。
  - **1–2 秒极速热切工作区**：`mcp switch` 仅热重载 `server.py`，不中断 Tailscale 隧道，支持书签别名与编号切换。
  - **桌面与通知栏增强**：生成 2 个 Termux:Widget 快捷脚本（`MCP-控制台.sh` / `MCP-切工作区.sh`），安装同源版 Termux:API 后自动启用通知栏实时状态与原生弹窗切目录。

---

## 目录结构

```text
.
├── README.md                  # 项目说明
├── AGENTS.md                  # 面向 AI 协作的开发与部署规范
├── server.py                  # MCP 服务端本体（零依赖 Python 标准库）
├── verify.py                  # 文件层自动化自检（60 项）
├── verify_exec.py             # 执行层自动化自检（22 项）
├── 一键同步.py                # 本机一键从 GitHub 增量同步源码（支持回滚与可选原子部署）
├── 改动计划.md                # 版本演进与阶段验收记录
└── termux-kit/
    ├── install_in_termux.sh   # Termux 一键安装与环境初始化脚本
    ├── mcp.sh                 # 启停 / 守护 / 热切 / 书签 / 菜单 / 体检主脚本
    └── tunnelctl.py           # Tailscale Funnel 隧道路由管理
```

---

## 内置 MCP 工具一览（15 个）

### 文件与工作区工具（10 个）

| 工具名 | 说明 |
|---|---|
| `list_dir` | 列出目录内容，支持 `json` 与省 token 的 `tree` 紧凑树视图，自动过滤缓存与敏感项 |
| `read_file` | 按起止行号分段读取 UTF-8 文本文件（兼容空文件） |
| `read_multiple_files` | 单次请求批量读取最多 20 个文件（上限 512 KB），减少隧道往返 |
| `write_file` | 原子写入或追加 UTF-8 文件，自动创建父目录 |
| `patch_file` | 精准替换片段，支持单条或批量原子 `edits`、CRLF/LF 容错与 unified diff 回显 |
| `search_text` | 优先调用 `ripgrep (rg)` 加速检索（默认尊重 `.gitignore`），不可用时自动回退纯 Python |
| `move_file` | 工作区内安全移动/重命名文件或目录（也可用于从 `.mcp-trash` 恢复） |
| `delete_file` | 软删除至工作区 `.mcp-trash/<时间戳>/`，禁止删除根目录 |
| `file_outline` | 零依赖提取 `.py`（AST）、`.js/.ts`、`.md`、`.sh` 的结构大纲与行号范围 |
| `workspace_info` | 只读返回当前工作区、服务版本、Git 分支/脏文件状态、本地工具链及工作区书签 |

### 异步命令执行工具（5 个）

> 命令执行采用异步任务模型：提交后立即返回 `job_id`，通过 `job_output` 轮询结果，规避隧道约 100 秒 HTTP 响应超时。

| 工具名 | 说明 |
|---|---|
| `run_shell` | 在工作区内后台异步执行 Shell 命令，支持自定义 `cwd` 与超时 |
| `job_output` | 按 `job_id` 拉取任务状态与尾部输出（支持服务端长轮询 `wait_seconds`） |
| `job_list` | 列出最近任务摘要与末尾预览 |
| `job_kill` | 强制终止运行中的任务及其子进程 |
| `job_clean` | 清理已结束的任务记录，释放内存 |

---

## 快速安装（Android Termux）

### 1. 准备存储权限与源码

在 Termux 中授权访问共享存储，并拉取本仓库（例如放到 `/sdcard/gemini-mcp-dev`）：

```bash
termux-setup-storage
git clone https://github.com/yimisunan/mcp-timi-gemini.git /sdcard/gemini-mcp-dev
```

### 2. 运行一键安装脚本

```bash
bash /sdcard/gemini-mcp-dev/termux-kit/install_in_termux.sh
```

脚本会自动完成：
1. 检查并安装基础依赖（`python`、`tailscale`、`curl`、`gawk`）；
2. 将运行文件部署至 `~/gemini-mcp/`（独立于工作区，防止配置泄露）；
3. 首次安装时自动生成 `~/gemini-mcp/.env`（含 24 位随机 `MCP_PATH`）与初始书签文件 `~/gemini-mcp/workspaces.conf`；
4. 安装全局快捷命令 `mcp`（`$PREFIX/bin/mcp`）；
5. 在 `~/.shortcuts/` 生成 `MCP-控制台.sh` 与 `MCP-切工作区.sh`（配合 Termux:Widget 使用）。

> **推荐可选工具链**（用于加速搜索与日常 Python 开发）：
> ```bash
> pkg install -y ripgrep git
> pip install ruff pytest
> ```

### 3. 启动服务并接入 Gemini

```bash
mcp start     # 启动服务与隧道（首次使用 Tailscale 会输出登录链接，需在控制台开启 Funnel）
mcp doctor    # 检查进程、防杀状态与公网连通性
mcp test      # 运行本地闭环自检（60 项文件 + 22 项执行）
mcp url       # 获取完整的公网 MCP 连接地址
```

将 `mcp url` 输出的地址填入 Gemini 客户端的自定义 MCP 配置即可连接。

---

## 常用命令速查

```bash
mcp menu                          # 打开交互式聚合控制台
mcp start | stop | restart        # 启停或重启服务
mcp status                        # 查看进程、工作区与隧道状态
mcp doctor                        # 全面体检（含公网 HTTP 200 与防杀状态）
mcp test                          # 运行全套自检（加 --public 可走公网测试）
mcp url                           # 打印当前公网 MCP 入口地址
mcp logs                          # 查看运行日志
mcp switch                        # 交互式极速热切换工作区（1–2 秒，不断隧道）
mcp switch <序号|别名|绝对路径>   # 直接切换目标工作区
mcp bookmark list                 # 查看工作区书签
mcp bookmark add <别名> <路径>    # 添加/更新工作区书签
mcp bookmark rm <别名|序号>       # 删除工作区书签
```

---

## 多端修改后在本机一键同步

在电脑或其他端修改并推送到 GitHub 后，可在安卓手机（Termux 或 Pydroid 3）源码目录直接运行：

```bash
python3 一键同步.py --dry-run        # 仅预览差异，不改动本地文件
python3 一键同步.py                  # 交互确认增量同步（同步后可选原子部署到 ~/gemini-mcp/）
python3 一键同步.py --yes --deploy   # 免确认同步并自动语法检查 + 原子部署运行文件
python3 一键同步.py --ssh            # 强制走 Termux 本机 SSH 浅克隆（私有仓库免 Token）
python3 一键同步.py --rollback       # 一键回滚到最近一次同步前的备份
```

> 所有覆盖/删除前均自动备份到 `.sync-backup/`（保留最近 5 份），并硬保护 `.mcp-trash/`、`AI撰写/`、`.env` 与 Tailscale 密钥。

---

## 安全与隐私须知

1. **妥善保管 `MCP_PATH` 与公网地址**：本服务通过随机路径隔离公网访问，**切勿将 `mcp url` 输出或 `~/gemini-mcp/.env` 提交到公开仓库或发给他人**。
2. **禁止暴露部署目录**：切勿将 `WORKSPACE_DIR` 指向 `~/gemini-mcp/`，否则会暴露 `.env` 与 Tailscale 节点密钥（脚本内置拦截）。
3. **运行态隔离**：`.env`、`ts/`（Tailscale 状态与密钥）、`workspaces.conf`、`run/`、`logs/` 仅保存在 Termux 私有目录 `~/gemini-mcp/` 中，不参与源码仓库同步。
4. **命令执行权限提醒**：`run_shell` 的默认工作目录位于工作区内，但子进程本身与 Termux 当前用户同权，请仅在可信的个人会话中使用。
