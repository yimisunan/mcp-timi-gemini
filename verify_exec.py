#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行层验收：验证 run_shell / job_output / job_list / job_kill / job_clean 与取消、超时、并发。

用法: python3 verify_exec.py <endpoint-url>
"""

import json
import sys
import time
import urllib.error
import urllib.request

URL = sys.argv[1] if len(sys.argv) > 1 else None
FAILS = []
PASSES = []


def call(name, arguments):
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        URL, data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=95) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("HTTP %s: %s" % (exc.code, exc.read().decode("utf-8", "replace")))
    return body["result"]


def data_of(result):
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    content = result.get("content") or []
    if content:
        return json.loads(content[0]["text"])
    return {}


def check(label, condition, detail=""):
    if condition:
        PASSES.append(label)
        print("  PASS  %s" % label)
    else:
        FAILS.append(label)
        print("  FAIL  %s  %s" % (label, detail))


def poll_until(job_id, deadline_seconds, wait=25):
    end = time.time() + deadline_seconds
    last = {}
    while time.time() < end:
        last = data_of(call("job_output", {"job_id": job_id, "wait_seconds": wait, "tail_lines": 100}))
        if last.get("status") != "running":
            return last
    return last


def main():
    if not URL:
        print("用法: python3 verify_exec.py <endpoint-url>")
        return 2

    print("== 基本执行")
    started = time.time()
    result = data_of(call("run_shell", {"command": "echo HELLO; pwd"}))
    elapsed = time.time() - started
    check("短命令同步返回输出", "HELLO" in result.get("output", ""), "output=%r" % result.get("output"))
    check("短命令退出码为 0", result.get("exit_code") == 0, "exit=%r" % result.get("exit_code"))
    check("短命令耗时合理", elapsed < 20, "elapsed=%.1fs" % elapsed)

    print("== 退出码传播")
    result = data_of(call("run_shell", {"command": "exit 42"}))
    if result.get("status") == "running":
        result = poll_until(result["job_id"], 30)
    check("非零退出码被记录", result.get("exit_code") == 42, "exit=%r status=%r" % (result.get("exit_code"), result.get("status")))
    check("失败状态标记正确", result.get("status") == "failed", "status=%r" % result.get("status"))

    print("== stderr 合并")
    result = data_of(call("run_shell", {"command": "echo OUT; echo ERR >&2"}))
    if result.get("status") == "running":
        result = poll_until(result["job_id"], 30)
    output = result.get("output", "")
    check("stdout 与 stderr 都收到", "OUT" in output and "ERR" in output, "output=%r" % output)

    print("== 长命令异步 + 轮询")
    started = time.time()
    result = data_of(call("run_shell", {"command": "sleep 45; echo ASYNC_DONE", "timeout_seconds": 120}))
    submit_elapsed = time.time() - started
    check("长命令立即返回 running", result.get("status") == "running", "status=%r" % result.get("status"))
    check("提交不被隧道超时阻塞", submit_elapsed < 30, "elapsed=%.1fs" % submit_elapsed)
    job_id = result.get("job_id")
    check("返回了 job_id", bool(job_id))

    final = poll_until(job_id, 120)
    check("轮询拿到最终结果", final.get("status") == "done", "status=%r" % final.get("status"))
    check("长命令输出完整", "ASYNC_DONE" in final.get("tail", ""), "tail=%r" % final.get("tail"))

    print("== cwd 生效")
    result = data_of(call("run_shell", {"command": "pwd", "cwd": "."}))
    if result.get("status") == "running":
        result = poll_until(result["job_id"], 30)
    check("cwd 落在工作区内", "/storage/emulated/0/" in result.get("output", "") or result.get("cwd", "").startswith("/storage"), "output=%r" % result.get("output"))

    print("== 工作区越界拒绝")
    result = call("run_shell", {"command": "pwd", "cwd": "../../etc"})
    check("cwd 越界被拒绝", result.get("isError") is True, "result=%r" % result)

    print("== 超时强制结束")
    result = data_of(call("run_shell", {"command": "sleep 300", "timeout_seconds": 3}))
    job_id = result.get("job_id")
    final = poll_until(job_id, 40, wait=5)
    check("超时任务被标记", final.get("status") == "timeout", "status=%r" % final.get("status"))

    print("== 主动结束")
    result = data_of(call("run_shell", {"command": "sleep 300", "timeout_seconds": 600}))
    job_id = result.get("job_id")
    killed = data_of(call("job_kill", {"job_id": job_id}))
    check("job_kill 生效", killed.get("killed") is True and killed.get("status") != "running", "res=%r" % killed)

    print("== 多字节中文跨块输出")
    result = data_of(call("run_shell", {"command": "python3 -c \"print('中文测试边界' * 1500 + 'END_MARK')\""}))
    if result.get("status") == "running":
        result = poll_until(result["job_id"], 30)
    zh_out = result.get("output", result.get("tail", ""))
    check("长中文跨 4KB 块无乱码", "\ufffd" not in zh_out and "END_MARK" in zh_out, "len=%d" % len(zh_out))

    print("== 任务列表与清理")
    listing = data_of(call("job_list", {}))
    check("job_list 返回任务", listing.get("count", 0) >= 3, "count=%r" % listing.get("count"))
    check("列表里有已经结束的任务", listing.get("running", 0) == 0, "running=%r" % listing.get("running"))
    jobs_items = listing.get("jobs") or []
    check(
        "job_list 仅返回摘要防爆上下文",
        bool(jobs_items) and all("tail_preview" in j and "output" not in j for j in jobs_items),
        "keys=%r" % (list(jobs_items[0].keys()) if jobs_items else []),
    )

    cleaned = data_of(call("job_clean", {}))
    check("job_clean 清掉已结束任务", cleaned.get("remaining") == 0, "res=%r" % cleaned)

    print("== 并发上限")
    ids = []
    for _ in range(3):
        result = data_of(call("run_shell", {"command": "sleep 25", "timeout_seconds": 60}))
        if result.get("job_id"):
            ids.append(result["job_id"])
    check("可同时提交多个任务", len(ids) == 3, "ids=%r" % ids)
    for job_id in ids:
        call("job_kill", {"job_id": job_id})

    print("== 不存在的任务")
    result = call("job_output", {"job_id": "does-not-exist"})
    check("未知 job_id 返回错误", result.get("isError") is True, "result=%r" % result)

    print()
    print("PASS=%d FAIL=%d" % (len(PASSES), len(FAILS)))
    if FAILS:
        for item in FAILS:
            print("  ! %s" % item)
        return 1
    print("ALL_EXEC_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
