# gguf-catalog

`gguf-model-manager`（llama.cpp GGUF 模型管理器 TUI）的**静态数据源**。

工具箱本身不直接调用 HuggingFace API：每个终端用户都去请求 HF 会很快撞上匿名限流。
本仓库定期从 hf-mirror 抓取元数据，生成 `catalog.json`，发布为 GitHub Release 资产，
只作为 Release 资产分发，`main` 不存 catalog。工具箱只消费静态 JSON。

> **要动手用**：看 [USAGE.md](USAGE.md) —— 取数据、筛模型、三重分类怎么用、缓存策略、
> 改规则、跑 CI、排查表、FAQ。本文件（README）是参考手册，USAGE.md 是操作指南。

## 三级结构

```
catalog.json
├─ taxonomy_index       三重分类索引（kind / architectures / openness）
└─ families[]           家族（Qwen / Llama / DeepSeek ...）
   └─ models[]          repo_id + downloads + last_modified
      │                 + kind / arch[] / openness（三重标签）
      └─ files[]        每个 .gguf / raw 权重：path, size, quant_label, sha256
```

## 刷新策略（两道闸门）

| 闸门 | 位置 | 行为 |
| --- | --- | --- |
| 第一道 | `.github/workflows/update-catalog.yml` | cron `0 0 * * 1`，每周一 UTC 00:00 一次；不接受每日/每小时调度 |
| 第二道 | `scripts/fetch_catalog.py` | 基准时间取自最近一次 `catalog-*` Release 资产内容里的 `generated_at`（CI 用 HTTP Range 只读前 4KB），不足 `REFRESH_DAYS`（7）天且非手动触发时**不抓取上游**，直接 `exit 0`；本地手动跑则回退读本地 `catalog.json` |

即使 cron 漂移、被误触发、或有人手动跑，也不会在 7 天内重复索引。
手动触发（`workflow_dispatch`）默认 `force=1`，可强制刷新；`force=0` 时仍走闸门。
首次运行（无旧 `catalog.json`）直接抓取。

## 抓取约束

- 数据源 `https://hf-mirror.com`，只用公开 JSON API，不解析 HTML。
- 发现条件 `filter=gguf`（`search` 只作为可选补充，默认空）。
- `expand` 用重复参数（`expand=lastModified&expand=downloads&expand=likes&expand=sha`，与官方 huggingface_hub 同款），不用 PHP 风格的 `expand[]`：后者只是被兼容，不保证长期有效。它会替换默认字段集，所以 `likes` 必须显式 expand，否则恒为 0。
- 分页用 **cursor**：从响应头 `Link` 中取 `rel="next"` 的 `cursor` 值，拼回自建参数；无 `rel="next"` 即停。不使用 `page` 参数。
- 串行请求，间隔 ≥ `RATE_INTERVAL`（默认 1.0s，硬下限 0.5s），不并发。
- 带 `Authorization: Bearer $HF_TOKEN` 与明确的 `User-Agent`；token 不写入日志/提交/catalog。
- 429/503：解析 `RateLimit` 头的 `t=<秒>` 精确等待后重试；无该头则指数退避 + 抖动；最多 `MAX_RETRIES`（默认 3）次。
- 单仓库 404/超时只跳过并记日志，不中断整体。
- 只取头部页（`MAX_PAGES` 默认 10，`PAGE_SIZE` 默认 50），不做全站遍历。

## 客户端消费顺序

1. `https://github.com/{owner}/gguf-catalog/releases/latest/download/catalog.json`（唯一远端通道）
2. 工具箱内置静态 JSON（最终兑底）

客户端缓存 **7 天**，7 天内不重复拉取；拉取失败沿用旧缓存，不因一次请求失败而清空列表。

## 失败保留策略

