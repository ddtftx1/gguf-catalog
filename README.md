# gguf-catalog

`gguf-model-manager`（llama.cpp GGUF 模型管理器 TUI）的**静态数据源**。

工具箱本身不直接调用 HuggingFace API：每个终端用户都去请求 HF 会很快撞上匿名限流。
本仓库定期从 HuggingFace API 抓取元数据（CI 同时跑镜像 `https://hf-mirror.com` 与官方 `https://huggingface.co` 两条独立流水线，本地手动默认 `https://hf-mirror.com`），生成 `catalog.json`，发布为 GitHub Release 资产，
只作为 Release 资产分发，`main` 不存 catalog。工具箱只消费静态 JSON。

> **要动手用**：看 [USAGE.md](USAGE.md) —— 取数据、筛模型、三重分类怎么用、缓存策略、
> 改规则、跑 CI、排查表、FAQ。本文件（README）是参考手册，USAGE.md 是操作指南。

## 三级结构

```
catalog.json
├─ taxonomy_index       三重分类索引（kind / architectures / openness）
├─ dependency_index     依赖索引（roles / kinds）
├─ split / parts[]      仅在分片时出现（> 1.9 GB）
└─ families[]           家族（Qwen / Llama / DeepSeek ...）
   └─ models[]          repo_id + downloads + last_modified
      │                 + kind / arch[] / openness（三重标签）
      │                 + deps（required / provided / missing / standalone / component_only）
      └─ files[]        每个 .gguf / raw 权重：path, size, quant_label, sha256, role
```

## 刷新策略（两道闸门）

| 闸门 | 位置 | 行为 |
| --- | --- | --- |
| 第一道 | `.github/workflows/update-catalog.yml` | cron `0 0 * * 1`，每周一 UTC 00:00 一次；不接受每日/每小时调度。wrapper 里的 `mirror` / `official` 两个 job 各调用一次 `.github/workflows/update-catalog-run.yml`（reusable workflow），两条 flavor 独立跑完 prepare→chunk1..16→publish、各自发布 Release |
| 第二道 | `scripts/fetch_catalog.py` | 基准时间取自最近一次本 flavor 的 `<TAG_PREFIX>-YYYYMMDD` Release（镜像 `catalog-*` ／ 官方 `catalog-hf-*`）资产内容里的 `generated_at`（CI 用 HTTP Range 只读前 4KB），不足 `REFRESH_DAYS`（7）天且非手动触发时**不抓取上游**，直接 `exit 0`；但上一版是截断快照（`discovery.truncated=true`）时**不拦**，放行继续续抓——否则一发布 truncated 的快照，下一轮 schedule 就被闸门 skip，剩下没抓的仓库又要等 7 天。本地手动跑则回退读本地 `catalog.json` |

两个 flavor 互不干扰：镜像的 tag 形如 `catalog-YYYYMMDD`，官方的 tag 形如 `catalog-hf-YYYYMMDD`；
7 天闸门按各自前缀分别判定（选 tag 用 `^${TAG_PREFIX}-[0-9]{8}$` 正则过滤，不会把镜像的 Release 当成官方的基线），
块间传递状态的 artifact 名也是分开的：`ci-state-catalog` / `ci-state-catalog-hf`。

即使 cron 漂移、被误触发、或有人手动跑，也不会在 7 天内重复索引；**除非上一轮是截断快照**（`truncated=true`）——那种情况下下一轮照常续抓，不等 7 天。
手动触发（`workflow_dispatch`）默认 `force=1`，可强制刷新；`force=0` 时仍走闸门。
首次运行（无旧 `catalog.json`）直接抓取。

## 抓取约束

