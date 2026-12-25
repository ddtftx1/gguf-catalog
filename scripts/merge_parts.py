#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""merge_parts.py — 把 split_catalog 产出的索引+分片合回完整 catalog.json。

prepare 阶段下载的 catalog.json 如果带 "split": true，它就是索引（families 只有
统计没有 models）。直接把索引当合并基线会让上一版模型全丢，所以合并不前先跑本脚本。

用法：python3 scripts/merge_parts.py --index catalog.json --dir . --out full.json
      （等价：--dir 与 index 同目录时自动按 parts[].file 拉取）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=1) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", required=True)
    ap.add_argument("--dir", default=".")
    ap.add_argument("--out", default=".")
    args = ap.parse_args(argv)

    idx = _load(args.index)
    base_dir = Path(args.dir)
    out = Path(args.out)

    if not idx.get("split"):
        # 非分片：原样拷过去
        out.write_text(json.dumps(idx, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print("not split; copied as-is")
        return 0

    # 按 parts[].file 顺序读分片，按 family name 归并
    merged_fams = {}
    order = []
    for pinfo in idx.get("parts") or []:
        fname = pinfo.get("file") or ""
        p = base_dir / fname
        if not p.exists():
            print("WARN: missing part %s" % p, file=sys.stderr)
            continue
        part = _load(p)
        for fam in part.get("families") or []:
            name = fam.get("name") or ""
            if name not in merged_fams:
                merged_fams[name] = {"name": name, "downloads": fam.get("downloads", 0), "models": []}
                order.append(name)
            merged_fams[name]["models"].extend(fam.get("models") or [])

    out_obj = {k: v for k, v in idx.items() if k not in ("split", "part_count", "parts", "families")}
    fams = [merged_fams[n] for n in order]
    # 按索引里的 families 顺序排（保持旧顺序）
    idx_order = [f.get("name") for f in idx.get("families") or []]
    fams.sort(key=lambda f: idx_order.index(f["name"]) if f["name"] in idx_order else len(idx_order))
    out_obj["families"] = fams
    out.write_text(_dump(out_obj), encoding="utf-8")
    print("merged %d parts -> %s (%d models)"
          % (len(idx.get("parts") or []), out, sum(len(f["models"]) for f in fams)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
