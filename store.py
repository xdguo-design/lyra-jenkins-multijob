#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
store.py —— hip-console 的账号 / 个人配置存储

这里不维护独立的控制台密码：账号就是 Jenkins 账号本身。
登录时用 Jenkins 用户名 + API Token（或密码）向 Jenkins 验证，通过即在该用户名下建档。

数据目录（默认脚本同级 data/）：
  data/users.json          账号表：Jenkins 用户名、Token、地址
  data/profiles/<u>.json   每个用户自己的发布配置：地址、节点顺序、参数、开关
  data/sessions.json       登录会话（重启不掉登录）

设计要点：
  · 一个 Jenkins 身份 = 一个控制台身份。可见 job、可构建 job 完全由 Jenkins 侧权限决定。
  · 每个人自己的节点顺序、参数、开关互不干扰。
  · 会话用 HttpOnly Cookie，不把凭据丢到 localStorage。
"""
import json
import os
import re
import secrets
import threading
import time

LOCK = threading.RLock()

SESSION_TTL = 12 * 3600  # 12 小时
USER_RE = re.compile(r"^[A-Za-z0-9_.\-]{2,64}$")


def _ensure(d):
    os.makedirs(d, exist_ok=True)


class Store:
    def __init__(self, root):
        self.root = os.path.abspath(root)
        self.data = os.path.join(self.root, "data")
        self.pdir = os.path.join(self.data, "profiles")
        _ensure(self.pdir)
        self.ufile = os.path.join(self.data, "users.json")
        self.sfile = os.path.join(self.data, "sessions.json")
        self.gfile = os.path.join(self.data, "settings.json")
        self.users = self._read(self.ufile, {})
        self.sessions = self._read(self.sfile, {})
        self.glob = self._read(self.gfile, {})

    # ---------- 全局配置 ----------
    def get_base(self, default=""):
        """Jenkins 地址：全局设置优先，否则用默认值。"""
        with LOCK:
            return (self.glob.get("base") or default or "").rstrip("/")

    def set_base(self, base):
        with LOCK:
            self.glob["base"] = (base or "").strip().rstrip("/")
            self._write(self.gfile, self.glob)
            return self.glob["base"]

    def get_ai_cfg(self):
        """AI 对话配置（OpenAI 兼容接口，可选；未配置时走内置本地智能引擎）。"""
        with LOCK:
            ai = dict(self.glob.get("ai") or {})
        return {
            "url": (ai.get("url") or os.environ.get("AI_API_URL") or "").strip().rstrip("/"),
            "key": (ai.get("key") or os.environ.get("AI_API_KEY") or "").strip(),
            "model": (ai.get("model") or os.environ.get("AI_MODEL") or "").strip(),
        }

    def set_ai_cfg(self, url="", key=None, model="", clear_key=False):
        with LOCK:
            ai = dict(self.glob.get("ai") or {})
            ai["url"] = (url or "").strip().rstrip("/")
            ai["model"] = (model or "").strip()
            if clear_key:
                ai["key"] = ""
            elif key is not None and str(key).strip():
                ai["key"] = str(key).strip()
            self.glob["ai"] = ai
            self._write(self.gfile, self.glob)
            return {"url": ai["url"], "model": ai["model"], "has_key": bool(ai.get("key"))}

    # ---------- 落盘 ----------
    def _read(self, path, default):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def _write(self, path, obj):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    def save_users(self):
        with LOCK:
            self._write(self.ufile, self.users)

    def save_sessions(self):
        with LOCK:
            self._write(self.sfile, self.sessions)

    # ---------- 账号 ----------
    def count(self):
        with LOCK:
            return len(self.users)

    def get(self, name):
        with LOCK:
            return self.users.get(name)

    def list_users(self):
        with LOCK:
            return [{"name": u["name"],
                     "created": u.get("created"),
                     "jenkins_user": (u.get("jenkins") or {}).get("user", ""),
                     "has_token": bool((u.get("jenkins") or {}).get("token")),
                     "is_admin": bool(u.get("admin"))}
                    for u in self.users.values()]

    def login(self, name, token, base=""):
        """Jenkins 已验证通过后调用：首次则建档，之后更新凭据。"""
        name = (name or "").strip()
        if not USER_RE.match(name):
            raise ValueError("用户名只能是 2-64 位字母数字 . _ -")
        if not (token or "").strip():
            raise ValueError("密码不能为空")
        with LOCK:
            u = self.users.get(name)
            first = u is None
            if first:
                u = {"name": name, "created": int(time.time()),
                     "admin": self.count() == 0}
            j = u.setdefault("jenkins", {})
            j["user"] = name
            j["token"] = (token or "").strip()
            if base:
                j["base"] = base.strip()
            self.users[name] = u
            self.save_users()
        if not os.path.exists(self.profile_path(name)):
            self.save_profile(name, {"base": base or "", "jobs": [],
                                     "auto": True, "stopfail": True})
        return u, first

    def set_jenkins(self, name, jenkins_token, base=""):
        """只更新 Jenkins Token；token 传 None 表示不改。"""
        with LOCK:
            u = self.users.get(name)
            if not u:
                raise ValueError("用户不存在")
            j = u.setdefault("jenkins", {})
            if jenkins_token is not None:
                j["token"] = (jenkins_token or "").strip()
            if base:
                j["base"] = base.strip()
            self.save_users()
            return dict(j)

    def delete(self, name):
        with LOCK:
            self.users.pop(name, None)
            self.save_users()
            p = self.profile_path(name)
            if os.path.exists(p):
                os.remove(p)

    # ---------- 个人配置 ----------
    def profile_path(self, name):
        safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", name)
        return os.path.join(self.pdir, safe + ".json")

    def load_profile(self, name):
        return self._read(self.profile_path(name),
                          {"base": "", "jobs": [], "auto": True, "stopfail": True})

    def save_profile(self, name, prof):
        with LOCK:
            self._write(self.profile_path(name), prof)

    # ---------- 会话 ----------
    def new_session(self, name):
        sid = secrets.token_urlsafe(32)
        with LOCK:
            self.sessions[sid] = {"user": name, "ts": int(time.time())}
            self._gc_sessions()
            self.save_sessions()
        return sid

    def _gc_sessions(self):
        now = time.time()
        for k in [k for k, v in self.sessions.items()
                  if now - v.get("ts", 0) > SESSION_TTL]:
            self.sessions.pop(k, None)

    def who(self, sid):
        if not sid:
            return None
        with LOCK:
            ent = self.sessions.get(sid)
            if not ent:
                return None
            if time.time() - ent.get("ts", 0) > SESSION_TTL:
                self.sessions.pop(sid, None)
                self.save_sessions()
                return None
            ent["ts"] = int(time.time())
            return ent["user"]

    def drop_session(self, sid):
        with LOCK:
            if sid in self.sessions:
                self.sessions.pop(sid, None)
                self.save_sessions()