- 数据源由 `HF_ENDPOINT` 决定：CI 用 `https://huggingface.co` 直连，本地手动默认 `https://hf-mirror.com`；只用公开 JSON API，不解析 HTML。
- 发现条件 `filter=gguf`（`search` 只作为可选补充，默认空）。
- `expand` 用重复参数（`expand=lastModified&expand=downloads&expand=likes&expand=sha`，与官方 huggingface_hub 同款），不用 PHP 风格的 `expand[]`：后者只是被兼容，不保证长期有效。它会替换默认字段集，所以 `likes` 必须显式 expand，否则恒为 0。
- 分页用 **cursor**：从响应头 `Link` 中取 `rel="next"` 的 `cursor` 值，拼回自建参数；无 `rel="next"` 即停。不使用 `page` 参数。
- 串行请求，间隔 ≥ `RATE_INTERVAL`（默认 1.0s，硬下限 0.5s），不并发。
- 默认**匿名**：不发 `Authorization` 头（`HF_TOKEN` 为空）。配了 Secret 才带 token；token 不写入日志/提交/catalog。
- 429/503：解析 `RateLimit` 头的 `t=<秒>` 精确等待后重试；无该头则指数退避 + 抖动；最多 `MAX_RETRIES`（默认 3）次。
- 单仓库 404/超时只跳过并记日志，不中断整体。
- 全站遍历靠多块串行分批完成：CI 里 `MAX_PAGES` 默认 400、`PAGE_SIZE` 100（每轮 4 万仓库），
  单块预算 4 小时 / 14,400 请求，超时即停（`truncated=true`），下块从 `cursor_state.json` 续。
  代码默认值仍是 10 / 50（供本地小规模试跑）。

## 匿名发现模式与分批推进

本仓库不配置 `HF_TOKEN`，全程匿名访问上游。因此发现阶段不是「一次跑完」，
而是「按时间预算分批推进」。理解这一点对正确消费数据很重要。

### 不保证全量覆盖

匿名模式下，上游有 500 请求 / 5 分钟窗口限制。长尾模型不会在第一轮就出现，
而是随着多轮发现逐步收录。**任何时刻拿到手的是一个快照，不是一个完整的全集。**

### truncated 是语义字段，不是错误码

`catalog.json` 顶层有 `discovery` 对象：

```json
{
  "mode": "anonymous",
  "truncated": true,
  "stopped_reason": "max_duration",
  "duration_sec": 14523,
  "requests_used": 3184,
  "resume_from": "eyJkb2N1bWVudCI6MTIzNDV9"
}
```

| 字段 | 含义 |
| --- | --- |
| `mode` | `anonymous`（无 token，默认）或 `token`（配了 Secret） |
| `truncated` | **true 表示本轮不完整**，还有仓库没抓完，下轮会继续 |
| `stopped_reason` | `completed` / `max_duration` / `max_requests` / `max_pages` / `rate_limited` |
| `duration_sec` | 本轮实际耗时（秒，整数） |
| `requests_used` | 本轮实际发出的请求数 |
| `resume_from` | 本轮起始的列表 cursor（空串 = 从列表头部开始） |

**`generated_at` 是「本文件何时生成」，不是「全量何时扫完」。** 当 `truncated=true` 时，
它只代表这一批的时间戳。消费端不要用它判断「数据是否已完整」。

`stopped_reason=max_pages` 是容易被误判的一种：`MAX_PAGES` 把列表分页封顶了，
但每页都正常抓完、`pending` 也清空了，看起来“跑完了”。实际上列表后面还有仓库没被发现，
所以仍标 `truncated=true`，断点保留，下轮从上次的 cursor 继续。

### 客户端应如何对待 truncated

```python
if catalog.get("discovery", {}).get("truncated"):
    # 数据可用，但知道它不全。适合：正常展示 + 在 UI 角落提示"索引仍在扩充"
    # 不适合：断言"某个模型不存在"，或把它当作 HF 全站的权威列表
    pass
```

缓存策略不受影响：仍是 **7 天缓存 + 拉取失败沿用旧缓存**。
`truncated` 不改变缓存时长 —— 若因 `truncated=true` 就缩短缓存，会给 GitHub 带来无意义的重复拉取。

