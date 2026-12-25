#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""split_catalog.py — 把超大 catalog.json 按 2 GB 上限分片。

GitHub Release 单个资产硬限 2 GB（超过会 422 拒收）。当前 catalog 已 1.5 GB，
按 6.7 KB/模型增长，很快就会撞线。规则：

  - 总大小 <= max_bytes（默认 1,900,000,000，留 100 MB 余量）：原样输出单文件
    catalog.json，行为不变（不产生分片，不写 split 标志）。
  - 超过：按 family 粒度装箱切成 catalog.part-0001.json ...，并把 catalog.json
    换成一份小索引：{...元信息..., split:true, part_count, parts, families:[{name,
    downloads, models(计数), parts}]}。索引里保留 stats / taxonomy_index /
    dependency_index，但 families 不带 models 正文。
  - 单个 family 自己超过预算时拆成多个 partial 块（partial:true）。

配套：merge_parts.py 能把索引+分片合回完整 catalog（prepare 阶段做合并基线用）。

用法：python3 scripts/split_catalog.py --in catalog.json --out-dir dist [--max-bytes N]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

DEFAULT_MAX_BYTES = 1_900_000_000  # 留 100 MB 余量；GitHub 单资产硬限 2 GB
PART_PREFIX = "catalog.part-"


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=1) + "\n"


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write(path, text):
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return len(text.encode("utf-8"))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="src", required=True)
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--max-bytes", type=int,
                    default=int(os.environ.get("CATALOG_PART_MAX_BYTES") or DEFAULT_MAX_BYTES))
    args = ap.parse_args(argv)

    src = Path(args.src)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    raw = json.loads(src.read_text(encoding="utf-8"))
    families = raw.get("families") or []
    meta_keys = ("schema", "generated_at", "source", "endpoint", "discovery",
                 "stats", "taxonomy_index", "dependency_index")
    head_meta = {k: raw[k] for k in meta_keys if k in raw}

    # 清掉上一次的分片，避免数量变少时留下陈旧文件
    for old in out_dir.glob(PART_PREFIX + "*.json"):
        old.unlink()

    whole = src.stat().st_size
    if whole <= args.max_bytes:
        dst = out_dir / "catalog.json"
        dst.write_bytes(src.read_bytes())
        print("single file %d bytes (<= %d) -> %s" % (whole, args.max_bytes, dst))
        return 0

    budget = args.max_bytes - 400  # 每块 wrapper（part/of/schema/generated_at）的余量
    parts = []          # list[list[family_dict]]
    cur = []
    cur_bytes = 0

    def flush():
        nonlocal cur, cur_bytes
        if cur:
            parts.append(cur)
            cur = []
            cur_bytes = 0

    for fam in families:
        fam_bytes = len(_dump(fam).encode("utf-8"))
        if cur_bytes + fam_bytes <= budget:
            cur.append(fam)
            cur_bytes += fam_bytes
            continue
        flush()
        if fam_bytes <= budget:
            cur.append(fam)
            cur_bytes += fam_bytes
            continue
        # 单个 family 就超过预算：按 model 拆成 partial 块
        name = fam.get("name") or ""
        downloads = fam.get("downloads", 0)
        chunk = []
        chunk_bytes = 0
        for m in fam.get("models") or []:
            mb = len(_dump(m).encode("utf-8"))
            if chunk and chunk_bytes + mb > budget:
                cur.append({"name": name, "downloads": downloads, "partial": True, "models": chunk})
                flush()
                chunk = []
                chunk_bytes = 0
            chunk.append(m)
            chunk_bytes += mb
        if chunk:
            cur.append({"name": name, "downloads": downloads, "partial": True, "models": chunk})
            flush()
    flush()

    n = len(parts)
    part_infos = []
    fam_parts = {}
    fam_counts = {}
    for i, fams in enumerate(parts, 1):
        name = "%s%04d.json" % (PART_PREFIX, i)
        payload = {
            "schema": raw.get("schema", 1),
            "generated_at": raw.get("generated_at", ""),
            "part": i,
            "of": n,
            "families": fams,
        }
        text = _dump(payload)
        size = _write(out_dir / name, text)
        part_infos.append({
            "file": name,
            "size": size,
            "sha256": _sha256_text(text),
            "models": sum(len(f.get("models") or []) for f in fams),
            "families": sorted({f.get("name") or "" for f in fams}),
        })
        for f in fams:
            fn = f.get("name") or ""
            lst = fam_parts.setdefault(fn, [])
            if name not in lst:
                lst.append(name)
            fam_counts[fn] = fam_counts.get(fn, 0) + len(f.get("models") or [])

    index = dict(head_meta)
    index["split"] = True
    index["part_count"] = n
    index["parts"] = part_infos
    index["families"] = [
        {"name": f.get("name") or "", "downloads": f.get("downloads", 0),
         "models": fam_counts.get(f.get("name") or "", 0),
         "parts": fam_parts.get(f.get("name") or "", [])}
        for f in families
    ]
    idx_text = _dump(index)
    _write(out_dir / "catalog.json", idx_text)
    print("split into %d parts; index %d bytes; largest part %d bytes"
          % (n, len(idx_text.encode("utf-8")), max([p["size"] for p in part_infos] or [0])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
