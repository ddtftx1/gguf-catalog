#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""taxonomy.py — 模型三重分类：能力类型(kind) / 推理架构(arch) / 开源透明度(openness)。

设计原则与 families.py 一致：所有规则来自 config/taxonomy.json，代码内不内建模型名。

kind 判定优先级：
  1. HF pipeline_tag（最权威，作者自行声明）
  2. HF tags 交集（补充 pipeline_tag 缺失或不准的情况）
  3. 仓库名/文件名兜底正则
  4. default_kind

arch 判定：仓库名 + 文件名正则，可多值叠加（例如 deepseek-v3-moe 同时是 moe）。
未命中任何非标准架构时归为 default_arch（transformer）。

openness 判定：纯 repo_id 正则白名单，命中即打标；未命中为 unknown。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config" / "taxonomy.json"

DEFAULT_KIND = "other"
DEFAULT_ARCH = "transformer"
DEFAULT_OPENNESS = "unknown"


def _compile_all(patterns):
    out = []
    for pat in patterns or []:
        try:
            out.append(re.compile(pat, re.IGNORECASE))
        except re.error as exc:
            print("[taxonomy] 正则无效 %r: %s" % (pat, exc), file=sys.stderr)
    return out


class Taxonomy:
    """从 taxonomy.json 加载三重分类规则。"""

    def __init__(self, config_path=None):
        path = Path(config_path) if config_path else DEFAULT_CONFIG
        self.default_kind = DEFAULT_KIND
        self.default_arch = DEFAULT_ARCH
        self.default_arch_name = DEFAULT_ARCH
        self.default_openness = DEFAULT_OPENNESS
        self.kinds = []                 # [(id, name, set(pipeline_tags), set(tags), [regex])]
        self.kind_names = {}            # id -> name
        self.archs = []                 # [(id, name, [regex])]
        self.arch_names = {}            # id -> name
        self.openness = []              # [(level, name, org, [regex])]
        self._loaded = False

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            print("[taxonomy] 配置不存在：%s" % path, file=sys.stderr)
            return
        except Exception as exc:
            print("[taxonomy] 配置读取失败 %s: %s" % (path, exc), file=sys.stderr)
            return

        self.default_kind = data.get("default_kind") or DEFAULT_KIND
        self.default_arch = data.get("default_arch") or DEFAULT_ARCH
        self.default_arch_name = data.get("default_arch_name") or self.default_arch
        self.default_openness = data.get("default_openness") or DEFAULT_OPENNESS

        for item in data.get("kinds") or []:
            kid = (item or {}).get("id")
            if not kid:
                continue
            name = item.get("name") or kid
            self.kinds.append((
                kid,
                name,
                set(item.get("pipeline_tags") or []),
                set(item.get("tags") or []),
                _compile_all(item.get("patterns")),
            ))
            self.kind_names[kid] = name

        for item in data.get("architectures") or []:
            aid = (item or {}).get("id")
            if not aid:
                continue
            name = item.get("name") or aid
            self.archs.append((aid, name, _compile_all(item.get("patterns"))))
            self.arch_names[aid] = name

        self.arch_names.setdefault(self.default_arch, self.default_arch_name)

        op = data.get("openness") or {}
        for level in ("fully-open", "open-weights"):
            for item in op.get(level) or []:
                nm = (item or {}).get("name")
                if not nm:
                    continue
                self.openness.append((level, nm, item.get("org") or "", _compile_all(item.get("patterns"))))

        self._loaded = True

    # ---------------- kind ----------------
    def classify_kind(self, pipeline_tag, tags, haystack):
        """返回 kind id。haystack 为仓库名+文件名的合并字符串。"""
        tag_set = {t.lower() for t in (tags or []) if isinstance(t, str)}
        pt = (pipeline_tag or "").strip().lower()

        # 1) pipeline_tag 精确匹配
        if pt:
            for kid, _name, pts, _tags, _rx in self.kinds:
                if pt in pts:
                    return kid
        # 2) tags 交集
        if tag_set:
            for kid, _name, _pts, tgs, _rx in self.kinds:
                if tgs and (tag_set & tgs):
                    return kid
        # 3) 名称正则兜底
        if haystack:
            for kid, _name, _pts, _tgs, rx in self.kinds:
                for r in rx:
                    if r.search(haystack):
                        return kid
        return self.default_kind

    # ---------------- arch ----------------
    def classify_arch(self, haystack):
        """返回 arch id 列表。未命中非标准架构时返回 [default_arch]。"""
        hits = []
        if haystack:
            for aid, _name, rxs in self.archs:
                for r in rxs:
                    if r.search(haystack):
                        hits.append(aid)
                        break
        if not hits:
            return [self.default_arch]
        return hits

    # ---------------- openness ----------------
    def classify_openness(self, repo_id):
        """返回 (level, name, org)。未命中返回 (default_openness, "", "")。"""
        rid = repo_id or ""
        for level, nm, org, rxs in self.openness:
            for r in rxs:
                if r.search(rid):
                    return level, nm, org
        return self.default_openness, "", ""

    def describe(self, model):
        """对单个模型产出三重标签，返回可直接写入 catalog 的 dict。"""
        rid = model.get("repo_id") or ""
        names = [f.get("file_name") or "" for f in model.get("files") or []]
        haystack = rid + " " + " ".join(names)

        kind = self.classify_kind(model.get("pipeline_tag"), model.get("tags"), haystack)
        archs = self.classify_arch(haystack)
        level, oname, org = self.classify_openness(rid)

        out = {
            "kind": kind,
            "arch": archs,
            "openness": level,
        }
        if oname:
            out["series"] = {"name": oname, "org": org, "openness": level}
        return out


_DEFAULT = None


def get_taxonomy(config_path=None):
    global _DEFAULT
    if config_path is not None:
        return Taxonomy(config_path)
    if _DEFAULT is None:
        _DEFAULT = Taxonomy()
    return _DEFAULT


def main(argv):
    if len(argv) < 2:
        print("usage: taxonomy.py <repo_id> [...]", file=sys.stderr)
        return 2
    tax = get_taxonomy()
    for rid in argv[1:]:
        fake = {"repo_id": rid, "files": []}
        d = tax.describe(fake)
        print("%s\tkind=%s\tarch=%s\topenness=%s" % (rid, d["kind"], ",".join(d["arch"]), d["openness"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