### 单 job 6 小时装不下全量，所以拆成 16 块串行

HF 上 `filter=gguf` 的仓库实测 **221,735** 个（2026-12-18 用 hf-mirror 把 `list_cursor` 翻到末尾、去重后得到；
2026-11-26 Malspark 对 HF 全部 3,273,389 个公开仓库的全库扫描给出 226,310 个，两数相差 2%。
未处理约 16.8 万个仓库，按 1 请求/秒算要 46 小时以上 —— 而 GitHub 对**单个 job** 的硬上限是 6 小时
（`timeout-minutes` 最大 360）。整个 workflow run 最长 35 天，但那是跨 job 的墙钟时间，
不能让单个 job 超过 6 小时。

因此一条 flavor 拆成 18 个 job（prepare + 16 块 chunk + publish），两条 flavor 各跑一遍：

```
prepare（闸门 + 拉基线，~1 分钟）
   └─> chunk1（4 小时） ──> chunk2 ──> … ──> chunk16（4 小时）
                                                   └─> publish（发布）
```

- 块间用 `actions/upload-artifact` / `download-artifact` 传 `ci_state/`（含 catalog 与断点），artifact 名为 `ci-state-<prefix>`（`ci-state-catalog` ／ `ci-state-catalog-hf`）。
- 任一 block 跑完发现 `truncated=false`（列表扫到末尾且 pending 清空），后续块自动跳过。
- 16 块合计约 **64 小时**理论预算。单块 4 小时 = 14,400 请求；`pending` 为空时才翻列表
  （最多 400 页 = 4 万仓库），每个 chunk 只做一件事：要么翻列表，要么消费 pending，所以 4 万新仓库要 3 块才吃得完。
- 按现状推演（done 53,988 / pending 25,937 / 未发现 141,810）：第 1–2 块清存量 pending，第 3–13 块逐轮翻列表 + 消费，
  第 13 块走到 completed（truncated=false），后面的块自动跳过。多出的 3 块就是余量。
- 发布只在最后做一次，避免中间态资产被覆盖。

本地复现这个串行行为（桩 1200 仓库、每块 200 请求上限）实测：

```
chunk1 → 176   truncated=True  max_requests
chunk2 → 376   truncated=True  max_requests
chunk3 → 576   …
chunk4 → 776   …
chunk5 → 976   …
chunk6 → 1176  …
chunk7 → 1200  truncated=False completed（断点重置）
```

每块都是接上一块的 `pending` 继续，模型数单调递增，没有重扫。

### 怎么让它跑得更完整

