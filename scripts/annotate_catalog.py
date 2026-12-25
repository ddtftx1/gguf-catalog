#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""annotate_catalog.py — 给现有 catalog.json 补上依赖标注（role / deps / dependency_index）。

为什么单独一个脚本：catalog.json 已经 1.6 GB，手机端 json.load 会 OOM；
CI runner（ubuntu-latest 16GB RAM）跑得动。【一次性补丁工具】下一次全量抓取会把字段直接写上。

幂等：已经有 deps / dependency_index 的模型不会被重算，不会改已有字段语义。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import dependencies as dependencies_mod  # noqa: E402
import taxonomy as taxonomy_mod  # noqa: E402


def build_taxonomy_index(models, tax):
    """与 fetch_catalog.build_taxonomy_index 等价的最小实现（避免跨脚本 import）。"""
    def _blank(name):
        return {"name": name, "count": 0, "downloads": 0, "repo_ids": []}
    kinds = {}
    for kid, name, _pts, _tgs, _rx in tax.kinds:
        kinds[kid] = _blank(name)
    arches = {aid: _blank(tax.arch_names.get(aid, aid)) for aid in tax.arch_names}
    opens = {lv: _blank(lv) for lv in ("fully-open", "open-weights", "unknown")}
    for m in sorted(models, key=lambda x: -int(x.get("downloads") or 0)):
        rid = m.get("repo_id") or ""
        dl = int(m.get("downloads") or 0)
        kid = m.get("kind") or tax.default_kind
        slot = kinds.setdefault(kid, _blank(tax.kind_names.get(kid, kid)))
        slot["count"] += 1
        slot["downloads"] += dl
        slot["repo_ids"].append(rid)
        for aid in m.get("arch") or [tax.default_arch]:
            aslot = arches.setdefault(aid, _blank(tax.arch_names.get(aid, aid)))
            aslot["count"] += 1
            aslot["downloads"] += dl
            aslot["repo_ids"].append(rid)
        lv = m.get("openness") or tax.default_openness
        oslot = opens.setdefault(lv, _blank(lv))
        oslot["count"] += 1
        oslot["downloads"] += dl
        oslot["repo_ids"].append(rid)
    def _compact(d):
        return {k: v for k, v in sorted(d.items(), key=lambda kv: -kv[1]["downloads"]) if v["count"] > 0}
    return {"kinds": _compact(kinds), "architectures": _compact(arches), "openness": _compact(opens)}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("usage: annotate_catalog.py catalog.json [out.json]", file=sys.stderr)
        return 2
    src = Path(argv[0])
    dst = Path(argv[1]) if len(argv) > 1 else src

    raw = json.loads(src.read_text(encoding="utf-8"))
    rules = dependencies_mod.get_rules()

    models = []
    for fam in raw.get("families") or []:
        if not isinstance(fam, dict):
            continue
        for m in fam.get("models") or []:
            if isinstance(m, dict):
                models.append(m)

    n_annot = 0
    for m in models:
        rules.annotate_model(m, m.get("kind") or "other")
        n_annot += 1

    raw["dependency_index"] = dependencies_mod.build_dependency_index(models, rules)
    # annotate_model 可能把纯组件仓库的 kind 改成 component；重建 taxonomy_index 与 stats
    try:
        tax = taxonomy_mod.get_taxonomy()
        raw["taxonomy_index"] = build_taxonomy_index(models, tax)
    except Exception as exc:  # import 失败等，不阻断 annotation
        print("WARN: 重建 taxonomy_index 失败: %s" % exc, file=sys.stderr)
    stats = raw.get("stats")
    if isinstance(stats, dict):
        stats["dependency_roles"] = len(raw["dependency_index"]["roles"])
        stats["deps_incomplete"] = sum(
            v.get("incomplete", 0) for v in raw["dependency_index"]["kinds"].values()
        )
        if "taxonomy_index" in raw and isinstance(raw["taxonomy_index"].get("kinds"), dict):
            stats["kinds"] = len(raw["taxonomy_index"]["kinds"])

    payload = json.dumps(raw, ensure_ascii=False, indent=1) + "\n"
    tmp = dst.parent / (dst.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(dst)
    print("annotated %d models -> %s (%.1f MB)" % (n_annot, dst, len(payload) / 1048576.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
