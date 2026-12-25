#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dependencies.py — 文件角色(role)与模型依赖(deps)标注。

设计原则与 taxonomy.py 一致：规则全部来自 config/dependency_roles.json，
代码内不硬编码模型名。

产出三块：
  1) files[].role        每个文件是干什么的（denoiser / vae / text_encoder / mmproj / codec / vocoder / clip_vision / lora / shard / main）
  2) model.deps          该模型运行必需哪些槽位、本仓提供了哪些、缺哪些、是否完整、上游 base 模型
  3) catalog.dependency_index  跨仓库索引：role -> 含该类文件的 repo 列表；kind -> 完整/不完整计数
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config" / "dependency_roles.json"

_SHARD_RE = re.compile(r"-\d{5}-of-\d{5}\.gguf$", re.IGNORECASE)
CORE_ROLES = ("main", "shard", "denoiser")
COMPONENT_KIND = "component"


def _compile_all(patterns):
    out = []
    for pat in patterns or []:
        try:
            out.append(re.compile(pat, re.IGNORECASE))
        except re.error as exc:
            print("[dependencies] 正则无效 %r: %s" % (pat, exc), file=sys.stderr)
    return out


class DependencyRules:
    def __init__(self, config_path=None):
        cfg_path = Path(config_path) if config_path else DEFAULT_CONFIG
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.roles = []
        for item in raw.get("roles") or []:
            rid = str(item.get("id") or "").strip()
            if not rid:
                continue
            self.roles.append((rid, _compile_all(item.get("file_patterns")), str(item.get("name") or rid)))
        self.required_by_kind = {
            str(k): [str(x) for x in (v or [])]
            for k, v in (raw.get("required_by_kind") or {}).items()
        }
        self.main_role_overrides = {str(k): str(v) for k, v in (raw.get("main_role_overrides") or {}).items()}
        self.required_by_pipeline_tag = {
            str(k).lower(): [str(x) for x in (v or [])]
            for k, v in (raw.get("required_by_pipeline_tag") or {}).items()
        }
        self.optional_by_kind = {
            str(k): [str(x) for x in (v or [])]
            for k, v in (raw.get("optional_by_kind") or {}).items()
        }
        self.role_names = {str(k): str(v) for k, v in (raw.get("role_names") or {}).items()}
        self.base_relations = {str(k): v for k, v in (raw.get("base_model_relations") or {}).items()}

    # ---------- file level ----------
    def file_role(self, path, kind=""):
        """返回文件角色 id。"""
        name = str(path or "")
        if _SHARD_RE.search(name):
            return "shard"
        for rid, patterns, _name in self.roles:
            for rx in patterns:
                if rx.search(name):
                    return rid
        return self.main_role_overrides.get(kind, "main")

    # ---------- model level ----------
    def required_slots(self, kind, pipeline_tag=""):
        """kind 必需槽位 + pipeline_tag 细分的必需槽位（如 image-to-video 还要 clip_vision）。"""
        slots = list(self.required_by_kind.get(kind) or [])
        extra = self.required_by_pipeline_tag.get(str(pipeline_tag or "").strip().lower()) or []
        for s in extra:
            if s not in slots:
                slots.append(s)
        return slots

    def optional_slots(self, kind):
        return list(self.optional_by_kind.get(kind) or [])

    def annotate_model(self, model, kind):
        """给 model 的 files[] 打 role，并算出 model["deps"]。原地修改，返回 deps。

        另：若所有文件都是组件（无 main/shard/denoiser），说明这个仓库不是成品模型，
        把 model["kind"] 改成 component，避免从 pipeline_tag 误判成对话/生图模型。
        """
        provided = set()
        has_core = False
        for f in model.get("files") or []:
            if not isinstance(f, dict):
                continue
            role = self.file_role(f.get("path") or f.get("file_name") or "", kind)
            f["role"] = role
            if role in CORE_ROLES:
                has_core = True
            else:
                provided.add(role)
        component_only = not has_core
        if component_only:
            # 整个仓库只有组件文件，没有成品权重：不是该 kind 的模型，不要求槽位
            required = []
            optional = []
            missing = []
            missing_optional = []
        else:
            required = self.required_slots(kind, model.get("pipeline_tag") or "")
            optional = [s for s in self.optional_slots(kind) if s not in required]
            missing = [s for s in required if s not in provided]
            missing_optional = [s for s in optional if s not in provided]
        base = self.parse_base_model(model.get("tags"))
        standalone = has_core and not missing
        if base and base.get("hard"):
            standalone = False
        deps = {
            "required": required,
            "provided": sorted(provided),
            "missing": missing,
            "complete": not missing,
            "standalone": standalone,
            "component_only": component_only,
        }
        if optional:
            deps["optional"] = optional
            deps["optional_missing"] = missing_optional
        if base:
            deps["base_model"] = base
        model["deps"] = deps
        if component_only and kind != COMPONENT_KIND:
            model["kind"] = COMPONENT_KIND
        return deps

    def parse_base_model(self, tags):
        """从 tags 里抽 base_model 关系。adapter 是硬依赖，其余是溯源。"""
        best = None
        for t in tags or []:
            if not isinstance(t, str) or not t.startswith("base_model:"):
                continue
            rest = t[len("base_model:") :]
            rel, rid = "base", rest
            if ":" in rest:
                head, tail = rest.split(":", 1)
                if head in self.base_relations and tail:
                    rel, rid = head, tail
            info = self.base_relations.get(rel) or {}
            cand = {"repo_id": rid, "relation": rel, "hard": bool(info.get("hard"))}
            if best is None or (cand["hard"] and not best["hard"]):
                best = cand
        return best


_DEFAULT = None


def get_rules(config_path=None):
    global _DEFAULT
    if config_path is not None:
        return DependencyRules(config_path)
    if _DEFAULT is None:
        _DEFAULT = DependencyRules()
    return _DEFAULT


def build_dependency_index(models, rules):
    """跨仓库索引：role -> 含该类文件的 repo 列表；kind -> 完整/不完整统计。"""
    roles = {}
    kinds = {}
    for m in models:
        if not isinstance(m, dict):
            continue
        rid = m.get("repo_id") or ""
        dl = int(m.get("downloads") or 0)
        kind = m.get("kind") or "other"
        deps = m.get("deps") or {}
        for role in deps.get("provided") or []:
            slot = roles.setdefault(role, {"name": rules.role_names.get(role, role), "count": 0, "downloads": 0, "repo_ids": []})
            slot["count"] += 1
            slot["downloads"] += dl
            slot["repo_ids"].append(rid)
        ks = kinds.setdefault(kind, {"total": 0, "complete": 0, "incomplete": 0,
                                      "standalone": 0, "component_only": 0, "missing_slots": {}})
        ks["total"] += 1
        if deps.get("standalone"):
            ks["standalone"] = ks.get("standalone", 0) + 1
        if deps.get("component_only"):
            ks["component_only"] = ks.get("component_only", 0) + 1
        if deps.get("complete", True):
            ks["complete"] += 1
        else:
            ks["incomplete"] += 1
            for slot in deps.get("missing") or []:
                ks["missing_slots"][slot] = ks["missing_slots"].get(slot, 0) + 1
    for slot in roles.values():
        slot["repo_ids"].sort()
    out_kinds = {}
    for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]["total"]):
        if v["incomplete"] or v["complete"]:
            out_kinds[k] = v
    return {
        "roles": dict(sorted(roles.items(), key=lambda kv: -kv[1]["count"])),
        "kinds": out_kinds,
    }
