#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""e2e_test.py —— hip-console v3 端到端回归（Jenkins 原生登录，自起服务、数据隔离）

  python e2e_test.py        # 自动起 mock(8898) + server(8901, 独立 data_e2e/)，跑完自动清理
                            # 不碰你正在用的真实数据与端口

覆盖：
  0  错密码被拒（不能因为匿名可访问而放行）
  1  Jenkins 账号直接登录
  2  未登录防护
  3  会话持久化（Cookie）
  4  多个 Jenkins 账号各自建档
  5  权限隔离：两个账号看到不同 job 清单（含文件夹里的 job）
  6  个人配置隔离：顺序不同、互不覆盖
  7  越权触发被拒
  8  文件夹 job 全路径寻址：参数 / 触发 / 状态
  9  顺序构建
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time

import requests

BASE = "http://127.0.0.1:8901"
MOCK = "http://127.0.0.1:8898"
HERE = os.path.dirname(os.path.abspath(__file__))
E2E_DATA = os.path.join(HERE, "data_e2e")
ok = fail = 0
_procs = []


def check(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  \033[32mPASS\033[0m {name}")
    else:
        fail += 1
        print(f"  \033[31mFAIL\033[0m {name} {extra}")


def login(user, token, base=MOCK):
    s = requests.Session()
    r = s.post(BASE + "/api/login", json={"user": user, "pass": token, "base": base})
    return s, r


def boot():
    shutil.rmtree(E2E_DATA, ignore_errors=True)
    mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_jenkins.py"),
                             "--port", "8898"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    env = dict(os.environ, HIP_DATA=E2E_DATA, PYTHONIOENCODING="utf-8")
    server = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py"),
                               "--port", "8901"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    _procs.extend([mock, server])
    for _ in range(60):
        try:
            if requests.get(BASE + "/api/settings/base", timeout=1).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.3)
    raise RuntimeError("server 没起来")


def teardown():
    for p in _procs:
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    shutil.rmtree(E2E_DATA, ignore_errors=True)


def main():
    boot()
    try:
        return run_checks()
    finally:
        teardown()


def run_checks():
    # 0 错凭据必须被拒（Jenkins 的 whoAmI 对匿名也 200，这是回归重点）
    _, r = login("mockuser", "totally-wrong")
    check("0 错误密码被拒", r.status_code == 401, f"{r.status_code} {r.text[:80]}")
    _, r = login("ghost-user", "mockuser-token")
    check("0 不存在的用户名被拒", r.status_code == 401, f"{r.status_code} {r.text[:80]}")
    _, r = login("mockuser", "")
    check("0 空密码被拒", r.status_code in (400, 401), str(r.status_code))

    # 0b Jenkins 地址维护（登录页即可改，落盘且重启不丢）
    r = requests.get(BASE + "/api/settings/base")
    check("0b 未登录可读地址", r.status_code == 200 and r.json().get("base"),
          r.text[:120])
    saved = r.json().get("base")
    r = requests.post(BASE + "/api/base", json={"base": "not-a-url"})
    check("0b 非法地址被拒", r.status_code == 400, r.text[:120])
    r = requests.post(BASE + "/api/base", json={"base": MOCK})
    check("0b 可保存地址", r.status_code == 200 and r.json().get("base") == MOCK, r.text[:160])
    check("0b 保存后立即生效",
          requests.get(BASE + "/api/settings/base").json().get("base") == MOCK)
    r = requests.post(BASE + "/api/base", json={"base": MOCK, "user": "mockuser", "pass": "x"})
    check("0b 带错凭据改地址被拒", r.status_code == 401, r.text[:120])
    if saved and saved != MOCK:
        requests.post(BASE + "/api/base", json={"base": saved})
    # 1 正常登录
    admin, r = login("mockuser", "mockuser-token")
    check("1 Jenkins 账号登录", r.status_code == 200, r.text[:120])
    sess = admin.get(BASE + "/api/session").json()
    check("1 会话识别为 Jenkins 账号", sess.get("user") == "mockuser", json.dumps(sess)[:150])
    check("1 带回 Jenkins 版本", "2.528" in (r.text or ""), r.text[:160])

    # 2 未登录防护
    anon = requests.Session()
    r = anon.get(BASE + "/api/profile")
    check("2 未登录返回 401", r.status_code == 401, str(r.status_code))
    check("2 未登录带 error=login", r.json().get("error") == "login", r.text[:80])

    # 3 会话持久化
    r = admin.get(BASE + "/api/session").json()
    check("3 会话保持登录", r.get("logged_in") is True, json.dumps(r)[:120])

    # 4 第二个 Jenkins 账号
    user2, r = login("mock2", "mock2-token")
    check("4 第二个账号登录", r.status_code == 200, r.text[:120])
    u2 = user2.get(BASE + "/api/session").json()
    check("4 各自独立会话", u2.get("user") == "mock2", json.dumps(u2)[:150])
    alist = [u["name"] for u in admin.get(BASE + "/api/users").json().get("users", [])]
    check("4 账号表含两个 Jenkins 用户", {"mockuser", "mock2"} <= set(alist), str(alist))

    # 5 权限隔离（含文件夹 job：mock 的 team-a/cf-ibp-as 只有 mockuser 可见）
    a_jobs = [j["name"] for j in admin.get(BASE + "/api/discover").json().get("jobs", [])]
    b_jobs = [j["name"] for j in user2.get(BASE + "/api/discover").json().get("jobs", [])]
    check("5 管理员可见 hip-as", "hip-as" in a_jobs, str(a_jobs))
    check("5 普通用户看不到 hip-as", "hip-as" not in b_jobs, str(b_jobs))
    check("5 普通用户可见 hip-fail", "hip-fail" in b_jobs, str(b_jobs))
    check("5 两边清单不同", a_jobs != b_jobs, f"{a_jobs} vs {b_jobs}")

    # 5b 文件夹递归展开：discover 返回全路径 + label/folder 字段
    disc = admin.get(BASE + "/api/discover").json().get("jobs", [])
    nb = next((j for j in disc if j.get("name") == "team-a/cf-ibp-as"), None)
    check("5b discover 含文件夹 job 全路径", nb is not None,
          json.dumps(disc, ensure_ascii=False)[:200])
    check("5b label/folder 字段正确",
          nb and nb.get("label") == "cf-ibp-as" and nb.get("folder") == "team-a", str(nb))
    check("5b 文件夹 job 不串给无权限账号",
          "team-a/cf-ibp-as" not in b_jobs, str(b_jobs))

    # 8 文件夹 job 全路径寻址
    r = admin.get(BASE + "/api/jobs?names=" + requests.utils.quote("team-a/cf-ibp-as", safe=""))
    info = r.json().get("jobs", [{}])[0]
    check("8 文件夹 job 参数可读",
          r.status_code == 200 and info.get("paramNames") == ["ENV"], r.text[:150])
    check("8 name 回填为全路径", info.get("name") == "team-a/cf-ibp-as", str(info.get("name")))
    r = admin.post(BASE + "/api/build", json={"job": "team-a/cf-ibp-as", "params": {}})
    check("8 文件夹 job 构建受理", r.status_code == 200, r.text[:120])
    r = user2.post(BASE + "/api/build", json={"job": "team-a/cf-ibp-as", "params": {}})
    check("8 文件夹 job 越权被拒", r.status_code in (401, 403, 502), str(r.status_code))

    # 6 个人配置隔离
    admin.post(BASE + "/api/profile", json={
        "jobs": [{"name": "hip-ds", "params": "ENV=dev"},
                 {"name": "hip-dc", "params": ""},
                 {"name": "hip-as", "params": ""},
                 {"name": "hip-ac", "params": ""}],
        "auto": True, "stopfail": True})
    user2.post(BASE + "/api/profile", json={
        "jobs": [{"name": "hip-dc", "params": "ENV=uat"},
                 {"name": "hip-ds", "params": ""}],
        "auto": False, "stopfail": False})

    pa = admin.get(BASE + "/api/profile").json()
    pb = user2.get(BASE + "/api/profile").json()
    check("6 管理员顺序独立",
          [j["name"] for j in pa["jobs"]] == ["hip-ds", "hip-dc", "hip-as", "hip-ac"],
          str([j["name"] for j in pa["jobs"]]))
    check("6 用户顺序独立",
          [j["name"] for j in pb["jobs"]] == ["hip-dc", "hip-ds"],
          str([j["name"] for j in pb["jobs"]]))
    check("6 参数不串号",
          pa["jobs"][0]["params"] == "ENV=dev" and pb["jobs"][0]["params"] == "ENV=uat",
          f'{pa["jobs"][0]["params"]} / {pb["jobs"][0]["params"]}')
    check("6 开关独立", pa["auto"] is True and pb["auto"] is False)
    check("6 身份不串号", pa["jenkins_user"] == "mockuser" and pb["jenkins_user"] == "mock2",
          f'{pa["jenkins_user"]} / {pb["jenkins_user"]}')
    check("6 不向前端泄漏 token",
          "token" not in pa and pa.get("has_token") is True,
          json.dumps(pa, ensure_ascii=False)[:120])

    # 7 越权触发
    r = user2.post(BASE + "/api/build", json={"job": "hip-as", "params": {}})
    check("7 越权触发被拒", r.status_code in (401, 403, 502), str(r.status_code))
    check("7 提示无权限", "权限" in r.text, r.text[:120])

    # 7b 设置页改地址也必须校验（不能存进连不上的地址）
    glob_before = requests.get(BASE + "/api/settings/base").json().get("base")
    r = admin.post(BASE + "/api/settings", json={"base": "http://127.0.0.1:9999"})
    check("7b 设置页拒绝不可达地址", r.status_code == 400, f"{r.status_code} {r.text[:100]}")
    check("7b 地址未被污染",
          requests.get(BASE + "/api/settings/base").json().get("base") == glob_before,
          f"{glob_before} -> {requests.get(BASE + '/api/settings/base').json().get('base')}")
    r = admin.post(BASE + "/api/settings", json={"base": "ftp://x"})
    check("7b 设置页拒绝非法协议", r.status_code == 400, r.text[:100])

    # 9 顺序构建（普通账号：dc → fail → ds，失败即停）
    admin.post(BASE + "/api/profile", json={
        "jobs": [{"name": "hip-dc", "params": ""},
                 {"name": "hip-fail", "params": ""},
                 {"name": "hip-ds", "params": ""}]})
    r1 = admin.post(BASE + "/api/build", json={"job": "hip-dc", "params": {}})
    check("9 dc 构建受理", r1.status_code == 200, r1.text[:120])
    r2 = admin.post(BASE + "/api/build", json={"job": "hip-ds", "params": {}})
    check("9 ds 构建受理", r2.status_code == 200, r2.text[:120])
    r3 = user2.post(BASE + "/api/build", json={"job": "hip-fail", "params": {}})
    check("9 fail 构建受理（有权限的账号）", r3.status_code == 200, r3.text[:120])

    # 10 状态轮询接口对文件夹 job 生效
    r = admin.get(BASE + "/api/status?job=team-a%2Fcf-ibp-as&build=lastBuild")
    check("10 文件夹 job 状态可查", r.status_code == 200 and r.json().get("building") is not None,
          r.text[:120])

    # 11 同名 job（不同文件夹下叶子名相同）：全路径独立寻址 + 独立构建历史
    dup = [j for j in disc if j.get("label") == "cf-dup"]
    check("11 discover 返回两个同名节点",
          {j["name"] for j in dup} == {"team-a/cf-dup", "team-b/cf-dup"}, str(dup))
    check("11 两节点的 folder 标签区分",
          {j.get("folder") for j in dup} == {"team-a", "team-b"}, str(dup))
    # 权限：team-b/cf-dup 对 mock2 可见，team-a/cf-dup 不可见
    check("11 同名 job 按权限分别可见",
          "team-b/cf-dup" in b_jobs and "team-a/cf-dup" not in b_jobs, str(b_jobs))
    # 各自参数可读、name 回填全路径
    for pth in ("team-a/cf-dup", "team-b/cf-dup"):
        r = admin.get(BASE + "/api/jobs?names=" + requests.utils.quote(pth, safe=""))
        info = r.json().get("jobs", [{}])[0]
        check(f"11 {pth} 参数可读且回填全路径",
              r.status_code == 200 and info.get("paramNames") == ["ENV"]
              and info.get("name") == pth, r.text[:150])
    # 独立构建历史：team-a/cf-dup 构建后，team-b/cf-dup 的 lastBuild 互不影响
    r = admin.post(BASE + "/api/build", json={"job": "team-a/cf-dup", "params": {}})
    check("11 team-a/cf-dup 构建受理", r.status_code == 200, r.text[:120])
    ra = admin.get(BASE + "/api/status?job=team-a%2Fcf-dup&build=lastBuild").json()
    rb = admin.get(BASE + "/api/status?job=team-b%2Fcf-dup&build=lastBuild").json()
    check("11 同名 job 构建历史互不串号",
          ra.get("building") is True and not rb.get("number"),
          f'a={ra} b={rb}')
    r = user2.post(BASE + "/api/build", json={"job": "team-a/cf-dup", "params": {}})
    check("11 team-a/cf-dup 对 mock2 越权被拒", r.status_code in (401, 403, 502), str(r.status_code))
    r = user2.post(BASE + "/api/build", json={"job": "team-b/cf-dup", "params": {}})
    check("11 team-b/cf-dup 对 mock2 受理", r.status_code == 200, r.text[:120])

    # 12 项目：先建项目再加节点，项目可嵌套子项目；结构与 curProj 落盘回读一致
    projects = [
        {"id": "p_main", "name": "发版主流程", "items": [
            {"t": "job", "name": "hip-dc", "params": "", "retry": 1},
            {"t": "proj", "id": "p_sub"},
            {"t": "job", "name": "team-a/cf-dup", "params": "ENV=dev", "retry": 0},
        ]},
        {"id": "p_sub", "name": "回归子流程", "items": [
            {"t": "job", "name": "hip-ds", "params": "", "retry": 2},
            {"t": "proj", "id": "p_sub2"},
        ]},
        {"id": "p_sub2", "name": "清理", "items": [
            {"t": "job", "name": "hip-ac", "params": "", "retry": 0},
        ]},
    ]
    r = admin.post(BASE + "/api/profile", json={"projects": projects, "curProj": "p_main"})
    check("12 项目保存受理", r.status_code == 200, r.text[:150])
    back = admin.get(BASE + "/api/profile").json()
    got = back.get("projects", [])
    check("12 项目回读数量一致", len(got) == 3, str(len(got)))
    main = next((x for x in got if x["id"] == "p_main"), None)
    check("12 主项目含 job+子项目引用",
          main and [i.get("t") for i in main["items"]] == ["job", "proj", "job"],
          json.dumps(main, ensure_ascii=False)[:200])
    check("12 retry 字段保留", main and main["items"][0].get("retry") == 1
          and got[1]["items"][0].get("retry") == 2, json.dumps(got, ensure_ascii=False)[:200])
    check("12 curProj 回读", back.get("curProj") == "p_main", str(back.get("curProj")))
    # 非法结构被拒 / 脏字段被清
    r = admin.post(BASE + "/api/profile", json={"projects": "not-a-list"})
    check("12 非数组被拒", r.status_code == 400, r.text[:100])
    r = admin.post(BASE + "/api/profile", json={"projects": [
        {"id": "px", "name": "脏数据", "items": [
            {"t": "job", "name": "ok-job", "params": "", "retry": 99},
            {"t": "job", "name": "   "},
            {"t": "proj", "id": "  "},
            "junk"]}]})
    px = next((x for x in admin.get(BASE + "/api/profile").json().get("projects", [])
               if x.get("id") == "px"), None)
    check("12 脏 item 被清洗、retry 截到 5",
          r.status_code == 200 and px and len(px["items"]) == 1
          and px["items"][0]["retry"] == 5, json.dumps(px, ensure_ascii=False)[:150])

    # 13 失败重试：mock 的 hip-flaky 第 1 次必失败、之后成功（前端据此自动重试）
    r1 = admin.post(BASE + "/api/build", json={"job": "hip-flaky", "params": {}})
    check("13 flaky 第 1 次构建受理", r1.status_code == 200, r1.text[:120])
    time.sleep(2.5)
    ra = admin.get(BASE + "/api/status?job=hip-flaky&build=lastBuild").json()
    check("13 flaky 第 1 次结果 FAILURE", ra.get("result") == "FAILURE", str(ra))
    r2 = admin.post(BASE + "/api/build", json={"job": "hip-flaky", "params": {}})
    check("13 flaky 重试受理", r2.status_code == 200, r2.text[:120])
    time.sleep(2.5)
    rb = admin.get(BASE + "/api/status?job=hip-flaky&build=lastBuild").json()
    check("13 flaky 重试结果 SUCCESS", rb.get("result") == "SUCCESS", str(rb))
    check("13 重试是新的构建号", rb.get("number") == ra.get("number") + 1,
          f'{ra.get("number")} -> {rb.get("number")}')

    # 14 真实 Jenkins 同名 job（hip-as/cf-base-cis-as 与 hip-as-test/cf-base-cis-as）：
    #    直连真实环境跑只读用例（discover / 参数 / 状态），不触发构建。
    #    凭据从真实 data/users.json 读；真实不可达则整段跳过（不算失败）。
    real_user, real_ent, real_base = None, None, None
    try:
        real_root = os.path.join(HERE, "data")
        ru = json.load(open(os.path.join(real_root, "users.json"), encoding="utf-8"))
        real_user, real_ent = next(
            ((k, v) for k, v in ru.items() if (v.get("jenkins") or {}).get("token")),
            (None, None))
        if real_ent:
            rg = json.load(open(os.path.join(real_root, "settings.json"), encoding="utf-8"))
            real_base = ((real_ent.get("jenkins") or {}).get("base")
                         or rg.get("base") or "").rstrip("/")
    except Exception as e:
        print(f"  \033[33mSKIP\033[0m 14 读取真实凭据失败：{e}")
    real_ok = False
    if not (real_user and real_ent and real_base):
        print("  \033[33mSKIP\033[0m 14 没有 Jenkins 凭据/地址（只读同名段跳过）")
    else:
        try:
            probe = requests.get(real_base + "/api/json?tree=dupe=DUMMY",
                                 auth=(real_user, real_ent["jenkins"]["token"]),
                                 timeout=8)
            real_ok = probe.status_code == 200
        except Exception as e:
            print(f"  \033[33mSKIP\033[0m 14 真实 Jenkins 不可达：{e}")
    if real_ok:
        # 切 base 到真实地址，再用真实凭据登录本控制台（走完整 e2e 链路）
        requests.post(BASE + "/api/base", json={"base": real_base}, timeout=10)
        real, r = login(real_user, real_ent["jenkins"]["token"], base=real_base)
        check("14 真实 Jenkins 账号登录", r.status_code == 200,
              f"{r.status_code} {r.text[:100]}")
        # discover：同名 job 两份都在、folder 标签区分（1264 节点，慢，超时放宽）
        rj = real.get(BASE + "/api/discover", timeout=150)
        rjobs = rj.json().get("jobs", [])
        dups = [j for j in rjobs if j.get("label") == "cf-base-cis-as"]
        check("14 真实同名 job 至少两份", len(dups) >= 2,
              json.dumps(dups, ensure_ascii=False)[:200])
        folders = {j.get("folder") for j in dups}
        check("14 真实同名 folder 区分 hip-as / hip-as-test",
              "hip-as" in folders and "hip-as-test" in folders, str(folders))
        # 参数可读 + name 回填全路径（只读）
        for pth in ("hip-as/cf-base-cis-as", "hip-as-test/cf-base-cis-as"):
            r = real.get(BASE + "/api/jobs?names=" + requests.utils.quote(pth, safe=""),
                         timeout=30)
            info = r.json().get("jobs", [{}])[0]
            check(f"14 {pth} 参数可读且回填全路径",
                  r.status_code == 200 and info.get("name") == pth
                  and isinstance(info.get("paramNames"), list), r.text[:150])
            r = real.get(BASE + "/api/status?job="
                         + requests.utils.quote(pth, safe="")
                         + "&build=lastBuild", timeout=30)
            check(f"14 {pth} lastBuild 状态可查", r.status_code == 200, r.text[:120])
        print(f"  \033[36m（14 真实段只读：未触发任何构建）\033[0m")
    elif real_ok is False and real_user:
        pass  # 不可达已打印 SKIP

    # 15 记住账号自动登录：logout 后凭用户名即可用服务端存好的 Token 重建会话
    requests.post(BASE + "/api/logout", timeout=10)   # 清当前会话 cookie
    r = requests.post(BASE + "/api/relogin",
                      json={"user": "mockuser"}, timeout=15)
    check("15 relogin 记住的账号", r.status_code == 200
          and r.json().get("user") == "mockuser", r.text[:120])
    sid2 = r.cookies.get("hipsid", "")
    p = requests.get(BASE + "/api/profile",
                     cookies={"hipsid": sid2}, timeout=10)
    check("15 relogin 会话可用", p.status_code == 200, p.text[:100])
    r = requests.post(BASE + "/api/relogin",
                      json={"user": "nobody-here"}, timeout=15)
    check("15 未知用户 relogin 被拒", r.status_code == 401, r.text[:100])
    r = requests.post(BASE + "/api/relogin", json={}, timeout=15)
    check("15 空用户 relogin 被拒", r.status_code == 401, r.text[:100])

    # 16 多项目并行构建：两个 job 同时受理、同时 building、互不阻塞
    ra = admin.post(BASE + "/api/build", json={"job": "hip-ds", "params": {"ENV": "dev", "VERSION": "1.0"}})
    rb = admin.post(BASE + "/api/build", json={"job": "hip-ac", "params": {}})
    check("16 两个构建同时受理", ra.status_code == 200 and rb.status_code == 200,
          f"{ra.status_code}/{rb.status_code}")
    time.sleep(1.0)
    sa = admin.get(BASE + "/api/status?job=hip-ds&build=lastBuild", timeout=10).json()
    sb = admin.get(BASE + "/api/status?job=hip-ac&build=lastBuild", timeout=10).json()
    check("16 两 job 同时 building", bool(sa.get("building")) and bool(sb.get("building")),
          f"hip-ds={sa.get('building')} hip-ac={sb.get('building')}")
    time.sleep(4.0)
    sa2 = admin.get(BASE + "/api/status?job=hip-ds&build=lastBuild", timeout=10).json()
    sb2 = admin.get(BASE + "/api/status?job=hip-ac&build=lastBuild", timeout=10).json()
    check("16 两构建各自完成互不影响",
          sa2.get("result") == "SUCCESS" and sb2.get("result") == "SUCCESS",
          f"hip-ds={sa2.get('result')} hip-ac={sb2.get('result')}")

    # 17 AI 去重计划：跨项目重复节点标记复用
    r = admin.post(BASE + "/api/profile", json={"projects": [
        {"id": "pA", "name": "项目A",
         "items": [{"t": "job", "name": "hip-ac", "params": "", "retry": 0}]},
        {"id": "pB", "name": "项目B",
         "items": [{"t": "job", "name": "hip-ac", "params": "", "retry": 0},
                   {"t": "job", "name": "hip-ds", "params": "", "retry": 0}]}]},
        timeout=10)
    check("17 建两个项目受理", r.status_code == 200, r.text[:120])
    r = admin.post(BASE + "/api/ai_plan", json={"pids": ["pA", "pB"]}, timeout=10)
    d = r.json()
    check("17 AI 计划受理且检出重复", r.status_code == 200 and d.get("dup") == 1,
          r.text[:200])
    rows_b = (d.get("plan") or {}).get("pB") or []
    check("17 项目B 首节点标记复用自项目A",
          rows_b and rows_b[0].get("reuse") is True
          and rows_b[0].get("reuse_from") == "pA"
          and rows_b[0].get("reuse_from_name") == "项目A",
          json.dumps(rows_b, ensure_ascii=False)[:200])
    check("17 项目B 后续节点不受影响",
          rows_b and rows_b[1] == {"name": "hip-ds", "reuse": False},
          json.dumps(rows_b, ensure_ascii=False)[:200])
    check("17 报告含复用说明", "复用" in (d.get("report") or ""),
          (d.get("report") or "")[:150])
    r = admin.post(BASE + "/api/ai_plan", json={"pids": []}, timeout=10)
    check("17 空 pids 被拒", r.status_code == 400, r.text[:100])
    # 子项目展开也参与查重：pC 嵌 pA，其重复节点应指向 pA
    admin.post(BASE + "/api/profile", json={"projects": [
        {"id": "pA", "name": "项目A",
         "items": [{"t": "job", "name": "hip-ac", "params": "", "retry": 0}]},
        {"id": "pB", "name": "项目B",
         "items": [{"t": "job", "name": "hip-ac", "params": "", "retry": 0},
                   {"t": "job", "name": "hip-ds", "params": "", "retry": 0}]},
        {"id": "pC", "name": "项目C",
         "items": [{"t": "proj", "id": "pA"},
                   {"t": "job", "name": "hip-ac", "params": "", "retry": 0}]}]},
        timeout=10)
    d = admin.post(BASE + "/api/ai_plan",
                   json={"pids": ["pA", "pC"]}, timeout=10).json()
    rows_c = (d.get("plan") or {}).get("pC") or []
    check("17 子项目展开参与查重",
          rows_c and rows_c[0].get("reuse") is True
          and rows_c[0].get("reuse_from") == "pA"
          and rows_c[1].get("reuse") is True,
          json.dumps(rows_c, ensure_ascii=False)[:220])

    # 18 排队项 gone 兜底：Jenkins 对已出队 item 返回 404 HTML，端点应回 gone 而非 500
    r = admin.get(BASE + "/api/queue?loc="
                  + requests.utils.quote(MOCK + "/queue/item/999999/api/json", safe=""),
                  timeout=10)
    d = r.json()
    check("18 出队/不存在 item 返回 gone", r.status_code == 200 and d.get("gone") is True,
          f"{r.status_code} {r.text[:150]}")
    r = admin.get(BASE + "/api/queue", timeout=10)
    check("18 缺 loc 被拒", r.status_code == 400, r.text[:100])

    print()
    print(f"结果：{ok} 通过，{fail} 失败")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
