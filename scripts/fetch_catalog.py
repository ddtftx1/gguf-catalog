#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fetch_catalog.py -- 从 hf-mirror 抓取 GGUF 元数据，生成静态 catalog.json。

硬性约束（与 README / 验收表一致）：
  1. 7 天刷新闸门：非手动触发且距上次 generated_at < REFRESH_DAYS -> 零网络请求退出。
  2. 分页只用 cursor（解析 Link 头的 rel="next"），不使用 page 参数。
  3. 发现条件 filter=gguf；search 仅作可选补充，默认关闭。
  4. 串行请求，间隔 >= RATE_INTERVAL（硬下限 0.5s）；绝不并发同一 endpoint。
  5. 429/503 按响应头精确等待（Retry-After -> RateLimit t= -> RateLimit-Policy w=），
     等满后不再叠加固定限速间隔；单请求重试上限仍是 MAX_RETRIES。
  6. 本轮总时长软上限 MAX_DURATION_SEC、请求数上限 MAX_REQUESTS；
     到点即停，保留已抓结果，标 discovery.truncated=true，正常退出而非抛致命错误。
  7. 分批推进：cursor_state.json 记录列表 cursor 与已处理仓库，下一轮从该点续跑；
     全量扫完，或请求数上限触发时重置状态。
  8. 单仓库失败只跳过并记日志，不中断整体。
  9. 结果为空 -> 非零退出，绝不覆盖已有 catalog.json。
 10. 中途停止时与上一版 catalog 合并，不丢已发布数据。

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
import dependencies as dependencies_mod  # noqa: E402

SCHEMA_VERSION = 1
DEFAULT_ENDPOINT = "https://hf-mirror.com"
USER_AGENT = "gguf-catalog/1.0 (+https://github.com/OWNER/gguf-catalog)"
GGUF_SUFFIX = ".gguf"
RAW_SUFFIXES = (".safetensors", ".bin", ".pth", ".pt", ".ckpt")

MAX_DURATION_DEFAULT = 14400
MAX_REQUESTS_DEFAULT = 5000
STOP_COMPLETED = "completed"
STOP_MAX_DURATION = "max_duration"
STOP_MAX_REQUESTS = "max_requests"
STOP_RATE_LIMITED = "rate_limited"
STOP_MAX_PAGES = "max_pages"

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
    """单次请求或单阶段失败（由调用方决定跳过或致命）。"""


class BudgetStop(Exception):
    """本轮预算耗尽（时间/请求数/硬限流）。携带 stopped_reason，非致命。"""

    def __init__(self, reason):
        Exception.__init__(self, reason)
        self.reason = reason


def log(msg):
    print("[%s] %s" % (datetime.now(timezone.utc).strftime("%H:%M:%S"), msg), flush=True)


def env_str(name, default=""):
    val = os.environ.get(name)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return default


def env_bool(name, default=False):
    val = env_str(name).lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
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

class Budget:
    """本轮发现的预算账本：时间软上限 + 请求数上限。

    设计要点：
      - 上限是时间，不是次数。单请求内部的 MAX_RETRIES 仍生效，但那是
        单请求级别的护栏，不会让整体循环无限重试。
      - 到点不抛致命错误，由调用方 catch BudgetStop 并继续写 partial 结果。
      - sleep 前先 check：一次要睡到超时就不睡了，直接停，避免超时睡过头。
    """

    def __init__(self, max_duration_sec, max_requests):
        self.started = time.monotonic()
        self.max_duration_sec = int(max_duration_sec) if max_duration_sec else 0
        self.max_requests = int(max_requests) if max_requests else 0
        self.requests_used = 0

    def elapsed(self):
        return time.monotonic() - self.started

    def remaining(self):
        if not self.max_duration_sec:
            return None
        return self.max_duration_sec - self.elapsed()

    def check(self):
        """到点/到量就抛 BudgetStop，在每次发请求前与每次 sleep 前调。"""
        if self.max_requests and self.requests_used >= self.max_requests:
            raise BudgetStop(STOP_MAX_REQUESTS)
        rem = self.remaining()
        if rem is not None and rem <= 0:
            raise BudgetStop(STOP_MAX_DURATION)

    def can_sleep(self, seconds):
        """能否安全睡 seconds 秒而不超时。不能睡到一半被砍。"""
        rem = self.remaining()
        if rem is None:
            return True
        return rem > float(seconds) + 0.5

    def sleep(self, seconds, why):
        """按需等待；若等待会超时则直接停（避免无意义地睡到超时）。"""
        seconds = float(seconds)
        if seconds <= 0:
            return
        if not self.can_sleep(seconds):
            rem = self.remaining()
            log("%s 需等待 %.1fs，但剩余时间仅 %.1fs，直接结束本轮（stopped_reason=%s）"
                % (why, seconds, rem if rem is not None else -1, STOP_MAX_DURATION))
            raise BudgetStop(STOP_MAX_DURATION)
        time.sleep(seconds)