- 生成失败 → 脚本非零退出 → workflow 后续步骤（发布 Release）不执行。
- 永远不会落下空 catalog：`families: []`、无模型、`gguf` 文件数为 0 时脚本直接报错退出，不写文件。
- 写入是原子的：先写 `catalog.json.tmp` 再 `os.replace`，中途崩溃不会损坏旧文件。
- 失败原因只进 workflow 日志与 job summary，不写入 catalog。
- 新目录第一次跑完之后，旧 Release 不会被删除，`releases/latest` 自动指向最新的那个。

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
| `source` | 固定 `hf-mirror` |
| `endpoint` | 实际使用的镜像地址 |
| `stats` | `families/models/files/gguf_files/pages/requests/skipped_repos` |
| `families[]` | 家族数组，按总 downloads 降序，`其他/未归类` 固定最后 |
| `taxonomy_index` | 三重分类索引：`kinds` / `architectures` / `openness`，每项含 `name`、`count`、`downloads`、`repo_ids` |

`families[]`：`name`、`downloads`（家族总量）、`models[]`（按 downloads 降序）。

`models[]` 的三重标签：

| 字段 | 取值 | 依据 |
| --- | --- | --- |
| `kind` | `chat` / `vision-chat` / `image-gen` / `video-gen` / `asr` / `tts` / `audio-chat` / `embedding` / `any-to-any` / `other` | HF `pipeline_tag` → `tags` 交集 → 名称正则 → 默认 |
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

## 环境变量 / 参数

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `HF_ENDPOINT` | `https://hf-mirror.com` | 镜像地址 |
| `HF_TOKEN` | 空 | 访问令牌（只从环境/Secret 读） |
| `PAGE_SIZE` | `50` | 每页条数 |
| `MAX_PAGES` | `10` | 最大页数（头部页策略） |
| `MAX_MODELS` | `2000` | 仓库数安全上限 |
| `RATE_INTERVAL` | `1.0` | 请求间隔秒（硬下限 0.5） |
| `MAX_RETRIES` | `3` | 429/网络错误重试次数 |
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
- `HF_TOKEN` 只通过 `env` 传给脚本，不 echo。
- 定时任务在仓库 60 天无提交时会被 GitHub 自动暂停，届时手动跑一次或改一下文件即可恢复。

## 已知限制

1. 镜像分页行为可能变：若 hf-mirror 不再返回 `Link: rel="next"`，脚本会在第一页后停止（宁可少取，不盲翻）。
2. CI 出口 IP 共享：匿名限流更严，所以必须配 `HF_TOKEN` Secret；仍然保守串行。
3. `MAX_PAGES` 只覆盖头部热门前 500 个仓库（默认 10*50），长尾不在本仓库解决。
4. catalog 体积随仓库数线性增长（每个 gguf 文件一条），未来可考虑拆成 `index.json + families/<name>.json` 分片。
5. 家族/量化归类是启发式：文件名不规范的仓库会落到 `其他/未归类` 或 `UNKNOWN`。
6. 三重标签均为启发式：`kind` 依赖 HF `pipeline_tag`，作者未填时退到 `tags` 或名称正则，仍可能落到 `other`；`arch` 靠仓库名/文件名正则；`openness` 靠组织白名单，新模型需手动维护。
7. `kind: other`（config.json、tokenizer 等）默认不收，避免 catalog 膨胀。
8. Release tag 按 UTC 日期：同一天多次手动刷新会覆盖当天资产（`--clobber`），跨天的 Release 不会删除。
9. main 不存 catalog，分发只走 Release asset；jsDelivr 兑底通道已移除。7 天闸门的基准取最近一次 `catalog-*` Release 资产内容里的 `generated_at`（Range 读头部 4KB），不是 asset 的 `updatedAt`——后者是上传时间，手动覆盖/恢复资产时会失真。
10. `INCLUDE_RAW_ONLY=1` 时 catalog 会包含纯原始权重仓库（`kind=raw`，无 gguf 文件），工具箱前端必须提示“需先 convert_hf_to_gguf.py 转换”。
11. 若 60 天内没有任何成功 catalog 提交，GitHub 会暂停 schedule；正常每周更新不会触发，若长期停更需要手动 dispatch 一次恢复。
