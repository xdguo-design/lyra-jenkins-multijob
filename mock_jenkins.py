#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mock_jenkins.py —— 本地假 Jenkins，用来离线验证 hip-console 全流程（不连内网）

  python mock_jenkins.py --port 8898

两个账号，权限不同，用来验证「不同人登录看到的节点不同」：
  mockuser / mockuser-token   可见 hip-ds hip-dc hip-as hip-ac
  mock2    / mock2-token      可见 hip-ds hip-dc hip-fail（没有 as/ac）
"""
import argparse, base64, itertools, json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

JOBS = {
    "hip-ds":   {"params": ["ENV", "VERSION"], "delay": 3, "owners": ["mockuser", "mock2"]},
    "hip-dc":   {"params": ["ENV", "VERSION"], "delay": 4, "owners": ["mockuser", "mock2"]},
    "hip-as":   {"params": ["ENV", "BRANCH"],  "delay": 6, "owners": ["mockuser"]},
    "hip-ac":   {"params": [],                 "delay": 2, "owners": ["mockuser"]},
    "hip-fail": {"params": [],                 "delay": 2, "owners": ["mock2"], "result": "FAILURE"},
    # 文件夹 job 的 key = 全路径；根层 job 的 key = 名字本身
    "team-a/cf-ibp-as": {"params": ["ENV"],    "delay": 5, "owners": ["mockuser"]},
    # 同名 fixture：不同文件夹下的同名 job —— 验证全路径寻址与独立构建历史
    "team-a/cf-dup": {"params": ["ENV"],       "delay": 2, "owners": ["mockuser"]},
    "team-b/cf-dup": {"params": ["ENV"],       "delay": 2, "owners": ["mockuser", "mock2"]},
    # flaky fixture：第 1 次构建 FAILURE，之后 SUCCESS —— 验证失败自动重试
    "hip-flaky": {"params": [],                "delay": 1, "owners": ["mockuser", "mock2"],
                  "fail_first": True},
}
# 文件夹：team-a/cf-ibp-as —— 验证 discover 能递归展开文件夹
FOLDERS = {"team-a": ["cf-ibp-as", "cf-dup"], "team-b": ["cf-dup"]}
USERS = {
    "mockuser": "mockuser-token",
    "mock2": "mock2-token",
}
BUILDS = {}
QUEUE = {}
qid = itertools.count(1)

# 完整路径 → 叶子名：team-a/cf-ibp-as → cf-ibp-as
PATH2LEAF = {f"{f}/{j}": j for f, js in FOLDERS.items() for j in js}


def resolve_job_path(p):
    """/job/x[/job/y]/... → (path, leaf)，根层 job 返回 (name, name)"""
    if "/job/" not in p:
        return None, None
    tail = p.split("/job/", 1)[1]
    segs = [s for s in tail.split("/") if s and s != "job"]
    stop = {"api", "lastBuild", "consoleText", "build", "buildWithParameters"}
    path_segs = []
    for s in segs:
        if s in stop or s.isdigit():
            break
        path_segs.append(s)
    cand = "/".join(path_segs)
    if cand in PATH2LEAF or cand in JOBS:
        return cand, PATH2LEAF.get(cand, cand)
    return None, None


def make_job_dict(k, user):
    """k = 全路径（根层 job 的路径就是它自己的名字）"""
    nums = [n for (j, n) in BUILDS if j == k]
    lb = None
    if nums:
        b = BUILDS[(k, max(nums))]
        lb = {"number": b["number"], "result": b["result"],
              "building": b["building"], "timestamp": b["timestamp"]}
    job = {"name": k.split("/")[-1], "color": "blue", "buildable": True}
    if lb:
        job["lastBuild"] = lb
        if lb.get("building"):
            job["color"] = ("red" if JOBS[k].get("result") == "FAILURE" else "blue") + "_anime"
    if JOBS[k].get("result") == "FAILURE":
        job["color"] = "red"
    return job


def run_build(job, num, delay):
    b = BUILDS[(job, num)]
    time.sleep(delay)
    if JOBS[job].get("fail_first") and num == 1:
        b["result"] = "FAILURE"     # flaky：第一次必失败，重试（num>=2）即成功
    else:
        b["result"] = JOBS[job].get("result", "SUCCESS")
    b["building"] = False
    b["duration"] = delay * 1000


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _j(self, code, obj, extra=None):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Jenkins", "2.528.3-mock")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _who(self):
        """解析 Basic 认证，返回 (用户名, 是否有效)。"""
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Basic "):
            return None, False
        try:
            u, _, p = base64.b64decode(h[6:]).decode().partition(":")
        except Exception:
            return None, False
        return u, USERS.get(u) == p

    def _deny(self):
        raw = b"<html><body>401 Unauthorized</body></html>"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="mock"')
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _forbidden(self):
        raw = b"<html><body>403 No permission</body></html>"
        self.send_response(403)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urlparse(self.path); p = u.path; q = parse_qs(u.query)

        if p == "/login":
            raw = b"<html><body>mock login</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("X-Jenkins", "2.528.3-mock")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers(); self.wfile.write(raw); return

        user, ok = self._who()
        if not ok:
            return self._deny()

        if p == "/whoAmI/api/json":
            return self._j(200, {"name": user, "anonymous": False,
                                 "authorities": ["authenticated", user]})

        if p == "/crumbIssuer/api/json":
            return self._j(200, {"crumb": "mockcrumb-" + user,
                                 "crumbRequestField": "Jenkins-Crumb"})

        # /job/[folder/]name/N|lastBuild/api/json —— 构建详情；无构建号的 /api/json 落到通用分支
        parts = p.strip("/").split("/")
        if len(parts) >= 4 and parts[0] == "job" and "api" in parts:
            i = parts.index("api")
            prev = parts[i - 1] if i >= 2 else ""
            if prev.isdigit() or prev == "lastBuild":
                num = prev
                job_path = "/".join(s for s in parts[1:i - 1] if s != "job")
                if job_path not in JOBS or user not in JOBS[job_path]["owners"]:
                    return self._forbidden()
                if num == "lastBuild":
                    nums = [n for (j, n) in BUILDS if j == job_path]
                    if not nums: return self._j(404, {"error": "no build"})
                    num = str(max(nums))
                b = BUILDS.get((job_path, int(num)))
                if not b: return self._j(404, {"error": "no build"})
                return self._j(200, b)

        if (p == "/api/json" or p.endswith("/api/json")) and "/queue/item/" not in p:
            if "/job/" in p:
                job_path, leaf = resolve_job_path(p)
                if not leaf:
                    return self._j(404, {"error": "no job"})
                if user not in JOBS[job_path]["owners"]:
                    return self._forbidden()   # 无权 -> 403，页面显示无权限
                nums = [n for (j, n) in BUILDS if j == job_path]
                last = max(nums) if nums else None
                lb = BUILDS.get((job_path, last)) if last else None
                d = {"name": leaf, "url": f"http://x/job/{leaf}/", "color": "blue",
                     "buildable": True, "paramNames": JOBS[job_path]["params"],
                     "property": [{"parameterDefinitions":
                                   [{"name": x} for x in JOBS[job_path]["params"]]}]}
                if lb:
                    d["lastBuild"] = {"number": lb["number"], "result": lb["result"],
                                      "building": lb["building"],
                                      "timestamp": lb["timestamp"],
                                      "duration": lb["duration"]}
                return self._j(200, d)
            # 根层清单：顶层 job + 文件夹（文件夹里按权限过滤子 job）
            jobs = []
            for k in JOBS:
                if "/" in k or user not in JOBS[k]["owners"]:
                    continue
                jobs.append(make_job_dict(k, user))
            for f, js in FOLDERS.items():
                visj = [j for j in js if user in JOBS[f + "/" + j]["owners"]]
                if visj:
                    jobs.append({"name": f,
                                 "jobs": [make_job_dict(f + "/" + j, user) for j in visj]})
            return self._j(200, {"jobs": jobs})

        if p.endswith("/consoleText"):
            job_path, leaf = resolve_job_path(p)
            if not leaf or user not in JOBS.get(job_path, {}).get("owners", []):
                return self._forbidden()
            segs = [s for s in p.strip("/").split("/") if s]
            num = segs[-2]
            if num == "lastBuild":
                nums = [n for (j, n) in BUILDS if j == job_path]
                num = str(max(nums)) if nums else "0"
            txt = (f"Started by user {user}\n[{leaf} #{num}] mock console\n"
                   + "\n".join(f"step {i}: ok" for i in range(1, 6))
                   + "\nFinished: SUCCESS\n")
            raw = txt.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers(); self.wfile.write(raw); return

        # /queue/item/N/api/json
        if p.startswith("/queue/item/"):
            n = int(p.split("/")[3])
            e = QUEUE.get(n)
            if not e:
                # 真实 Jenkins：已出队/不存在的队列项返回 404 HTML（不是 JSON）
                body = b"<html><body><h1>404 Not Found</h1>queue item gone</body></html>"
                self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            return self._j(200, e)

        return self._j(404, {"error": "not found", "path": p})

    def do_POST(self):
        u = urlparse(self.path); p = u.path
        ln = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(ln).decode() if ln else ""
        params = dict(x.split("=", 1) for x in body.split("&") if "=" in x)

        user, ok = self._who()
        if not ok:
            return self._deny()
        if self.headers.get("Jenkins-Crumb") != "mockcrumb-" + user:
            return self._j(403, {"error": "no crumb"})

        if p.startswith("/job/") and ("/build" in p):
            job_path, leaf = resolve_job_path(p)
            job = job_path   # 全路径作 key：同名 job 各自独立构建历史
            if not job or job not in JOBS: return self._j(404, {"error": "no job"})
            if user not in JOBS[job]["owners"]:
                return self._forbidden()
            want = JOBS[job]["params"]
            if p.endswith("buildWithParameters") and not want:
                return self._j(400, {"error": "this job takes no parameters"})
            for k in params:
                if k not in want:
                    return self._j(400, {"error": f"unexpected param {k}"})
            num = 1 + max([n for (j, n) in BUILDS if j == job] + [0])
            BUILDS[(job, num)] = {"number": num, "result": None, "building": True,
                                  "duration": 0, "timestamp": int(time.time() * 1000),
                                  "url": f"http://x/job/{job}/{num}/"}
            n = next(qid)
            def _dequeue(n=n, num=num, job=job):
                QUEUE[n] = {"why": None, "cancelled": False,
                            "executable": {"number": num, "url": f"http://x/job/{job}/{num}/"}}
            threading.Timer(1.0, _dequeue).start()
            # 真实 Jenkins：队列项出队后保留一小段时间，然后 item API 变 404
            threading.Timer(5.0, lambda n=n: QUEUE.pop(n, None)).start()
            threading.Thread(target=run_build, args=(job, num, JOBS[job]["delay"]),
                             daemon=True).start()
            self.send_response(201)
            self.send_header("Location", f"http://x/queue/item/{n}/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return self._j(200, {"ok": True, "queue": n})

        return self._j(404, {"error": "not found"})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8898)
    a = ap.parse_args()
    print(f"mock jenkins on http://127.0.0.1:{a.port}")
    for u, t in USERS.items():
        vis = [k for k, v in JOBS.items() if u in v["owners"]]
        print(f"  {u} / {t}  可见 {','.join(vis)}")
    ThreadingHTTPServer(("127.0.0.1", a.port), H).serve_forever()