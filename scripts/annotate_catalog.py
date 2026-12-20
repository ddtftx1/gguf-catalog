#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""annotate_catalog.py — 给现有 catalog.json 补上依赖标注（role / deps / dependency_index）。

为什么单独一个脚本：catalog.json 已经 1.4 GB，手机端 json.load 会 OOM；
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
    stats = raw.get("stats")
    if isinstance(stats, dict):
        stats["dependency_roles"] = len(raw["dependency_index"]["roles"])
        stats["deps_incomplete"] = sum(
            v.get("incomplete", 0) for v in raw["dependency_index"]["kinds"].values()
        )

    payload = json.dumps(raw, ensure_ascii=False, indent=1) + "\n"
    tmp = dst.parent / (dst.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(dst)
    print("annotated %d models -> %s (%.1f MB)" % (n_annot, dst, len(payload) / 1048576.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
