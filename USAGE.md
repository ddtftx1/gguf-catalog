# gguf-catalog 使用指南

面向两类人：

- **客户端开发者**：你要写一个消费 `catalog.json` 的工具（如 ggufmm），想知道怎么拿、怎么筛、怎么不把自己写死。
- **仓库维护者**：你要改规则、加家族、跑 CI，或者本地重新生成一份。

只想快速拿到数据，跳到下面的「30 秒上手」。

## 目录

- [30 秒上手](#30-秒上手)
- [数据结构](#数据结构) — 顶层字段、`stats`、`models[]`、`files[]`
- [三重分类怎么用](#三重分类怎么用) — `kind` / `arch` / `openness` / `taxonomy_index`
- [常用查询配方](#常用查询配方) — 找量化、按显存筛、拼 URL、校验
- [缓存策略](#缓存策略别每次启动都下-32-mb) — TTL、条件请求、降级
- [维护者：改规则](#维护者改规则) — 加家族、加分类、正则检查清单
- [维护者：本地跑一遍](#维护者本地跑一遍) — 闸门、试跑、全量、长尾
- [分批推进与断点续跑](#分批推进与断点续跑) — `discovery`、时间预算、cursor_state、多轮补长尾
- [维护者：CI 与发布](#维护者ci-与发布) — 触发、两道闸门、失败保留
- [排查表](#排查表) — 客户端 / 数据 / CI 三类现象
- [FAQ](#faq)
- [一页速查](#一页速查)

---

## 30 秒上手

固定 URL 永远指向最新一期，不用管 tag：

```bash
curl -sL https://github.com/ddtftx1/gguf-catalog/releases/latest/download/catalog.json -o catalog.json
```

拿到后先确认数据是新的：

```python
import json
d = json.load(open('catalog.json'))
print(d['generated_at'])   # 2026-12-13T11:30:33Z
print(d['stats'])
# {'families': 15, 'models': 498, 'files': 9937, 'gguf_files': 8188,
#  'pages': 10, 'requests': 510, 'skipped_repos': 2,
#  'kinds': 3, 'architectures': 2, 'openness': 2}
```

**体积提醒**：当前约 3.2 MB，随仓库数线性增长。不要每次启动都下载，见「缓存策略」。

---

## 数据结构

```
catalog.json
├─ schema            int，结构版本，当前 1；字段不兼容变更时才升
├─ generated_at      ISO8601 UTC，内容生成时刻；也是 7 天闸门的基准
├─ source / endpoint 数据来源标识与镜像地址
├─ stats             各项计数，用于自检与健康判断
├─ taxonomy_index    三重分类索引（kind / architectures / openness）
└─ families[]        家族分组，按总 downloads 降序，其他/未归类固定最后
   └─ models[]       repo_id + downloads + kind + arch + openness + files
      └─ files[]     path, file_name, size, kind, quant_label, quant_raw, sha256
```

### `stats` 字段

| 字段 | 含义 | 怎么用 |
| --- | --- | --- |
| `families` | 命中的家族数 | 突然变少说明规则坏了 |
| `models` | 仓库数 | 正常 400-500（受 `MAX_PAGES` 限制） |
| `files` | 文件条目总数 | 体积估算依据 |
| `gguf_files` | 其中 `.gguf` 数量 | **为 0 则脚本拒写**，不会产出空 catalog |
| `requests` | 本次抓取发的请求数 | 排查限流用 |
| `skipped_repos` | 无 gguf 被跳过的仓库数 | 占 500 的 0.4% 左右属正常 |
| `kinds` / `architectures` / `openness` | 三种分类各几个非空桶 | 判断分类规则是否生效 |

### `models[]` 字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `repo_id` | str | `org/name`，全局唯一，可作主键 |
| `downloads` | int | HF 累计下载数 |
| `likes` | int | HF 点赞数 |
| `last_modified` | str | 上游仓库最后修改时间 |
| `sha` | str | 仓库当前 commit SHA |
| `pipeline_tag` | str | HF 官方能力标签，可能为空 |
| `tags` | str[] | HF 标签数组，含 `base_model:` 等带冒号项 |
| `kind` | str | **能力类型** |
| `arch` | str[] | **推理架构**，可多值 |
| `openness` | str | **开源透明度** |
| `series` | obj | 仅命中白名单时存在：`{name, org, openness}` |
| `files` | obj[] | 文件列表 |

### `files[]` 字段

```json
{
 "path": "UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
 "file_name": "Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
 "size": 11876524128,
 "kind": "gguf",
 "quant_label": "IQ2_XXS",
 "quant_raw": "IQ2_XXS",
 "sha256": "a3279790ac5ed52479275f9d7877f473f98261620541184d51a46d4414e2cc3b"
}
```

- `path` 是**拼接下载 URL 的唯一正确字段**：`{endpoint}/{repo_id}/resolve/main/{path}`。
- `file_name` 用于显示与匹配，但不保证唯一（不同子目录可能重名）。
- `size` 是字节数。**分片模型必须全部下载**，别只看第一片就以为总量就那么点。
- `kind` 取 `gguf` / `raw` / `other`。只有 `gguf` 能被 llama.cpp 直接加载。
- `quant_label` 已归一化（`Q4_K_M`、`IQ2_XXS`、`BF16`），`quant_raw` 保留原始写法。
  **筛选用 `quant_label`**，`quant_raw` 写法不统一（`Q4_K_M` / `q4_k_m` / `Q4-K-M` 都存在）。

---

## 三重分类怎么用

这是本仓库与普通模型列表的区别。三个维度**互相独立**，可以组合。

### 1. `kind` — 能力类型

决定「这个模型能干什么」，用于产品层筛选。

| `kind` | 中文 | 典型用途 |
| --- | --- | --- |
| `chat` | 对话模型 | 纯文本对话、补全 |
| `vision-chat` | 识图对话模型（VLM） | 图片问答、OCR、看图 |
| `image-gen` | 生图模型 | Stable Diffusion / FLUX 类 |
| `video-gen` | 视频生成模型 | 文生视频、图生视频 |
| `asr` | 语音识别模型 | Whisper 类，语音转文字 |
| `tts` | 语音合成模型 | 文字转语音 |
| `audio-chat` | 音频对话模型 | 语音进语音出 |
| `embedding` | 向量/检索模型 | RAG 检索、语义相似度、重排 |
| `any-to-any` | 全模态模型 | 任意模态进任意模态出 |
| `other` | 其他 | 元数据缺失或无法归类 |

判定优先级：HF `pipeline_tag` → `tags` 交集 → 仓库名/文件名正则 → `other`。
**`other` 不等于「垃圾」**，只等于「作者没填元数据且名字看不出能力」。

### 2. `arch` — 推理架构

数组，因为架构可叠加（`["transformer","moe"]` 表示 Transformer 骨干 + MoE 稀疏激活）。

| `arch` | 含义 | 对使用者的实际影响 |
| --- | --- | --- |
| `transformer` | 标准多头注意力 | 默认值，llama.cpp 直接支持 |
| `moe` | 稀疏混合专家 | **激活参数远小于总参数**，显存按激活算，文件按总量下载 |
| `mamba` | 纯状态空间，无注意力 | 线性复杂度，长上下文友好 |
| `hybrid-mamba` | Mamba-Transformer 交错 | 介于两者之间 |
| `rwkv` | 纯 RNN，无 KV cache | 长文本显存恒定 |
| `linear-attention` | RetNet/xLSTM 等 | 次二次复杂度 |

**关键提醒**：llama.cpp 对非 Transformer 架构的支持是**逐个模型适配**的，不是通用能力。
`arch` 含 `mamba`/`rwkv` 不等于「llama.cpp 能跑」，要看具体模型是否已被上游支持。

### 3. `openness` — 开源透明度

| 值 | 含义 | 名单 |
| --- | --- | --- |
| `fully-open` | 代码 + 权重 + 训练数据 + 训练脚本全公开 | OLMo/OLMoE、Pythia、Amber/K2/Crystal、BLOOM、StarCoder2、RWKV |
| `open-weights` | 仅权重开放，数据/代码未公开 | Llama、Qwen、DeepSeek、Gemma、Mistral、GLM、MiniCPM、InternLM、Yi、Baichuan、Hunyuan、MiniMax、Kimi、Phi、DBRX、Nemotron、Granite、GPT-OSS、Seed-OSS、EXAONE、SmolLM、StableLM、Falcon、Command |
| `unknown` | 不在白名单，未做判定 | 其余全部 |

**`unknown` 不是「闭源」**，是「本仓库没有人工核实过」。这是刻意设计——开源透明度不能靠猜。

### `taxonomy_index` — 别自己遍历

只想拿「生图模型有哪些」，**直接读索引**，不要遍历 `families[].models[]`：

```python
idx = d['taxonomy_index']['kinds']['image-gen']
print(idx['count'], idx['downloads'])
for rid in idx['repo_ids'][:5]:        # 已按 downloads 降序
    print(rid)
```

每个桶含 `name`（中文显示名）、`count`、`downloads`（桶内总和）、`repo_ids`（降序）。
索引只保留有命中的桶，空桶不出现。

---

## 常用查询配方

下面都是可直接跑的例子，`d` 是已经载入的 catalog。

### 找某个量化的所有文件

```python
want = 'Q4_K_M'
hits = []
for fam in d['families']:
    for m in fam['models']:
        for f in m['files']:
            if f['quant_label'] == want and f['kind'] == 'gguf':
                hits.append((m['repo_id'], f['size'], f['path']))
hits.sort(key=lambda x: x[1])
for rid, size, path in hits[:10]:
    print('%6.2f GB  %s' % (size / 1e9, rid))
```

### 按显存预算挑模型

只看**总大小**，并注意 MoE 的激活参数和文件大小不是一回事：

```python
budget = 8 * 1024**3      # 8 GB
cands = []
for fam in d['families']:
    for m in fam['models']:
        gguf = [f for f in m['files'] if f['kind'] == 'gguf']
        if not gguf:
            continue
        total = sum(f['size'] for f in gguf)
        if total <= budget:
            cands.append((total, m['repo_id'], m['kind'], m.get('arch')))
cands.sort(reverse=True)
for total, rid, kind, arch in cands[:15]:
    print('%6.2f GB  %-14s %-40s arch=%s' % (total / 1e9, kind, rid[:40], ','.join(arch or [])))
```

注意 `total` 是**该模型全部 gguf 文件之和**，而一个仓库通常同时提供多个量化档位（Q4_K_M、Q8_0…）。
上面这样算会把所有档位加在一起，得到的是「这个仓库总共有多大」，不是「下一档」。
正确做法是先按 `quant_label` 选档，再求和：

```python
want = 'Q4_K_M'
for fam in d['families']:
    for m in fam['models']:
        picked = [f for f in m['files'] if f['kind'] == 'gguf' and f['quant_label'] == want]
        if not picked:
            continue
        total = sum(f['size'] for f in picked)
        if total <= budget:
            print('%6.2f GB  %s' % (total / 1e9, m['repo_id']))
```

> 警告：这个筛选只看文件体积。实际显存需求还取决于 KV cache、上下文长度、批大小。
> MoE 模型的**文件大小≈总参数**，但**显存≈激活参数**，两者差异可能达 3-5 倍。

### 只要 VLM，且要完全开源

```python
for rid in d['taxonomy_index']['kinds'].get('vision-chat', {}).get('repo_ids', []):
    m = next(x for f in d['families'] for x in f['models'] if x['repo_id'] == rid)
    if m['openness'] == 'fully-open':
        print(rid)
```

当前 top500 里 VLM 全是 `open-weights` 或 `unknown`，所以这段会输出空。这是数据事实，不是代码错。
把 `fully-open` 换成 `open-weights` 就能看到结果。

### 找非 Transformer 架构

```python
for aid in ('mamba', 'hybrid-mamba', 'rwkv', 'linear-attention'):
    bucket = d['taxonomy_index']['architectures'].get(aid)
    print(aid, '-', bucket['count'] if bucket else 0)
    for rid in (bucket or {}).get('repo_ids', [])[:5]:
        print('   ', rid)
```

> 当前 top500 里这几个桶都是空的。这是**数据事实**而非 bug——它们排在第 500 名之后。
> 需要覆盖长尾就把 `MAX_PAGES` 提到 30-40 重新生成一次。

### 拼下载 URL

```python
import urllib.parse
ep   = d['endpoint']            # https://hf-mirror.com
rid  = m['repo_id']
f    = m['files'][0]
url  = '%s/%s/resolve/main/%s' % (ep, rid, urllib.parse.quote(f['path']))
```

路径含中文/空格时必须 `quote`，HF 对未编码路径会返回 400。

### 校验下载完整性

```python
import hashlib
def sha256_of(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()

assert sha256_of('local.gguf') == f['sha256']
```

> `sha256` 是 HF 提供的 LFS 哈希，对分片是**每片独立**的，不要拼起来算。

---

## 缓存策略：别每次启动都下 3.2 MB

### 最小可用版本

```python
import json, os, time, urllib.request

CACHE = os.path.expanduser('~/.cache/gguf-catalog.json')
TTL   = 7 * 24 * 3600
URL   = 'https://github.com/ddtftx1/gguf-catalog/releases/latest/download/catalog.json'

def load_catalog():
    if os.path.exists(CACHE) and time.time() - os.path.getmtime(CACHE) < TTL:
        return json.load(open(CACHE, encoding='utf-8'))
    req = urllib.request.Request(URL, headers={'User-Agent': 'my-tool/1.0'})
    with urllib.request.urlopen(req, timeout=300) as r:
        raw = r.read()
    data = json.loads(raw)
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    open(CACHE, 'wb').write(raw)
    return data
```

### 三个必须注意的点

1. **超时要给够**。3.2 MB 在国内直连 GitHub 可能只有 14 KB/s，需要约 4 分钟。
   默认的 30 秒会失败。建议 `timeout=300`，并支持 `Range` 续传。
2. **用 `generated_at` 判断新旧，不要用文件 mtime**。用户手动拷贝/解压会改 mtime。
3. **失败要能降级**。缓存里有旧数据就先用旧的，别因为网络问题让整个工具不可用。

### 更省流量的做法（条件请求）

Release 资产的 `ETag` 每次覆盖上传都会变。带上 `If-None-Match`，命中则返回 304 零字节：

```python
etag_file = CACHE + '.etag'
headers = {'User-Agent': 'my-tool/1.0'}
if os.path.exists(etag_file):
    headers['If-None-Match'] = open(etag_file).read().strip()
try:
    req = urllib.request.Request(URL, headers=headers)
    with urllib.request.urlopen(req, timeout=300) as r:
        raw = r.read()
        etag = r.headers.get('ETag')
        if etag:
            open(etag_file, 'w').write(etag)
        data = json.loads(raw)
        open(CACHE, 'wb').write(raw)
except urllib.error.HTTPError as e:
    if e.code == 304:
        data = json.load(open(CACHE, encoding='utf-8'))   # 没变，用缓存
    else:
        raise
```

配合 TTL，就能做到「一周一次条件请求，其余时间零流量」。

---

## 维护者：改规则

所有分类规则都是**数据驱动**的，改 JSON 即可，不用动 Python 代码。

### 加一个模型家族

编辑 `config/family_patterns.json`，在 `families` 数组里加一项：

```json
{ "name": "MyFamily", "patterns": ["myfamily", "(?:^|[\\s/_\\-])mf[0-9]"] }
```

规则要点：

- `patterns` 是正则，大小写不敏感，`re.IGNORECASE`。
- **数组顺序即优先级**，先匹配 `repo_id`，再匹配文件名，都不中归 `default_family`。
- 边界字符要写全。`(?:^|/)foo` 只能匹配 `foo` 和 `org/foo`，匹配不到 `community/Foo-Bar-7B`。
  推荐写法：`(?:^|[\s/_\-])foo(?:[\s/_\-]|$)`。
- 短名字要小心，`yi`、`k2`、`phi` 这类必须加边界，否则会命中无关词。

改完本地验证。**加规则之前**先跑一次作为对照，会看到未命中：

```bash
python3 scripts/families.py unsloth/Qwen4-35B-A3B-GGUF community/MyFamily-7B
# Qwen               unsloth/Qwen4-35B-A3B-GGUF
# 其他/未归类         community/MyFamily-7B      ← 规则还没加
```

把上面的 JSON 写进 `config/family_patterns.json` **之后**再跑：

```bash
python3 scripts/families.py unsloth/Qwen4-35B-A3B-GGUF community/MyFamily-7B
# Qwen               unsloth/Qwen4-35B-A3B-GGUF
# MyFamily           community/MyFamily-7B      ← 命中
```

### 加一个能力类型 / 架构 / 开源条目

编辑 `config/taxonomy.json`：

- **`kinds`**：加 `id` / `name` / `desc` / `pipeline_tags` / `tags`。
  优先级从高到低：`pipeline_tag` 精确匹配 → `tags` 交集 → `patterns` 正则 → `default_kind`。
  **`kinds` 数组顺序决定优先级**，特化类型必须排在泛化类型之前
  （比如 `vision-chat` 必须排在 `chat` 前面，否则 VLM 会被误吞）。
- **`architectures`**：加 `id` / `name` / `patterns`。命中即加入 `arch` 数组，**可多值**。
  未命中任何项时归 `default_arch`（`transformer`）。
- **`openness`**：加 `fully-open` 或 `open-weights` 条目，`patterns` 匹配 `repo_id`。
  这是人工白名单，**加之前必须确认事实**，不要靠猜。

改完验证：

```bash
python3 scripts/taxonomy.py allenai/OLMo-7B Ling/RWKV-7-2.9B Qwen/Qwen2.5-VL-7B-Instruct
# allenai/OLMo-7B                 kind=other  arch=transformer  openness=fully-open
# Ling/RWKV-7-2.9B                kind=other  arch=rwkv         openness=fully-open
# Qwen/Qwen2.5-VL-7B-Instruct     kind=other  arch=transformer  openness=open-weights
```

（`kind=other` 是因为这里只传了 `repo_id`、没有 HF 元数据，属预期行为。
要看真实 `kind`，得跑一次 `fetch_catalog.py`。）

### 正则书写检查清单

改任何规则前过一遍：

1. 有没有加边界？`foo` 会命中 `food`、`foo-bar`、`xfoo`。
2. 会不会误伤？加完后把「不该命中」的样本也跑一遍。
   典型事故：`bloom` 命中了 `bloomer010`，`qwen` 漏掉了 `Huihui-Qwen3.8`。
3. 顺序对吗？更具体的规则必须排更前。
4. 能不能编译？`python3 -c "import json,re;[re.compile(p,re.I) for f in json.load(open('config/taxonomy.json'))['kinds'] for p in f.get('patterns',[])]"`

---

## 维护者：本地跑一遍

### 只验证闸门，不发请求

```bash
python3 scripts/fetch_catalog.py --check-only
# [06:15:57] 未到刷新周期，跳过（基准 Release catalog generated_at ..., 还需 6 days, 23:51:17）
# skip=true
```

### 小规模试跑（推荐改完规则后先跑这个）

```bash
python3 scripts/fetch_catalog.py --max-pages 1 --page-size 12 --out /tmp/try.json
```

约 20 秒，只发 13 个请求，不会碰线上资产。
检查 `/tmp/try.json` 里的 `stats` 与 `taxonomy_index` 是否符合预期。

### 正式生成

```bash
python3 scripts/fetch_catalog.py --out catalog.json
```

全量约 8-9 分钟、510 个请求。**注意本地跑出来的文件不会自动发布**，发布靠 CI。

### 扩大覆盖面（抓长尾）

默认只抓热门前 500（`MAX_PAGES=10` × `PAGE_SIZE=50`）。要看长尾（比如 mamba/RWKV）：

```bash
MAX_PAGES=40 PAGE_SIZE=50 python3 scripts/fetch_catalog.py --out catalog-long.json
```

代价：请求数线性增长（约 2000 个），耗时可能超过 30 分钟，匿名限流下大概率被 429。
**本地跑务必配 `HF_TOKEN`。**

---

## 分批推进与断点续跑

本节对应「匿名模式下不可能一次跑完」这个事实。不是可选项，是本仓库的工作方式。

### 先看结论

| 你看到的 | 意味着什么 | 你该怎么做 |
| --- | --- | --- |
| `truncated: false` 且 `stopped_reason: completed` | 本轮扫到了列表末尾，没有剩余待处理仓库 | 正常使用 |
| `truncated: true` + `stopped_reason: max_duration` | 时间用完了，还有仓库没抓 | 再 dispatch 一轮，会自动续跑 |
| `truncated: true` + `stopped_reason: max_requests` | 请求数到上限了 | 再 dispatch 一轮，或调大 `max_requests` |
| `truncated: true` + `stopped_reason: max_pages` | `MAX_PAGES` 把列表分页封顶了 | 再 dispatch 一轮（会续跑），或调大 `max_pages` |
| 没有 `discovery` 字段 | 旧版 catalog（本机制上线前生成的） | 等下一轮或手动 dispatch 一次 |

### `discovery` 字段完整语义

```json
"discovery": {
  "mode": "anonymous",
  "truncated": true,
  "stopped_reason": "max_duration",
  "duration_sec": 14403,
  "requests_used": 3184,
  "resume_from": "eyJkb2N1bWVudCI6MTIzNDV9"
}
```

- **`mode`**：`anonymous` = 未发送 `Authorization` 头；`token` = 配了 `HF_TOKEN`。
  两者都合法，区别只是限流门槛。本仓库默认 `anonymous`。
- **`truncated`**：唯一的「是否完整」判据。`true` 就表示还有东西没抓。
- **`stopped_reason`**：五个值。`completed` 是唯一表示「跑完了」的。
  其余四个（`max_duration` / `max_requests` / `max_pages` / `rate_limited`）都意味着下轮继续。
  **`max_pages` 特别容易误判**：每页都抓完了、`pending` 也空了，看起来完整，
  但 `MAX_PAGES` 把列表封顶了，后面还有仓库没被发现。这时 `truncated` 仍是 `true`。
- **`duration_sec`**：整数秒。用于判断预算是否合理（若每轮都卡在 14400，说明需要更多轮次或更大预算）。
- **`requests_used`**：实际发出数，包含重试。可用来反推匿名配额消耗。
- **`resume_from`**：本轮起始的列表 cursor。空串表示从头部开始。
  注意它记录的是起点，不是终点；要看终点请读 `cursor_state.json`。

### 断点存在哪里：`cursor_state.json`

这是 Release 的第二个资产，与 `catalog.json` 并列。结构：

```json
{
  "schema": 1,
  "updated_at": "2026-12-14T02:11:20Z",
  "list_cursor": null,
  "list_pages_done": 0,
  "pending": [ { "repo_id": "org/model-007", "downloads": 9930 } ],
  "done": [ "org/model-000", "org/model-001" ]
}
```

| 字段 | 作用 |
| --- | --- |
| `list_cursor` | 列表分页断点。`null` = 列表已扫到末尾 |
| `list_pages_done` | 已完成的列表页数（仅审计用） |
| `pending` | 已发现但还没拉文件树的仓库（含完整元数据，不必重查列表） |
| `done` | 已处理完的 repo_id（含跳过的），永远不会重复抓 |

关键设计：发现与抓取分两个阶段。

```
阶段 1（列表）-> 把发现的仓库全部写入 pending -> 立即落盘
阶段 2（树）  -> 从 pending 逐条消费 -> 每条成功后从 pending 移除、加入 done -> 定期落盘
```

所以即使阶段 2 只跑了 6 个就超时，这 6 个已经在 `done` 里，`pending` 剩 34 个，
下一轮直接从这 34 个继续，不会重新扫列表，也不会重抓已完成的 6 个。

### 手动多轮补长尾

```bash
# 第 1 轮：默认 4 小时预算 / 5000 请求
gh workflow run update-catalog.yml -f force=1

# 等它跑完，看结果
gh run list --repo ddtftx1/gguf-catalog --limit 1

# 第 2 轮：同样的命令，会自动从上次断点续
gh workflow run update-catalog.yml -f force=1
```

不需要手动传断点。workflow 会在「恢复基线 catalog 与上轮断点」这一步
从最新 `catalog-*` Release 下载 `cursor_state.json`，注入到 `.ci/`。

重复 dispatch 直到 `truncated` 变成 `false`。届时 `cursor_state.json` 会被重置为空，
下次从头扫（因为上一轮已经确认扫到了末尾）。

### 调预算

| 目标 | 参数 | 注意 |
| --- | --- | --- |
| 单轮跑久一点 | `-f max_duration_sec=18000` | 上限 21600（=6h），超了 job 先被 kill |
| 单轮多发请求 | `-f max_requests=8000` | 匿名 500/5min 窗口是硬墙，并发不了 |
| 只验证流程 | `-f max_duration_sec=60 -f max_pages=2 -f page_size=12` | 快，但别让它覆盖当天全量资产（见下） |

不要为了「跑完」把 `max_duration_sec` 调到 6 小时以上 ——
workflow 的 `timeout-minutes: 360` 会先把 job 杀掉，被杀时不会写 catalog，
反而浪费一轮。要更长的覆盖就多跑几轮。

### 本地跑（不经 CI）

```bash
cd ~/工作区集合/gguf-catalog

# 第一轮：只给 10 秒，故意中断
MAX_DURATION_SEC=10 MAX_PAGES=100 PAGE_SIZE=50 \
  python3 scripts/fetch_catalog.py --force \
  --out /tmp/c1.json --state-file /tmp/st.json

# 看断点
python3 -c "import json;s=json.load(open('/tmp/st.json'));print('pending',len(s['pending']),'done',len(s['done']))"

# 第二轮：给足预算，从断点续
MAX_DURATION_SEC=600 MAX_PAGES=100 PAGE_SIZE=50 \
  python3 scripts/fetch_catalog.py --force \
  --out /tmp/c1.json --state-file /tmp/st.json \
  --baseline /tmp/c1.json
```

`--baseline` 把上一轮的模型并进来。不加它，第二轮产出的 catalog 只含本轮抓到的模型，
数量会看起来「倒退」——这是本地跑最容易踩的坑（CI 里已自动处理）。

### 小规模验证会污染当天资产（重要）

`TAG = catalog-$(date -u +%Y%m%d)`，同一天只有一个 tag，`gh release upload --clobber` 直接覆盖。
所以用 `max_pages=2 page_size=12` 验证流程，会把当天的全量资产换成 24 个模型的残片。

规避方式（任选）：

1. 验证时不发布：本地跑脚本，不发 Release。
2. 验证后立即再 dispatch 一轮全量覆盖回来。
3. 改 tag 命名加时间后缀（需改 workflow，本仓库当前不做）。

### 429 为什么不会卡死

旧版行为：等 `RateLimit t=` 秒 -> 睡 -> 再叠加 `RATE_INTERVAL` 间隔 -> 重发。
实际等待 = 响应头值 + 1 秒 + `RATE_INTERVAL`，在密集 429 时会越等越慢。

现在：

```
收到 429/503
  -> 读 Retry-After（秒数或 HTTP-date）
  -> 读 RateLimit 的 t=
  -> 读 RateLimit-Policy 的 w=
  -> 都没有才指数退避
  -> 检查剩余预算能否睡下；睡不下直接结束本轮（不做无意义的等待）
  -> 预算够 -> 精确 sleep -> 立即重发（不叠加 interval）
```

单请求仍有 `MAX_RETRIES=3` 兜底，避免某个 URL 永远 429 时死循环；
但整体循环的上限是时间，不是次数——这才是「按时间预算推进」的核心。

### cursor_state 并发写冲突

不做跨进程文件锁。理由与边界：

- CI 侧：`concurrency.group: update-catalog` + `cancel-in-progress: false`，
  同一时刻只有一个 run，天然串行。
- 本地侧：不要与 CI 同时跑。两个进程各自 `os.replace` 写同一个文件，
  后写者赢，表现为断点回退（重新抓一遍已完成的部分）。
- 损坏风险：用 `tmp + os.replace` 原子替换，不会出现半截 JSON。
  即使文件真的坏了，`load()` 会当作「没有状态」从头开始，不会崩。

---

## 维护者：CI 与发布

### 触发方式

```bash
# 常规（7 天闸门生效，未到期会跳过）
gh workflow run update-catalog.yml --repo OWNER/gguf-catalog -f force=0

# 强制刷新（忽略闸门）
gh workflow run update-catalog.yml --repo OWNER/gguf-catalog -f force=1

# 小规模验证发布链路（会覆盖当天资产！）
gh workflow run update-catalog.yml --repo OWNER/gguf-catalog -f force=1 -f max_pages=1 -f page_size=12
```

> **小规模跑会覆盖线上资产**。因为 Release tag 按 UTC 日期，`--clobber` 会用小样本替换 3.2 MB 全量。
> 跑完必须用全量文件重新上传恢复，否则线上就是残缺数据。

### 两道闸门

| 闸门 | 位置 | 行为 |
| --- | --- | --- |
| 第一道 | `schedule` cron + `concurrency` | 每小时触发，同组串行，不会并发写 |
| 第二道 | `scripts/fetch_catalog.py --check-only` | 不足 `REFRESH_DAYS`（7）天且非手动时，**不发上游请求**直接 `exit 0` |

第二道的基准时间是**从 Release 资产内容里读的 `generated_at`**（用 HTTP Range 只取前 4 KB），
不是 asset 的 `updatedAt`。二者区别：

```
generated_at  2026-12-13T06:07:10Z   ← 内容真正生成时刻（正确基准）
updatedAt     2026-12-13T06:18:48Z   ← 资产被上传/覆盖的时刻
```

手动覆盖资产（如小规模跑完再恢复全量）会让 `updatedAt` 前进，但内容没变。
用 `updatedAt` 做闸门会导致「刚刷新过」的误判，所以没用它。

### 失败保留策略

任何一步失败都**不会**覆盖已有资产：

| 失败点 | 行为 |
| --- | --- |
| 列表拉取失败 | `return 10`，不写文件 |
| 本轮无产出（一个模型也没抓到） | `publish=false`，正常退出（exit 0），不覆盖已有资产 |
| `gguf_files == 0` | `return 13`，保留上一版 |
| 写入用 `os.replace` | 原子替换，不会留下半截文件 |

上一期 Release 永远可用，客户端不会因为 CI 失败而拿不到数据。

---

## 排查表

### 客户端拿不到数据

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `404` | Release 还没创建过，或 tag 不匹配 | 用 `releases/latest/download/` 固定 URL；首次需等 CI 跑完 |
| `403` | GitHub 对匿名请求限流 | 加 `User-Agent`，必要时重试 |
| 超时 | 国内直连慢（实测约 14 KB/s） | `timeout=300` + `Range` 续传 |
| 拿到但内容空 | 拉到了 LFS 指针而非实际文件 | 确认走的是 `releases/download/`，不是 `raw` |

### 数据看着不对

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `stats.gguf_files == 0` | 本地跑时上游异常 | 正常情况脚本会拒写；检查是否拿到的是旧文件 |
| `models` 远小于预期 | `MAX_PAGES` 太小 | 默认 500，属预期；要长尾调 `MAX_PAGES` |
| `其他/未归类` 占比很高 | 家族规则没覆盖 | 正常 37% 左右；补规则可降 |
| `kind: other` 很多 | 作者没填 `pipeline_tag` | 正常；HF 上约 18% 仓库无此字段 |
| `arch` 只有 `transformer`/`moe` | top500 里确实没有 mamba/RWKV | 属数据事实，需扩大抓取范围 |
| `openness: unknown` 很多 | 白名单未覆盖 | 属设计，人工维护 |

### CI 不更新

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 日志 `未到刷新周期` | 7 天闸门生效 | 需 `force=1` |
| 日志 `Link 头无 rel=next` | 镜像分页行为变了 | 正常终止，不会盲翻 |
| `HTTP 429` 频繁 | 未配 `HF_TOKEN` 或并发过高 | 配 Secret；别降 `RATE_INTERVAL` |
| schedule 不再触发 | 60 天无成功提交，GitHub 暂停 | 手动 dispatch 一次恢复 |

---

## FAQ

**Q：`unknown` 是不是表示这个模型不能商用？**

不是。`unknown` 只表示「本仓库没核实过它的开源程度」。许可要看 HF 仓库的 `license:` 标签，
它原样保留在 `tags` 里：

```python
lic = [t for t in m['tags'] if t.startswith('license:')]
```

**Q：为什么 `kind: chat` 里混了 translation / text-classification？**

因为它们都是纯文本进文本出，产品层归为同一档。要细分就自己看 `pipeline_tag`。

**Q：`arch: moe` 的模型，显存要按总量算吗？**

不用。MoE 每 token 只激活部分专家。文件大小≈总参数，显存≈激活参数。
但这个仓库**不提供**激活参数量——需要看模型卡。`stats` 和 `files` 里都没有这个信息。

**Q：为什么没有 `params`（参数量）字段？**

HF 的列表 API 不返回参数量，要拿只能解析每个 GGUF 文件的头部，代价是每仓库一次额外请求。
目前用 `size` 近似（`参数量 ≈ size / bytes_per_param`）。要做精确值需要改抓取逻辑。

**Q：能直接拿 `raw` 类型的文件用吗？**

不能。`kind: raw` 是原始权重（safetensors/bin），需要先用 `convert_hf_to_gguf.py` 转换。
默认 `INCLUDE_RAW_ONLY=0`，不会收这类仓库；开了之后前端必须提示用户。

**Q：`sha256` 和 HF 页面上显示的不一样？**

HF 显示的是 LFS 的 SHA-256，和这个字段应该一致。若不一致，多半是拿到了 LFS 指针文件（几百字节）。
先 `ls -l` 看大小对不对。

**Q：能不能按参数量排序？**

不能，没有该字段。可以按 `size` 代理，但不同量化的 size 差异很大，跨量化比较无意义。

**Q：顶层 `schema` 什么时候会变？**

只在字段不兼容变更时升（比如删字段、改类型）。**加字段不升**，客户端应该忽略未知字段。

---

## 一页速查

```
取数据      https://github.com/ddtftx1/gguf-catalog/releases/latest/download/catalog.json
判断新旧    d['generated_at']
健康检查    d['stats']['gguf_files'] > 0
按能力筛    d['taxonomy_index']['kinds'][kind]['repo_ids']
按架构筛    d['taxonomy_index']['architectures'][arch]['repo_ids']
按开源度筛  d['taxonomy_index']['openness'][level]['repo_ids']
拼下载链接  {d['endpoint']}/{repo_id}/resolve/main/{quote(f['path'])}
量化筛选    f['quant_label']   （不要用 quant_raw）
校验        sha256(file) == f['sha256']
```
