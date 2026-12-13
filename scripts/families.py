#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""families.py — 模型家族分组规则。

规则全部来自 config/family_patterns.json，代码里不内建任何模型名，
方便后续通过改 JSON + 重新触发 workflow 调整分组。

匹配顺序：
  1. families[] 数组顺序（配置里越靠前优先级越高）
  2. 先对 repo_id 做不区分大小写的正则搜索
  3. repo_id 不命中，再对文件名列表依次试探
  4. 全部不命中 -> default_family（默认“其他/未归类”）

用法（自测）：
    python3 scripts/families.py unsloth/Qwen4-35B-A3B-GGUF
    -> Qwen
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config" / "family_patterns.json"
DEFAULT_FAMILY = "其他/未归类"


class FamilyMatcher:
    """从 JSON 加载家族规则，匹配 repo_id + 文件名。"""

    def __init__(self, config_path=None):
        path = Path(config_path) if config_path else DEFAULT_CONFIG
        self.default_family = DEFAULT_FAMILY
        self._rules = []  # [(name, compiled_regex)]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:  # 配置写坏了不能直接死，退化成全量未知
            print("[families] 配置读取失败 %s: %s" % (path, exc), file=sys.stderr)
            return

        self.default_family = data.get("default_family") or DEFAULT_FAMILY
        for item in data.get("families") or []:
            name = (item or {}).get("name")
            patterns = (item or {}).get("patterns") or []
            if not name or not patterns:
                continue
            for pat in patterns:
                try:
                    self._rules.append((name, re.compile(pat, re.IGNORECASE)))
                except re.error as exc:
                    print("[families] 正则无效 %r: %s" % (pat, exc), file=sys.stderr)

    @property
    def names(self):
        return [name for name, _ in self._rules]

    def match(self, repo_id, file_names=()):
        rid = repo_id or ""
        for name, regex in self._rules:
            if regex.search(rid):
                return name
        for file_name in file_names:
            fn = file_name or ""
            for name, regex in self._rules:
                if regex.search(fn):
                    return name
        return self.default_family


_DEFAULT = None


def get_matcher(config_path=None):
    global _DEFAULT
    if config_path is not None:
        return FamilyMatcher(config_path)
    if _DEFAULT is None:
        _DEFAULT = FamilyMatcher()
    return _DEFAULT


def match(repo_id, file_names=(), config_path=None):
    return get_matcher(config_path).match(repo_id, file_names)


def main(argv):
    if len(argv) < 2:
        print("usage: families.py <repo_id> [...]", file=sys.stderr)
        return 2
    matcher = get_matcher()
    for repo_id in argv[1:]:
        print("%s\t%s" % (matcher.match(repo_id), repo_id))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
