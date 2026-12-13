#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fetch_catalog.py — 从 hf-mirror 抓取 GGUF 元数据，生成静态 catalog.json。

硬性约束（与 README / Q8 验收表一致）：
  1. 7 天刷新闸门：非手动触发且距上次 generated_at < REFRESH_DAYS -> 零网络请求退出。
  2. 分页只用 cursor（解析 Link 头的 rel="next"），不使用 page 参数。
  3. 发现条件 filter=gguf；search 仅作可选补充，默认关闭。
  4. 串行请求，间隔 >= RATE_INTERVAL（硬下限 0.5s）。
  5. 429 解析 RateLimit 头 t=<秒> 精确等待，否则指数退避 + 抖动，最多 MAX_RETRIES 次。
  6. 单仓库失败只跳过并记日志，不中断整体。
  7. 结果为空 -> 非零退出，绝不覆盖已有 catalog.json。

只依赖 Python 标准库，Termux / GitHub Actions 直接跑。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import families as families_mod  # noqa: E402
import quant as quant_mod  # noqa: E402
import taxonomy as taxonomy_mod  # noqa: E402

SCHEMA_VERSION = 1
DEFAULT_ENDPOINT = "https://hf-mirror.com"
USER_AGENT = "gguf-catalog/1.0 (+https://github.com/OWNER/gguf-catalog)"
GGUF_SUFFIX = ".gguf"
RAW_SUFFIXES = (".safetensors", ".bin", ".pth", ".pt", ".ckpt")
BASE_PARAMS = [
    ("filter", "gguf"),
    ("sort", "downloads"),
    ("direction", "-1"),
    ("expand", "lastModified"),
    ("expand", "downloads"),
    ("expand", "likes"),
    ("expand", "sha"),
    ("expand", "pipeline_tag"),
    ("expand", "tags"),
]


class FetchError(RuntimeError):
    pass


def log(msg):
    print("[%s] %s" % (datetime.now(timezone.utc).strftime("%H:%M:%S"), msg), flush=True)


def env_str(name, default=""):
    val = os.environ.get(name)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return default


