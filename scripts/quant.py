#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""quant.py — GGUF 量化标签归一化。

规则：按「从具体到宽泛」的顺序匹配 token，命中即返回；
解析不出返回 ("UNKNOWN", "")，任何情况下都不抛异常。

用法（自测）：
    python3 scripts/quant.py "Q4_K_M/model-Q4_K_M-00001-of-00002.gguf"
    -> Q4_K_M\tQ4_K_M
"""

from __future__ import annotations

import re
import sys

UNKNOWN = "UNKNOWN"

# 顺序敏感：更长 / 更具体的 token 必须排在其前缀之前。
# 每项匹配时追加负向前瞻 (?![0-9A-Z_])，避免 Q4_0 吃掉 Q4_0_4_4、Q2_K 吃掉 Q2_K_S。
_TOKENS: list[str] = [
    # I-quant（最具体，先匹配）
    "IQ2_XXS", "IQ2_XS", "IQ3_XXS", "IQ3_XS",
    "IQ4_XS", "IQ4_NL",
    "IQ2_S", "IQ2_M", "IQ3_S", "IQ3_M", "IQ1_S", "IQ1_M",
    # K-quant 带后缀
    "Q2_K_S", "Q3_K_S", "Q3_K_M", "Q3_K_L",
    "Q4_K_S", "Q4_K_M", "Q4_K_L",
    "Q5_K_S", "Q5_K_M", "Q5_K_L",
    "Q6_K_L",
    # K-quant 裸标签
    "Q2_K", "Q3_K", "Q4_K", "Q5_K", "Q6_K", "Q8_K",
    # 老式 qx_y，含 S3 分块变体（必须排在 Q4_0 之前）
    "Q4_0_4_4", "Q4_0_4_8", "Q4_0_8_8",
    "Q4_0", "Q4_1", "Q5_0", "Q5_1", "Q8_0", "Q8_1", "Q2_0",
    # 浮点 / 特殊格式
    "MXFP4", "TQ1_0", "TQ2_0",
    "BF16", "FP16", "F16", "FP32", "F32", "FP8",
    "INT8", "INT4",
    "AWQ", "GPTQ",
]

_RULES = [
    (tok, re.compile(re.escape(tok) + r"(?![0-9A-Z_])", re.IGNORECASE))
    for tok in _TOKENS
]

# 通用兜底：形状仍像量化、但不在 _TOKENS 里的标签，统一大写输出。
_GENERIC = re.compile(
    r"(?:^|[/_\-. ])"
    r"(iq[1-4]_[a-z]{1,3}"
    r"|q[2-8]_k(?:_[smlx]+)?"
    r"|q[2-8]_[0-8](?:_[0-9]_[0-9])?"
    r"|(?:bf|fp|f)16|(?:bf|fp|f)32"
    r"|mxfp[48]|fp[48]|int[48]|tq[12]_[0-9])"
    r"(?![0-9a-z])",
    re.IGNORECASE,
)

_RANK = {tok: i for i, tok in enumerate(_TOKENS)}


def normalize(path: str) -> tuple:
    """返回 (quant_label, quant_raw)。quant_raw 为命中的原始片段。"""
    try:
        text = path or ""
        if not text:
            return UNKNOWN, ""
        for label, pattern in _RULES:
            m = pattern.search(text)
            if m:
                return label, m.group(0)
        m = _GENERIC.search(text)
        if m:
            raw = m.group(1)
            return raw.upper(), raw
        return UNKNOWN, ""
    except Exception:  # 兜底：任何异常都不允许打断抓取
        return UNKNOWN, ""


def rank(label: str) -> int:
    """量化标签排序权重，越小越靠前；UNKNOWN 固定最后。"""
    if not label or label == UNKNOWN:
        return 10000
    return _RANK.get(label, 5000)


def main(argv: list) -> int:
    if len(argv) < 2:
        print("usage: quant.py <path-or-filename> [...]", file=sys.stderr)
        return 2
    for arg in argv[1:]:
        label, raw = normalize(arg)
        print("%s\t%s\t%s" % (label, raw or "-", arg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
