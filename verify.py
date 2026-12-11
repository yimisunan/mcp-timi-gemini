#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地验收脚本：对无状态 MCP 端点跑完协议与 5 个工具，并验证安全硬规则。

用法:
  python3 verify.py http://127.0.0.1:8765/s-xxxx/mcp
"""

import json
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

URL = sys.argv[1] if len(sys.argv) > 1 else None
FAILS = []
PASSES = []


def post(payload, expect_status=200, raw=False):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        URL,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, (body if raw else (json.loads(body) if body.strip() else None))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body) if body.strip() else None
        except json.JSONDecodeError:
            parsed = body
        return exc.code, parsed


def rpc(method, params=None, msg_id=1):
    payload = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        payload["params"] = params
    return post(payload)


def call_tool(name, arguments):
    status, body = rpc("tools/call", {"name": name, "arguments": arguments})
    if status != 200 or not isinstance(body, dict) or "result" not in body:
        return status, {"isError": True, "error": body}
    return status, body["result"]


def data_of(res):
    """取工具返回的结构化数据（优先 structuredContent，回退解析文本块）。"""
    if not isinstance(res, dict):
        return {}
    if isinstance(res.get("structuredContent"), dict):
        return res["structuredContent"]
    content = res.get("content") or []
    if content and content[0].get("type") == "text":
        try:
            parsed = json.loads(content[0]["text"])
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def check(label, condition, detail=""):
    if condition:
        PASSES.append(label)
        print("  PASS  %s" % label)
    else:
        FAILS.append("%s %s" % (label, detail))
        print("  FAIL  %s  %s" % (label, detail))


def main():
    if not URL:
        print("用法: python3 verify.py <endpoint-url>")
        return 2

    print("== 协议层")
    status, body = rpc("initialize", {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "verify", "version": "1.0"},
    }, 1)
    check("initialize 200", status == 200, "status=%s" % status)
    negotiated = (body or {}).get("result", {}).get("protocolVersion")
    check("initialize 回显协议版本", negotiated == "2025-06-18", "got=%r" % negotiated)
    caps = (body or {}).get("result", {}).get("capabilities", {})
    check("initialize 声明 tools 能力", "tools" in caps, "caps=%r" % caps)

    status, _ = post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    check("notifications/initialized 返回 202", status == 202, "status=%s" % status)

    status, body = rpc("ping", {}, 2)
    check("ping 200", status == 200 and body.get("result") == {}, "body=%r" % (body,))

    status, body = rpc("tools/list", {}, 3)
    tools = (body or {}).get("result", {}).get("tools", [])
    names = [tool.get("name") for tool in tools]
    check("tools/list 200", status == 200, "status=%s" % status)
    expected = [
        "list_dir",
        "read_file",
        "read_multiple_files",
        "write_file",
        "patch_file",
        "search_text",
        "move_file",
        "delete_file",
        "file_outline",
        "workspace_info",
    ]
    check("tools/list 含文件工具", all(n in names for n in expected), "got=%r" % (names,))
    exec_tools = ["run_shell", "job_output", "job_list", "job_kill", "job_clean"]
    check("tools/list 含执行工具", all(n in names for n in exec_tools), "got=%r" % (names,))
    check("全部工具带 inputSchema", all(isinstance(t.get("inputSchema"), dict) for t in tools))
    check("全部工具带 description", all(t.get("description") for t in tools))
    check("全部工具带 annotations", all(isinstance(t.get("annotations"), dict) and "readOnlyHint" in t.get("annotations", {}) for t in tools))

    status, body = rpc("resources/list", {}, 4)
    check("未知方法返回 -32601", (body or {}).get("error", {}).get("code") == -32601, "body=%r" % (body,))

    status, _ = post({"jsonrpc": "2.0", "id": 5, "method": "nope"})
    check("未知方法 HTTP 200", status == 200, "status=%s" % status)

    try:
        req = urllib.request.Request(URL, method="GET", headers={"Accept": "text/event-stream"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            ctype = resp.headers.get("Content-Type", "")
            check("GET 建立 SSE 通知通道",
                  resp.status == 200 and "text/event-stream" in ctype,
                  "status=%s ctype=%s" % (resp.status, ctype))
    except urllib.error.HTTPError as exc:
        check("GET 建立 SSE 通知通道", False, "status=%s" % exc.code)
    except Exception as exc:  # 读超时属于正常（流会挂着等心跳）
        check("GET 建立 SSE 通知通道", "timed out" in str(exc).lower(), str(exc))

    print("== 工具：write_file / read_file")
    probe_path = "_mcp_verify/probe.md"
    status, res = call_tool("write_file", {
        "path": probe_path,
        "content": "line one\nline two\nline three\nline four\n",
    })
    check("write_file 创建成功", status == 200 and data_of(res).get("created") is True, "res=%r" % (res,))

    status, res = call_tool("write_file", {"path": probe_path, "content": "appended\n", "mode": "append"})
    check("write_file append 成功", status == 200 and data_of(res).get("mode") == "append", "res=%r" % (res,))

    status, res = call_tool("read_file", {"path": probe_path, "start_line": 2, "end_line": 3})
    text = ""
    if isinstance(res, dict) and res.get("content"):
        text = res["content"][0]["text"]
    check("read_file 起止行读取", "line two" in text and "line three" in text, "text=%r" % text[:120])
    check("read_file 不越界", "line one" not in text and "line four" not in text, "text=%r" % text[:120])

    empty_path = "_mcp_verify/empty.txt"
    status, res = call_tool("write_file", {"path": empty_path, "content": ""})
    status_e, res_e = call_tool("read_file", {"path": empty_path})
    empty_data = data_of(res_e)
    check(
        "read_file 读取 0 字节空文件正常",
        status_e == 200 and not res_e.get("isError") and empty_data.get("total_lines") == 0 and empty_data.get("content") == "",
        "res=%r" % (res_e,),
    )

    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = [pool.submit(call_tool, "read_file", {"path": probe_path}) for _ in range(5)]
        results = [f.result() for f in futs]
    check(
        "并发 5 路 POST 读取稳定",
        all(st == 200 and not r.get("isError") and "line two" in data_of(r).get("content", "") for st, r in results),
        "results=%r" % ([(st, r.get("isError")) for st, r in results],),
    )

    status, res = call_tool("patch_file", {"path": probe_path, "old_text": "line three", "new_text": "LINE THREE"})
    payload = json.loads(res["content"][0]["text"]) if isinstance(res, dict) and res.get("content") else {}
    check("patch_file 精准替换", payload.get("replaced") == 1, "res=%r" % (payload,))
    check(
        "patch_file 返回 unified diff",
        "-line three" in payload.get("diff", "") and "+LINE THREE" in payload.get("diff", ""),
        "diff=%r" % (payload.get("diff", "")[:160],),
    )

    status, res = call_tool("patch_file", {"path": probe_path, "old_text": "line twoo", "new_text": "x"})
    err_text = res["content"][0]["text"] if isinstance(res, dict) and res.get("content") else ""
    check("patch_file 未命中报错", res.get("isError") is True, "res=%r" % (res,))
    check("patch_file 未命中含相近行提示", "相近片段" in err_text, "err=%r" % err_text[:200])

    batch_path = "_mcp_verify/batch.txt"
    call_tool("write_file", {"path": batch_path, "content": "alpha = 1\nbeta = 2\ngamma = 3\n"})
    status, res = call_tool("patch_file", {
        "path": batch_path,
        "edits": [
            {"old_text": "alpha = 1", "new_text": "alpha = 10"},
            {"old_text": "gamma = 3", "new_text": "gamma = 30"},
        ],
    })
    b_payload = data_of(res)
    check(
        "patch_file 批量 edits 成功",
        status == 200 and not res.get("isError") and b_payload.get("edits_applied") == 2 and b_payload.get("replaced") == 2,
        "res=%r" % (b_payload,),
    )

    status, res = call_tool("patch_file", {
        "path": batch_path,
        "edits": [
            {"old_text": "alpha = 10", "new_text": "alpha = 999"},
            {"old_text": "NOT_EXISTS_LINE", "new_text": "boom"},
        ],
    })
    _, after_fail = call_tool("read_file", {"path": batch_path})
    check(
        "patch_file 批量中途失败原子不落盘",
        res.get("isError") is True and "alpha = 10" in data_of(after_fail).get("content", ""),
        "res=%r content=%r" % (res, data_of(after_fail).get("content", "")),
    )

    crlf_path = "_mcp_verify/crlf.txt"
    call_tool("write_file", {"path": crlf_path, "content": "first\r\nsecond\r\nthird\r\n"})
    status, res = call_tool("patch_file", {
        "path": crlf_path,
        "old_text": "first\nsecond",
        "new_text": "FIRST\nSECOND",
    })
    c_payload = data_of(res)
    check(
        "patch_file 容错 CRLF/LF 换行差异",
        status == 200 and not res.get("isError") and c_payload.get("newline_normalized") is True,
        "res=%r" % (c_payload,),
    )

    print("== 工具：read_multiple_files / list_dir(tree) / move_file / delete_file")
    status, res = call_tool("read_multiple_files", {
        "paths": [probe_path, batch_path, "_mcp_verify/no_such_file.txt"],
        "with_line_numbers": True,
    })
    m_payload = data_of(res)
    check(
        "read_multiple_files 批量读取并隔离单条错误",
        status == 200 and m_payload.get("ok_count") == 2 and m_payload.get("error_count") == 1,
        "res=%r" % (m_payload,),
    )

    status, res = call_tool("list_dir", {"path": "_mcp_verify", "format": "tree", "max_depth": 3})
    t_payload = data_of(res)
    check(
        "list_dir 紧凑 tree 视图正常",
        status == 200 and t_payload.get("format") == "tree" and "probe.md" in t_payload.get("tree", "") and "entries" not in t_payload,
        "res=%r" % (t_payload,),
    )

    mv_src = "_mcp_verify/move_src.txt"
    mv_dst = "_mcp_verify/sub/move_dst.txt"
    call_tool("write_file", {"path": mv_src, "content": "move-me\n"})
    status, res = call_tool("move_file", {"src": mv_src, "dst": mv_dst})
    check("move_file 移动并自动建父目录", status == 200 and not res.get("isError") and data_of(res).get("dst") == mv_dst, "res=%r" % (res,))

    call_tool("write_file", {"path": mv_src, "content": "new-version\n"})
    status, res = call_tool("move_file", {"src": mv_src, "dst": mv_dst})
    check("move_file 默认禁止覆盖已存在目标", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("move_file", {"src": mv_src, "dst": mv_dst, "overwrite": True})
    check(
        "move_file overwrite=true 允许覆盖",
        status == 200 and not res.get("isError") and data_of(res).get("overwritten") is True,
        "res=%r" % (res,),
    )

    status, res = call_tool("delete_file", {"path": mv_dst})
    d_payload = data_of(res)
    trash_path = d_payload.get("trash_path", "")
    check(
        "delete_file 软删除移入 .mcp-trash",
        status == 200 and d_payload.get("soft_deleted") is True and trash_path.startswith(".mcp-trash/"),
        "res=%r" % (d_payload,),
    )

    status, res = call_tool("move_file", {"src": trash_path, "dst": mv_dst})
    check(
        "move_file 可从 .mcp-trash 恢复文件",
        status == 200 and not res.get("isError"),
        "res=%r" % (res,),
    )

    status, res = call_tool("delete_file", {"path": "."})
    check("delete_file 拒绝删除工作区根目录", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("delete_file", {"path": ".mcp-trash"})
    check("delete_file 拒绝删除 .mcp-trash 本身", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("move_file", {"src": "_mcp_verify", "dst": "_mcp_verify/sub/nested"})
    check("move_file 拒绝将目录移入自身子目录", res.get("isError") is True, "res=%r" % (res,))

    print("== 工具：list_dir / search_text")
    status, res = call_tool("list_dir", {"path": "."})
    payload = json.loads(res["content"][0]["text"]) if res.get("content") else {}
    names = [entry.get("name") for entry in payload.get("entries", [])]
    check("list_dir 列出根目录", "_mcp_verify" in names, "names=%r" % (names,))
    check("list_dir 过滤 .git/.nomedia", ".nomedia" not in names and ".git" not in names, "names=%r" % (names,))

    status, res = call_tool("search_text", {"query": "LINE THREE", "path": "_mcp_verify", "file_glob": "*.md", "context_lines": 1})
    payload = json.loads(res["content"][0]["text"]) if res.get("content") else {}
    check("search_text 命中", payload.get("match_count", 0) >= 1, "res=%r" % (payload,))
    check(
        "search_text 优先使用 ripgrep 且返回上下文",
        payload.get("engine") == "rg" and bool((payload.get("matches") or [{}])[0].get("context")),
        "res=%r" % (payload,),
    )

    status, res = call_tool("search_text", {"query": "line\\s+two", "is_regex": True, "path": "_mcp_verify"})
    payload = json.loads(res["content"][0]["text"]) if res.get("content") else {}
    check("search_text 正则模式", payload.get("match_count", 0) >= 1, "res=%r" % (payload,))

    status, res = call_tool("search_text", {"query": "line(?=\\s+two)", "is_regex": True, "path": "_mcp_verify"})
    fb_payload = data_of(res)
    check(
        "search_text 前瞻正则自动回退 Python 引擎",
        status == 200 and fb_payload.get("engine") == "python" and fb_payload.get("match_count", 0) >= 1,
        "res=%r" % (fb_payload,),
    )

    call_tool("write_file", {"path": "_mcp_verify/.gitignore", "content": "ignored_by_git.txt\n"})
    call_tool("write_file", {"path": "_mcp_verify/ignored_by_git.txt", "content": "GITIGNORE_UNIQUE_TOKEN\n"})
    call_tool("write_file", {"path": "_mcp_verify/visible_by_git.txt", "content": "GITIGNORE_UNIQUE_TOKEN\n"})
    status, res = call_tool("search_text", {"query": "GITIGNORE_UNIQUE_TOKEN", "path": "_mcp_verify"})
    gi_paths = [m.get("path", "") for m in data_of(res).get("matches", [])]
    check(
        "search_text 默认尊重 .gitignore",
        any("visible_by_git.txt" in p for p in gi_paths) and not any("ignored_by_git.txt" in p for p in gi_paths),
        "paths=%r" % (gi_paths,),
    )
    status, res = call_tool(
        "search_text",
        {"query": "GITIGNORE_UNIQUE_TOKEN", "path": "_mcp_verify", "respect_gitignore": False},
    )
    all_paths = [m.get("path", "") for m in data_of(res).get("matches", [])]
    check(
        "search_text respect_gitignore=false 可搜忽略文件",
        any("ignored_by_git.txt" in p for p in all_paths),
        "paths=%r" % (all_paths,),
    )

    print("== 工具：file_outline / workspace_info")
    py_sample = "_mcp_verify/sample.py"
    call_tool("write_file", {
        "path": py_sample,
        "content": (
            "class Demo:\n"
            "    def run(self, x):\n"
            "        return x + 1\n\n"
            "async def fetch_data(url, timeout=5):\n"
            "    return url\n"
        ),
    })
    status, res = call_tool("file_outline", {"path": py_sample})
    py_out = data_of(res)
    py_names = [s.get("name") for s in py_out.get("symbols", [])]
    check(
        "file_outline Python AST 解析类与函数",
        status == 200 and py_out.get("language") == "python" and py_names == ["Demo", "run", "fetch_data"],
        "res=%r" % (py_out,),
    )

    js_sample = "_mcp_verify/sample.js"
    call_tool("write_file", {
        "path": js_sample,
        "content": (
            "// function ignoredComment() {}\n"
            "export class App {}\n"
            "export async function startServer(port) { return port; }\n"
            "const helper = (a, b) => a + b;\n"
        ),
    })
    status, res = call_tool("file_outline", {"path": js_sample})
    js_out = data_of(res)
    js_names = [s.get("name") for s in js_out.get("symbols", [])]
    check(
        "file_outline JS 提取导出/函数且跳过注释",
        status == 200 and js_out.get("language") == "javascript" and js_names == ["App", "startServer", "helper"],
        "res=%r" % (js_out,),
    )

    md_sample = "_mcp_verify/sample.md"
    call_tool("write_file", {
        "path": md_sample,
        "content": (
            "# Title One\n"
            "```python\n"
            "# not a heading\n"
            "```\n"
            "## Section Two\n"
        ),
    })
    status, res = call_tool("file_outline", {"path": md_sample})
    md_out = data_of(res)
    md_names = [s.get("name") for s in md_out.get("symbols", [])]
    check(
        "file_outline Markdown 提取标题并跳过代码块",
        status == 200 and md_out.get("language") == "markdown" and md_names == ["Title One", "Section Two"],
        "res=%r" % (md_out,),
    )

    status, res = call_tool("workspace_info", {})
    ws_out = data_of(res)
    check(
        "workspace_info 返回工作区、版本与工具链摘要",
        status == 200
        and not res.get("isError")
        and ws_out.get("server", {}).get("tools_count") == 15
        and bool(ws_out.get("workspace", {}).get("path"))
        and ws_out.get("toolchain", {}).get("rg") is True,
        "res=%r" % (ws_out,),
    )

    print("== 安全硬规则")
    status, res = call_tool("read_file", {"path": "../../etc/passwd"})
    check("拒绝 ../ 目录穿越", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("read_file", {"path": "/etc/passwd"})
    check("拒绝绝对路径越界", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("write_file", {"path": ".env", "content": "x"})
    check("拒绝写 .env", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("write_file", {"path": "_mcp_verify/.env.local", "content": "x"})
    check("拒绝写 .env.local", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("write_file", {"path": "_mcp_verify/.env.example", "content": "PORT=8765\n"})
    check("白名单放行 .env.example", status == 200 and not res.get("isError"), "res=%r" % (res,))

    status, res = call_tool("write_file", {"path": "a/server.key", "content": "x"})
    check("拒绝 *.key", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("write_file", {"path": "certs/client.pem", "content": "x"})
    check("拒绝 *.pem", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("write_file", {"path": "conf/app_secret.json", "content": "x"})
    check("拒绝 *secret*", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("write_file", {"path": ".git/config", "content": "x"})
    check("拒绝 .git 内部路径", res.get("isError") is True, "res=%r" % (res,))

    status, res = call_tool("list_dir", {"path": ".."})
    check("list_dir 拒绝越界", res.get("isError") is True, "res=%r" % (res,))

    print("== 清理")
    status, res = call_tool("write_file", {"path": "_mcp_verify/cleanup.txt", "content": "x"})
    cleanup_ok = status == 200
    check("清理用写入正常", cleanup_ok)

    print()
    print("PASS=%d FAIL=%d" % (len(PASSES), len(FAILS)))
    if FAILS:
        for item in FAILS:
            print("  ! %s" % item)
        return 1
    print("ALL_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
