#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hip-console —— 多人 Jenkins 发布控制台

启动：python server.py            （默认 http://127.0.0.1:8899）
      python server.py --port 9000 --host 0.0.0.0

页面里「设置」处维护 Jenkins 地址 / 用户名 / API Token：
  · 每个人一个控制台账号，登录后只看到自己的节点与执行路径
  · 自己的 Jenkins 凭据独立存（加密哈希不落明文 token 在页面）
  · 自己拖拽排序、自己填参数，互不干扰
"""
import argparse
import json
import os
import threading
import time
import webbrowser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

import re
import requests

from store import Store
from ai_assistant import local_ai_chat, llm_ai_chat

JENKINS_URL = os.environ.get("JENKINS_URL", "http://192.168.16.170:8080").rstrip("/")
ROOT = os.path.dirname(os.path.abspath(__file__))
UA = "hip-console/2.0"


def job_url(base, job):
    """job 支持文件夹路径：team-a/cf-ibp-as → base/job/team-a/job/cf-ibp-as"""
    segs = [quote(s, safe="") for s in str(job).split("/") if s]
    return base + "/job/" + "/job/".join(segs)


# 递归 tree：展开 4 层文件夹，命中绝大多数组织结构
DISCOVER_TREE = ("?tree=jobs[name,color,buildable,"
                 "lastBuild[number,result,building,timestamp],"
                 "jobs[name,color,buildable,"
                 "lastBuild[number,result,building,timestamp],"
                 "jobs[name,color,buildable,"
                 "lastBuild[number,result,building,timestamp],"
                 "jobs[name,color,buildable,"
                 "lastBuild[number,result,building,timestamp]]]]]")


def flatten_jobs(nodes, prefix, out):
    """把文件夹树拍平：folder 里的 job 生成 path（team-a/cf-ibp-as）+ label（cf-ibp-as）"""
    for j in nodes or []:
        name = j.get("name")
        if not name:
            continue
        path = f"{prefix}/{name}" if prefix else name
        children = j.get("jobs")
        if children:
            flatten_jobs(children, path, out)   # 文件夹：只展开，不作为节点列出
            continue
        lb = j.get("lastBuild") or {}
        out.append({
            "name": path,
            "label": name,
            "folder": prefix or "",
            "color": j.get("color"),
            "buildable": j.get("buildable", True),
            "lastBuild": {
                "number": lb.get("number"),
                "result": lb.get("result"),
                "building": lb.get("building"),
                "timestamp": lb.get("timestamp"),
            } if lb else None,
        })
COOKIE = "hipsid"

STORE = Store(os.environ.get("HIP_DATA", ROOT))

# (base, user, token) -> {s: requests.Session, crumb, ts}
_sessions = {}
_lock = threading.Lock()
_boot = {"base": JENKINS_URL}


def session_for(base, user, token):
    """复用 (base, user, token) 对应的 requests.Session 和 CSRF crumb。"""
    key = (base, user, token)
    with _lock:
        ent = _sessions.get(key)
    if ent and time.time() - ent["ts"] < 1800:
        return ent["s"], ent["crumb"]

    s = requests.Session()
    s.headers["User-Agent"] = UA
    s.auth = (user, token)
    crumb = ""
    try:
        r = s.get(base + "/crumbIssuer/api/json", timeout=10)
        if r.ok:
            crumb = (r.json() or {}).get("crumb", "")
    except Exception:
        pass
    with _lock:
        _sessions[key] = {"s": s, "crumb": crumb, "ts": time.time()}
    return s, crumb


def drop_session(base, user, token):
    with _lock:
        _sessions.pop((base, user, token), None)


def clear_sessions():
    with _lock:
        _sessions.clear()


class Handler(BaseHTTPRequestHandler):
    server_version = "hip-console"

    # ---------- 基础工具 ----------
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _html(self, code, body, extra=None):
        return self._send(code, body, "text/html; charset=utf-8", extra)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8") if n else "{}"
        try:
            return json.loads(raw or "{}")
        except Exception:
            return {}

    def _sid(self):
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie") or "")
        except Exception:
            return None
        m = c.get(COOKIE)
        return m.value if m else None

    def _me(self):
        """当前登录用户名字，未登录返回 None。"""
        return STORE.who(self._sid())

    def _jenkins(self, me):
        """取当前用户的 Jenkins (base, user, token)。"""
        u = STORE.get(me) or {}
        j = u.get("jenkins") or {}
        prof = STORE.load_profile(me)
        base = (j.get("base") or prof.get("base") or STORE.get_base(_boot["base"])).rstrip("/")
        return base, j.get("user", ""), j.get("token", "")

    @staticmethod
    def _jenkins_login(base, user, token):
        """用 Jenkins 本身校验用户名 + API Token（或密码）。返回 (ok, 原因, 版本)。"""
        base = (base or "").strip().rstrip("/")
        user = (user or "").strip()
        if not base or not user or not (token or "").strip():
            return False, "Jenkins 地址、用户名、密码都要填", ""
        try:
            s = requests.Session()
            s.headers["User-Agent"] = UA
            s.auth = (user, token.strip())
            # 关键：Jenkins 的 whoAmI 对匿名请求也返回 200（name=anonymous），
            # 所以必须比对返回的 name 是否就是提交的用户名，否则错凭据会被当成有效。
            r = s.get(base + "/whoAmI/api/json", timeout=10)
            ver = r.headers.get("X-Jenkins", "") or ""
            if r.status_code in (401, 403):
                return False, "Jenkins 用户名或密码不正确", ver
            if r.ok:
                try:
                    who = (r.json() or {}).get("name") or ""
                except Exception:
                    who = ""
                if (who or "").strip().lower() == user.lower():
                    return True, "", ver
                if not who or who.strip().lower() == "anonymous":
                    return False, "Jenkins 用户名或密码不正确", ver
                return False, f"Jenkins 返回的身份是 {who}，与填写的 {user} 不一致", ver
            # 老版本 Jenkins 无 whoAmI：用需要认证的接口判断
            r2 = s.get(base + "/api/json?tree=mode", timeout=10)
            if r2.status_code in (401, 403):
                return False, "Jenkins 用户名或密码不正确", ver
            if not r2.ok:
                return False, f"Jenkins 返回 {r2.status_code}，凭据可能不正确", ver
            return True, "", ver
        except Exception as e:
            return False, f"连不上 Jenkins：{e}", ""

    def _need_auth(self, r):
        if r.status_code == 401:
            return {"error": "auth", "status": 401,
                    "detail": "Jenkins 用户名或 API Token 不正确"}
        if r.status_code == 403:
            return {"error": "forbidden", "status": 403,
                    "detail": "你的 Jenkins 账号没有该 job 的权限"}
        return None

    # ---------- 路由 ----------
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        q = parse_qs(u.query)

        if path in ("/", "/index.html"):
            return self._send_file("index.html", "text/html; charset=utf-8")
        if path == "/api/ping":
            url = (q.get("url") or [STORE.get_base(_boot["base"])])[0].rstrip("/")
            try:
                r = requests.get(url + "/login", timeout=8)
                return self._send(200, {"ok": True, "url": url,
                                        "version": r.headers.get("X-Jenkins", "?"),
                                        "status": r.status_code})
            except Exception as e:
                return self._send(200, {"ok": False, "url": url, "error": str(e)})

        if path == "/api/session":
            me = self._me()
            if not me:
                return self._send(200, {"logged_in": False})
            uu = STORE.get(me) or {}
            j = uu.get("jenkins") or {}
            return self._send(200, {
                "logged_in": True, "user": me,
                "display": me,
                "is_admin": bool(uu.get("admin")),
                "jenkins_user": j.get("user", "") or me,
                "has_token": bool(j.get("token")),
                "base": (j.get("base") or (STORE.load_profile(me)).get("base")
                         or STORE.get_base(_boot["base"])),
            })

        if not path.startswith("/api/"):
            return self._send(404, {"error": "not found"})

        if path == "/api/settings/base":
            # 未登录也能读当前地址：登录页要显示它
            return self._send(200, {"base": STORE.get_base(_boot["base"])})

        me = self._me()
        if not me:
            return self._send(401, {"error": "login", "detail": "未登录"})

        if path == "/api/profile":
            prof = STORE.load_profile(me)
            base, ju, jt = self._jenkins(me)
            prof["base"] = base
            prof["jenkins_user"] = ju
            prof["has_token"] = bool(jt)
            return self._send(200, prof)

        if path == "/api/users":
            uu = STORE.get(me) or {}
            if not uu.get("admin"):
                return self._send(403, {"error": "只有管理员可看用户列表"})
            return self._send(200, {"users": STORE.list_users()})

        if path == "/api/ai/config":
            cfg = STORE.get_ai_cfg()
            return self._send(200, {"url": cfg["url"], "model": cfg["model"], "has_key": bool(cfg["key"])})

        base, ju, jt = self._jenkins(me)
        if not ju or not jt:
            return self._send(401, {"error": "nocred", "detail": "还没配置 Jenkins 用户名/API Token"})

        s, crumb = session_for(base, ju, jt)

        if path == "/api/discover":
            # 列出当前 Jenkins 凭据「可见」的节点（job）——递归展开文件夹，
            # 文件夹里的 job 以 path 形式返回（team-a/cf-ibp-as），权限不同的账号清单天然不同
            view = (q.get("view") or [""])[0].strip()
            target = f"{base}/view/{quote(view, safe='')}/api/json" if view else f"{base}/api/json"
            try:
                r = s.get(target + DISCOVER_TREE, timeout=25)
                na = self._need_auth(r)
                if na:
                    return self._send(na["status"], na)
                jobs = []
                flatten_jobs(r.json().get("jobs"), "", jobs)
                return self._send(200, {"base": base, "view": view,
                                        "jenkins_user": ju, "jobs": jobs})
            except Exception as e:
                return self._send(500, {"error": str(e)})

        if path == "/api/jobs":
            names = [n.strip() for n in (q.get("names") or [""])[0].split(",") if n.strip()]
            out = []
            for name in names:
                try:
                    r = s.get(job_url(base, name) + "/api/json"
                              "?tree=name,url,color,buildable,"
                              "lastBuild[number,result,timestamp,duration,building],"
                              "property[parameterDefinitions[name,type]]",
                              timeout=15)
                    if r.status_code == 404:
                        out.append({"name": name, "missing": True})
                        continue
                    if r.status_code == 403:
                        # 该用户在这条 job 上无权限：单独标记，不影响其它 job
                        out.append({"name": name, "forbidden": True})
                        continue
                    na = self._need_auth(r)
                    if na:
                        return self._send(na["status"], na)
                    d = r.json()
                    d["name"] = name       # 回填完整 path，前端按 path 对齐任务列表
                    d["path"] = name
                    params = []
                    for prop in d.get("property") or []:
                        for pd in prop.get("parameterDefinitions") or []:
                            params.append(pd.get("name"))
                    d["paramNames"] = params
                    out.append(d)
                except Exception as e:
                    out.append({"name": name, "error": str(e)})
            return self._send(200, {"jobs": out})

        if path == "/api/console":
            job = (q.get("job") or [""])[0]
            build = (q.get("build") or ["lastBuild"])[0] or "lastBuild"
            try:
                r = s.get(job_url(base, job) + f"/{build}/consoleText", timeout=20)
                na = self._need_auth(r)
                if na:
                    return self._send(na["status"], na)
                txt = r.text or ""
                if len(txt) > 150000:
                    txt = "…（前面已截断）\n" + txt[-150000:]
                return self._send(200, txt, "text/plain; charset=utf-8")
            except Exception as e:
                return self._send(500, {"error": str(e)})

        if path == "/api/status":
            job = (q.get("job") or [""])[0]
            build = (q.get("build") or ["lastBuild"])[0] or "lastBuild"
            try:
                r = s.get(job_url(base, job) + f"/{build}/api/json"
                          "?tree=number,result,building,duration,timestamp,url,"
                          "estimatedDuration", timeout=15)
                na = self._need_auth(r)
                if na:
                    return self._send(na["status"], na)
                return self._send(200, r.json())
            except Exception as e:
                return self._send(500, {"error": str(e)})

        if path == "/api/queue":
            loc = (q.get("loc") or [""])[0]
            if not loc:
                return self._send(400, {"error": "need loc"})
            pu = urlparse(loc)
            path_q = (pu.path or "") + (("?" + pu.query) if pu.query else "")
            # loc 原样是 HTML 页面：必须补 /api/json 才能拿到队列项 JSON
            # （真实 Jenkins 对 /queue/item/N/ 返回 HTML；mock 不区分，e2e 曾因此假绿）
            if re.search(r"/queue/item/\d+/?$", path_q):
                path_q = path_q.rstrip("/") + "/api/json"
            target = base + path_q if path_q.startswith("/") else loc
            try:
                r = s.get(target, timeout=15)
                na = self._need_auth(r)
                if na:
                    return self._send(na["status"], na)
                try:
                    d = r.json()
                except ValueError:
                    # Jenkins 对「已出队」的队列项返回 404 HTML（不是 302）：
                    # 这不代表提交丢了，前端会转查 job lastBuild 兜底
                    return self._send(200, {"gone": True, "http": r.status_code})
                ex = d.get("executable")
                if not ex and d.get("number") and d.get("url"):
                    ex = {"url": d["url"], "number": d.get("number")}
                return self._send(200, {"why": d.get("why"),
                                        "cancelled": d.get("cancelled"),
                                        "executable": ex})
            except Exception as e:
                return self._send(500, {"error": str(e)})

        if path == "/api/queue_cancel":
            # 用户主动停止：取消 Jenkins 队列项（放弃排队）
            loc = (q.get("loc") or [""])[0]
            m = re.search(r"/queue/item/(\d+)", loc or "")
            if not m:
                return self._send(400, {"error": "loc 里没有 queue item id"})
            try:
                r = s.post(base + "/queue/cancelItem?id=" + m.group(1), timeout=15)
                na = self._need_auth(r)
                if na:
                    return self._send(na["status"], na)
                return self._send(200, {"ok": True})
            except Exception as e:
                return self._send(500, {"error": str(e)})

        if path == "/api/stop_build":
            # 用户主动停止：终止正在运行的构建
            job = (q.get("job") or [""])[0]
            build = (q.get("build") or ["lastBuild"])[0] or "lastBuild"
            if not job:
                return self._send(400, {"error": "need job"})
            try:
                r = s.post(job_url(base, job) + f"/{build}/stop", timeout=15)
                na = self._need_auth(r)
                if na:
                    return self._send(na["status"], na)
                return self._send(200, {"ok": True})
            except Exception as e:
                return self._send(500, {"error": str(e)})

        if path == "/api/crumb":
            return self._send(200, {"crumb": crumb})

        return self._send(404, {"error": "not found"})

    def do_PUT(self):
        return self.do_POST()

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        body = self._body()

        # ---------- 无需登录 ----------
        if path == "/api/login":
            # 直接用 Jenkins 账号登录：用户名 + API Token（或 Jenkins 密码），向 Jenkins 验证
            name = (body.get("user") or "").strip()
            tok = body.get("pass") or ""
            base = (body.get("base") or STORE.get_base(_boot["base"])).strip().rstrip("/")
            if not name or not tok:
                return self._send(400, {"error": "用户名和密码都要填"})
            okv, why, ver = self._jenkins_login(base, name, tok)
            if not okv:
                return self._send(401, {"error": why})
            try:
                uu, first = STORE.login(name, tok, base)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            sid = STORE.new_session(name)
            return self._send(200, {"ok": True, "user": name, "base": base,
                                    "jenkins_version": ver, "first": first},
                              extra={"Set-Cookie":
                                     f"{COOKIE}={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=43200"})

        if path == "/api/base":
            # 登录页就能改 Jenkins 地址：先用传入凭据探一下，通过才落盘
            base = (body.get("base") or "").strip().rstrip("/")
            name = (body.get("user") or "").strip()
            tok = body.get("pass") or ""
            if not base:
                return self._send(400, {"error": "地址不能为空"})
            if not base.startswith(("http://", "https://")):
                return self._send(400, {"error": "地址要以 http:// 或 https:// 开头"})
            if name and tok:
                okv, why, ver = self._jenkins_login(base, name, tok)
                if not okv:
                    return self._send(401, {"error": why})
                STORE.set_base(base)
                return self._send(200, {"ok": True, "base": base, "jenkins_version": ver})
            # 没给凭据时只探测可达性，不当作验证通过
            try:
                r = requests.get(base + "/login", timeout=8)
                ver = r.headers.get("X-Jenkins", "")
            except Exception as e:
                return self._send(400, {"error": f"连不上：{e}"})
            STORE.set_base(base)
            return self._send(200, {"ok": True, "base": base, "jenkins_version": ver,
                                    "unverified": True})

        if path == "/api/logout":
            sid = self._sid()
            if sid:
                STORE.drop_session(sid)
            return self._send(200, {"ok": True},
                              extra={"Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0"})

        if path == "/api/relogin":
            # 记住的账号自动登录：前端打开页面时带上上次登录的用户名，
            # 服务端用该账号存好的 Jenkins Token 重新验证并建会话。
            # Token 全程不出服务端，前端只传用户名；主动「退出」会清掉前端的记住标记。
            name = (body.get("user") or "").strip()
            u = STORE.get(name)
            j = (u or {}).get("jenkins") or {}
            tok = j.get("token") or ""
            base = (j.get("base") or STORE.get_base(_boot["base"])).strip().rstrip("/")
            if not name or not tok:
                return self._send(401, {"error": "没有记住的凭据"})
            okv, why, ver = self._jenkins_login(base, name, tok)
            if not okv:
                return self._send(401, {"error": f"记住的凭据已失效，请重新登录：{why}"})
            sid = STORE.new_session(name)
            return self._send(200, {"ok": True, "user": name, "base": base,
                                    "jenkins_version": ver},
                              extra={"Set-Cookie":
                                     f"{COOKIE}={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=43200"})

        # ---------- 需要登录 ----------
        me = self._me()
        if not me:
            return self._send(401, {"error": "login", "detail": "未登录"})

        if path == "/api/ai_plan":
            # AI 构建计划：把要一起构建的项目集合展开成 job 清单，找跨项目重复节点。
            # 语义：按传入顺序，先出现的项目照常构建；后出现的项目里，与前面项目重复的
            # job 标记 reuse —— 前端跳过 trigger，等先提交的项目跑完复用其结果，不重复构建。
            pids = body.get("pids") or []
            if not isinstance(pids, list) or not pids:
                return self._send(400, {"error": "pids 要是非空数组"})
            prof = STORE.load_profile(me)
            projects = {p["id"]: p for p in prof.get("projects", [])}
            running = set(x for x in (body.get("running") or []) if isinstance(x, str))

            def expand(pid, seen=()):
                if pid in seen or pid not in projects:
                    return []
                out = []
                for it in projects[pid].get("items", []):
                    if it.get("t") == "proj":
                        out.extend(expand(it.get("id", ""), seen + (pid,)))
                    elif (it.get("name") or "").strip():
                        out.append(it["name"].strip())
                return out

            first_owner = {}
            plan = {}
            dup = 0
            names = {}
            for pid in pids:
                pid = str(pid)
                c = projects.get(pid)
                nm = (c.get("name") if c else pid)
                rows = []
                for jn in expand(pid):
                    if jn in first_owner and first_owner[jn] != pid:
                        owner_nm = names.get(first_owner[jn], first_owner[jn])
                        rows.append({"name": jn, "reuse": True, "reuse_from": first_owner[jn],
                                     "reuse_from_name": owner_nm})
                        dup += 1
                    else:
                        if jn not in first_owner:
                            first_owner[jn] = pid
                            names[pid] = nm
                        rows.append({"name": jn, "reuse": False})
                plan[pid] = rows
            # 分析报告（人话版）
            lines = []
            for pid in pids:
                pid = str(pid)
                c = projects.get(pid)
                nm = (c.get("name") if c else pid)
                rows = plan.get(pid) or []
                reuses = [r for r in rows if r.get("reuse")]
                if not rows:
                    continue
                if reuses:
                    lines.append(f"「{nm}」{len(rows)} 个节点，{len(reuses)} 个与前面的项目重复（"
                                 + "、".join(f"{r['name']} ← 来自「{r['reuse_from_name']}」" for r in reuses[:6])
                                 + ("…" if len(reuses) > 6 else "") + "），将复用结果不重复构建")
                else:
                    running_mark = "（执行中）" if pid in running else ""
                    lines.append(f"「{nm}」{running_mark}{len(rows)} 个节点全部独立，无重复")
            report = "；".join(lines) if lines else "没有可分析的项目"
            return self._send(200, {"plan": plan, "dup": dup, "report": report})

        if path == "/api/ai/config":
            res = STORE.set_ai_cfg(
                url=body.get("url") or "",
                key=body.get("key"),
                model=body.get("model") or "",
                clear_key=bool(body.get("clear_key")),
            )
            return self._send(200, {"ok": True, **res})

        if path == "/api/ai/chat":
            msg = (body.get("message") or "").strip()
            history = body.get("history") or []
            ctx = body.get("context") or {}
            cfg = STORE.get_ai_cfg()
            if cfg.get("url") and cfg.get("key"):
                out = llm_ai_chat(cfg, msg, history, ctx.get("projects"), ctx.get("nodes"), ctx.get("running"))
            else:
                out = local_ai_chat(msg, ctx.get("projects"), ctx.get("nodes"), ctx.get("running"))
            return self._send(200, out)

        if path == "/api/settings":
            # 维护 Jenkins 地址 / API Token（用户名永远是当前登录的 Jenkins 账号）
            base = (body.get("base") or "").strip().rstrip("/")
            jt = body.get("jenkins_token")
            if base and not base.startswith(("http://", "https://")):
                return self._send(400, {"error": "地址要以 http:// 或 https:// 开头"})
            # 地址变了就先用当前账号凭据验一次，避免存进一个连不上的地址
            if base and base != STORE.get_base(_boot["base"]):
                _b, _u, _t = self._jenkins(me)
                okv, why, _v = self._jenkins_login(base, _u or me, _t)
                if not okv:
                    return self._send(400, {"error": why})
            # 新 token 也要先验一次
            if jt:
                okv, why, _v = self._jenkins_login(
                    base or STORE.get_base(_boot["base"]), me, jt)
                if not okv:
                    return self._send(400, {"error": why})
            try:
                STORE.set_jenkins(me, jt, base)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            if base:
                # 地址是全局的：所有账号共用同一个 Jenkins
                STORE.set_base(base)
                prof = STORE.load_profile(me)
                prof["base"] = base
                STORE.save_profile(me, prof)
                clear_sessions()
            return self._send(200, {"ok": True, "base": STORE.get_base(_boot["base"])})

        if path == "/api/profile":
            prof = STORE.load_profile(me)
            jobs = body.get("jobs")
            if jobs is not None:
                prof["jobs"] = [
                    {"name": (j.get("name") or "").strip(),
                     "params": j.get("params") or ""}
                    for j in jobs if (j.get("name") or "").strip()
                ]
            chains = body.get("chains")
            if chains is not None:
                if not isinstance(chains, dict):
                    return self._send(400, {"error": "chains 要是对象"})
                clean = {}
                for cname, arr in chains.items():
                    nm = (cname or "").strip()
                    if not nm:
                        continue
                    clean[nm] = [
                        {"name": (j.get("name") or "").strip(),
                         "params": j.get("params") or ""}
                        for j in (arr or [])
                        if isinstance(j, dict) and (j.get("name") or "").strip()
                    ]
                prof["chains"] = clean
            # 项目：有序列表，item = job（name/params/retry）或 proj（嵌套子项目 id）
            projs = body.get("projects")
            if projs is not None:
                if not isinstance(projs, list):
                    return self._send(400, {"error": "projects 要是数组"})
                cleanp = []
                ids = set()
                for p in projs:
                    if not isinstance(p, dict):
                        continue
                    pid = str(p.get("id") or "").strip()
                    nm = str(p.get("name") or "").strip()
                    if not pid or not nm or pid in ids:
                        continue
                    ids.add(pid)
                    items = []
                    for it in (p.get("items") or []):
                        if not isinstance(it, dict):
                            continue
                        if it.get("t") == "proj":
                            rid = str(it.get("id") or "").strip()
                            if rid:
                                items.append({"t": "proj", "id": rid})
                        else:
                            n = str(it.get("name") or "").strip()
                            if not n:
                                continue
                            try:
                                rt = max(0, min(5, int(it.get("retry") or 0)))
                            except Exception:
                                rt = 0
                            items.append({"t": "job", "name": n,
                                          "params": it.get("params") or "",
                                          "retry": rt,
                                          "sub": bool(it.get("sub")),
                                          "par": bool(it.get("par"))})
                    cleanp.append({"id": pid, "name": nm, "items": items})
                prof["projects"] = cleanp
            if "curProj" in body:
                prof["curProj"] = str(body.get("curProj") or "").strip() or None
            for k in ("auto", "stopfail"):
                if k in body:
                    prof[k] = bool(body[k])
            if body.get("base"):
                prof["base"] = body["base"].strip().rstrip("/")
            STORE.save_profile(me, prof)
            return self._send(200, prof)

        base, ju, jt = self._jenkins(me)

        if path == "/api/ping-auth":
            if not ju or not jt:
                return self._send(401, {"error": "nocred", "detail": "未配置 Jenkins 凭据"})
            s, _ = session_for(base, ju, jt)
            try:
                r = s.get(f"{base}/whoAmI/api/json", timeout=10)
                na = self._need_auth(r)
                if na:
                    return self._send(na["status"], na)
                d = r.json()
                d["base"] = base
                return self._send(200, d)
            except Exception as e:
                return self._send(500, {"error": str(e)})

        if path == "/api/build":
            if not ju or not jt:
                return self._send(401, {"error": "nocred", "detail": "未配置 Jenkins 凭据"})
            job = (body.get("job") or "").strip()
            params = body.get("params") or {}
            if not job:
                return self._send(400, {"error": "need job"})
            s, crumb = session_for(base, ju, jt)
            headers = {"Jenkins-Crumb": crumb} if crumb else {}

            def fire(use_params=True):
                if params and use_params:
                    return s.post(job_url(base, job) + "/buildWithParameters",
                                  data=params, headers=headers,
                                  timeout=20, allow_redirects=False)
                return s.post(job_url(base, job) + "/build",
                              headers=headers, timeout=20, allow_redirects=False)

            try:
                r = fire()
                if r.status_code == 400 and params:
                    r = fire(use_params=False)
                if r.status_code in (401, 403) and crumb:
                    drop_session(base, ju, jt)
                    s, crumb = session_for(base, ju, jt)
                    headers["Jenkins-Crumb"] = crumb
                    r = fire()
                na = self._need_auth(r)
                if na:
                    return self._send(na["status"], na)
                if r.status_code not in (200, 201, 302):
                    detail = (r.text or "")[:400]
                    if r.status_code in (401, 403):
                        detail = self._need_auth(r)["detail"]
                    return self._send(502, {"error": f"trigger failed HTTP {r.status_code}",
                                            "detail": detail})
                return self._send(200, {"ok": True, "status": r.status_code,
                                        "location": r.headers.get("Location", "")})
            except Exception as e:
                return self._send(500, {"error": str(e)})

        return self._send(404, {"error": "not found"})

    def _send_file(self, name, ctype):
        p = os.path.join(ROOT, name)
        if not os.path.exists(p):
            return self._send(404, f"missing {name}", "text/plain; charset=utf-8")
        with open(p, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--url", default=None)
    a = ap.parse_args()

    if a.url:
        _boot["base"] = a.url.rstrip("/")

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print("\n  hip-console 已启动")
    print(f"  控制台  http://{a.host}:{a.port}")
    print(f"  默认 Jenkins {_boot['base']}")
    print(f"  账号数 {STORE.count()}（0 个时首次访问可自助创建管理员）")
    print("  Ctrl+C 退出\n")
    if a.open:
        threading.Thread(target=lambda: webbrowser.open(
            f"http://{a.host}:{a.port}"), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止")


if __name__ == "__main__":
    main()