class CursorState:
    """cursor_state.json 的读写封装（带原子替换）。

    字段：
      list_cursor      —— 下一轮列表分页的起点（None 表示从头）
      list_pages_done  —— 已完成的列表页数（仅用于日志/审计）
      pending          —— 已发现但尚未拉文件树的仓库元数据（列表页的中间结果）
      done             —— 已处理完毕的 repo_id（含跳过）
      updated_at       —— 上次写入时间

    并发：只允许单实例串行。workflow 侧已有 concurrency.group，本地手动跑时
    也只有一个进程，因此不做跨进程锁；这里只做原子替换防止半截文件。
    """

    def __init__(self, path):
        self.path = Path(path)
        self.list_cursor = None
        self.list_pages_done = 0
        self.pending = []
        self.done = set()
        self.loaded = False

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self
        except (OSError, ValueError) as exc:
            log("cursor_state.json 不可读（%s），当作没有状态从头开始" % exc)
            return self
        if not isinstance(data, dict):
            return self
        cur = data.get("list_cursor")
        self.list_cursor = str(cur) if isinstance(cur, str) and cur.strip() else None
        try:
            self.list_pages_done = int(data.get("list_pages_done") or 0)
        except (TypeError, ValueError):
            self.list_pages_done = 0
        pend = data.get("pending")
        if isinstance(pend, list):
            self.pending = [p for p in pend if isinstance(p, dict) and p.get("repo_id")]
        done = data.get("done")
        if isinstance(done, list):
            self.done = {str(d) for d in done if isinstance(d, str)}
        self.loaded = True
        return self

    def reset(self):
        self.list_cursor = None
        self.list_pages_done = 0
        self.pending = []
        self.done = set()

    def save(self):
        data = {
            "schema": SCHEMA_VERSION,
            "updated_at": iso(now_utc()),
            "list_cursor": self.list_cursor,
            "list_pages_done": self.list_pages_done,
            "pending": self.pending,
            "done": sorted(self.done),
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.parent / (self.path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            log("写 cursor_state.json 失败（不影响本轮结果）: %s" % exc)

    def add_pending(self, metas):
        """把新发现的仓库登记为待处理，已在 done 里的不重复登记。"""
        seen = {str(p.get("repo_id")) for p in self.pending if isinstance(p, dict)}
        for meta in metas:
            rid = str(meta.get("repo_id") or "")
            if not rid or rid in seen or rid in self.done:
                continue
            self.pending.append(meta)
            seen.add(rid)

    def take_pending(self):
        """取出待处理队列（不清空；处理完成的用 resolve_pending 移除）。"""
        return [p for p in self.pending if isinstance(p, dict) and p.get("repo_id")]

    def resolve_pending(self, repo_id):
        rid = str(repo_id)
        self.pending = [p for p in self.pending if str(p.get("repo_id")) != rid]
        self.done.add(rid)

    def describe(self):
        return "cursor=%s pages=%d pending=%d done=%d" % (
            (self.list_cursor[:12] + "…") if self.list_cursor else "<none>",
            self.list_pages_done, len(self.pending), len(self.done))


class Client:
    """串行 HTTP 客户端：限速、429 按响应头精确等待、预算控制、绝不并发。

    与旧版的差别：
      - 持有 Budget，每次发请求前先 check()，到点抛 BudgetStop（非致命）。
      - 429/503 的等待直接交给 Budget.sleep()：等待期间不再叠加 _pace 间隔，
        也不在等待后补一次限速（否则实际等待 = 响应头 + interval）。
      - 等待值全部来自响应头，无硬编码大常数。
    """

    def __init__(self, endpoint, token, interval, max_retries, timeout, budget):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.interval = max(0.5, float(interval))
        self.max_retries = max(0, int(max_retries))
        self.timeout = max(5.0, float(timeout))
        self.budget = budget
        self._last = 0.0
        self.rate_limited_hits = 0

    @property
    def requests(self):
        return self.budget.requests_used

    def _headers(self):
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if self.token:
            headers["Authorization"] = "Bearer %s" % self.token
        return headers

    def _pace(self):
        """发请求前的固定间隔。预算到点则抛出，不再空等。"""
        self.budget.check()
        wait = self._last + self.interval - time.monotonic()
        if wait > 0:
            self.budget.sleep(wait, "限速间隔")
        self._last = time.monotonic()

    def _raw(self, url):
        self._pace()
        self.budget.requests_used += 1
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read() or b""
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            return 0, {}, str(exc).encode("utf-8", "replace")

    def get_json(self, url, label):
        """取 JSON。失败一律抛 FetchError；预算耗尽抛 BudgetStop 向上传递。"""
        attempt = 0
        while True:
            status, headers, body = self._raw(url)
            if status == 200:
                try:
                    return json.loads(body.decode("utf-8")), headers
                except (ValueError, UnicodeDecodeError) as exc:
                    raise FetchError("%s: JSON 解析失败: %s" % (label, exc))
            if status in (429, 503):
                self.rate_limited_hits += 1
                wait, src = wait_from_ratelimit(headers, attempt)
                if attempt >= self.max_retries:
                    raise FetchError("%s: 重试耗尽（HTTP %d）" % (label, status))
                # 预算不允许等满就不等，直接结束本轮：这是 rate_limited 停因
                if not self.budget.can_sleep(wait):
                    log("%s -> HTTP %d，响应头要求等待 %.1fs（%s），剩余时间不足，结束本轮"
                        % (label, status, wait, src))
                    raise BudgetStop(STOP_MAX_DURATION)
                log("%s -> HTTP %d，按响应头 %s 等待 %.1fs 后重试（%d/%d）"
                    % (label, status, src, wait, attempt + 1, self.max_retries))
                self.budget.sleep(wait, "限流等待")
                # 关键：等完之后立刻发下一发，不再叠加固定限速间隔
                self._last = 0.0
                attempt += 1
                continue
            if status == 0:
                if attempt >= self.max_retries:
                    raise FetchError("%s: 网络错误 %s" % (label, body[:200].decode("utf-8", "replace")))
                self.budget.sleep(min(30.0, 2.0 ** attempt) + random.uniform(0.0, 0.5), "网络重试退避")
                attempt += 1
                continue
            raise FetchError("%s: HTTP %d %s" % (label, status, body[:300].decode("utf-8", "replace")))


def wait_from_ratelimit(headers, attempt):
    """按响应头算精确等待秒数，返回 (seconds, source)。

    优先级：Retry-After（秒数或 HTTP-date）-> RateLimit 头的 t= ->
    RateLimit-Policy 的 w= -> 指数退避（仅当前三者均缺失时的兼容兼底）。
    不打印响应头原文，只回传命中的字段名。
    """
    retry_after = headers.get("retry-after")
    if retry_after:
        try:
            return max(1.0, float(retry_after) + 1.0), "Retry-After"
        except ValueError:
            parsed = parse_http_date(retry_after)
            if parsed is not None:
                delta = (parsed - now_utc()).total_seconds()
                return max(1.0, delta + 1.0), "Retry-After(date)"
    rl = headers.get("ratelimit") or ""
    m = re.search(r"t\s*=\s*(\d+(?:\.\d+)?)", rl)
    if m:
        return float(m.group(1)) + 1.0, "RateLimit t="
    policy = headers.get("ratelimit-policy") or ""
    m = re.search(r"w\s*=\s*(\d+(?:\.\d+)?)", policy)
    if m:
        return min(float(m.group(1)), 300.0) + 1.0, "RateLimit-Policy w="
    return min(60.0, 2.0 ** attempt) + random.uniform(0.0, 0.75), "指数退避"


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
    """第二道 7 天闸门：返回 (skip, reason)。语义未变。

    基准时间来源优先级：
      1. LAST_GENERATED_AT，CI 从最近一次 Release 资产头部解析（内容里的 generated_at）；
         main 分支不再存 catalog.json，这是 CI 下唯一可靠的锚点。
      2. 本地 catalog.json 的 generated_at，用于手动运行或旧布局。

    例外：上一次 catalog 是截断快照（LAST_TRUNCATED=true/1）时不拦——
    还没抓完，放行让下一轮继续续抓，否则要再等 7 天。
    """
    if force:
        return False, "强制刷新（workflow_dispatch / FORCE_REFRESH=1），忽略 7 天闸门"

    # 上轮产出的是「截断快照」（discovery.truncated=true）：还没抓完，不该被 7 天闸门拦。
    # 不放开这条：上一轮一发布 truncated 的 catalog，generated_at 就刷新，下一轮
    # 自动触发的 schedule 直接 skip，剩下没抓的仓库要再等整整 7 天。
    if env_bool("LAST_TRUNCATED", False):
        return False, "上轮 catalog 未抓完（truncated=true），忽略 7 天闸门，继续续抓"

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


def load_previous_catalog(out_path, baseline_path=None):
    """读上一版 catalog，用于分批合并。

    查找顺序：baseline_path（CI 从 Release 下载的基线）-> out_path（本地旧版）。
    main 不存 catalog，所以 CI 下只有 baseline_path 能提供合并基线；
    缺了它，分批推进会让每轮 catalog 只含本轮模型、数量剧烈倒退。
    """
    candidates = []
    if baseline_path:
        candidates.append(Path(baseline_path))
    candidates.append(Path(out_path))
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            continue
        if isinstance(data, dict):
            log("合并基线：使用 %s" % path)
            return data
    return None


def previous_models(prev_catalog):
    """从上一版 catalog 里抽出 repo_id -> model 的映射。"""
    if not isinstance(prev_catalog, dict):
        return {}
    out = {}
    for fam in prev_catalog.get("families") or []:
        if not isinstance(fam, dict):
            continue
        for model in fam.get("models") or []:
            if isinstance(model, dict) and model.get("repo_id"):
                out[str(model["repo_id"])] = model
    return out


def collect_models(client, args, endpoint, state):
    """cursor 分页拉列表，可从上轮的 list_cursor 续跑。

    返回 (ordered dict, pages_this_round, resumed_from, exhausted)。
    exhausted=True 表示上游已无下一页（即本轮看到了列表末尾）。
    BudgetStop 不在此捕获，交由 main 统一处理以便写 partial catalog。
    """
    models = {}
    pages = 0
    cursor = state.list_cursor
    resumed_from = cursor
    exhausted = False

    if cursor:
        log("从 cursor_state 续跑列表分页（pages_done=%d）" % state.list_pages_done)

    while pages < args.max_pages and len(models) < args.max_models:
        pages += 1
        url = models_url(endpoint, args.page_size, cursor, args.search)
        log("列表第 %d 页（本轮已收 %d，续跑起点=%s）"
            % (pages, len(models), (resumed_from[:12] + "…") if resumed_from else "<头"))
        try:
            data, headers = client.get_json(url, "models/page-%d" % pages)
        except FetchError as exc:
            if pages == 1 and not resumed_from:
                raise
            log("%s；保留已有 %d 条并停止分页" % (exc, len(models)))
            break
        if not isinstance(data, list) or not data:
            log("列表返回空，分页结束")
            exhausted = True
            break
        for item in data:
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or item.get("modelId") or "").strip()
            if not rid or rid in models or rid in state.done:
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
        state.list_pages_done += 1
        # 逐页落盘：列表阶段被预算中断时，已发现的仓库不会丢
        state.list_cursor = cursor
        state.add_pending([m for m in models.values()])
        try:
            state.save()
        except (OSError, TypeError, ValueError) as exc:
            log("cursor_state 中途写入异常（忽略）: %s" % exc)
        if not cursor:
            log("Link 头无 rel=next，分页到末尾")
            exhausted = True
            break
    # 把断点写回状态，供本轮中断时也能续跑
    state.list_cursor = cursor if not exhausted else None
    if exhausted:
        state.list_pages_done = 0
    return models, pages, resumed_from, exhausted


def build_models(client, endpoint, raw_models, keep_kinds, state, include_raw_only=False, tax=None,
                models_out=None, skipped_out=None):
    """逐个仓库拉文件树；单仓库失败只跳过。

    raw_models 可以是 dict 或 list；state.done 里的 repo_id 直接跳过，
    实现跨轮次不重复抓。
    预算耗尽时抛 BudgetStop，已完成的部分已经累在 models 里。
    """
    # 关键：结果写进调用方传入的列表而不是局部变量。
    dep_rules = dependencies_mod.get_rules()
    # 预算耗尽时 BudgetStop 会抛出，若用局部变量，已抓到的模型随栈销毁而丢失。
    models = models_out if models_out is not None else []
    skipped = skipped_out if skipped_out is not None else []
    # 兼容两种输入：dict(repo_id -> meta) 与 list[meta]
    if isinstance(raw_models, dict):
        items = list(raw_models.items())
    else:
        items = [(str(m.get("repo_id")), m) for m in raw_models
                 if isinstance(m, dict) and m.get("repo_id")]
    total = len(items)
    index = 0
    for rid, meta in items:
        if rid in state.done:
            continue
        index += 1
        try:
            data, _ = client.get_json(tree_url(endpoint, rid), rid)
            items = data if isinstance(data, list) else []
            files = build_files(items, keep_kinds)
        except FetchError as exc:
            log("跳过 %s：%s" % (rid, exc))
            skipped.append(rid)
            state.resolve_pending(rid)
            continue
        has_gguf = any(f["kind"] == "gguf" for f in files)
        has_raw = any(f["kind"] == "raw" for f in files)
        state.resolve_pending(rid)
        if not has_gguf and not (include_raw_only and has_raw):
            log("跳过 %s：无 gguf 文件" % rid)
            skipped.append(rid)
            continue
        model = dict(meta)
        model["files"] = files
        if tax is not None:
            model.update(tax.describe(model))
        dep_rules.annotate_model(model, model.get("kind") or "other")
        models.append(model)
        if index % 20 == 0:
            log("进度 已处理 %d（待处理队列 %d），本批收录 %d" % (index, total, len(models)))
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
    """按 kind / arch / openness 三个维度建立索引，供前端直接筛选。"""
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

    def _compact(d):
        return {k: v for k, v in sorted(d.items(), key=lambda kv: -kv[1]["downloads"]) if v["count"] > 0}

    return {
        "kinds": _compact(kinds),
        "architectures": _compact(arches),
        "openness": _compact(opens),
    }


def write_summary(status, note, catalog, elapsed, skipped):
    """status: 成功 / 部分完成 / 跳过 / 失败。部分完成也写，便于看 discovery。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## gguf-catalog 抓取结果", "", "| 项 | 值 |", "| --- | --- |"]
    lines.append("| 状态 | %s |" % status)
    lines.append("| 说明 | %s |" % str(note).replace("|", "/"))
    if catalog:
        stats = catalog.get("stats") or {}
        disc = catalog.get("discovery") or {}
        lines.append("| 生成时间 | %s |" % catalog.get("generated_at"))
        if disc:
            lines.append("| 发现模式 | %s |" % disc.get("mode"))
            lines.append("| truncated | %s |" % disc.get("truncated"))
            lines.append("| stopped_reason | %s |" % disc.get("stopped_reason"))
            lines.append("| duration_sec | %s |" % disc.get("duration_sec"))
            lines.append("| requests_used | %s |" % disc.get("requests_used"))
            if disc.get("resume_from"):
                lines.append("| resume_from | %s |" % str(disc.get("resume_from"))[:16])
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
    parser.add_argument("--max-pages", type=int, default=env_int("MAX_PAGES", 10, 1, 5000))
    parser.add_argument("--max-models", type=int, default=env_int("MAX_MODELS", 2000, 1, 200000))
    parser.add_argument("--rate-interval", type=float, default=env_float("RATE_INTERVAL", 1.0, 0.5))
    parser.add_argument("--max-retries", type=int, default=env_int("MAX_RETRIES", 3, 0, 10))
    parser.add_argument("--max-duration-sec", type=int, default=env_int("MAX_DURATION_SEC", MAX_DURATION_DEFAULT, 1))
    parser.add_argument("--max-requests", type=int, default=env_int("MAX_REQUESTS", MAX_REQUESTS_DEFAULT, 1))
    parser.add_argument("--state-file", default=env_str("STATE_FILE", str(ROOT / "cursor_state.json")),
                        help="cursor 断点状态文件")
    parser.add_argument("--baseline", default=env_str("BASELINE_CATALOG", ""),
                        help="上一版 catalog 路径，用于分批合并（CI 从 Release 下载）")
    parser.add_argument("--no-resume", action="store_true", help="忽略 cursor_state，本轮从头扫")
    parser.add_argument("--refresh-days", type=int, default=env_int("REFRESH_DAYS", 7, 1, 365))
    parser.add_argument("--timeout", type=float, default=env_float("HTTP_TIMEOUT", 30.0, 5.0))
    parser.add_argument("--keep-kinds", default=env_str("KEEP_KINDS", "gguf,raw"), help="逗号分隔：gguf,raw,other")
    parser.add_argument("--search", default=env_str("SEARCH_QUERY", ""), help="可选补充搜索词，默认空")
    parser.add_argument("--include-raw-only", action="store_true", default=str(env_str("INCLUDE_RAW_ONLY", "0")).lower() in ("1", "true", "yes", "on"), help="无 gguf 但有 raw 权重的仓库也收录")
    parser.add_argument("--check-only", action="store_true", help="只跑 7 天闸门并把 skip 写进 GITHUB_OUTPUT")
    parser.add_argument("--force", action="store_true", help="忽略 7 天闸门")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    force = bool(args.force) or env_str("FORCE_REFRESH").lower() in ("1", "true", "yes", "on")
    endpoint = args.endpoint.rstrip("/")
    out_path = Path(args.out).expanduser()
    state_path = Path(args.state_file).expanduser()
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
        log("运行模式：匿名（不发送 Authorization 头）")
    else:
        log("运行模式：已认证（token 不打印、不落盘）")

    budget = Budget(args.max_duration_sec, args.max_requests)
    client = Client(endpoint, token, args.rate_interval, args.max_retries, args.timeout, budget)

    state = CursorState(state_path)
    if args.no_resume:
        log("指定 --no-resume，忽略 cursor_state，本轮从头扫")
    else:
        state.load()
        if state.loaded:
            log("已加载 cursor_state：%s" % state.describe())

    log("预算：max_duration=%ss max_requests=%s" % (args.max_duration_sec, args.max_requests))

    prev_catalog = load_previous_catalog(out_path, args.baseline)
    prev_map = previous_models(prev_catalog)
    # prev_map 里的 model dict 是 prev_catalog 里那些的引用（不复制）；
    # 删掉外壳能回收旧 taxonomy_index / dependency_index 的大列表
    del prev_catalog
    if prev_map:
        log("合并基线含 %d 个模型" % len(prev_map))

    stopped_reason = STOP_COMPLETED
    # 列表是否真的扫到末尾。False 表示还有下一页没走，本轮一定不完整。
    # 这是 truncated 判定的组成部分：pending 清空 ≠ 全量扫完。
    list_exhausted = True
    resumed_from = state.list_cursor or ""
    pages = 0
    models = []
    skipped = []

    # ---------- 阶段 1：列表分页，把发现结果登记为 pending ----------
    try:
        if state.pending:
            log("cursor_state 已有 %d 个待处理仓库，跳过列表分页直接进入抓取" % len(state.pending))
            list_exhausted = state.list_cursor is None
        else:
            raw_models, pages, resumed_from, exhausted = collect_models(client, args, endpoint, state)
            list_exhausted = exhausted
            log("列表共发现 %d 个新仓库（本轮 %d 页，已扫到末尾=%s）" % (len(raw_models), pages, exhausted))
            state.add_pending(list(raw_models.values()))
            state.save()
            log("列表阶段完成，状态已落盘：%s" % state.describe())
    except BudgetStop as stop:
        stopped_reason = stop.reason
        log("列表阶段预算耗尽（%s），保留已发现结果" % stopped_reason)
    except FetchError as exc:
        log("致命错误：列表拉取失败：%s" % exc)
        write_summary("失败", "列表拉取失败：%s" % exc, None, time.time() - started, [])
        emit_output("publish", "false")
        return 10

    # ---------- 阶段 2：逐仓库拉文件树，从 pending 队列消费 ----------
    if stopped_reason == STOP_COMPLETED:
        pending = state.take_pending()
        if pending:
            log("待处理队列 %d 个仓库，开始拉取文件树" % len(pending))
            tax = taxonomy_mod.get_taxonomy()
            try:
                build_models(client, endpoint, pending, keep_kinds, state,
                             args.include_raw_only, tax,
                             models_out=models, skipped_out=skipped)
            except BudgetStop as stop:
                stopped_reason = stop.reason
                log("抓取阶段预算耗尽（%s），已完成 %d 个仓库" % (stopped_reason, len(models)))
            # 无论成功/中断都落盘，已完成的不再重抓
            try:
                state.save()
            except (OSError, TypeError, ValueError) as exc:
                log("cursor_state 写入异常（忽略）: %s" % exc)
            log("抓取阶段结束：%s" % state.describe())
        else:
            log("待处理队列为空（可能已全部完成）")

    # ---------- 合并非本轮数据 ----------
    merged = {}
    for rid, model in prev_map.items():
        merged[rid] = model
    for model in models:
        rid = model.get("repo_id")
        if rid:
            merged[rid] = model

    # 基线里的旧模型可能没有 role/deps 字段，补齐后再建索引
    dep_rules = dependencies_mod.get_rules()
    for m in merged.values():
        if isinstance(m, dict) and "deps" not in m:
            dep_rules.annotate_model(m, m.get("kind") or "other")

    # 不完整的三种情形，任一成立都算 truncated：
    #   1) 预算中断（max_duration / max_requests）
    #   2) 还有 pending 没抓完
    #   3) 列表没扫到末尾：MAX_PAGES 封顶导致后面还有仓库没被发现
    # 第 3 条是最容易漏的：pending 清空、无预算中断，但列表只走了前 N 页。
    # 若把它算成 completed，会 reset 断点，下轮永远从头部重扫，长尾永远进不来。
    truncated = ((stopped_reason != STOP_COMPLETED)
                 or bool(state.pending)
                 or not list_exhausted)
    if not list_exhausted and stopped_reason == STOP_COMPLETED:
        stopped_reason = STOP_MAX_PAGES

    if not merged:
        # 本轮一个模型都没拿到（典型：首次跑就撞上短预算）。
        # 这不是致命错误：pending 已落盘，下一轮会接着抓。
        # 关键是不能写一个空 catalog 覆盖有效数据，所以既不写文件也不发布。
        log("本轮未产出任何模型（stopped_reason=%s，pending=%d），不写 catalog、不发布，保留上一版"
            % (stopped_reason, len(state.pending)))
        write_summary("无产出", "stopped_reason=%s pending_left=%d，未写文件"
                      % (stopped_reason, len(state.pending)), None, time.time() - started, skipped)
        emit_output("skip", "false")
        emit_output("publish", "false")
        emit_output("truncated", "true")
        emit_output("stopped_reason", stopped_reason)
        emit_output("duration_sec", int(time.time() - started))
        emit_output("requests_used", budget.requests_used)
        emit_output("pending_left", len(state.pending))
        return 0

    all_models = list(merged.values())
    families = group_families(all_models, families_mod.get_matcher())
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
        emit_output("publish", "false")
        return 13

    # 收尾：真正扫完（无 pending 且无预算中断）才重置断点
    if not truncated:
        state.reset()
        log("本轮完成且无待处理仓库，重置 cursor_state")
    try:
        state.save()
    except (OSError, TypeError, ValueError) as exc:
        log("cursor_state 写入异常（忽略）: %s" % exc)

    tax = taxonomy_mod.get_taxonomy()
    taxonomy_index = build_taxonomy_index(all_models, tax)
    dependency_index = dependencies_mod.build_dependency_index(all_models, dep_rules)
    elapsed_sec = int(time.time() - started)
    catalog = {
        "schema": SCHEMA_VERSION,
        "generated_at": iso(now_utc()),
        "source": (urllib.parse.urlparse(endpoint).hostname or "").removeprefix("www."),
        "endpoint": endpoint,
        "discovery": {
            "mode": "anonymous" if not token else "token",
            "truncated": bool(truncated),
            "stopped_reason": stopped_reason,
            "duration_sec": elapsed_sec,
            "requests_used": budget.requests_used,
            "resume_from": resumed_from or "",
        },
        "stats": {
            "families": len(families),
            "models": len(all_models),
            "files": all_files,
            "gguf_files": gguf_files,
            "pages": pages,
            "requests": budget.requests_used,
            "skipped_repos": len(skipped),
            "kinds": len(taxonomy_index["kinds"]),
            "architectures": len(taxonomy_index["architectures"]),
            "openness": len(taxonomy_index["openness"]),
            "dependency_roles": len(dependency_index["roles"]),
            "deps_incomplete": sum(v.get("incomplete", 0) for v in dependency_index["kinds"].values()),
        },
        "taxonomy_index": taxonomy_index,
        "dependency_index": dependency_index,
        "families": families,
    }

    tmp_path = out_path.parent / (out_path.name + ".tmp")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 流式写盘：整份 catalog 1.6 GB，json.dumps 成一个大字符串再多拷贝两次
    # 会把内存顶到 16 GB runner 的线上，一 OOM 就 "lost communication"，
    # 整块 4 小时白干（chunk10 attempt1、chunk16 attempt2 都是这样挂的）。
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(catalog, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    written_bytes = tmp_path.stat().st_size
    os.replace(tmp_path, out_path)

    log("完成：%d 个家族 / %d 个模型 / %d 个 gguf / 请求 %d 次 / %ds / truncated=%s / reason=%s"
        % (len(families), len(all_models), gguf_files, budget.requests_used,
           elapsed_sec, truncated, stopped_reason))
    log("已写入 %s（%.1f KB）" % (out_path, written_bytes / 1024.0))

    summary_status = "成功" if not truncated else "部分完成"
    write_summary(summary_status, "stopped_reason=%s pending_left=%d" % (stopped_reason, len(state.pending)),
                  catalog, elapsed_sec, skipped)

    emit_output("skip", "false")
    emit_output("publish", "true")
    emit_output("truncated", "true" if truncated else "false")
    emit_output("stopped_reason", stopped_reason)
    emit_output("duration_sec", elapsed_sec)
    emit_output("requests_used", budget.requests_used)
    emit_output("pending_left", len(state.pending))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