手动 dispatch 多轮，每轮吃一部分。断点存在 `cursor_state.json` 里，随 Release 资产一起发布，
下一轮自动接着上次的位置继续（详见 [USAGE.md](USAGE.md#分批推进与断点续跑)）。

```bash
# 每轮 4 小时预算（默认），跑到 5000 请求为止
gh workflow run update-catalog.yml -f force=1

# 单轮更长的预算（注意 job 硬上限 6 小时）
gh workflow run update-catalog.yml -f force=1 \
  -f max_duration_sec=18000 -f max_requests=8000
```

### 429 处理

遇到 429/503 时**按响应头等待，不写死常数**：

1. `Retry-After`（秒数或 HTTP-date）
2. `RateLimit: "api";r=0;t=144` 里的 `t=`
3. `RateLimit-Policy: ...w=300` 里的 `w=`
4. 以上均缺失才用指数退避（兼容兜底）

等待期间不叠加固定限速间隔，等完立即重发。单请求仍有 `MAX_RETRIES` 上限，
但**整体循环的上限是时间，不是次数**。若响应头要求的等待超过剩余预算，
直接结束本轮（`stopped_reason=max_duration`）而不是睡到超时被 kill。


## 客户端消费顺序

1. `https://github.com/{owner}/gguf-catalog/releases/latest/download/catalog.json`（唯一远端通道）
2. 工具箱内置静态 JSON（最终兑底）

**如果 `catalog.json` 里 `split: true`**，它只是一个索引（`families[].models` 不在里面）：
再按 `parts[].file` 下载 `catalog.part-NNNN.json` 合并（同 release，`releases/latest/download/<file>`）。

客户端缓存 **7 天**，7 天内不重复拉取；拉取失败沿用旧缓存，不因一次请求失败而清空列表。

## 失败保留策略

- 生成失败 → 脚本非零退出 → workflow 后续步骤（发布 Release）不执行。
- 永远不会落下空 catalog：`families: []`、无模型、`gguf` 文件数为 0 时脚本不写文件。
- **预算到点不是失败**：`max_duration` / `max_requests` 触发时正常退出（exit 0），
  写出的 catalog 标 `truncated=true`，已抓到的内容照常发布 —— 这是设计行为，不是异常。
- **无产出时不覆盖**：本轮一个模型都没抓到时，`publish=false`，workflow 不动已有
  `catalog.json` 资产（但 `cursor_state.json` 仍会更新，保证下轮能续跑）。
- 写入是原子的：先写 `catalog.json.tmp` 再 `os.replace`，中途崩溃不会损坏旧文件。
- 失败原因只进 workflow 日志与 job summary，不写入 catalog。
- 新目录第一次跑完之后，旧 Release 不会被删除；`releases/latest` 会指向最近发布的那一个——两条 flavor 哪个先跑完 publish 就指向哪个（两边内容相同，仅 `endpoint` / `source` 字段不同）。

## 本地手动运行（Termux / 任意 Python 3.9+）

```bash
cd gguf-catalog

# 1. 只跑闸门，不发请求
python3 scripts/fetch_catalog.py --check-only

# 2. 小规模试跑（只拉 2 页 * 30 个仓库，写到临时文件）
MAX_PAGES=2 PAGE_SIZE=30 FORCE_REFRESH=1 \
  python3 scripts/fetch_catalog.py --out "$HOME/tmp_cache/catalog.json"

# 3. 正式生成
HF_TOKEN=hf_xxx FORCE_REFRESH=1 python3 scripts/fetch_catalog.py

# 4. 单位自测
python3 scripts/quant.py 'Q4_K_M/model-Q4_K_M-00001-of-00002.gguf'
python3 scripts/families.py unsloth/Qwen4-35B-A3B-GGUF
```

无第三方依赖，仅标准库。

## catalog.json 字段

顶层：

| 字段 | 说明 |
| --- | --- |
| `schema` | 结构版本，当前 `1` |
| `generated_at` | 生成时间（UTC，ISO8601），也是 7 天闸门的依据 |
| `source` | 数据源域名，由 `endpoint` 的 hostname 生成（如 `huggingface.co` / `hf-mirror.com`） |
| `endpoint` | 实际使用的 API 地址 |
| `stats` | `families/models/files/gguf_files/pages/requests/skipped_repos/kinds/architectures/openness/dependency_roles/deps_incomplete` |
| `families[]` | 家族数组，按总 downloads 降序，`其他/未归类` 固定最后 |
| `taxonomy_index` | 三重分类索引：`kinds` / `architectures` / `openness`，每项含 `name`、`count`、`downloads`、`repo_ids` |
| `dependency_index` | 依赖索引：`roles`（哪些仓库含某种角色文件）与 `kinds`（各类型 complete/incomplete/standalone/component_only） |
| `split` / `part_count` / `parts[]` | 仅分片时出现；`split:true` 表示 `families[].models` 在 `catalog.part-NNNN.json` 里 |

`families[]`：`name`、`downloads`（家族总量）、`models[]`（按 downloads 降序）。

`models[]` 的三重标签：

| 字段 | 取值 | 依据 |
| --- | --- | --- |
| `kind` | `chat` / `vision-chat` / `image-gen` / `video-gen` / `asr` / `tts` / `audio-chat` / `embedding` / `any-to-any` / `other` / `component` | HF `pipeline_tag` → `tags` 交集 → 名称正则 → 默认；纯组件仓库（无成品权重）改判 `component` |
| `arch` | `transformer` / `moe` / `mamba` / `hybrid-mamba` / `rwkv` / `linear-attention`，可多值 | 仓库名 + 文件名正则 |
| `openness` | `fully-open` / `open-weights` / `unknown` | `config/taxonomy.json` 组织白名单 |

`models[]`：`repo_id`、`downloads`、`likes`、`last_modified`、`sha`（仓库 commit）、`files[]`。

`files[]`：

| 字段 | 说明 |
| --- | --- |
| `path` | 仓库内相对路径；分片文件（`-00001-of-00002.gguf`）保留原路径，不合并 |
| `file_name` | 路径的文件名部分 |
| `size` | 字节 |
| `kind` | `gguf` / `raw` / `other`（默认只收录 gguf 与 raw） |
| `quant_label` | 归一化量化标签，解析不出为 `UNKNOWN` |
| `quant_raw` | 文件名/路径中命中的原始片段 |
| `sha256` | 来自文件树条目的 `lfs.oid`；没有则为空字符串 |
| `role` | 文件角色：`main` / `shard` / `denoiser` / `vae` / `text_encoder` / `mmproj` / `clip_vision` / `vision_encoder` / `audio_encoder` / `codec` / `vocoder` / `lora` / `controlnet` / `mtp` / `draft` / `eagle` / `pos_embed` / `tcdecoder` |

## 模型依赖（role / deps / dependency_index）

有些 GGUF 不是独立可跑的，需要配套文件。实测来源：

- **生图 / 视频模型**：GGUF 只是 denoiser，运行还需要 VAE + 文本编码器（CLIP / T5 / umt5 / Qwen3-VL 等）。
  HF 仓库 README 原话：`A GGUF is the denoiser only, so it needs the VAE and the text encoder`。
- **VLM（image-text-to-text）**：需要 `mmproj` 投影层才能看图，没有就只是纯文本模型。
- **LoRA / adapter**：必须加载到 base model 上才能用（tag `base_model:adapter:...`）。
- **TTS**：需要音频 codec / tokenizer 或 vocoder。
- 纯文本 chat、embedding、ASR 无必选依赖。

字段说明：

`files[].role` 由文件名规则（`config/dependency_roles.json`）判定；未命中者为 `main`，
`image-gen` / `video-gen` 的 main 记为 `denoiser`；分片 `-00001-of-00002.gguf` 记 `shard`。

`models[].deps`：

| 字段 | 说明 |
| --- | --- |
| `required` | 该类型运行必需哪些槽位（`image-gen`→`vae`+`text_encoder`；`vision-chat`→`mmproj`；`tts`→`codec`） |
| `provided` | 本仓库内提供的槽位 |
| `missing` | 本仓库没有、需要去别处找的槽位 |
| `complete` | 是否不缺任何槽位 |
| `standalone` | 能否独立运行：有成品权重且不缺必需槽位，并且没有硬 base_model 依赖 |
| `component_only` | 仓库里全是组件（LoRA/mmproj/text_encoder/codec 等），没有成品权重 |
| `optional` / `optional_missing` | 可选槽位（如 tts 的 audio_encoder、video-gen 的 clip_vision、image-gen 的 controlnet） |
| `base_model`（可选） | `{repo_id, relation, hard}`；`relation` ∈ `adapter`(硬依赖)/`merge`/`finetune`/`quantized`/`base` |

`dependency_index`：

```
roles: { vae: {name, count, downloads, repo_ids}, text_encoder: {...}, ... }
kinds: { image-gen: {total, complete, incomplete, missing_slots: {text_encoder: N}}, ... }
```

`stats.dependency_roles` 与 `stats.deps_incomplete` 是对应汇总。

### 角色（role）一览

| role | 含义 |
| --- | --- |
| `main` / `shard` / `denoiser` | 成品权重主体 / 分片 / 扩散去噪主干 |
| `mmproj` / `projector` | 多模态投影层（VLM 必需） |
| `vae` | 变分自编码器（生图/视频必需） |
| `text_encoder` | 文本编码器（CLIP/T5/umt5，生图/视频必需） |
| `clip_vision` | CLIP 视觉编码器（image-to-video 必需） |
| `vision_encoder` | 视觉塔（VLM 另一种形态） |
| `audio_encoder` | 音频编码器（声音克隆 TTS） |
| `codec` / `vocoder` | 音频编解码器 / 声码器（TTS 必需） |
| `lora` | LoRA / adapter（必须加载到 base 模型） |
| `controlnet` | ControlNet 控制网（可选适配器） |
| `mtp` / `draft` / `eagle` | 推测解码相关（可选） |
| `pos_embed` / `tcdecoder` | 零散组件 |

### 额外依赖规则

- `required_by_pipeline_tag`：按 pipeline_tag 追加必需槽位，例如 `image-to-video` 还要 `clip_vision`。
- `optional_by_kind`：可选槽位，列入 `deps.optional` / `deps.optional_missing`，不算不完整。
- 纯组件仓库（只有 LoRA/mmproj/text_encoder/codec 等，没有 `main/shard/denoiser`）：`kind` 改为 `component`，`component_only=true`，`standalone=false`，不要求该 kind 的槽位。

### 大文件分片（> 2 GB）

GitHub Release 单资产硬限 2 GB。`catalog.json` 已约 1.6 GB（2026-12-20 快照）；超过 `CATALOG_PART_MAX_BYTES`
（默认 1,900,000,000，留 100 MB 余量）时自动分片：

- 生成 `catalog.part-0001.json` …（按 family 粒度装箱，单个 family 超限才拆 partial 块）
- `catalog.json` 换成**索引**：`{...元信息..., split:true, part_count, parts:[{file,size,sha256,models,families}], families:[{name,downloads,models(计数),parts}]}`
- 未超限时 `catalog.json` 原样单文件（`split` 字段不存在）

客户端若要读全量数据，先看 `catalog.json` 的 `split`：为 true 时再拉 `parts[].file` 合并。
prepare 阶段会自动把分片合并回基线（`scripts/merge_parts.py`）。

## 环境变量 / 参数

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `HF_ENDPOINT` | `https://hf-mirror.com` | API 地址；本地手动默认 hf-mirror，CI 设为 `https://huggingface.co` 直连 |
| `HF_TOKEN` | 空 | 访问令牌（只从环境/Secret 读） |
| `PAGE_SIZE` | `50`（CI 用 100） | 每页条数，硬上限 100 |
| `MAX_PAGES` | `10`（CI 用 400） | 最大页数；400 页 × 100 = 4 万仓库 |
| `MAX_MODELS` | `2000`（CI 用 50000） | 仓库数安全上限 |
| `RATE_INTERVAL` | `1.0` | 请求间隔秒（硬下限 0.5） |
| `MAX_RETRIES` | `3` | 429/网络错误重试次数 |
| `MAX_DURATION_SEC` | `14400` | 本轮时间预算（秒）。到点主动停，标 `truncated=true`、`stopped_reason=max_duration` |
| `MAX_REQUESTS` | `5000`（CI 用 14400） | 本轮请求数上限。到量即停，标 `stopped_reason=max_requests` |
| `CATALOG_PART_MAX_BYTES` | `1900000000` | 分片阈值（字节）；catalog 超它则按 family 切 `catalog.part-NNNN.json` |
| `STATE_FILE` | `<repo>/cursor_state.json` | 断点状态文件路径 |
| `BASELINE_CATALOG` | 空 | 上一版 catalog 路径，用于分批合并；CI 从 Release 下载到 `.ci/baseline.json` |
| `REFRESH_DAYS` | `7` | 刷新周期（天） |
| `HTTP_TIMEOUT` | `30` | 单请求超时秒 |
| `KEEP_KINDS` | `gguf,raw` | 收录的文件类型 |
| `INCLUDE_RAW_ONLY` | `0` | `1` 时把“只有 safetensors/bin、没有 gguf”的仓库也收录，文件 `kind=raw`，前端需提示“需转换” |
| `SEARCH_QUERY` | 空 | 可选补充搜索词，默认不启用 |
| `FORCE_REFRESH` | 空 | `1/true/yes/on` 时跳过 7 天闸门 |

## 家族与量化规则

- 家族规则：`config/family_patterns.json`，31 条。`patterns` 是正则（大小写不敏感），数组顺序即优先级；先匹配 `repo_id`，再匹配文件名；都不中归 `default_family`。
  覆盖：DeepSeek、Qwen、Llama、Mistral、Gemma、Phi、GLM、Yi、InternLM、MiniCPM、Hunyuan、Kimi、MiniMax、Command、GPT-OSS、Seed-OSS、Falcon、OLMo、StableLM、Granite、Nemotron、EXAONE、SmolLM、Baichuan、Mamba、RWKV、Jamba、DBRX、Pythia、BLOOM、StarCoder。
- 类型/架构/开源度规则：`config/taxonomy.json`。`kinds` 按能力归类（优先用 HF `pipeline_tag`，其次 `tags`，最后名称兜底）；`architectures` 识别非 Transformer 架构（Mamba / 混合 Mamba / RWKV / MoE / 线性注意力，可叠加）；`openness` 是组织白名单，`fully-open` 指代码+权重+训练数据+脚本全公开（OLMo/OLMoE、Pythia、Amber/K2/Crystal、BLOOM、StarCoder2、RWKV），`open-weights` 指仅权重开放（Llama、Qwen、DeepSeek、Gemma、Mistral、GLM、MiniCPM、InternLM、Yi、Baichuan、Hunyuan、MiniMax、Kimi、Phi、DBRX、Nemotron、Granite、GPT-OSS、Seed-OSS、EXAONE、SmolLM、StableLM、Falcon、Command），其余为 `unknown`。
  注意：`openness` 无法从 HF 元数据推断，靠人工维护，新模型需要手动加规则。
- 量化规则：`scripts/quant.py`，从具体到宽泛（`IQ2_XXS` → `Q4_K_M` → `Q4_0` → `BF16/F16/F32` → `MXFP4/TQ1_0/AWQ/GPTQ`），带负向前瞻避免 `Q4_0` 吃掉 `Q4_0_4_4`；解析不出返回 `UNKNOWN`，不抛异常。
- `config/modelscope_watchlist.json` 为预留的 ModelScope 补充源清单，当前未启用（脚本不读）。

## 安全与权限

- workflow 需要 `contents: write`（创建/覆盖 Release asset）。
- `HF_TOKEN` 只从 Secret 注入到 `env`，不 echo、不写入代码/日志/catalog/commit。
- 本仓库推送使用 SSH key：SSH 推送不受 OAuth token 的 `workflow` scope 限制，能力上等效于向仓库写代码。因此建议使用专用 deploy key（只授本仓库写权限）并为私钥加 passphrase，不要复用个人主 key。
- 若以后给 main 开启分支保护，CI 已不再推 main，不会因此失败。

## GitHub Actions 说明

- `concurrency.group: update-catalog` + `cancel-in-progress: false`：不并行、不互相中断。
- 下载/提交/发布三个步骤都用 `if: steps.gate.outputs.skip == 'false'`（fail-closed）：gate 步骤自身失败时 `skip` 是空字符串，不会被当成 true 而误放行。
- `permissions: contents: write`：仅用于创建/更新 Release 资产，CI 已不再推 `main`。
- `timeout-minutes: 30`：10 页 * 50 仓库 * 1s ≈ 500s，留足余量。
- `HF_ENDPOINT` 由调用方传入：wrapper 的 `mirror` job 传 `https://hf-mirror.com`、`official` job 传 `https://huggingface.co`；本地手动跑不设该变量，默认仍是 `https://hf-mirror.com`。`source` 字段记录 endpoint 的域名，Release notes 里也会带上 `源=$HF_ENDPOINT`。
- `HF_TOKEN` 只通过 `env` 传给脚本，不 echo。
- 定时任务在仓库 60 天无提交时会被 GitHub 自动暂停，届时手动跑一次或改一下文件即可恢复。

## 已知限制

1. 上游分页行为可能变：若 endpoint 不再返回 `Link: rel="next"`，脚本会在第一页后停止（宁可少取，不盲翻）。
2. CI 出口 IP 共享：匿名限流更严。本仓库的应对是不配 token、靠时间预算分批推进，而不是提高并发或轮换出口。配了 `HF_TOKEN` 也能跑（`discovery.mode` 会变成 `token`），但非必需。
3. 默认 `MAX_PAGES=400` × `PAGE_SIZE=100` = 每轮 4 万仓库；到 2026-12-20 全量 16 块跑完是 **215,930** 个模型。
   任何时刻的 catalog 都只是快照，未跑完时看 `discovery.truncated`。
4. catalog 体积随仓库数线性增长（2026-12-20 快照 1.59 GB）。超过 1.9 GB 会自动按 family 分片
   （`catalog.part-NNNN.json` + `catalog.json` 变成索引），见 USAGE「大文件分片」。
5. 家族/量化归类是启发式：文件名不规范的仓库会落到 `其他/未归类` 或 `UNKNOWN`。
6. 三重标签均为启发式：`kind` 依赖 HF `pipeline_tag`，作者未填时退到 `tags` 或名称正则，仍可能落到 `other`；`arch` 靠仓库名/文件名正则；`openness` 靠组织白名单，新模型需手动维护。
7. `kind: other`（config.json、tokenizer 等）默认不收，避免 catalog 膨胀。
8. Release tag 按 UTC 日期：同一天多次手动刷新会覆盖当天资产（`--clobber`），跨天的 Release 不会删除。
9. main 不存 catalog，分发只走 Release asset；jsDelivr 兑底通道已移除。7 天闸门的基准取本 flavor 最近一次 `<TAG_PREFIX>-YYYYMMDD` Release 资产内容里的 `generated_at`（两个 flavor 各算各的）（Range 读头部 4KB），不是 asset 的 `updatedAt`——后者是上传时间，手动覆盖/恢复资产时会失真。
10. `INCLUDE_RAW_ONLY=1` 时 catalog 会包含纯原始权重仓库（`kind=raw`，无 gguf 文件），工具箱前端必须提示“需先 convert_hf_to_gguf.py 转换”。
11. 若 60 天内没有任何成功 catalog 提交，GitHub 会暂停 schedule；正常每周更新不会触发，若长期停更需要手动 dispatch 一次恢复。
12. **6 小时硬上限**：workflow `timeout-minutes: 360`。脚本软上限 `MAX_DURATION_SEC` 默认 4 小时，总在硬上限之前生效；把 `max_duration_sec` 设到 21600 以上没有意义，job 会先被 GitHub 杀掉。
13. **匿名 500 请求 / 5 分钟窗口**：这是上游硬限制。预算再大也不能突破，只能等窗口滚动。实际吞吐约 1 请求/秒（`RATE_INTERVAL=1.0`），
    4 小时约能发 14000 个请求。CI 里 `MAX_REQUESTS` 设为 14400 与之对齐，所以块通常卡在 `max_duration` 或 `max_pages`；
    脚本内置默认值 `5000` 只用于本地小规模试跑。
14. **cursor_state 并发冲突**：不做跨进程锁。workflow 侧有 `concurrency.group: update-catalog`（`cancel-in-progress: false`）保证单实例串行；本地手动跑时不要与 CI 同时跑，否则后写入者覆盖先写入者，表现为断点回退（不会损坏 catalog，只是多抓一遍）。
