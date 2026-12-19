#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gemini-local-files —— 零依赖 MCP Streamable HTTP 服务（无状态模式）。

仅使用 Python 标准库，不依赖 fastmcp / starlette / uvicorn 等第三方包。

协议端点（全部挂在 .env 中的 MCP_PATH 下，例如 /s-xxxxxxxx/mcp）：
  POST  -> initialize / notifications/initialized / ping / tools/list / tools/call
  GET   -> 405 Method Not Allowed（无状态模式不建立独立 SSE 流）
  其他  -> 404

安全模型：
  1. 所有入参路径经 os.path.realpath 归一后必须落在 WORKSPACE_DIR 内（含符号链接逃逸检查）。
  2. 只监听 127.0.0.1:8765，公网入口由 Tailscale Funnel / cloudflared 隧道提供，路径前缀为一次性随机串。
  3. 硬拒绝 .env / *.key / *.pem / *secret* / .git 内部路径的读写与搜索。

工具：
  list_dir / read_file / read_multiple_files / write_file / patch_file / search_text / move_file / delete_file  文件管理
  file_outline / workspace_info                                                                                 代码大纲与工作区感知
  run_shell / job_output / job_list / job_kill / job_clean                                                      命令执行（异步任务）

命令执行采用异步任务模型：提交后立即返回 job_id，由调用方轮询 job_output。
这样才能绕过 Cloudflare / Tailscale 约 100 秒的响应超时，跑几分钟的测试也不会断。
"""

from __future__ import annotations

import ast
import codecs
import difflib
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

SERVER_NAME = "gemini-local-files"
SERVER_VERSION = "2.2.0"
LATEST_PROTOCOL = "2025-06-18"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")

MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_READ_BYTES = 8 * 1024 * 1024
MAX_WRITE_BYTES = 8 * 1024 * 1024
MAX_READ_LINES = 5000
MAX_LIST_ENTRIES = 2000
MAX_SEARCH_RESULTS = 500
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_MULTI_READ_FILES = 20
MAX_MULTI_READ_TOTAL_BYTES = 512 * 1024
MAX_TREE_DEPTH = 10
MAX_PATCH_EDITS = 50
MAX_PATCH_DIFF_CHARS = 4000
MAX_OUTLINE_SYMBOLS = 500
RG_SEARCH_TIMEOUT = 30
INFO_CMD_TIMEOUT = 3
TRASH_DIR_NAME = ".mcp-trash"

# 命令执行限制
MAX_JOB_OUTPUT = 256 * 1024
MAX_JOB_TAIL_LINES = 400
MAX_CONCURRENT_JOBS = 8
JOB_RETENTION_SECONDS = 1800
DEFAULT_JOB_TIMEOUT = 300
MAX_JOB_TIMEOUT = 1800

# SSE 通知通道：客户端 initialize 之后通常会开一条流接收服务端通知。
# 无状态模式没有推送内容，但保持连接并心跳，避免客户端把 405 当成连接失败。
SSE_HOLD_SECONDS = 900
SSE_HEARTBEAT_SECONDS = 15
MAX_ACTIVE_SSE = 16

SHUTDOWN_EVENT = threading.Event()
SSE_LOCK = threading.Lock()
ACTIVE_SSE = 0

# 列表/遍历时自动过滤的噪音项
HIDDEN_DIRS = {".git", "__pycache__", "node_modules", ".ruff_cache", ".pytest_cache", TRASH_DIR_NAME}
HIDDEN_FILES = {".nomedia"}

# 安全硬规则：任何路径分量命中即拒绝
DENY_DIR_NAMES = {".git"}
DENY_NAME_PATTERNS = ("*.key", "*.pem", "*secret*")
DENY_EXACT_NAMES = (".env",)
# 仅放行明确的非密钥示例模板文件
ALLOW_EXACT_NAMES = {".env.example", ".env.sample", ".env.template"}

CONFIG = {
    "workspace": None,   # realpath 后的工作区根
    "mcp_path": None,    # 例如 /s-xxxxxxxxxxxxxxxxxxxxxxxx/mcp
    "host": "127.0.0.1",
    "port": 8765,
}

# job_id -> Job
JOBS: dict[str, "Job"] = {}
JOBS_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def log(message: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sys.stderr.write("[%s] %s\n" % (stamp, message))
    sys.stderr.flush()


class ToolError(Exception):
    """可预期的工具层错误，转为 MCP isError 结果。"""


def read_env_file(path: str) -> dict:
    values = {}
    if not os.path.exists(path):
        raise SystemExit("配置文件不存在: %s" % path)
    with open(path, "r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            values[key.strip()] = value
    return values


def normalize_mcp_path(value: str) -> str:
    path = (value or "").strip()
    if not path:
        raise SystemExit("MCP_PATH 不能为空")
    if not path.startswith("/"):
        path = "/" + path
    path = path.rstrip("/")
    if not re.match(r"^(/[A-Za-z0-9._~-]+)+$", path):
        raise SystemExit("MCP_PATH 非法，只允许路径安全字符: %r" % value)
    return path


def is_denied_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in ALLOW_EXACT_NAMES:
        return False
    for exact in DENY_EXACT_NAMES:
        if lowered == exact or lowered.startswith(exact + "."):
            return True
    for pattern in DENY_NAME_PATTERNS:
        if fnmatch.fnmatchcase(lowered, pattern):
            return True
    return False


def inside_root(root: str, candidate: str) -> bool:
    if candidate == root:
        return True
    return candidate.startswith(root + os.sep)


def relative_to_root(path: str) -> str:
    rel = os.path.relpath(path, CONFIG["workspace"])
    return "." if rel in ("", ".") else rel.replace(os.sep, "/")


def format_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def resolve_path(raw_path, *, must_exist=False, want_dir=False, want_file=False) -> str:
    """把用户路径锁死在工作区内，返回 realpath 结果。"""
    workspace = CONFIG["workspace"]
    if raw_path is None:
        raw_path = "."
    if not isinstance(raw_path, str):
        raise ToolError("path 必须是字符串")
    value = raw_path.strip()
    if not value:
        value = "."
    if value.startswith("~"):
        raise ToolError("不支持 ~ 路径，请使用相对工作区的路径，例如 'notes/a.md'")

    if os.path.isabs(value):
        candidate = os.path.realpath(value)
    else:
        candidate = os.path.realpath(os.path.join(workspace, value))

    if not inside_root(workspace, candidate):
        raise ToolError("拒绝访问：路径越出工作区 -> %s" % value)

    rel = os.path.relpath(candidate, workspace)
    if rel not in ("", "."):
        for part in rel.split(os.sep):
            if part in ("", "."):
                continue
            if part.lower() in DENY_DIR_NAMES:
                raise ToolError("拒绝访问：.git 内部路径不可读写")
            if is_denied_name(part):
                raise ToolError("拒绝访问：命中敏感文件规则 -> %s" % part)

    if must_exist and not os.path.exists(candidate):
        raise ToolError("路径不存在: %s" % relative_to_root(candidate))
    if want_dir and not os.path.isdir(candidate):
        raise ToolError("不是目录: %s" % relative_to_root(candidate))
    if want_file and not os.path.isfile(candidate):
        raise ToolError("不是普通文件: %s" % relative_to_root(candidate))
    return candidate


def is_hidden_entry(name: str, is_dir: bool) -> bool:
    if is_dir:
        return name in HIDDEN_DIRS or is_denied_name(name) or name.lower() in DENY_DIR_NAMES
    return name in HIDDEN_FILES or is_denied_name(name)


def atomic_write(target: str, data: bytes) -> None:
    tmp = "%s.tmp-%d-%d" % (target, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def count_lines(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


# --------------------------------------------------------------------------- #
# 文件工具实现
# --------------------------------------------------------------------------- #
def _build_dir_tree(target: str, max_depth: int, max_entries: int) -> tuple[str, int, int, bool]:
    """构建紧凑目录树文本，返回 (tree_text, dir_count, file_count, truncated)。"""
    root = CONFIG["workspace"]
    root_label = relative_to_root(target)
    lines = [root_label + ("/" if root_label != "." else "")]
    state = {"dirs": 0, "files": 0, "truncated": False}

    def walk(dir_path: str, prefix: str, depth: int) -> None:
        if state["truncated"] or depth > max_depth:
            return
        try:
            raw_names = os.listdir(dir_path)
        except OSError:
            return

        dirs = []
        files = []
        for name in raw_names:
            full = os.path.join(dir_path, name)
            is_dir = os.path.isdir(full)
            if is_hidden_entry(name, is_dir):
                continue
            if is_dir and not inside_root(root, os.path.realpath(full)):
                continue
            (dirs if is_dir else files).append((name, full, is_dir))

        dirs.sort(key=lambda item: item[0])
        files.sort(key=lambda item: item[0])
        children = dirs + files

        for idx, (name, full, is_dir) in enumerate(children):
            if state["dirs"] + state["files"] >= max_entries:
                state["truncated"] = True
                return
            is_last = idx == len(children) - 1
            branch = "└── " if is_last else "├── "
            suffix = "/" if is_dir else ""
            if is_dir:
                state["dirs"] += 1
            else:
                state["files"] += 1
            if is_dir and depth == max_depth:
                lines.append("%s%s%s..." % (prefix, branch, name + suffix))
                continue
            lines.append("%s%s%s" % (prefix, branch, name + suffix))
            if is_dir and not os.path.islink(full):
                next_prefix = prefix + ("    " if is_last else "│   ")
                walk(full, next_prefix, depth + 1)
                if state["truncated"]:
                    return

    walk(target, "", 1)
    if state["truncated"]:
        lines.append("... (已达 max_entries=%d 上限，结果已截断)" % max_entries)
    return "\n".join(lines), state["dirs"], state["files"], state["truncated"]


def tool_list_dir(args: dict) -> dict:
    target = resolve_path(args.get("path", "."), must_exist=True, want_dir=True)
    recursive = bool(args.get("recursive", False))
    fmt = (args.get("format") or "json").strip().lower()
    if fmt not in ("json", "tree"):
        raise ToolError("format 只能是 json 或 tree")
    try:
        max_entries = int(args.get("max_entries", 500))
    except (TypeError, ValueError):
        raise ToolError("max_entries 必须是整数")
    max_entries = max(1, min(max_entries, MAX_LIST_ENTRIES))

    max_depth_raw = args.get("max_depth", None)
    if max_depth_raw in (None, ""):
        max_depth = 4 if fmt == "tree" else None
    else:
        try:
            max_depth = int(max_depth_raw)
        except (TypeError, ValueError):
            raise ToolError("max_depth 必须是整数")
        max_depth = max(1, min(max_depth, MAX_TREE_DEPTH))

    if fmt == "tree":
        tree_text, dir_count, file_count, truncated = _build_dir_tree(target, max_depth or 4, max_entries)
        return {
            "path": relative_to_root(target),
            "abs_path": target,
            "workspace": CONFIG["workspace"],
            "format": "tree",
            "max_depth": max_depth or 4,
            "count": dir_count + file_count,
            "dir_count": dir_count,
            "file_count": file_count,
            "truncated": truncated,
            "tree": tree_text,
        }

    entries = []
    truncated = False

    def add(full_path: str, name: str, is_dir: bool) -> bool:
        try:
            info = os.stat(full_path)
        except OSError as exc:
            entries.append({
                "name": name,
                "path": relative_to_root(full_path),
                "type": "dir" if is_dir else "file",
                "error": str(exc),
            })
            return True
        entries.append({
            "name": name,
            "path": relative_to_root(full_path),
            "type": "dir" if is_dir else "file",
            "size": None if is_dir else info.st_size,
            "modified": format_time(info.st_mtime),
            "symlink": os.path.islink(full_path),
        })
        return True

    if recursive:
        base_depth = target.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            cur_depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
            dirnames[:] = sorted(d for d in dirnames if not is_hidden_entry(d, True))
            if not inside_root(CONFIG["workspace"], os.path.realpath(dirpath)):
                dirnames[:] = []
                continue
            if max_depth is not None and cur_depth >= max_depth:
                dirnames[:] = []
                continue
            for name in dirnames:
                if len(entries) >= max_entries:
                    truncated = True
                    break
                add(os.path.join(dirpath, name), name, True)
            if truncated:
                break
            for name in sorted(filenames):
                if is_hidden_entry(name, False):
                    continue
                if len(entries) >= max_entries:
                    truncated = True
                    break
                add(os.path.join(dirpath, name), name, False)
            if truncated:
                break
    else:
        try:
            names = sorted(os.listdir(target))
        except OSError as exc:
            raise ToolError("无法读取目录: %s" % exc)
        for name in names:
            full_path = os.path.join(target, name)
            is_dir = os.path.isdir(full_path)
            if is_hidden_entry(name, is_dir):
                continue
            if len(entries) >= max_entries:
                truncated = True
                break
            add(full_path, name, is_dir)

    dir_count = sum(1 for item in entries if item.get("type") == "dir")
    return {
        "path": relative_to_root(target),
        "abs_path": target,
        "workspace": CONFIG["workspace"],
        "format": "json",
        "recursive": recursive,
        "count": len(entries),
        "dir_count": dir_count,
        "file_count": len(entries) - dir_count,
        "truncated": truncated,
        "entries": entries,
    }


def tool_read_file(args: dict) -> dict:
    target = resolve_path(args.get("path"), must_exist=True, want_file=True)
    if not os.access(target, os.R_OK):
        raise ToolError("文件不可读: %s" % relative_to_root(target))

    with_line_numbers = bool(args.get("with_line_numbers", False))
    try:
        start_line = int(args.get("start_line", 1) or 1)
    except (TypeError, ValueError):
        raise ToolError("start_line 必须是整数")
    end_raw = args.get("end_line", None)
    try:
        end_line = int(end_raw) if end_raw not in (None, "", 0) else None
    except (TypeError, ValueError):
        raise ToolError("end_line 必须是整数")

    size = os.path.getsize(target)
    if size > MAX_READ_BYTES:
        raise ToolError("文件过大（%d 字节），超过单次读取上限 %d 字节，请分段读取" % (size, MAX_READ_BYTES))

    with open(target, "rb") as handle:
        raw = handle.read(MAX_READ_BYTES + 1)
    if b"\x00" in raw[:8192]:
        raise ToolError("疑似二进制文件，拒绝按文本读取: %s" % relative_to_root(target))

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if text.endswith("\n") and not lines:
        lines = [""]
    total_lines = len(lines)

    start_line = max(1, start_line)
    if total_lines == 0:
        if start_line > 1:
            raise ToolError("起始行 %d 超出文件总行数 0" % start_line)
        if end_line is not None and end_line < start_line:
            raise ToolError("end_line(%d) 不能小于 start_line(%d)" % (end_line, start_line))
        return {
            "path": relative_to_root(target),
            "size": size,
            "encoding": "utf-8",
            "total_lines": 0,
            "start_line": 1,
            "end_line": 0,
            "returned_lines": 0,
            "has_more": False,
            "next_start_line": None,
            "content": "",
        }
    if end_line is None:
        end_line = min(total_lines, start_line + MAX_READ_LINES - 1)
    end_line = min(end_line, total_lines)

    if start_line > total_lines:
        raise ToolError("起始行 %d 超出文件总行数 %d" % (start_line, total_lines))
    if end_line < start_line:
        raise ToolError("end_line(%d) 不能小于 start_line(%d)" % (end_line, start_line))

    selected = lines[start_line - 1:end_line]
    if with_line_numbers:
        content = "\n".join("%6d| %s" % (start_line + idx, line) for idx, line in enumerate(selected))
    else:
        content = "\n".join(selected)

    return {
        "path": relative_to_root(target),
        "size": size,
        "encoding": "utf-8",
        "total_lines": total_lines,
        "start_line": start_line,
        "end_line": end_line,
        "returned_lines": len(selected),
        "has_more": end_line < total_lines,
        "next_start_line": end_line + 1 if end_line < total_lines else None,
        "content": content,
    }


def tool_read_multiple_files(args: dict) -> dict:
    paths = args.get("paths", None)
    if not isinstance(paths, list) or not paths:
        raise ToolError("paths 必须是非空字符串数组")
    if len(paths) > MAX_MULTI_READ_FILES:
        raise ToolError("单次最多读取 %d 个文件（收到 %d 个）" % (MAX_MULTI_READ_FILES, len(paths)))

    with_line_numbers = bool(args.get("with_line_numbers", False))
    try:
        max_lines_per_file = int(args.get("max_lines_per_file", 500) or 500)
    except (TypeError, ValueError):
        raise ToolError("max_lines_per_file 必须是整数")
    max_lines_per_file = max(1, min(max_lines_per_file, MAX_READ_LINES))

    files = []
    ok_count = 0
    error_count = 0
    total_bytes = 0
    truncated = False

    for item in paths:
        raw_path = item if isinstance(item, str) else str(item)
        if total_bytes >= MAX_MULTI_READ_TOTAL_BYTES:
            truncated = True
            error_count += 1
            files.append({
                "path": raw_path,
                "ok": False,
                "error": "已达批量读取总字节上限（%d 字节），请分批或用 read_file 单独读取" % MAX_MULTI_READ_TOTAL_BYTES,
            })
            continue
        try:
            res = tool_read_file({
                "path": item,
                "start_line": 1,
                "end_line": max_lines_per_file,
                "with_line_numbers": with_line_numbers,
            })
        except ToolError as exc:
            error_count += 1
            files.append({"path": raw_path, "ok": False, "error": str(exc)})
            continue
        except OSError as exc:
            error_count += 1
            files.append({"path": raw_path, "ok": False, "error": str(exc)})
            continue

        content_bytes = len(res["content"].encode("utf-8"))
        if total_bytes + content_bytes > MAX_MULTI_READ_TOTAL_BYTES:
            truncated = True
            error_count += 1
            files.append({
                "path": res["path"],
                "ok": False,
                "size": res["size"],
                "total_lines": res["total_lines"],
                "error": "加入该文件将超出批量读取总字节上限（%d 字节），请改用 read_file 分段读取" % MAX_MULTI_READ_TOTAL_BYTES,
            })
            continue

        total_bytes += content_bytes
        ok_count += 1
        res["ok"] = True
        files.append(res)

    return {
        "count": len(paths),
        "ok_count": ok_count,
        "error_count": error_count,
        "total_bytes": total_bytes,
        "truncated": truncated,
        "files": files,
    }


def tool_write_file(args: dict) -> dict:
    target = resolve_path(args.get("path"))
    content = args.get("content", None)
    if not isinstance(content, str):
        raise ToolError("content 必须是字符串")
    mode = (args.get("mode") or "overwrite").strip().lower()
    if mode not in ("overwrite", "append"):
        raise ToolError("mode 只能是 overwrite 或 append")
    create_parents = args.get("create_parents", True)
    if create_parents is None:
        create_parents = True

    parent = os.path.dirname(target)
    created_dir = False
    if not os.path.isdir(parent):
        if not create_parents:
            raise ToolError("父目录不存在: %s" % relative_to_root(parent))
        os.makedirs(parent, exist_ok=True)
        created_dir = True

    data = content.encode("utf-8")
    payload = data
    if mode == "append" and os.path.exists(target):
        with open(target, "rb") as handle:
            payload = handle.read() + data
    if len(payload) > MAX_WRITE_BYTES:
        raise ToolError("写入内容超过上限 %d 字节" % MAX_WRITE_BYTES)

    existed = os.path.exists(target)
    atomic_write(target, payload)
    return {
        "path": relative_to_root(target),
        "abs_path": target,
        "mode": mode,
        "created": not existed,
        "created_parent": created_dir,
        "bytes_written": len(data),
        "size": len(payload),
        "lines": count_lines(payload.decode("utf-8", errors="replace")),
    }


def _find_closest_snippets(text: str, needle: str, max_hints: int = 2) -> str:
    """在未命中时找出文件中最相近的 1-2 段原文行号，辅助定位空白或拼写差异。"""
    lines = text.splitlines()
    needle_lines = needle.splitlines() or [needle]
    if not lines or len(lines) > 5000:
        return ""
    win = max(1, min(len(needle_lines), len(lines)))
    target_norm = "\n".join(line.strip() for line in needle_lines)
    if not target_norm:
        return ""

    scored = []
    for idx in range(0, len(lines) - win + 1):
        block = lines[idx: idx + win]
        cand_norm = "\n".join(line.strip() for line in block)
        if not cand_norm:
            continue
        ratio = difflib.SequenceMatcher(None, target_norm, cand_norm).ratio()
        if ratio >= 0.45:
            scored.append((ratio, idx, block))
    if not scored:
        return ""

    scored.sort(key=lambda item: item[0], reverse=True)
    picked = []
    for ratio, idx, block in scored:
        if any(abs(idx - prev_idx) < win for _, prev_idx, _ in picked):
            continue
        picked.append((ratio, idx, block))
        if len(picked) >= max_hints:
            break

    parts = []
    for ratio, idx, block in picked:
        snippet = "\n".join("  %6d| %s" % (idx + offset + 1, ln[:160]) for offset, ln in enumerate(block[:6]))
        if len(block) > 6:
            snippet += "\n  ... (省略 %d 行)" % (len(block) - 6)
        parts.append("相近片段（第 %d 行起，相似度 %.0f%%）：\n%s" % (idx + 1, ratio * 100, snippet))
    return "\n".join(parts)


def _normalize_newlines(value: str, style: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", style)


def _build_unified_diff(rel_path: str, before: str, after: str) -> str:
    diff_lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile="a/" + rel_path,
            tofile="b/" + rel_path,
            lineterm="",
            n=2,
        )
    )
    if not diff_lines:
        return ""
    diff_text = "\n".join(diff_lines)
    if len(diff_text) > MAX_PATCH_DIFF_CHARS:
        return diff_text[:MAX_PATCH_DIFF_CHARS] + "\n... (diff 已截断)"
    return diff_text


def tool_patch_file(args: dict) -> dict:
    target = resolve_path(args.get("path"), must_exist=True, want_file=True)
    edits_raw = args.get("edits", None)
    old_text_single = args.get("old_text", None)

    if edits_raw is not None:
        if old_text_single is not None:
            raise ToolError("不能同时传入 old_text 与 edits，请二选一")
        if not isinstance(edits_raw, list) or not edits_raw:
            raise ToolError("edits 必须是非空数组")
        if len(edits_raw) > MAX_PATCH_EDITS:
            raise ToolError("单次 edits 最多 %d 条（收到 %d 条）" % (MAX_PATCH_EDITS, len(edits_raw)))
        edit_specs = []
        for idx, item in enumerate(edits_raw, 1):
            if not isinstance(item, dict):
                raise ToolError("edits[%d] 必须是对象" % idx)
            old_t = item.get("old_text", None)
            new_t = item.get("new_text", "")
            if not isinstance(old_t, str) or old_t == "":
                raise ToolError("edits[%d].old_text 必须是非空字符串" % idx)
            if new_t is None:
                new_t = ""
            if not isinstance(new_t, str):
                raise ToolError("edits[%d].new_text 必须是字符串" % idx)
            edit_specs.append((old_t, new_t, bool(item.get("replace_all", False))))
    else:
        new_t = args.get("new_text", "")
        if not isinstance(old_text_single, str) or old_text_single == "":
            raise ToolError("old_text 必须是非空字符串（或改用 edits 数组）")
        if new_t is None:
            new_t = ""
        if not isinstance(new_t, str):
            raise ToolError("new_text 必须是字符串")
        edit_specs = [(old_text_single, new_t, bool(args.get("replace_all", False)))]

    with open(target, "rb") as handle:
        raw = handle.read(MAX_READ_BYTES + 1)
    if len(raw) > MAX_READ_BYTES:
        raise ToolError("文件过大，无法 patch")
    if b"\x00" in raw[:8192]:
        raise ToolError("疑似二进制文件，拒绝 patch")
    original_text = raw.decode("utf-8", errors="replace")
    file_newline = "\r\n" if "\r\n" in original_text else "\n"

    current_text = original_text
    total_occurrences = 0
    total_replaced = 0
    first_line = None
    newline_normalized = False
    is_batch = len(edit_specs) > 1

    for idx, (old_t, new_t, replace_all) in enumerate(edit_specs, 1):
        prefix = ("第 %d/%d 条补丁失败（整批已中止，原文件未修改）：" % (idx, len(edit_specs))) if is_batch else ""
        match_old = old_t
        match_new = new_t
        occurrences = current_text.count(match_old)
        if occurrences == 0:
            norm_old = _normalize_newlines(old_t, file_newline)
            if norm_old != old_t:
                norm_occ = current_text.count(norm_old)
                if norm_occ > 0:
                    match_old = norm_old
                    match_new = _normalize_newlines(new_t, file_newline)
                    occurrences = norm_occ
                    newline_normalized = True
        if occurrences == 0:
            hint = _find_closest_snippets(current_text, old_t)
            msg = "%s未找到待替换内容（old_text 未匹配）。请先 read_file 核对原文的空白与换行" % prefix
            if hint:
                msg = "%s\n%s" % (msg, hint)
            raise ToolError(msg)
        if occurrences > 1 and not replace_all:
            raise ToolError(
                "%sold_text 匹配到 %d 处，存在歧义。请提供更长的唯一片段，或显式设置 replace_all=true"
                % (prefix, occurrences)
            )

        index = current_text.find(match_old)
        hit_line = current_text[:index].count("\n") + 1
        if first_line is None:
            first_line = hit_line
        current_text = (
            current_text.replace(match_old, match_new)
            if replace_all else current_text.replace(match_old, match_new, 1)
        )
        total_occurrences += occurrences
        total_replaced += occurrences if replace_all else 1

    payload = current_text.encode("utf-8")
    if len(payload) > MAX_WRITE_BYTES:
        raise ToolError("替换后文件超过上限 %d 字节" % MAX_WRITE_BYTES)
    atomic_write(target, payload)

    rel_path = relative_to_root(target)
    after_lines = current_text.splitlines()
    first_line = first_line or 1
    preview_start = max(0, first_line - 3)
    preview_end = min(len(after_lines), first_line + 2)
    preview = "\n".join(
        "%6d| %s" % (preview_start + idx + 1, line)
        for idx, line in enumerate(after_lines[preview_start:preview_end])
    )
    diff_text = _build_unified_diff(rel_path, original_text, current_text)

    return {
        "path": rel_path,
        "edits_applied": len(edit_specs),
        "occurrences": total_occurrences,
        "replaced": total_replaced,
        "first_line": first_line,
        "newline_normalized": newline_normalized,
        "size_before": len(raw),
        "size_after": len(payload),
        "lines_after": len(after_lines),
        "preview": preview,
        "diff": diff_text,
    }


def tool_move_file(args: dict) -> dict:
    src_target = resolve_path(args.get("src"), must_exist=True)
    dst_target = resolve_path(args.get("dst"))
    overwrite = bool(args.get("overwrite", False))
    create_parents = args.get("create_parents", True)
    if create_parents is None:
        create_parents = True

    root = CONFIG["workspace"]
    if src_target == root:
        raise ToolError("禁止移动工作区根目录本身")
    if dst_target == root:
        raise ToolError("目标路径不能是工作区根目录本身")
    if src_target == dst_target:
        raise ToolError("源路径与目标路径相同: %s" % relative_to_root(src_target))
    if os.path.isdir(src_target) and inside_root(src_target, dst_target):
        raise ToolError("禁止将目录移动到其自身子目录下")

    overwritten = False
    if os.path.exists(dst_target):
        if not overwrite:
            raise ToolError("目标路径已存在（如需覆盖请显式设置 overwrite=true）: %s" % relative_to_root(dst_target))
        if os.path.isdir(dst_target):
            raise ToolError("安全限制：不支持直接覆盖已存在的目录 -> %s" % relative_to_root(dst_target))
        if os.path.isdir(src_target):
            raise ToolError("不能用目录覆盖已存在的文件 -> %s" % relative_to_root(dst_target))
        os.remove(dst_target)
        overwritten = True

    parent = os.path.dirname(dst_target)
    if not os.path.isdir(parent):
        if not create_parents:
            raise ToolError("目标父目录不存在: %s" % relative_to_root(parent))
        os.makedirs(parent, exist_ok=True)

    entry_type = "dir" if os.path.isdir(src_target) else "file"
    src_rel = relative_to_root(src_target)
    trash_root = os.path.realpath(os.path.join(root, TRASH_DIR_NAME))
    from_trash = inside_root(trash_root, src_target) and src_target != trash_root
    src_parent = os.path.dirname(src_target)

    shutil.move(src_target, dst_target)

    # 若从回收站恢复文件，顺手清理变空的回收站子目录（不删 .mcp-trash 根）
    if from_trash:
        cur = src_parent
        while inside_root(trash_root, cur) and cur != trash_root:
            try:
                os.rmdir(cur)
            except OSError:
                break
            cur = os.path.dirname(cur)

    return {
        "src": src_rel,
        "dst": relative_to_root(dst_target),
        "type": entry_type,
        "overwritten": overwritten,
    }


def tool_delete_file(args: dict) -> dict:
    target = resolve_path(args.get("path"), must_exist=True)
    root = CONFIG["workspace"]
    if target == root:
        raise ToolError("禁止删除工作区根目录本身")

    trash_root = os.path.realpath(os.path.join(root, TRASH_DIR_NAME))
    if inside_root(trash_root, target):
        raise ToolError("禁止对回收站（%s）目录或其内部项执行 delete_file" % TRASH_DIR_NAME)

    rel = relative_to_root(target)
    entry_type = "dir" if os.path.isdir(target) else "file"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    trash_target = os.path.join(root, TRASH_DIR_NAME, stamp, rel)
    if os.path.exists(trash_target):
        trash_target = os.path.join(root, TRASH_DIR_NAME, "%s-%s" % (stamp, uuid.uuid4().hex[:6]), rel)

    os.makedirs(os.path.dirname(trash_target), exist_ok=True)
    shutil.move(target, trash_target)
    trash_rel = relative_to_root(os.path.realpath(trash_target))
    return {
        "path": rel,
        "type": entry_type,
        "soft_deleted": True,
        "trash_path": trash_rel,
        "restore_hint": "如需恢复，可用 move_file 将 trash_path 移回原路径",
    }


def _is_safe_search_file(real: str, root: str) -> bool:
    """二次安全校验：确保搜索命中的文件路径仍在工作区内且未命中敏感/隐藏规则。"""
    if not inside_root(root, real):
        return False
    rel = os.path.relpath(real, root)
    if rel in ("", "."):
        return True
    parts = rel.split(os.sep)
    for idx, part in enumerate(parts):
        is_dir = idx < len(parts) - 1
        if part.lower() in DENY_DIR_NAMES or is_denied_name(part):
            return False
        if is_dir and part in HIDDEN_DIRS:
            return False
        if not is_dir and part in HIDDEN_FILES:
            return False
    return True


def _search_text_rg(
    query: str,
    target: str,
    root: str,
    globs: list[str],
    is_regex: bool,
    case_sensitive: bool,
    context_lines: int,
    max_results: int,
    respect_gitignore: bool,
) -> dict | None:
    """使用 ripgrep (rg --json) 加速搜索；不可用或正则不兼容时返回 None 回退 Python。"""
    rg_bin = shutil.which("rg")
    if not rg_bin:
        return None

    cmd = [
        rg_bin,
        "--json",
        "--no-messages",
        "--no-follow",
        "--max-filesize",
        str(MAX_SEARCH_FILE_BYTES),
    ]
    if respect_gitignore:
        cmd.append("--no-require-git")
    else:
        cmd.append("--no-ignore")

    if not is_regex:
        cmd.append("--fixed-strings")
    cmd.append("--case-sensitive" if case_sensitive else "--ignore-case")

    is_single_file = os.path.isfile(target)
    if not is_single_file and globs != ["*"]:
        for g in globs:
            cmd.extend(["-g", g])

    if not is_single_file:
        for hidden_dir in sorted(HIDDEN_DIRS):
            cmd.extend(["-g", "!%s/**" % hidden_dir, "-g", "!%s" % hidden_dir])
        for hidden_file in sorted(HIDDEN_FILES):
            cmd.extend(["-g", "!%s" % hidden_file])
        for pat in DENY_NAME_PATTERNS:
            cmd.extend(["-g", "!%s" % pat])
        cmd.extend(["-g", "!.env"])

    cmd.extend(["--", query, target])

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        return None

    matches = []
    scanned_files = set()
    skipped = 0
    truncated = False
    stats_searches = None
    timed_out = False

    def on_timeout():
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(RG_SEARCH_TIMEOUT, on_timeout)
    timer.daemon = True
    timer.start()

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            try:
                event = json.loads(raw_line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            ev_type = event.get("type")
            data = event.get("data") or {}
            if ev_type == "begin":
                path_text = (data.get("path") or {}).get("text")
                if path_text:
                    scanned_files.add(path_text)
            elif ev_type == "summary":
                stats = data.get("stats") or {}
                if isinstance(stats.get("searches"), int):
                    stats_searches = stats["searches"]
            elif ev_type == "match":
                path_text = (data.get("path") or {}).get("text")
                line_num = data.get("line_number")
                line_text = (data.get("lines") or {}).get("text")
                if not path_text or not isinstance(line_num, int) or line_text is None:
                    continue
                full = path_text if os.path.isabs(path_text) else os.path.join(root, path_text)
                real = os.path.realpath(full)
                if not _is_safe_search_file(real, root):
                    skipped += 1
                    continue
                if is_single_file and globs != ["*"]:
                    if not any(fnmatch.fnmatchcase(os.path.basename(real), g) for g in globs):
                        continue
                scanned_files.add(real)
                clean_line = line_text.rstrip("\r\n")
                matches.append({
                    "path": relative_to_root(real),
                    "line": line_num,
                    "text": clean_line[:400],
                    "_real": real,
                })
                if len(matches) >= max_results:
                    truncated = True
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    break
    finally:
        timer.cancel()
        if proc.stdout:
            try:
                proc.stdout.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except OSError:
                pass
        if proc.stderr:
            try:
                proc.stderr.close()
            except OSError:
                pass

    if timed_out:
        return None
    # rg exit_code: 0=命中, 1=无命中, 2=错误（如 Rust regex 不支持前瞻/反向引用 -> 无感回退 Python）
    if not truncated and proc.returncode not in (0, 1):
        return None

    if context_lines and matches:
        file_cache: dict[str, list[str]] = {}
        for rec in matches:
            real = rec["_real"]
            if real not in file_cache:
                try:
                    with open(real, "rb") as handle:
                        file_cache[real] = handle.read().decode("utf-8", errors="replace").splitlines()
                except OSError:
                    file_cache[real] = []
            lines = file_cache[real]
            line_idx = rec["line"] - 1
            if lines and 0 <= line_idx < len(lines):
                low = max(0, line_idx - context_lines)
                high = min(len(lines), line_idx + context_lines + 1)
                rec["context"] = [
                    {"line": low + idx + 1, "text": lines[low + idx][:400]}
                    for idx in range(high - low)
                ]

    for rec in matches:
        rec.pop("_real", None)

    return {
        "query": query,
        "path": relative_to_root(target),
        "glob": ",".join(globs),
        "engine": "rg",
        "respect_gitignore": respect_gitignore,
        "files_scanned": stats_searches if stats_searches is not None else len(scanned_files),
        "files_skipped": skipped,
        "match_count": len(matches),
        "truncated": truncated,
        "matches": matches,
    }


def _search_text_python(
    query: str,
    target: str,
    root: str,
    globs: list[str],
    pattern: re.Pattern,
    context_lines: int,
    max_results: int,
    respect_gitignore: bool,
) -> dict:
    matches = []
    scanned = 0
    skipped = 0
    truncated = False

    def iter_files(start: str):
        if os.path.isfile(start):
            yield start
            return
        for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames
                if not is_hidden_entry(d, True)
                and inside_root(root, os.path.realpath(os.path.join(dirpath, d)))
            )
            for name in sorted(filenames):
                if is_hidden_entry(name, False):
                    continue
                yield os.path.join(dirpath, name)

    for full_path in iter_files(target):
        if truncated:
            break
        real = os.path.realpath(full_path)
        if not _is_safe_search_file(real, root):
            skipped += 1
            continue
        if not any(fnmatch.fnmatchcase(os.path.basename(real), glob) for glob in globs):
            continue
        try:
            size = os.path.getsize(real)
        except OSError:
            skipped += 1
            continue
        if size > MAX_SEARCH_FILE_BYTES:
            skipped += 1
            continue

        scanned += 1
        try:
            with open(real, "rb") as handle:
                raw = handle.read()
        except OSError:
            skipped += 1
            continue
        if b"\x00" in raw[:8192]:
            skipped += 1
            continue
        lines = raw.decode("utf-8", errors="replace").splitlines()

        for line_index, line in enumerate(lines):
            if not pattern.search(line):
                continue
            record = {
                "path": relative_to_root(real),
                "line": line_index + 1,
                "text": line[:400],
            }
            if context_lines:
                low = max(0, line_index - context_lines)
                high = min(len(lines), line_index + context_lines + 1)
                record["context"] = [
                    {"line": low + idx + 1, "text": lines[low + idx][:400]}
                    for idx in range(high - low)
                ]
            matches.append(record)
            if len(matches) >= max_results:
                truncated = True
                break

    return {
        "query": query,
        "path": relative_to_root(target),
        "glob": ",".join(globs),
        "engine": "python",
        "respect_gitignore": respect_gitignore,
        "files_scanned": scanned,
        "files_skipped": skipped,
        "match_count": len(matches),
        "truncated": truncated,
        "matches": matches,
    }


def tool_search_text(args: dict) -> dict:
    query = args.get("query", None)
    if not isinstance(query, str) or query == "":
        raise ToolError("query 必须是非空字符串")
    target = resolve_path(args.get("path", "."), must_exist=True)
    is_regex = bool(args.get("is_regex", False))
    case_sensitive = bool(args.get("case_sensitive", False))
    respect_gitignore = args.get("respect_gitignore", True)
    if respect_gitignore is None:
        respect_gitignore = True
    respect_gitignore = bool(respect_gitignore)

    try:
        context_lines = max(0, min(int(args.get("context_lines", 0) or 0), 5))
    except (TypeError, ValueError):
        raise ToolError("context_lines 必须是整数")
    try:
        max_results = max(1, min(int(args.get("max_results", 100) or 100), MAX_SEARCH_RESULTS))
    except (TypeError, ValueError):
        raise ToolError("max_results 必须是整数")

    globs = [item.strip() for item in str(args.get("file_glob") or "*").split(",") if item.strip()]
    if not globs:
        globs = ["*"]

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if is_regex else re.escape(query), flags)
    except re.error as exc:
        raise ToolError("正则表达式无效: %s" % exc)

    root = CONFIG["workspace"]
    rg_result = _search_text_rg(
        query=query,
        target=target,
        root=root,
        globs=globs,
        is_regex=is_regex,
        case_sensitive=case_sensitive,
        context_lines=context_lines,
        max_results=max_results,
        respect_gitignore=respect_gitignore,
    )
    if rg_result is not None:
        return rg_result

    return _search_text_python(
        query=query,
        target=target,
        root=root,
        globs=globs,
        pattern=pattern,
        context_lines=context_lines,
        max_results=max_results,
        respect_gitignore=respect_gitignore,
    )


# --------------------------------------------------------------------------- #
# 代码大纲与工作区感知（v2.2.0）
# --------------------------------------------------------------------------- #
def _format_py_args(args_node: ast.arguments) -> str:
    parts = []
    for arg in getattr(args_node, "posonlyargs", []):
        parts.append(arg.arg)
    if getattr(args_node, "posonlyargs", []):
        parts.append("/")
    for arg in args_node.args:
        parts.append(arg.arg)
    if args_node.vararg:
        parts.append("*" + args_node.vararg.arg)
    elif args_node.kwonlyargs:
        parts.append("*")
    for arg in args_node.kwonlyargs:
        parts.append(arg.arg)
    if args_node.kwarg:
        parts.append("**" + args_node.kwarg.arg)
    sig = ", ".join(parts)
    if len(sig) > 80:
        sig = sig[:77] + "..."
    return "(%s)" % sig


def _outline_python(text: str, max_symbols: int) -> tuple[list[dict], bool, str | None]:
    symbols = []
    truncated = False
    warning = None

    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        warning = "Python 语法解析失败（第 %s 行：%s），已回退正则大纲" % (exc.lineno, exc.msg)
        py_re = re.compile(r"^(\s*)(async\s+def|def|class)\s+([A-Za-z_]\w*)\s*(\([^)]*\))?")
        for idx, line in enumerate(text.splitlines(), 1):
            m = py_re.match(line)
            if not m:
                continue
            if len(symbols) >= max_symbols:
                truncated = True
                break
            indent, kw, name, sig = m.groups()
            kind = "class" if kw == "class" else ("async_function" if kw.startswith("async") else "function")
            symbols.append({
                "kind": kind,
                "name": name,
                "signature": sig or "",
                "start_line": idx,
                "end_line": idx,
                "depth": len(indent) // 4,
            })
        return symbols, truncated, warning

    def visit_body(body: list, depth: int, parent: str | None) -> None:
        nonlocal truncated
        for node in body:
            if truncated:
                return
            if isinstance(node, ast.ClassDef):
                if len(symbols) >= max_symbols:
                    truncated = True
                    return
                bases = []
                for b in node.bases:
                    try:
                        bases.append(ast.unparse(b))
                    except Exception:  # noqa: BLE001
                        pass
                sig = "(%s)" % ", ".join(bases) if bases else ""
                if len(sig) > 80:
                    sig = sig[:77] + "..."
                item = {
                    "kind": "class",
                    "name": node.name,
                    "signature": sig,
                    "start_line": node.lineno,
                    "end_line": getattr(node, "end_lineno", node.lineno) or node.lineno,
                    "depth": depth,
                }
                if parent:
                    item["parent"] = parent
                symbols.append(item)
                visit_body(node.body, depth + 1, node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if len(symbols) >= max_symbols:
                    truncated = True
                    return
                is_async = isinstance(node, ast.AsyncFunctionDef)
                if parent and depth > 0:
                    kind = "async_method" if is_async else "method"
                else:
                    kind = "async_function" if is_async else "function"
                item = {
                    "kind": kind,
                    "name": node.name,
                    "signature": _format_py_args(node.args),
                    "start_line": node.lineno,
                    "end_line": getattr(node, "end_lineno", node.lineno) or node.lineno,
                    "depth": depth,
                }
                if parent:
                    item["parent"] = parent
                symbols.append(item)

    visit_body(tree.body, 0, None)
    return symbols, truncated, warning


def _outline_js_ts(text: str, max_symbols: int) -> tuple[list[dict], bool]:
    symbols = []
    truncated = False
    in_block_comment = False

    re_class = re.compile(r"^(\s*)(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")
    re_func = re.compile(
        r"^(\s*)(?:export\s+(?:default\s+)?)?(async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*(\([^)]*\))"
    )
    re_arrow = re.compile(
        r"^(\s*)(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(async\s+)?(?:function\s*)?(\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?:=>|\{)"
    )
    re_exports = re.compile(
        r"^(\s*)(?:exports|module\.exports)\.([A-Za-z_$][\w$]*)\s*=\s*(async\s+)?(?:function\s*)?(\([^)]*\))?"
    )
    re_ts_type = re.compile(r"^(\s*)(?:export\s+)?(interface|type|enum)\s+([A-Za-z_$][\w$]*)")

    for idx, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_block_comment = True
            continue
        if not stripped or stripped.startswith("//") or stripped.startswith("*"):
            continue

        matched = None
        m = re_class.match(line)
        if m:
            indent, name = m.groups()
            matched = ("class", name, "", len(indent) // 2)
        if not matched:
            m = re_func.match(line)
            if m:
                indent, is_async, name, sig = m.groups()
                matched = ("async_function" if is_async else "function", name, sig[:80], len(indent) // 2)
        if not matched:
            m = re_arrow.match(line)
            if m:
                indent, name, is_async, sig = m.groups()
                if not sig.startswith("("):
                    sig = "(%s)" % sig
                matched = ("async_function" if is_async else "function", name, sig[:80], len(indent) // 2)
        if not matched:
            m = re_ts_type.match(line)
            if m:
                indent, kw, name = m.groups()
                matched = (kw, name, "", len(indent) // 2)
        if not matched:
            m = re_exports.match(line)
            if m:
                indent, name, is_async, sig = m.groups()
                matched = ("export", name, (sig or "")[:80], len(indent) // 2)

        if matched:
            if len(symbols) >= max_symbols:
                truncated = True
                break
            kind, name, sig, depth = matched
            symbols.append({
                "kind": kind,
                "name": name,
                "signature": sig,
                "start_line": idx,
                "end_line": idx,
                "depth": min(depth, 4),
            })

    return symbols, truncated


def _outline_markdown(text: str, max_symbols: int) -> tuple[list[dict], bool]:
    symbols = []
    truncated = False
    fence_char = None
    heading_re = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")

    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            ch = stripped[:3]
            if fence_char is None:
                fence_char = ch
            elif stripped.startswith(fence_char):
                fence_char = None
            continue
        if fence_char is not None:
            continue
        m = heading_re.match(line)
        if not m:
            continue
        if len(symbols) >= max_symbols:
            truncated = True
            break
        hashes, title = m.groups()
        level = len(hashes)
        symbols.append({
            "kind": "heading",
            "level": level,
            "name": title[:120],
            "signature": hashes,
            "start_line": idx,
            "end_line": idx,
            "depth": level - 1,
        })
    return symbols, truncated


def _outline_shell(text: str, max_symbols: int) -> tuple[list[dict], bool]:
    symbols = []
    truncated = False
    sh_re = re.compile(r"^(\s*)(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\s*\)\s*\{?")
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = sh_re.match(line)
        if not m:
            continue
        indent, name = m.groups()
        if name in ("if", "for", "while", "until", "case", "select"):
            continue
        if len(symbols) >= max_symbols:
            truncated = True
            break
        symbols.append({
            "kind": "function",
            "name": name,
            "signature": "()",
            "start_line": idx,
            "end_line": idx,
            "depth": len(indent) // 2,
        })
    return symbols, truncated


def _format_outline_text(symbols: list[dict], language: str) -> str:
    lines = []
    for sym in symbols:
        pad = "  " * min(sym.get("depth", 0), 5)
        start = sym["start_line"]
        end = sym.get("end_line", start)
        loc = ("L%d-%d" % (start, end)) if end > start else ("L%d" % start)
        if language == "markdown":
            lines.append("%-10s %s%s %s" % (loc, pad, sym.get("signature", "#"), sym["name"]))
        else:
            kind = sym["kind"]
            prefix = {
                "class": "class",
                "function": "def",
                "async_function": "async def",
                "method": "def",
                "async_method": "async def",
                "interface": "interface",
                "type": "type",
                "enum": "enum",
                "export": "export",
            }.get(kind, kind)
            lines.append("%-10s %s%s %s%s" % (loc, pad, prefix, sym["name"], sym.get("signature", "")))
    return "\n".join(lines)


def tool_file_outline(args: dict) -> dict:
    target = resolve_path(args.get("path"), must_exist=True, want_file=True)
    try:
        max_symbols = int(args.get("max_symbols", 200) or 200)
    except (TypeError, ValueError):
        raise ToolError("max_symbols 必须是整数")
    max_symbols = max(1, min(max_symbols, MAX_OUTLINE_SYMBOLS))

    size = os.path.getsize(target)
    if size > MAX_READ_BYTES:
        raise ToolError("文件过大（%d 字节），超过上限 %d 字节" % (size, MAX_READ_BYTES))
    with open(target, "rb") as handle:
        raw = handle.read(MAX_READ_BYTES + 1)
    if b"\x00" in raw[:8192]:
        raise ToolError("疑似二进制文件，无法提取结构大纲: %s" % relative_to_root(target))

    text = raw.decode("utf-8", errors="replace")
    total_lines = count_lines(text)
    ext = os.path.splitext(target)[1].lower()
    warning = None

    if ext in (".py", ".pyw", ".pyi"):
        language = "python"
        symbols, truncated, warning = _outline_python(text, max_symbols)
    elif ext in (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx"):
        language = "typescript" if ext in (".ts", ".tsx") else "javascript"
        symbols, truncated = _outline_js_ts(text, max_symbols)
    elif ext in (".md", ".markdown"):
        language = "markdown"
        symbols, truncated = _outline_markdown(text, max_symbols)
    elif ext in (".sh", ".bash"):
        language = "shell"
        symbols, truncated = _outline_shell(text, max_symbols)
    else:
        language = "unsupported"
        symbols, truncated = [], False
        warning = "暂不支持 %s 后缀的结构大纲解析（当前支持 .py / .js / .ts / .md / .sh）" % (ext or "<无后缀>")

    result = {
        "path": relative_to_root(target),
        "language": language,
        "total_lines": total_lines,
        "symbol_count": len(symbols),
        "truncated": truncated,
        "outline": _format_outline_text(symbols, language),
        "symbols": symbols,
    }
    if warning:
        result["parse_warning"] = warning
    return result


def _run_quick_cmd(argv: list[str], cwd: str) -> tuple[int | None, str]:
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            timeout=INFO_CMD_TIMEOUT,
            check=False,
        )
        return proc.returncode, proc.stdout.decode("utf-8", errors="replace").strip()
    except (OSError, subprocess.TimeoutExpired):
        return None, ""


def _read_workspace_bookmarks(current_workspace: str) -> list[dict]:
    candidates = [
        os.path.join(BASE_DIR, "workspaces.conf"),
        os.path.expanduser("~/gemini-mcp/workspaces.conf"),
    ]
    seen = set()
    conf_path = None
    for path in candidates:
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        if os.path.isfile(real):
            conf_path = real
            break
    if not conf_path:
        return []

    bookmarks = []
    try:
        with open(conf_path, "r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#") or "|" not in line:
                    continue
                alias, _, path_val = line.partition("|")
                alias = alias.strip()
                path_val = path_val.strip()
                if not alias or not path_val:
                    continue
                exists = os.path.isdir(path_val)
                active = os.path.realpath(path_val) == current_workspace if exists else False
                bookmarks.append({
                    "alias": alias,
                    "path": path_val,
                    "exists": exists,
                    "active": active,
                })
    except OSError:
        return []
    return bookmarks


def tool_workspace_info(args: dict) -> dict:
    root = CONFIG["workspace"]
    git_bin = shutil.which("git")
    git_info: dict = {"is_repo": False}

    if git_bin:
        rc, out = _run_quick_cmd([git_bin, "rev-parse", "--is-inside-work-tree"], root)
        if rc == 0 and out == "true":
            _, branch = _run_quick_cmd([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], root)
            _, head = _run_quick_cmd([git_bin, "log", "-1", "--oneline"], root)
            rc_st, st_out = _run_quick_cmd([git_bin, "status", "--porcelain"], root)
            staged = 0
            modified = 0
            untracked = 0
            if rc_st == 0 and st_out:
                for line in st_out.splitlines():
                    if len(line) < 2:
                        continue
                    if line.startswith("??"):
                        untracked += 1
                    else:
                        if line[0] != " ":
                            staged += 1
                        if line[1] != " ":
                            modified += 1
            git_info = {
                "is_repo": True,
                "branch": branch or "HEAD",
                "head": head,
                "staged": staged,
                "modified": modified,
                "untracked": untracked,
                "clean": (staged + modified + untracked) == 0,
            }

    tool_names = ("python3", "node", "npm", "git", "rg", "ruff", "pytest", "bash")
    toolchain = {name: bool(shutil.which(name)) for name in tool_names}
    toolchain["python_version"] = sys.version.split()[0]

    bookmarks = _read_workspace_bookmarks(root)
    active_alias = next((b["alias"] for b in bookmarks if b.get("active")), None)

    return {
        "server": {
            "name": SERVER_NAME,
            "version": SERVER_VERSION,
            "protocol": LATEST_PROTOCOL,
            "tools_count": len(TOOL_IMPL),
        },
        "workspace": {
            "path": root,
            "name": os.path.basename(root),
            "active_bookmark": active_alias,
            "writable": os.access(root, os.W_OK),
        },
        "git": git_info,
        "toolchain": toolchain,
        "bookmarks": bookmarks,
    }


# --------------------------------------------------------------------------- #
# 命令执行：异步任务模型
# --------------------------------------------------------------------------- #
class Job:
    """一次后台命令执行。输出边跑边收，超出上限后只保留尾部。"""

    def __init__(self, command: str, cwd: str, timeout: int, shell: str):
        self.id = uuid.uuid4().hex[:16]
        self.command = command
        self.cwd = cwd
        self.timeout = timeout
        self.shell = shell
        self.status = "running"          # running | done | failed | timeout | killed
        self.exit_code = None
        self.created_at = time.time()
        self.started_at = None
        self.finished_at = None
        self.truncated = False
        self.output_bytes = 0
        self.buffer = []
        self.lock = threading.Lock()
        self.proc = None
        self.timer = None

    # ---- 输出 ----
    def append(self, chunk: str) -> None:
        with self.lock:
            self.output_bytes += len(chunk)
            self.buffer.append(chunk)
            # 超过上限时丢掉最前面的内容，保留尾部
            while self.output_bytes > MAX_JOB_OUTPUT and len(self.buffer) > 1:
                dropped = self.buffer.pop(0)
                self.output_bytes -= len(dropped)
                self.truncated = True

    def text(self) -> str:
        with self.lock:
            return "".join(self.buffer)

    def tail(self, lines: int) -> str:
        text = self.text()
        if not text:
            return ""
        parts = text.splitlines()
        if len(parts) <= lines:
            return text
        return "\n".join(parts[-lines:])

    def elapsed(self) -> float:
        start = self.started_at or self.created_at
        end = self.finished_at or time.time()
        return round(end - start, 2)

    def snapshot(self, tail_lines: int = 0, summary: bool = False) -> dict:
        data = {
            "job_id": self.id,
            "command": self.command,
            "cwd": self.cwd,
            "shell": self.shell,
            "status": self.status,
            "running": self.status == "running",
            "exit_code": self.exit_code,
            "elapsed_seconds": self.elapsed(),
            "timeout_seconds": self.timeout,
            "output_bytes": self.output_bytes,
            "truncated": self.truncated,
        }
        if summary:
            preview = self.tail(5)
            if len(preview) > 500:
                preview = preview[-500:]
            data["tail_preview"] = preview
        elif tail_lines:
            data["tail"] = self.tail(tail_lines)
            data["tail_lines"] = min(tail_lines, len(self.text().splitlines()) or 0)
        else:
            data["output"] = self.text()
        return data


def prune_jobs() -> None:
    """清理过期与超量的已结束任务。"""
    now = time.time()
    with JOBS_LOCK:
        finished = [
            (job.finished_at or now, job_id)
            for job_id, job in JOBS.items()
            if job.status != "running"
        ]
        for finished_at, job_id in finished:
            if now - finished_at > JOB_RETENTION_SECONDS:
                JOBS.pop(job_id, None)

        if len(JOBS) > 200:
            running = [jid for jid, job in JOBS.items() if job.status == "running"]
            idle = sorted(
                (job.finished_at or job.created_at, job_id)
                for job_id, job in JOBS.items()
                if job_id not in running
            )
            for _, job_id in idle[: max(0, len(JOBS) - 200)]:
                JOBS.pop(job_id, None)


def running_job_count() -> int:
    with JOBS_LOCK:
        return sum(1 for job in JOBS.values() if job.status == "running")


def resolve_shell(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    prefix = os.environ.get("PREFIX", "")
    if prefix:
        candidate = os.path.join(prefix, "bin", name)
        if os.path.isfile(candidate):
            return candidate
    return "/bin/" + name


def run_job(job: Job) -> None:
    """在线程里跑命令并把输出写回任务。"""
    job.started_at = time.time()
    try:
        if job.shell == "sh":
            argv = [resolve_shell("sh"), "-c", job.command]
        else:
            argv = [resolve_shell("bash"), "-c", job.command]

        job.proc = subprocess.Popen(
            argv,
            cwd=job.cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
        )
    except Exception as exc:  # noqa: BLE001
        job.status = "failed"
        job.finished_at = time.time()
        job.append("启动失败: %s\n" % exc)
        return

    def on_timeout():
        if job.status == "running" and job.proc and job.proc.poll() is None:
            job.status = "timeout"
            try:
                os.killpg(job.proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    job.proc.kill()
                except OSError:
                    pass

    job.timer = threading.Timer(job.timeout, on_timeout)
    job.timer.daemon = True
    job.timer.start()

    try:
        assert job.proc.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        fd = job.proc.stdout.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            decoded = decoder.decode(chunk, final=False)
            if decoded:
                job.append(decoded)
        tail_text = decoder.decode(b"", final=True)
        if tail_text:
            job.append(tail_text)
        job.proc.wait()
        if job.status == "running":
            job.exit_code = job.proc.returncode
            job.status = "done" if job.proc.returncode == 0 else "failed"
    except Exception as exc:  # noqa: BLE001
        job.append("\n读取输出异常: %s\n" % exc)
        if job.status == "running":
            job.status = "failed"
    finally:
        if job.timer:
            job.timer.cancel()
        if job.proc and job.proc.stdout:
            try:
                job.proc.stdout.close()
            except OSError:
                pass
        job.finished_at = time.time()
        if job.status != "running" and job.exit_code is None:
            job.exit_code = job.proc.returncode if job.proc else None


def tool_run_shell(args: dict) -> dict:
    command = args.get("command", None)
    if not isinstance(command, str) or command.strip() == "":
        raise ToolError("command 必须是非空字符串")

    cwd_raw = args.get("cwd", ".")
    cwd = resolve_path(cwd_raw, must_exist=True, want_dir=True)

    shell = (args.get("shell") or "bash").strip().lower()
    if shell not in ("bash", "sh"):
        raise ToolError("shell 只能是 bash 或 sh")

    try:
        timeout = int(args.get("timeout_seconds", DEFAULT_JOB_TIMEOUT) or DEFAULT_JOB_TIMEOUT)
    except (TypeError, ValueError):
        raise ToolError("timeout_seconds 必须是整数")
    timeout = max(1, min(timeout, MAX_JOB_TIMEOUT))

    if running_job_count() >= MAX_CONCURRENT_JOBS:
        raise ToolError(
            "并发任务已达上限 %d，先等现有任务结束，或用 job_kill 结束掉不用的任务" % MAX_CONCURRENT_JOBS
        )

    prune_jobs()
    job = Job(command, cwd, timeout, shell)
    with JOBS_LOCK:
        JOBS[job.id] = job

    thread = threading.Thread(target=run_job, args=(job,), daemon=True)
    thread.start()

    # 短暂等一下，让快命令直接带回结果，省掉一次轮询
    deadline = time.time() + 2.0
    while time.time() < deadline and job.status == "running":
        time.sleep(0.05)

    result = job.snapshot()
    result["hint"] = (
        "任务已在后台运行，用 job_output 轮询结果。"
        if job.status == "running" else "任务已结束，结果见 output。"
    )
    return result


def require_job(job_id) -> Job:
    if not isinstance(job_id, str) or not job_id:
        raise ToolError("job_id 必须是非空字符串")
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise ToolError("找不到任务: %s（已结束的任务保留 %d 分钟）" % (job_id, JOB_RETENTION_SECONDS // 60))
    return job


def tool_job_output(args: dict) -> dict:
    job = require_job(args.get("job_id"))
    try:
        tail_lines = int(args.get("tail_lines", 120) or 0)
    except (TypeError, ValueError):
        raise ToolError("tail_lines 必须是整数")
    tail_lines = max(0, min(tail_lines, MAX_JOB_TAIL_LINES))
    try:
        wait = float(args.get("wait_seconds", 0) or 0)
    except (TypeError, ValueError):
        raise ToolError("wait_seconds 必须是数字")
    # 单次最长等 30 秒，留足隧道余量
    wait = max(0.0, min(wait, 30.0))

    if wait > 0 and job.status == "running":
        deadline = time.time() + wait
        while time.time() < deadline and job.status == "running":
            time.sleep(0.1)

    data = job.snapshot(tail_lines=tail_lines)
    data["next"] = (
        "仍在运行，继续轮询" if job.status == "running" else "已结束"
    )
    return data


def tool_job_list(args: dict) -> dict:
    prune_jobs()
    with JOBS_LOCK:
        jobs = list(JOBS.values())
    jobs.sort(key=lambda item: item.created_at, reverse=True)
    return {
        "count": len(jobs),
        "running": sum(1 for job in jobs if job.status == "running"),
        "jobs": [job.snapshot(summary=True) for job in jobs[:50]],
    }


def tool_job_kill(args: dict) -> dict:
    job = require_job(args.get("job_id"))
    if job.status != "running":
        return {"job_id": job.id, "killed": False, "status": job.status, "reason": "任务已结束"}

    try:
        if job.proc is not None:
            try:
                os.killpg(job.proc.pid, signal.SIGKILL)
            except OSError:
                job.proc.kill()
        killed = True
    except OSError as exc:
        killed = False
        job.append("\n结束失败: %s\n" % exc)

    deadline = time.time() + 5
    while time.time() < deadline and job.status == "running":
        time.sleep(0.1)

    if job.status == "running":
        job.status = "killed"
        job.finished_at = time.time()
    return {"job_id": job.id, "killed": killed, "status": job.status, "exit_code": job.exit_code}


def tool_job_clean(args: dict) -> dict:
    with JOBS_LOCK:
        removable = [job_id for job_id, job in JOBS.items() if job.status != "running"]
        for job_id in removable:
            JOBS.pop(job_id, None)
        remaining = len(JOBS)
    return {"removed": len(removable), "remaining": remaining}


TOOL_IMPL = {
    "list_dir": tool_list_dir,
    "read_file": tool_read_file,
    "read_multiple_files": tool_read_multiple_files,
    "write_file": tool_write_file,
    "patch_file": tool_patch_file,
    "search_text": tool_search_text,
    "move_file": tool_move_file,
    "delete_file": tool_delete_file,
    "file_outline": tool_file_outline,
    "workspace_info": tool_workspace_info,
    "run_shell": tool_run_shell,
    "job_output": tool_job_output,
    "job_list": tool_job_list,
    "job_kill": tool_job_kill,
    "job_clean": tool_job_clean,
}


# --------------------------------------------------------------------------- #
# 工具声明
# --------------------------------------------------------------------------- #
TOOLS = [
    {
        "name": "list_dir",
        "title": "列出目录",
        "description": (
            "列出工作区内目录内容，支持 json（默认）和紧凑 tree 树视图。自动过滤 .git / __pycache__ / node_modules / "
            ".ruff_cache / .pytest_cache / .mcp-trash / .nomedia 以及 .env、*.key、*.pem、*secret* 等敏感项"
            "（放行 .env.example / .env.sample / .env.template）。path 为相对工作区根目录的路径，默认 '.'。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作区的目录路径，默认 '.'"},
                "recursive": {"type": "boolean", "description": "json 模式下是否递归遍历，默认 false"},
                "format": {
                    "type": "string",
                    "enum": ["json", "tree"],
                    "description": "输出格式：json（默认详细条目）或 tree（紧凑目录树，大幅省 token）",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "最大展开深度（tree 默认 4，最大 %d；json+recursive 时可选限制深度）" % MAX_TREE_DEPTH,
                },
                "max_entries": {"type": "integer", "description": "返回条目上限，默认 500，最大 2000"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "read_file",
        "title": "读取文本文件",
        "description": (
            "读取工作区内 UTF-8 文本文件，支持起止行号分段读取（空文件合法返回空内容）。"
            "返回总行数、当前区间、是否还有后续内容以及 next_start_line，便于继续分段读取。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作区的文件路径"},
                "start_line": {"type": "integer", "description": "起始行号，从 1 开始，默认 1"},
                "end_line": {"type": "integer", "description": "结束行号（含），缺省时按上限自动截断"},
                "with_line_numbers": {"type": "boolean", "description": "是否在每行前加行号，默认 false"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_multiple_files",
        "title": "批量读取文件",
        "description": (
            "一次请求批量读取工作区内多个 UTF-8 文本文件（最多 %d 个，总内容上限 %d KB），减少公网往返耗时。"
            "单个文件失败不会中断其余文件读取，会在对应条目中返回 error。"
            % (MAX_MULTI_READ_FILES, MAX_MULTI_READ_TOTAL_BYTES // 1024)
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "相对工作区的文件路径数组（1-%d 个）" % MAX_MULTI_READ_FILES,
                },
                "with_line_numbers": {"type": "boolean", "description": "是否在每行前加行号，默认 false"},
                "max_lines_per_file": {
                    "type": "integer",
                    "description": "每个文件最多读取行数，默认 500，上限 %d" % MAX_READ_LINES,
                },
            },
            "required": ["paths"],
            "additionalProperties": False,
        },
    },
    {
        "name": "write_file",
        "title": "写入文件",
        "description": (
            "将文本写入工作区内文件（UTF-8）。mode=overwrite 整体覆盖，mode=append 追加。"
            "父目录不存在时默认自动创建。写入使用同目录临时文件 + os.replace 原子替换。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作区的文件路径"},
                "content": {"type": "string", "description": "完整文本内容"},
                "mode": {"type": "string", "enum": ["overwrite", "append"], "description": "默认 overwrite"},
                "create_parents": {"type": "boolean", "description": "是否自动创建父目录，默认 true"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "patch_file",
        "title": "局部精准替换",
        "description": (
            "在文件内精准替换片段，支持单条（old_text/new_text）或原子批量（edits 数组，全匹配才落盘）。"
            "自动容错 CRLF/LF 换行符差异，未命中时返回相近行提示，成功后返回标准 unified diff。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作区的文件路径"},
                "old_text": {"type": "string", "description": "单条模式：待替换的原始片段，需唯一（与 edits 二选一）"},
                "new_text": {"type": "string", "description": "单条模式：替换后的内容，可为空字符串表示删除"},
                "replace_all": {"type": "boolean", "description": "单条模式：是否替换全部匹配，默认 false"},
                "edits": {
                    "type": "array",
                    "description": "批量原子模式：按顺序校验并一次性落盘（任一条失败则原文件不变）",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_text": {"type": "string", "description": "待替换的原始片段"},
                            "new_text": {"type": "string", "description": "替换后的内容，可为空字符串"},
                            "replace_all": {"type": "boolean", "description": "是否替换全部匹配，默认 false"},
                        },
                        "required": ["old_text"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_text",
        "title": "全文搜索",
        "description": (
            "在工作区内递归搜索文本，返回文件相对路径、行号和整行内容。"
            "优先调用 ripgrep (rg) 加速并默认尊重 .gitignore，不可用或不兼容正则时无感回退纯 Python；"
            "始终二次校验工作区边界与敏感文件规则。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词或正则"},
                "path": {"type": "string", "description": "搜索起点，相对工作区，默认 '.'"},
                "file_glob": {"type": "string", "description": "文件名过滤，如 '*.md' 或 '*.md,*.txt'，默认 '*'"},
                "is_regex": {"type": "boolean", "description": "query 是否为正则，默认 false"},
                "case_sensitive": {"type": "boolean", "description": "是否区分大小写，默认 false"},
                "context_lines": {"type": "integer", "description": "命中行前后附带的上下文行数，0-5，默认 0"},
                "max_results": {"type": "integer", "description": "命中上限，默认 100，最大 500"},
                "respect_gitignore": {
                    "type": "boolean",
                    "description": "使用 ripgrep 时是否尊重 .gitignore 规则，默认 true",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "move_file",
        "title": "移动或重命名",
        "description": (
            "在工作区内移动或重命名文件/目录（源与目标均受安全边界校验）。"
            "默认禁止覆盖已存在目标，禁止覆盖目录或将目录移入自身子目录；亦可用于从 .mcp-trash 恢复软删除文件。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "src": {"type": "string", "description": "源相对路径（文件或目录）"},
                "dst": {"type": "string", "description": "目标相对路径"},
                "overwrite": {"type": "boolean", "description": "目标文件已存在时是否允许覆盖，默认 false"},
                "create_parents": {"type": "boolean", "description": "目标父目录不存在时是否自动创建，默认 true"},
            },
            "required": ["src", "dst"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_file",
        "title": "软删除（移入回收站）",
        "description": (
            "安全软删除工作区内的文件或目录：不会永久删除，而是移入工作区 .mcp-trash/<时间戳>/ 下，返回可恢复的 trash_path。"
            "禁止删除工作区根目录或 .mcp-trash 内部项。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "待软删除的相对路径（文件或目录）"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "file_outline",
        "title": "代码结构大纲",
        "description": (
            "零依赖提取文件结构大纲与起止行号，适合先定位大文件函数/类/标题再精准 read_file。"
            "支持 Python (.py，AST 精准解析)、JS/TS (.js/.mjs/.ts/.tsx)、Markdown (.md) 与 Shell (.sh)。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作区的文件路径"},
                "max_symbols": {
                    "type": "integer",
                    "description": "最多返回符号数，默认 200，上限 %d" % MAX_OUTLINE_SYMBOLS,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace_info",
        "title": "工作区状态速览",
        "description": (
            "只读返回当前工作区路径、服务版本、Git 仓库分支与脏文件统计、本地开发工具链可用性及 workspaces.conf 书签列表，"
            "便于新对话快速确认所处项目防止误改。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "run_shell",
        "title": "执行命令",
        "description": (
            "在工作区内执行 shell 命令，异步后台运行并返回 job_id，用 job_output 轮询输出。"
            "适合跑测试、构建、git、python、node 等。命令在非交互式 shell 里执行，没有 TTY。"
            "注意：只有工作区内的路径受保护校验，命令本身可以访问整机。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的完整命令"},
                "cwd": {"type": "string", "description": "工作目录，相对工作区，默认 '.'"},
                "shell": {"type": "string", "enum": ["bash", "sh"], "description": "使用的 shell，默认 bash"},
                "timeout_seconds": {
                    "type": "integer",
                    "description": "超时秒数，默认 %d，最大 %d；超时会被强制结束" % (DEFAULT_JOB_TIMEOUT, MAX_JOB_TIMEOUT),
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_output",
        "title": "读取命令输出",
        "description": (
            "按 job_id 读取命令输出与状态。默认只回尾部 120 行；status=running 表示还没结束，继续轮询。"
            "wait_seconds 可在服务端等一会再回，减少轮询次数（单次最多 30 秒）。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "run_shell 返回的任务 ID"},
                "tail_lines": {"type": "integer", "description": "只回尾部多少行，默认 120，最大 400"},
                "wait_seconds": {"type": "number", "description": "等待若干秒再返回，最多 30"},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_list",
        "title": "列出任务",
        "description": "列出最近的任务元信息与最后 5 行输出预览（完整日志请用 job_output 读取），便于找回 job_id 或确认是否有任务卡住。",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "job_kill",
        "title": "结束任务",
        "description": "强制结束一个仍在运行的任务（连同其子进程）。",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "要结束的任务 ID"},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_clean",
        "title": "清理已完成任务",
        "description": "清除所有已结束的任务记录，释放内存。运行中的任务不受影响。",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


# --------------------------------------------------------------------------- #
# JSON-RPC / MCP 协议层
# --------------------------------------------------------------------------- #
def rpc_result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def rpc_error(msg_id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


def tool_result(payload, is_error=False):
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    result = {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}
    if isinstance(payload, dict) and not is_error:
        result["structuredContent"] = payload
    return result


def handle_initialize(params: dict) -> dict:
    requested = params.get("protocolVersion") if isinstance(params, dict) else None
    if requested in SUPPORTED_PROTOCOLS:
        negotiated = requested
    else:
        negotiated = LATEST_PROTOCOL
    return {
        "protocolVersion": negotiated,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": (
            "本服务访问一个受控工作区目录（相对路径以工作区根为基准），并能执行 shell 命令。\n"
            "文件：所有路径经 realpath 校验锁死在工作区内；.env、*.key、*.pem、*secret*、.git 内部路径会被拒绝。\n"
            "执行：run_shell 异步起任务并立刻返回 job_id，必须用 job_output 轮询，直到 status 不再是 running。"
            "不要假设一次调用就能拿到完整输出——隧道有约 100 秒响应上限，长命令靠轮询才不会断。\n"
            "改完代码后建议真的跑一次测试（run_shell + 轮询），把退出码和失败输出作为交付依据。"
        ),
    }


def handle_tools_call(params: dict):
    name = params.get("name") if isinstance(params, dict) else None
    arguments = params.get("arguments") if isinstance(params, dict) else None
    if not isinstance(name, str) or name not in TOOL_IMPL:
        raise ToolError("未知工具: %r（可用：%s）" % (name, ", ".join(TOOL_IMPL)))
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ToolError("arguments 必须是对象")
    return TOOL_IMPL[name](arguments)


def dispatch(message):
    """返回 (响应字典或 None, HTTP 状态码)。"""
    if not isinstance(message, dict):
        return rpc_error(None, -32600, "Invalid Request: 消息必须是 JSON 对象"), 200
    if message.get("jsonrpc") != "2.0":
        return rpc_error(message.get("id"), -32600, "Invalid Request: jsonrpc 必须为 '2.0'"), 200

    method = message.get("method")
    if not isinstance(method, str):
        return rpc_error(message.get("id"), -32600, "Invalid Request: 缺少 method"), 200

    msg_id = message.get("id")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        params = {}

    if method.startswith("notifications/"):
        return None, 202

    if method == "initialize":
        return rpc_result(msg_id, handle_initialize(params)), 200

    if method == "ping":
        return rpc_result(msg_id, {}), 200

    if method == "tools/list":
        return rpc_result(msg_id, {"tools": TOOLS}), 200

    if method == "tools/call":
        try:
            payload = handle_tools_call(params)
        except ToolError as exc:
            return rpc_result(msg_id, tool_result({"error": str(exc)}, is_error=True)), 200
        except Exception as exc:  # noqa: BLE001 - 工具异常必须回传给调用方
            log("tool error: %s" % traceback.format_exc())
            return rpc_result(
                msg_id,
                tool_result({"error": "%s: %s" % (type(exc).__name__, exc)}, is_error=True),
            ), 200
        return rpc_result(msg_id, tool_result(payload)), 200

    if method in ("resources/list", "prompts/list", "completion/complete", "logging/setLevel"):
        return rpc_error(msg_id, -32601, "Method not supported: %s（本服务仅提供 tools）" % method), 200

    return rpc_error(msg_id, -32601, "Method not found: %s" % method), 200


# --------------------------------------------------------------------------- #
# HTTP 层
# --------------------------------------------------------------------------- #
class McpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "%s/%s" % (SERVER_NAME, SERVER_VERSION)
    sys_version = ""
    timeout = 60

    # ---- 通用响应辅助 ----
    def _common_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Mcp-Session-Id, Accept")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("X-Content-Type-Options", "nosniff")

    def _send_json(self, payload, status=200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self._common_headers()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return

    def _send_empty(self, status) -> None:
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self._common_headers()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return

    def _path_matches(self) -> bool:
        raw = urlparse(self.path).path
        candidate = unquote(raw)
        candidate = candidate.rstrip("/") or "/"
        return candidate == CONFIG["mcp_path"].rstrip("/")

    def _read_body(self) -> bytes:
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            chunks = []
            total = 0
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    raise ToolError("chunked 编码非法")
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                total += size
                if total > MAX_BODY_BYTES:
                    raise ToolError("请求体超过上限")
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)

        length = self.headers.get("Content-Length")
        if length is None:
            return b""
        try:
            size = int(length)
        except ValueError:
            raise ToolError("Content-Length 非法")
        if size < 0 or size > MAX_BODY_BYTES:
            raise ToolError("请求体超过上限")
        return self.rfile.read(size) if size else b""

    # ---- 请求分发 ----
    def do_OPTIONS(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        if not self._path_matches():
            self._send_empty(404)
            return
        self._send_empty(204)

    def do_GET(self):  # noqa: N802
        if not self._path_matches():
            self._send_json({"error": "not_found", "hint": "路径前缀不匹配"}, 404)
            return
        # 不少 MCP 客户端在 initialize 之后会开一条 GET SSE 通道接收服务端通知。
        # 无状态模式没有消息要推，但必须给出合法的 text/event-stream，
        # 否则客户端会把 405 当成连接失败（Gemini App 表现为 CONNECTION_CLOSED / URL_ERROR）。
        self._serve_event_stream()

    def _serve_event_stream(self) -> None:
        """开一条只发心跳的 SSE 流，让客户端的通知通道能正常建立。"""
        global ACTIVE_SSE
        with SSE_LOCK:
            if ACTIVE_SSE >= MAX_ACTIVE_SSE:
                overloaded = True
            else:
                ACTIVE_SSE += 1
                overloaded = False
        if overloaded:
            self.close_connection = True
            try:
                self.send_response(503)
                self.send_header("Retry-After", "5")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self._common_headers()
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                pass
            log("GET %s -> 503 SSE limit reached (%d)" % (self.path, MAX_ACTIVE_SSE))
            return

        deadline = time.time() + SSE_HOLD_SECONDS
        self.close_connection = True
        try:
            # SSE 长连接单独放宽 socket 写超时，避免正常保活被误杀
            self.connection.settimeout(max(SSE_HEARTBEAT_SECONDS * 2, 60))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self._common_headers()
            self.end_headers()

            def emit(payload: str) -> bool:
                data = payload.encode("utf-8")
                self.wfile.write(("%x\r\n" % len(data)).encode("ascii"))
                self.wfile.write(data)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                return True

            # 先回一个注释帧，让客户端立刻认为流已建立
            emit(": connected\n\n")
            log("GET %s -> 200 event-stream (client opened notification channel)" % self.path)

            while time.time() < deadline and not SHUTDOWN_EVENT.is_set():
                wait_sec = min(SSE_HEARTBEAT_SECONDS, max(0.1, deadline - time.time()))
                if SHUTDOWN_EVENT.wait(wait_sec):
                    break
                if time.time() >= deadline:
                    break
                emit(": ping\n\n")

            # 用 0 长度块正常收尾，避免客户端把关闭当成异常
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            reason = "server shutdown" if SHUTDOWN_EVENT.is_set() else ("%.0fs" % SSE_HOLD_SECONDS)
            log("GET %s -> SSE closed (%s)" % (self.path, reason))
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            log("GET %s -> client closed the event stream" % self.path)
        except Exception:  # noqa: BLE001
            log("GET %s -> event stream error: %s" % (self.path, traceback.format_exc()))
        finally:
            with SSE_LOCK:
                ACTIVE_SSE = max(0, ACTIVE_SSE - 1)

    def do_HEAD(self):  # noqa: N802
        # HEAD 不能开流，只回报能力
        if not self._path_matches():
            self._send_empty(404)
            return
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self._common_headers()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return

    def do_POST(self):  # noqa: N802
        started = time.time()
        if not self._path_matches():
            self._send_json({"error": "not_found", "hint": "路径前缀不匹配"}, 404)
            log("POST %s -> 404 (path mismatch)" % self.path)
            return

        try:
            raw = self._read_body()
        except ToolError as exc:
            self._send_json(rpc_error(None, -32600, str(exc)), 413)
            log("POST body error: %s" % exc)
            return

        if not raw.strip():
            self._send_json(rpc_error(None, -32700, "Parse error: 空请求体"), 400)
            log("POST empty body -> 400")
            return

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(rpc_error(None, -32700, "Parse error: %s" % exc), 400)
            log("POST parse error -> 400: %s" % exc)
            return

        try:
            if isinstance(payload, list):
                if not payload:
                    self._send_json(rpc_error(None, -32600, "Invalid Request: 空批量"), 400)
                    return
                responses = []
                notification_only = True
                for item in payload:
                    response, _ = dispatch(item)
                    if response is not None:
                        responses.append(response)
                        notification_only = False
                if notification_only:
                    self._send_empty(202)
                    log("POST batch notifications -> 202 (%.1f ms)" % ((time.time() - started) * 1000))
                    return
                self._send_json(responses, 200)
                log("POST batch(%d) -> 200 (%.1f ms)" % (len(payload), (time.time() - started) * 1000))
                return

            response, status = dispatch(payload)
            if response is None:
                self._send_empty(status)
                method = payload.get("method") if isinstance(payload, dict) else "?"
                log("POST %s -> %d (%.1f ms)" % (method, status, (time.time() - started) * 1000))
                return

            self._send_json(response, status)
            detail = ""
            if isinstance(payload, dict) and payload.get("method") == "tools/call":
                try:
                    detail = " tool=%s" % payload.get("params", {}).get("name")
                except AttributeError:
                    detail = ""
            method = payload.get("method") if isinstance(payload, dict) else "?"
            log("POST %s%s -> %d (%.1f ms)" % (method, detail, status, (time.time() - started) * 1000))
        except Exception:  # noqa: BLE001 - 兜底，避免线程静默崩溃
            log("handler crashed: %s" % traceback.format_exc())
            try:
                self._send_json(rpc_error(None, -32603, "Internal error"), 500)
            except Exception:  # noqa: BLE001
                pass

    def log_message(self, fmt, *args):  # 静音默认 stderr 访问日志
        return


class McpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def load_config(env_path: str = ENV_FILE) -> dict:
    values = read_env_file(env_path)
    workspace_raw = (values.get("WORKSPACE_DIR") or "").strip()
    if not workspace_raw:
        raise SystemExit(".env 缺少 WORKSPACE_DIR")
    workspace = os.path.realpath(workspace_raw)
    if not os.path.isdir(workspace):
        raise SystemExit("WORKSPACE_DIR 不存在或不是目录: %s" % workspace_raw)
    probe = os.path.join(workspace, ".mcp-write-probe")
    try:
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write("ok")
        os.remove(probe)
    except OSError as exc:
        raise SystemExit("WORKSPACE_DIR 不可写: %s (%s)" % (workspace_raw, exc))

    mcp_path = normalize_mcp_path(values.get("MCP_PATH") or "")
    host = (values.get("HOST") or CONFIG["host"]).strip()
    try:
        port = int((values.get("PORT") or CONFIG["port"]).strip())
    except ValueError:
        raise SystemExit(".env 中 PORT 必须是整数")
    if not (1 <= port <= 65535):
        raise SystemExit(".env 中 PORT 超出范围")

    CONFIG.update({"workspace": workspace, "mcp_path": mcp_path, "host": host, "port": port})
    return dict(CONFIG)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    env_path = ENV_FILE
    check_only = False
    for index, item in enumerate(argv):
        if item == "--env" and index + 1 < len(argv):
            env_path = argv[index + 1]
        elif item.startswith("--env="):
            env_path = item.split("=", 1)[1]
        elif item in ("--check", "-c"):
            check_only = True

    config = load_config(env_path)
    log("workspace = %s" % config["workspace"])
    log("mcp_path  = %s" % config["mcp_path"])
    log("listen    = http://%s:%d%s" % (config["host"], config["port"], config["mcp_path"]))
    log("tools     = %s" % ", ".join(TOOL_IMPL))

    if check_only:
        print(json.dumps({
            "ok": True,
            "workspace": config["workspace"],
            "mcp_path": config["mcp_path"],
            "listen": "http://%s:%d%s" % (config["host"], config["port"], config["mcp_path"]),
            "tools": list(TOOL_IMPL),
        }, ensure_ascii=False, indent=2))
        return 0

    try:
        httpd = McpServer((config["host"], config["port"]), McpHandler)
    except OSError as exc:
        log("监听失败 %s:%d -> %s" % (config["host"], config["port"], exc))
        return 1

    SHUTDOWN_EVENT.clear()

    def shutdown(signum, _frame):
        log("收到信号 %s，正在关闭..." % signum)
        SHUTDOWN_EVENT.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, shutdown)
        except (ValueError, OSError):
            pass

    log("服务已就绪: http://%s:%d%s" % (config["host"], config["port"], config["mcp_path"]))
    try:
        httpd.serve_forever(poll_interval=0.3)
    finally:
        httpd.server_close()
        log("已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