def env_int(name, default, minimum=None, maximum=None):
    try:
        val = int(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return default
    if minimum is not None and val < minimum:
        return minimum
    if maximum is not None and val > maximum:
        return maximum
    return val


def env_float(name, default, minimum=None):
    try:
        val = float(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return default
    if minimum is not None and val < minimum:
        return minimum
    return val


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(text):
    if not text or not isinstance(text, str):
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_http_date(text):
    """解析 HTTP-date 格式的 Retry-After（RFC 7231）；失败返回 None。"""
    if not text:
        return None
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(text.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def emit_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s=%s\n" % (key, str(value).replace("\n", " ")))
    except OSError as exc:
        log("写 GITHUB_OUTPUT 失败: %s" % exc)

class Client:
    """串行 HTTP 客户端：限速、429 精确等待、重试上限、绝不并发。"""

    def __init__(self, endpoint, token, interval, max_retries, timeout):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.interval = max(0.5, float(interval))
        self.max_retries = max(0, int(max_retries))
        self.timeout = max(5.0, float(timeout))
        self.requests = 0
        self._last = 0.0

    def _headers(self):
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if self.token:
            headers["Authorization"] = "Bearer %s" % self.token
        return headers

    def _pace(self):
        wait = self._last + self.interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def _raw(self, url):
        self._pace()
        self.requests += 1
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read() or b""
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            return 0, {}, str(exc).encode("utf-8", "replace")

    def get_json(self, url, label):
        attempt = 0
        while True:
            status, headers, body = self._raw(url)
            if status == 200:
                try:
                    return json.loads(body.decode("utf-8")), headers
                except (ValueError, UnicodeDecodeError) as exc:
                    raise FetchError("%s: JSON 解析失败: %s" % (label, exc))
            if status in (429, 503):
                wait = wait_from_ratelimit(headers, attempt)
                log("%s -> HTTP %d，等待 %.1fs（另加 %.1fs 限速间隔）后重试（%d/%d）" % (label, status, wait, self.interval, attempt + 1, self.max_retries))
                if attempt >= self.max_retries:
                    raise FetchError("%s: 重试耗尽（HTTP %d）" % (label, status))
                time.sleep(wait)
                attempt += 1
                continue
            if status == 0:
                if attempt >= self.max_retries:
                    raise FetchError("%s: 网络错误 %s" % (label, body[:200].decode("utf-8", "replace")))
                time.sleep(min(30.0, 2.0 ** attempt) + random.uniform(0.0, 0.5))
                attempt += 1
                continue
            raise FetchError("%s: HTTP %d %s" % (label, status, body[:300].decode("utf-8", "replace")))


def wait_from_ratelimit(headers, attempt):
    """优先用 RateLimit 头精确等待；没有则指数退避 + 抖动。"""
    retry_after = headers.get("retry-after")
    if retry_after:
        try:
            return max(1.0, float(retry_after) + 1.0)
        except ValueError:
            parsed = parse_http_date(retry_after)
            if parsed is not None:
                return max(1.0, (parsed - now_utc()).total_seconds() + 1.0)
    rl = headers.get("ratelimit") or ""
    m = re.search(r"t\s*=\s*(\d+(?:\.\d+)?)", rl)
    if m:
        return float(m.group(1)) + 1.0
    policy = headers.get("ratelimit-policy") or ""
    m = re.search(r"w\s*=\s*(\d+(?:\.\d+)?)", policy)
    if m:
        return min(float(m.group(1)), 300.0) + 1.0
    return min(60.0, 2.0 ** attempt) + random.uniform(0.0, 0.75)


def models_url(endpoint, page_size, cursor=None, search=""):
    params = list(BASE_PARAMS) + [("limit", str(page_size))]
    if search:
        params.append(("search", search))
    if cursor:
        params.append(("cursor", cursor))
    return "%s/api/models?%s" % (endpoint, urllib.parse.urlencode(params))


def next_cursor(link_header):
    """从 Link 头里只取 rel="next" 的 cursor 参数值，其它一律丢弃。"""
    if not link_header or not isinstance(link_header, str):
        return None
    for url, rel in re.findall(r'<([^>]+)>\s*;\s*rel\s*=\s*"?([A-Za-z]+)"?', link_header):
        if rel.lower() != "next":
            continue
        query = urllib.parse.urlparse(url).query
        values = urllib.parse.parse_qs(query).get("cursor") or []
        if values and values[0].strip():
            return values[0].strip()
    return None


def tree_url(endpoint, repo_id):
    rid = urllib.parse.quote(repo_id, safe="/")
    return "%s/api/models/%s/tree/main?recursive=true" % (endpoint, rid)


def classify(path):
    lower = path.lower()
    if lower.endswith(GGUF_SUFFIX):
        return "gguf"
    for suffix in RAW_SUFFIXES:
        if lower.endswith(suffix):
            return "raw"
    return "other"


def build_files(items, keep_kinds):
    """把 /tree 返回项转成 catalog 的 files[]。只保留 keep_kinds。"""
    files = []
    for item in items or []:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        path = item.get("path") or ""
        if not path:
            continue
        kind = classify(path)
        if kind not in keep_kinds:
            continue
        lfs = item.get("lfs") if isinstance(item.get("lfs"), dict) else {}
        sha = str(lfs.get("oid") or "").strip()
        size = item.get("size")
        if not isinstance(size, int):
            size = lfs.get("size") if isinstance(lfs.get("size"), int) else 0
        label, raw = quant_mod.normalize(path)
        files.append({
            "path": path,
            "file_name": path.rsplit("/", 1)[-1],
            "size": int(size or 0),
            "kind": kind,
            "quant_label": label,
            "quant_raw": raw,
            "sha256": sha,
        })
    files.sort(key=lambda f: (quant_mod.rank(f["quant_label"]), -f["size"], f["path"]))
    return files

def gate_should_skip(out_path, force, refresh_days):
    """第二道 7 天闸门：返回 (skip, reason)。

    基准时间来源优先级：
      1. LAST_GENERATED_AT，CI 从最近一次 Release 资产的 updatedAt 取；
         main 分支不再存 catalog.json，这是 CI 下唯一可靠的锚点。
      2. 本地 catalog.json 的 generated_at，用于手动运行或旧布局。
    两道都不存在时按首次抓取处理。判定语义（7 天窗口、force 放行）不变。
    """
    if force:
        return False, "强制刷新（workflow_dispatch / FORCE_REFRESH=1），忽略 7 天闸门"

    baseline = parse_iso(env_str("LAST_GENERATED_AT"))
    source = "Release catalog generated_at"
    if baseline is None:
        source = "本地 catalog.json"
        try:
            data = json.loads(Path(out_path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False, "无 Release 时间戳也无本地 catalog.json，首次抓取"
        except (OSError, ValueError) as exc:
            return False, "本地 catalog.json 不可读（%s），按首次抓取" % exc
        baseline = parse_iso(data.get("generated_at")) if isinstance(data, dict) else None
        if baseline is None:
            return False, "本地 catalog.json 缺少 generated_at，按首次抓取"

    age = now_utc() - baseline
    window = timedelta(days=refresh_days)
    if age < window:
        remain = str(window - age).split(".")[0]
        return True, "未到刷新周期，跳过（基准 %s %s，还需 %s）" % (source, iso(baseline), remain)
    return False, "距上次生成 %s（%s %s），超过 %d 天阈值" % (str(age).split(".")[0], source, iso(baseline), refresh_days)


def collect_models(client, args, endpoint):
    """cursor 分页拉列表，返回 (ordered dict, 页数)。"""
    models = {}
    pages = 0
    cursor = None
    while pages < args.max_pages and len(models) < args.max_models:
        pages += 1
        url = models_url(endpoint, args.page_size, cursor, args.search)
        log("列表第 %d 页（已收 %d）" % (pages, len(models)))
        try:
            data, headers = client.get_json(url, "models/page-%d" % pages)
        except FetchError as exc:
            if pages == 1:
                raise
            log("%s；保留已有 %d 条并停止分页" % (exc, len(models)))
            break
        if not isinstance(data, list) or not data:
            log("列表返回空，分页结束")
            break
        for item in data:
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or item.get("modelId") or "").strip()
            if not rid or rid in models:
                continue
            models[rid] = {
                "repo_id": rid,
                "downloads": int(item.get("downloads") or 0),
                "likes": int(item.get("likes") or 0),
                "last_modified": str(item.get("lastModified") or item.get("createdAt") or ""),
                "sha": str(item.get("sha") or ""),
                "pipeline_tag": str(item.get("pipeline_tag") or ""),
                "tags": [t for t in (item.get("tags") or []) if isinstance(t, str)],
            }
            if len(models) >= args.max_models:
                break
        cursor = next_cursor(headers.get("link"))
        if not cursor:
            log("Link 头无 rel=next，分页结束")
            break
    return models, pages


def build_models(client, endpoint, raw_models, keep_kinds, include_raw_only=False, tax=None):
    """逐个仓库拉文件树；单仓库失败只跳过。

    include_raw_only=False（默认）：只收含 .gguf 的仓库，符合 llama.cpp 工具箱定位。
    include_raw_only=True：只有 safetensors/bin 等原始权重的仓库也收，kind=raw，
    前端提示“需转换”，避免以后为了接单下载整模型而改 catalog 结构。
    """
    models = []
    skipped = []
    total = len(raw_models)
    for index, (rid, meta) in enumerate(raw_models.items(), 1):
        try:
            data, _ = client.get_json(tree_url(endpoint, rid), rid)
            items = data if isinstance(data, list) else []
            files = build_files(items, keep_kinds)
        except FetchError as exc:
            log("跳过 %s：%s" % (rid, exc))
            skipped.append(rid)
            continue
        has_gguf = any(f["kind"] == "gguf" for f in files)
        has_raw = any(f["kind"] == "raw" for f in files)
        if not has_gguf and not (include_raw_only and has_raw):
            log("跳过 %s：无 gguf 文件" % rid)
            skipped.append(rid)
            continue
        model = dict(meta)
        model["files"] = files
        if tax is not None:
            model.update(tax.describe(model))
        models.append(model)
        if index % 20 == 0 or index == total:
            log("进度 %d/%d，已收录 %d" % (index, total, len(models)))
    return models, skipped


def group_families(models, matcher):
    """按家族分组；家族内按 downloads 降序，家族按总 downloads 降序，未归类固定最后。"""
    buckets = {}
    for model in models:
        names = [f.get("file_name") or "" for f in model.get("files") or []]
        family = matcher.match(model.get("repo_id") or "", names)
        buckets.setdefault(family, []).append(model)
    default_family = matcher.default_family
    families = []
    for name, items in buckets.items():
        items.sort(key=lambda m: (-int(m.get("downloads") or 0), m.get("repo_id") or ""))
        total = sum(int(m.get("downloads") or 0) for m in items)
        families.append({"name": name, "downloads": total, "models": items})
    families.sort(key=lambda fam: (-fam["downloads"], fam["name"]))
    families.sort(key=lambda fam: fam["name"] == default_family)
    return families


def build_taxonomy_index(models, tax):
    """按 kind / arch / openness 三个维度建立索引，供前端直接筛选。
    每个维度：{"<id>": {"name": str, "count": int, "downloads": int, "repo_ids": [...]}}
    repo_ids 按 downloads 降序，便于前端「看某类里最热的是哪些」。
    """
    def _blank(name):
        return {"name": name, "count": 0, "downloads": 0, "repo_ids": []}

    kinds = {}
    for kid, name, _pts, _tgs, _rx in tax.kinds:
        kinds[kid] = _blank(name)
    arches = {aid: _blank(tax.arch_names.get(aid, aid)) for aid in tax.arch_names}
    open_names = {
        "fully-open": "完全开源（代码+权重+数据）",
        "open-weights": "仅开放权重",
        "unknown": "未标注",
    }
    opens = {lv: _blank(open_names.get(lv, lv)) for lv in open_names}

    ordered = sorted(models, key=lambda m: -int(m.get("downloads") or 0))
    for m in ordered:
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
        oslot = opens.setdefault(lv, _blank(open_names.get(lv, lv)))
        oslot["count"] += 1
        oslot["downloads"] += dl
        oslot["repo_ids"].append(rid)

    # 只保留有命中的维度，按 downloads 降序
    def _compact(d, keep_names=False):
        return {k: v for k, v in sorted(d.items(), key=lambda kv: -kv[1]["downloads"]) if v["count"] > 0}

    return {
        "kinds": _compact(kinds),
        "architectures": _compact(arches),
        "openness": _compact(opens),
    }


def write_summary(status, note, catalog, elapsed, skipped):
    """status: 成功 / 跳过 / 失败。skip 也写一条，方便在 Actions 页面看出为何没更新。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## gguf-catalog 抓取结果", "", "| 项 | 值 |", "| --- | --- |"]
    lines.append("| 状态 | %s |" % status)
    lines.append("| 说明 | %s |" % str(note).replace("|", "/"))
    if status == "成功" and catalog:
        stats = catalog.get("stats") or {}
        lines.append("| 生成时间 | %s |" % catalog.get("generated_at"))
        lines.append("| 家族数 | %s |" % stats.get("families"))
        lines.append("| 模型数 | %s |" % stats.get("models"))
        lines.append("| gguf 文件数 | %s |" % stats.get("gguf_files"))
        lines.append("| 总文件数 | %s |" % stats.get("files"))
        lines.append("| 请求数 | %s |" % stats.get("requests"))
    if skipped:
        preview = ", ".join(skipped[:10])
        if len(skipped) > 10:
            preview += " …"
        lines.append("| 跳过仓库 | %d：%s |" % (len(skipped), preview.replace("|", "/")))
    lines.append("| 耗时 | %.1fs |" % elapsed)
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        pass

def build_parser():
    parser = argparse.ArgumentParser(description="抓取 hf-mirror GGUF 元数据并生成 catalog.json")
    parser.add_argument("--out", default=str(ROOT / "catalog.json"), help="catalog 输出路径")
    parser.add_argument("--endpoint", default=env_str("HF_ENDPOINT", DEFAULT_ENDPOINT), help="镜像地址")
    parser.add_argument("--page-size", type=int, default=env_int("PAGE_SIZE", 50, 1, 100))
    parser.add_argument("--max-pages", type=int, default=env_int("MAX_PAGES", 10, 1, 200))
    parser.add_argument("--max-models", type=int, default=env_int("MAX_MODELS", 2000, 1, 20000))
    parser.add_argument("--rate-interval", type=float, default=env_float("RATE_INTERVAL", 1.0, 0.5))
    parser.add_argument("--max-retries", type=int, default=env_int("MAX_RETRIES", 3, 0, 10))
    parser.add_argument("--refresh-days", type=int, default=env_int("REFRESH_DAYS", 7, 1, 365))
    parser.add_argument("--timeout", type=float, default=env_float("HTTP_TIMEOUT", 30.0, 5.0))
    parser.add_argument("--keep-kinds", default=env_str("KEEP_KINDS", "gguf,raw"), help="逗号分隔：gguf,raw,other")
    parser.add_argument("--search", default=env_str("SEARCH_QUERY", ""), help="可选补充搜索词，默认空（不作主发现条件）")
    parser.add_argument("--include-raw-only", action="store_true", default=str(env_str("INCLUDE_RAW_ONLY", "0")).lower() in ("1", "true", "yes", "on"), help="无 gguf 但有 raw 权重的仓库也收录")
    parser.add_argument("--check-only", action="store_true", help="只跑 7 天闸门并把 skip 写进 GITHUB_OUTPUT")
    parser.add_argument("--force", action="store_true", help="忽略 7 天闸门")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    force = bool(args.force) or env_str("FORCE_REFRESH").lower() in ("1", "true", "yes", "on")
    endpoint = args.endpoint.rstrip("/")
    out_path = Path(args.out).expanduser()
    keep_kinds = {k.strip() for k in str(args.keep_kinds).split(",") if k.strip()} or {"gguf", "raw"}

    skip, reason = gate_should_skip(out_path, force, args.refresh_days)
    log(reason)
    if args.check_only:
        emit_output("skip", "true" if skip else "false")
        emit_output("reason", reason.replace("\n", " "))
        print("skip=%s" % ("true" if skip else "false"))
        return 0
    if skip:
        emit_output("skip", "true")
        write_summary("跳过", reason, None, 0.0, [])
        return 0

    started = time.time()
    token = env_str("HF_TOKEN")
    if not token:
        log("警告：未检测到 HF_TOKEN，按匿名限流运行")
    client = Client(endpoint, token, args.rate_interval, args.max_retries, args.timeout)

    try:
        raw_models, pages = collect_models(client, args, endpoint)
    except FetchError as exc:
        log("致命错误：列表拉取失败：%s" % exc)
        write_summary("失败", "列表拉取失败：%s" % exc, None, time.time() - started, [])
        return 10
    log("列表共发现 %d 个仓库（%d 页）" % (len(raw_models), pages))
    if not raw_models:
        log("错误：未发现任何模型，不写入 catalog.json")
        write_summary("失败", "未发现任何模型", None, time.time() - started, [])
        return 11

    tax = taxonomy_mod.get_taxonomy()
    models, skipped = build_models(client, endpoint, raw_models, keep_kinds, args.include_raw_only, tax)
    if not models:
        log("错误：没有任何可用模型，保留上一版 catalog.json")
        write_summary("失败", "没有任何可用模型", None, time.time() - started, skipped)
        return 12

    families = group_families(models, families_mod.get_matcher())
    gguf_files = 0
    all_files = 0
    for fam in families:
        for model in fam["models"]:
            for item in model["files"]:
                all_files += 1
                if item["kind"] == "gguf":
                    gguf_files += 1
    if gguf_files == 0:
        log("错误：gguf 文件数为 0，不写入 catalog.json")
        write_summary("失败", "gguf 文件数为 0", None, time.time() - started, skipped)
        return 13

    taxonomy_index = build_taxonomy_index(models, tax)
    generated = now_utc()
    catalog = {
        "schema": SCHEMA_VERSION,
        "generated_at": iso(generated),
        "source": "hf-mirror",
        "endpoint": endpoint,
        "stats": {
            "families": len(families),
            "models": len(models),
            "files": all_files,
            "gguf_files": gguf_files,
            "pages": pages,
            "requests": client.requests,
            "skipped_repos": len(skipped),
            "kinds": len(taxonomy_index["kinds"]),
            "architectures": len(taxonomy_index["architectures"]),
            "openness": len(taxonomy_index["openness"]),
        },
        "taxonomy_index": taxonomy_index,
        "families": families,
    }

    payload = json.dumps(catalog, ensure_ascii=False, indent=1) + "\n"
    tmp_path = out_path.parent / (out_path.name + ".tmp")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, out_path)

    elapsed = time.time() - started
    log("完成：%d 个家族 / %d 个模型 / %d 个 gguf / 请求 %d 次 / %.1fs"
        % (len(families), len(models), gguf_files, client.requests, elapsed))
    log("已写入 %s（%.1f KB）" % (out_path, len(payload.encode("utf-8")) / 1024.0))
    write_summary("成功", "catalog.json 已更新", catalog, elapsed, skipped)
    emit_output("skip", "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
