#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ai_assistant.py —— hip-console AI 路由与 Skill 执行引擎

当前仅开放两个 Skill，不做其他额外操作：
1. create_project —— 创建项目（可选附带节点）
2. build_project  —— 构建项目（普通顺序构建 / 智能构建）
"""
import json
import re
import requests

SKILLS = {
    "create_project": "创建项目（参数：name, items[]）",
    "build_project": "构建项目（参数：project_id, smart）",
}


def _leaf(name):
    return str(name or "").split("/")[-1]


def _match_projects(query, projects):
    q = query.strip().lower()
    if not q:
        return []
    exact = [p for p in projects if (p.get("name") or "").strip().lower() == q]
    if exact:
        return exact
    return [p for p in projects if q in (p.get("name") or "").lower()]


def _match_nodes(query, nodes):
    q = query.strip().lower()
    if not q:
        return []
    exact = [
        n for n in nodes
        if (n.get("name") or "").lower() == q or _leaf(n.get("name")).lower() == q
    ]
    if exact:
        return exact
    terms = [t for t in re.split(r"\s+", q) if t]
    return [
        n for n in nodes
        if all(
            t in f"{n.get('name', '')} {n.get('folder', '')}".lower()
            for t in terms
        )
    ]


def _clean_target(text, verbs):
    s = text.strip()
    for v in verbs:
        s = re.sub(rf"^{re.escape(v)}[\s:：]*", "", s, flags=re.I)
    s = re.sub(r"^(一下|帮我|请|把|将|给)\s*", "", s)
    s = re.sub(r"(这个项目|项目|吧|呢|啊|吗)$", "", s).strip()
    return s


def local_ai_chat(message, projects=None, nodes=None, running=None):
    """本地路由分析：仅路由到 create_project / build_project 两个 Skill。"""
    msg = (message or "").strip()
    projects = projects or []
    nodes = nodes or []
    low = msg.lower()

    if not msg:
        return {
            "reply": "当前支持两个 Skill：「创建项目」和「构建项目」。请直接输入指令。",
            "actions": [],
            "mode": "local",
        }

    # Skill 1: create_project
    if any(w in low for w in ("新建项目", "创建项目", "建个项目", "建一个项目", "create_project", "create project")):
        m = re.search(
            r"(?:新建项目|创建项目|建个项目|建一个项目|create_project|create project)\s*(?:叫|名为|名称为|名称|:|：)?\s*([^\s,，、]+)(?:\s*(?:包含|加入|添加|有|节点为)\s*(.+))?$",
            msg,
            re.I,
        )
        if not m or not m.group(1).strip():
            return {
                "reply": "请告诉我要创建的项目名称，例如：\n「创建项目 叫 测试发布，包含 cf-cfusion 和 cf-adapter-test」",
                "actions": [],
                "mode": "local",
            }
        pname = m.group(1).strip().strip("「」\"'")
        raw_items = (m.group(2) or "").strip()
        parts = [x.strip() for x in re.split(r"[,，、\s]+|和|与", raw_items) if x.strip()]
        matched_names = []
        missing = []
        for pt in parts:
            hits = _match_nodes(pt, nodes)
            if hits:
                if hits[0]["name"] not in matched_names:
                    matched_names.append(hits[0]["name"])
            else:
                missing.append(pt)
        tip = f"，已匹配 {len(matched_names)} 个节点：{'、'.join(_leaf(x) for x in matched_names)}" if matched_names else ""
        miss_tip = f"（未找到节点：{'、'.join(missing)}）" if missing else ""
        return {
            "reply": f"[路由 → create_project]\n已创建项目「{pname}」{tip}{miss_tip}。",
            "actions": [{
                "skill": "create_project",
                "type": "create_project",
                "target": pname,
                "items": matched_names,
                "label": f"＋ 创建 {pname}",
                "auto": True,
            }],
            "mode": "local",
        }

    # Skill 2: build_project
    is_smart = any(w in low for w in ("智能构建", "ai构建", "ai 构建", "智能执行", "智能发布"))
    build_words = ("智能构建", "ai构建", "ai 构建", "智能执行", "智能发布", "构建项目", "执行项目", "构建", "执行", "发布", "跑一下", "跑", "build_project", "build", "run")
    has_build = any(w in low for w in build_words)
    target_q = _clean_target(msg, build_words) if has_build else msg

    if has_build or _match_projects(target_q, projects):
        if not target_q:
            if not projects:
                return {"reply": "当前还没有项目，可以先说「创建项目 叫 xxx」。", "actions": [], "mode": "local"}
            return {
                "reply": "[路由 → build_project]\n请指定要构建的项目：",
                "actions": [
                    {
                        "skill": "build_project",
                        "type": "build_project",
                        "target": p["id"],
                        "smart": is_smart,
                        "label": f"{'🤖 智能构建' if is_smart else '▶ 构建'} {p['name']}",
                        "auto": False,
                    }
                    for p in projects[:8] if p.get("count", 0) > 0
                ],
                "mode": "local",
            }

        hits = _match_projects(target_q, projects)
        if len(hits) == 1:
            p = hits[0]
            if p.get("count", 0) == 0:
                return {
                    "reply": f"[路由 → build_project]\n项目「{p['name']}」目前有 0 个节点，请先添加节点后再构建。",
                    "actions": [],
                    "mode": "local",
                }
            tag = "🤖 智能构建" if is_smart else "▶ 构建"
            return {
                "reply": f"[路由 → build_project]\n已触发{('智能构建' if is_smart else '构建')}项目「{p['name']}」（{p.get('count', 0)} 个节点）。",
                "actions": [{
                    "skill": "build_project",
                    "type": "build_project",
                    "target": p["id"],
                    "smart": is_smart,
                    "label": f"{tag} {p['name']}",
                    "auto": True,
                }],
                "mode": "local",
            }
        if len(hits) > 1:
            return {
                "reply": f"[路由 → build_project]\n「{target_q}」匹配到 {len(hits)} 个项目，请选择：",
                "actions": [
                    {
                        "skill": "build_project",
                        "type": "build_project",
                        "target": p["id"],
                        "smart": is_smart,
                        "label": f"{'🤖' if is_smart else '▶'} {p['name']} ({p.get('count', 0)}节点)",
                        "auto": False,
                    }
                    for p in hits[:8] if p.get("count", 0) > 0
                ],
                "mode": "local",
            }
        avail = "、".join(p["name"] for p in projects[:6])
        return {
            "reply": f"没有找到名为「{target_q}」的项目。" + (f"当前项目：{avail}" if avail else ""),
            "actions": [],
            "mode": "local",
        }

    # 非两项 Skill 的其他请求：仅提示当前能力边界，不做额外操作
    return {
        "reply": (
            "当前仅开放两个 Skill，不做其他额外操作：\n"
            "1. 创建项目：如「创建项目 叫 测试发布，包含 cf-cfusion」\n"
            "2. 构建项目：如「构建 双通道药品」或「智能构建 医技预约」"
        ),
        "actions": [],
        "mode": "local",
    }


def llm_ai_chat(cfg, message, history=None, projects=None, nodes=None, running=None):
    """外接 OpenAI 兼容模型做路由分析，严格限制只路由到 create_project / build_project。"""
    url = (cfg or {}).get("url", "").rstrip("/")
    key = (cfg or {}).get("key", "")
    model = (cfg or {}).get("model", "") or "gpt-4o-mini"
    if not url or not key:
        return local_ai_chat(message, projects, nodes, running)

    endpoint = url if url.endswith("/chat/completions") else f"{url}/chat/completions"
    proj_brief = [{"id": p.get("id"), "name": p.get("name"), "count": p.get("count", 0)} for p in (projects or [])[:40]]
    node_brief = [n.get("name") for n in (nodes or [])[:120]]

    sys_prompt = (
        "你是 hip-console 的 AI 路由器。你只负责把用户指令路由到以下两个 Skill 之一，禁止执行或编造任何其他操作：\n"
        "1. create_project: 创建项目，参数 target=项目名, items=节点完整name数组\n"
        "2. build_project: 构建项目，参数 target=项目id, smart=true|false\n\n"
        "严格只返回一个 JSON 对象（不要 markdown 代码块）：\n"
        '{"reply":"简明中文回复","actions":[{"skill":"create_project|build_project","target":"...","items":["..."],"smart":false,"label":"按钮文案","auto":true}]}\n'
        "规则：\n"
        "- 若用户请求不属于这两个 Skill，返回 actions: [] 并说明仅支持「创建项目」和「构建项目」。\n"
        "- target 必须严格使用上下文里的项目 id（build_project）或新项目名（create_project）；items 只能从可用节点中选取完整 name。\n"
        f"- 项目列表：{json.dumps(proj_brief, ensure_ascii=False)}\n"
        f"- 可用节点：{json.dumps(node_brief, ensure_ascii=False)}"
    )

    msgs = [{"role": "system", "content": sys_prompt}]
    for h in (history or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": str(h["content"])[:400]})
    msgs.append({"role": "user", "content": message})

    try:
        r = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"model": model, "messages": msgs, "temperature": 0.1},
            timeout=25,
        )
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"].strip()
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.S).strip()
        data = json.loads(content)
        if not isinstance(data, dict) or "reply" not in data:
            raise ValueError("invalid json structure")
        raw_acts = data.get("actions") if isinstance(data.get("actions"), list) else []
        # 严格过滤：只允许两个 Skill
        valid_acts = []
        for a in raw_acts:
            sk = a.get("skill") or a.get("type")
            if sk in ("create_project", "build_project"):
                a["skill"] = sk
                a["type"] = sk
                valid_acts.append(a)
        return {
            "reply": str(data.get("reply") or ""),
            "actions": valid_acts,
            "mode": f"llm:{model}",
        }
    except Exception as e:
        fb = local_ai_chat(message, projects, nodes, running)
        fb["note"] = f"外接模型调用失败（{e}），已切换本地引擎"
        return fb
