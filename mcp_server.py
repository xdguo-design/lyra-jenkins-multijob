#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mcp_server.py —— hip-console MCP Server (stdio JSON-RPC 2.0)

零额外依赖（仅需 Python 标准库 + requests），可直接挂载到任意 MCP 客户端
（Antigravity / Claude Desktop / Cursor / VS Code 等）：

  python mcp_server.py                    # 默认使用第一个已配置 Jenkins 凭据的账号
  python mcp_server.py --user <用户名>    # 或设环境变量 HIP_USER=<用户名>

暴露工具：
  - list_projects   列出维护的项目与阶段/节点结构
  - create_project  创建新项目（可带节点列表）
  - build_project   按项目配置的阶段（串行/并行/子项目展开）构建项目
  - list_nodes      列出当前账号在 Jenkins 上可见的节点
  - get_build_log   拉取指定 job 的构建 console 日志
"""
import argparse
import concurrent.futures
import json
import os
import re
import sys
import time
from urllib.parse import urlparse

import requests

from server import (
    DISCOVER_TREE,
    JENKINS_URL,
    STORE,
    drop_session,
    flatten_jobs,
    job_url,
    session_for,
)


def _pick_user(explicit_user=""):
    u = (explicit_user or os.environ.get("HIP_USER") or "").strip()
    if u:
        return u
    # 默认选第一个有 Jenkins token 的用户
    for name, rec in (STORE.users or {}).items():
        if (rec.get("jenkins") or {}).get("token"):
            return name
    users = list((STORE.users or {}).keys())
    return users[0] if users else ""


def _jenkins_ctx(user):
    rec = STORE.get(user) or {}
    j = rec.get("jenkins") or {}
    prof = STORE.load_profile(user)
    base = (j.get("base") or prof.get("base") or STORE.get_base(JENKINS_URL)).rstrip("/")
    ju = j.get("user") or user
    jt = j.get("token") or ""
    if not ju or not jt:
        raise RuntimeError(f"账号「{user or '未指定'}」未配置 Jenkins 凭据，请先在网页控制台登录一次")
    return base, ju, jt, prof


def _expand_plan(pid, projects_by_id, seen=()):
    if pid in seen or pid not in projects_by_id:
        return []
    out = []
    for it in projects_by_id[pid].get("items", []):
        if it.get("t") == "proj":
            out.extend(_expand_plan(it.get("id", ""), projects_by_id, seen + (pid,)))
        elif (it.get("name") or "").strip() and not it.get("sub"):
            out.append(dict(it))
    return out


def _group_stages(flat):
    stages = []
    for j in flat:
        if j.get("par") and stages:
            stages[-1].append(j)
        else:
            stages.append([j])
    return stages


def _parse_params(s):
    out = {}
    for kv in str(s or "").split(","):
        if "=" in kv:
            k, v = kv.split("=", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def _trigger_and_wait(base, ju, jt, job_item, wait=True):
    name = job_item["name"].strip()
    params = _parse_params(job_item.get("params"))
    tries = 1 + int(job_item.get("retry") or 0)
    s, crumb = session_for(base, ju, jt)
    headers = {"Jenkins-Crumb": crumb} if crumb else {}

    last_res = None
    last_num = None
    for attempt in range(1, tries + 1):
        # 记下触发前 lastBuild 号基线
        baseline = 0
        try:
            rb = s.get(job_url(base, name) + "/lastBuild/api/json?tree=number", timeout=10)
            if rb.ok:
                baseline = int((rb.json() or {}).get("number") or 0)
        except Exception:
            pass

        def fire(use_params=True):
            if params and use_params:
                return s.post(job_url(base, name) + "/buildWithParameters",
                              data=params, headers=headers, timeout=20, allow_redirects=False)
            return s.post(job_url(base, name) + "/build",
                          headers=headers, timeout=20, allow_redirects=False)

        r = fire()
        if r.status_code == 400 and params:
            r = fire(use_params=False)
        if r.status_code in (401, 403) and crumb:
            drop_session(base, ju, jt)
            s, crumb = session_for(base, ju, jt)
            headers["Jenkins-Crumb"] = crumb
            r = fire()
        if r.status_code not in (200, 201, 302):
            raise RuntimeError(f"{name} 触发失败 HTTP {r.status_code}: {(r.text or '')[:200]}")

        loc = r.headers.get("Location", "")
        if not wait:
            return {"job": name, "status": "TRIGGERED", "queue": loc}

        # 等待队列分配 executor
        build_num = None
        if loc and "/queue/item/" in loc:
            pu = urlparse(loc)
            pq = (pu.path or "") + (("?" + pu.query) if pu.query else "")
            if re.search(r"/queue/item/\d+/?$", pq):
                pq = pq.rstrip("/") + "/api/json"
            qurl = base + pq if pq.startswith("/") else loc
            for _ in range(240):
                rq = s.get(qurl, timeout=15)
                try:
                    qd = rq.json()
                except ValueError:
                    qd = {"gone": True}
                ex = qd.get("executable") or {}
                if ex.get("number"):
                    build_num = ex["number"]
                    break
                if qd.get("cancelled"):
                    raise RuntimeError(f"{name} 在队列中被取消")
                if qd.get("gone") or not rq.ok:
                    rb2 = s.get(job_url(base, name) + "/lastBuild/api/json?tree=number", timeout=10)
                    if rb2.ok:
                        n2 = int((rb2.json() or {}).get("number") or 0)
                        if n2 > baseline:
                            build_num = n2
                            break
                time.sleep(1.5)

        bref = str(build_num) if build_num else "lastBuild"
        for _ in range(600):
            rs = s.get(job_url(base, name) + f"/{bref}/api/json?tree=number,result,building,duration", timeout=15)
            if rs.ok:
                sd = rs.json() or {}
                last_num = sd.get("number")
                if not sd.get("building"):
                    last_res = sd.get("result") or "UNKNOWN"
                    dur = round((sd.get("duration") or 0) / 1000.0, 1)
                    if last_res == "SUCCESS":
                        return {"job": name, "build": last_num, "result": last_res, "duration_s": dur}
                    break
            time.sleep(2.5)
        if attempt < tries:
            time.sleep(3)

    return {"job": name, "build": last_num, "result": last_res or "TIMEOUT"}


def tool_list_projects(user, args):
    prof = STORE.load_profile(user)
    projects = prof.get("projects") or []
    by_id = {p["id"]: p for p in projects}
    out = []
    for p in projects:
        flat = _expand_plan(p["id"], by_id)
        stages = _group_stages(flat)
        out.append({
            "id": p["id"],
            "name": p["name"],
            "node_count": len(flat),
            "stages": [[j["name"] for j in stg] for stg in stages],
        })
    return {"user": user, "projects": out}


def tool_create_project(user, args):
    name = (args.get("name") or "").strip()
    if not name:
        raise ValueError("name 不能为空")
    items = args.get("items") or []
    prof = STORE.load_profile(user)
    projects = prof.get("projects") or []
    pid = "p" + hex(int(time.time() * 1000))[2:]
    proj = {
        "id": pid,
        "name": name,
        "items": [{"t": "job", "name": str(x).strip(), "params": "", "retry": 0} for x in items if str(x).strip()],
    }
    projects.append(proj)
    prof["projects"] = projects
    STORE.save_profile(user, prof)
    return {"ok": True, "project": {"id": pid, "name": name, "node_count": len(proj["items"])}}


def tool_build_project(user, args):
    query = (args.get("project") or "").strip()
    if not query:
        raise ValueError("project（项目名称或 ID）不能为空")
    wait = args.get("wait", True)
    stop_on_fail = args.get("stop_on_fail", True)

    base, ju, jt, prof = _jenkins_ctx(user)
    projects = prof.get("projects") or []
    by_id = {p["id"]: p for p in projects}

    target = by_id.get(query)
    if not target:
        exact = [p for p in projects if (p.get("name") or "").strip().lower() == query.lower()]
        if len(exact) == 1:
            target = exact[0]
        else:
            fuzzy = [p for p in projects if query.lower() in (p.get("name") or "").lower()]
            if len(fuzzy) == 1:
                target = fuzzy[0]
            elif len(fuzzy) > 1:
                raise RuntimeError("匹配到多个项目，请明确名称：" + "、".join(p["name"] for p in fuzzy))
            else:
                raise RuntimeError(f"未找到项目「{query}」")

    flat = _expand_plan(target["id"], by_id)
    if not flat:
        raise RuntimeError(f"项目「{target['name']}」没有可执行的节点")
    stages = _group_stages(flat)

    stage_results = []
    aborted = False
    for idx, stg in enumerate(stages, 1):
        if len(stg) == 1:
            res = _trigger_and_wait(base, ju, jt, stg[0], wait=wait)
            stg_out = [res]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(stg))) as ex:
                stg_out = list(ex.map(lambda j: _trigger_and_wait(base, ju, jt, j, wait=wait), stg))
        stage_results.append({"stage": idx, "results": stg_out})
        if wait and stop_on_fail and any(r.get("result") != "SUCCESS" for r in stg_out):
            aborted = True
            break

    return {
        "project": target["name"],
        "project_id": target["id"],
        "wait": wait,
        "stopped_on_fail": aborted,
        "stages": stage_results,
    }


def tool_list_nodes(user, args):
    kw = (args.get("keyword") or "").strip().lower()
    base, ju, jt, _ = _jenkins_ctx(user)
    s, _ = session_for(base, ju, jt)
    r = s.get(base + "/api/json" + DISCOVER_TREE, timeout=25)
    r.raise_for_status()
    jobs = []
    flatten_jobs(r.json().get("jobs"), "", jobs)
    if kw:
        terms = kw.split()
        jobs = [j for j in jobs if all(t in f"{j['name']} {j['folder']}".lower() for t in terms)]
    return {"total": len(jobs), "nodes": jobs[:100]}


def tool_get_build_log(user, args):
    job = (args.get("job") or "").strip()
    build = str(args.get("build") or "lastBuild").strip() or "lastBuild"
    tail_chars = int(args.get("tail_chars") or 8000)
    if not job:
        raise ValueError("job 不能为空")
    base, ju, jt, _ = _jenkins_ctx(user)
    s, _ = session_for(base, ju, jt)
    r = s.get(job_url(base, job) + f"/{build}/consoleText", timeout=20)
    r.raise_for_status()
    txt = r.text or ""
    if len(txt) > tail_chars:
        txt = "…（前文已截断）\n" + txt[-tail_chars:]
    return {"job": job, "build": build, "log": txt}


TOOLS = [
    {
        "name": "list_projects",
        "description": "列出 hip-console 中当前账号维护的全部发布项目及其阶段/节点结构",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "create_project",
        "description": "在 hip-console 中创建一个新的发布项目（可附带 Jenkins 节点列表）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "项目名称"},
                "items": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选，加入该项目的 Jenkins job 全路径列表",
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "build_project",
        "description": "按维护项目的编排顺序与阶段（串行/并行/子项目展开）触发 Jenkins 构建",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "要构建的项目名称或项目 ID"},
                "wait": {"type": "boolean", "description": "是否等待整条链路构建完成，默认 true"},
                "stop_on_fail": {"type": "boolean", "description": "某阶段失败时是否中止后续阶段，默认 true"},
            },
            "required": ["project"],
        },
    },
    {
        "name": "list_nodes",
        "description": "列出当前 Jenkins 账号有权限访问的节点（job）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "可选，按名称或文件夹关键字过滤"},
            },
        },
    },
    {
        "name": "get_build_log",
        "description": "获取指定 Jenkins job 的构建控制台日志",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job": {"type": "string", "description": "Jenkins job 名称或全路径"},
                "build": {"type": "string", "description": "构建号，默认 lastBuild"},
                "tail_chars": {"type": "integer", "description": "最多返回末尾字符数，默认 8000"},
            },
            "required": ["job"],
        },
    },
]

HANDLERS = {
    "list_projects": tool_list_projects,
    "create_project": tool_create_project,
    "build_project": tool_build_project,
    "list_nodes": tool_list_nodes,
    "get_build_log": tool_get_build_log,
}


def _send(obj):
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def main():
    ap = argparse.ArgumentParser(description="hip-console MCP Server (stdio)")
    ap.add_argument("--user", default="", help="使用的 hip-console 账号名")
    args = ap.parse_args()
    user = _pick_user(args.user)

    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        # Notification（无 id）无需回包
        if req_id is None:
            continue

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hip-console-mcp", "version": "1.0.0"},
                },
            })
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tname = params.get("name")
            targs = params.get("arguments") or {}
            fn = HANDLERS.get(tname)
            if not fn:
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"未知工具: {tname}"}], "isError": True},
                })
                continue
            try:
                res = fn(user, targs)
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]},
                })
            except Exception as e:
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"执行失败: {e}"}], "isError": True},
                })
        else:
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })


if __name__ == "__main__":
    main()
