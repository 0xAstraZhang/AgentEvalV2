# AgentEval 接入指南（Onboarding & Proxy）

本文档说明如何安装 AgentEval，并以**非侵入方式**将现有 Agent（SUT，System Under Test）接入评测体系、通过四道验收门禁并将轨迹导入本地账本。

> 接入完成后的批量评测、评分器配置、L0–L3 归因分析与 Web 工作台用法，请参见 [docs/usage.md](usage.md)。

---

## 1. 环境要求与安装

- **Python**: `>= 3.11`
- **包管理**: 推荐使用 [`uv`](https://docs.astral.sh/uv/)，也可使用标准 `pip`
- **前端依赖**: Web Workbench 静态资源已预构建并内置在 `src/agenteval/ui/static/` 中，日常使用**无需安装 Node.js**

### 使用 `uv` 安装（推荐）

```bash
# 在 AgentEval 仓库根目录安装
uv sync
uv run agenteval --version
uv run agenteval --help
```

若要在被测 Agent 的虚拟环境中直接安装本地 AgentEval：

```bash
uv pip install -e /path/to/AgentEvalV2
```

### 使用 `pip` 安装

```bash
pip install -e /path/to/AgentEvalV2
agenteval --version
```

> 后文命令均以 `agenteval` 简写；若在 AgentEval 仓库内用 `uv` 运行且未激活虚拟环境，在命令前加上 `uv run ` 即可。

### 常用环境变量

| 环境变量 | 说明 | 默认值 |
| --- | --- | --- |
| `AGENTEVAL_STORE_DIR` | 本地评测账本目录（含 `agenteval.db` 与 `blobs/`），也可在各命令中用 `--store-dir` 覆盖 | `.agenteval` |
| `OPENAI_API_KEY` | `user_sim`（`mode: llm`）或 `llm_judge` 使用 OpenAI 接口时的默认密钥 | — |
| `ANTHROPIC_API_KEY` | `user_sim`（`mode: llm`）或 `llm_judge` 使用 Anthropic 接口时的默认密钥 | — |

> 如需使用自定义环境变量名（例如中转网关 Key），可在对应模型配置中通过 `api_key_env` 与 `base_url` 指定。

---

## 2. 非侵入接入原则与内置规范

接入现有 Agent 仓库时，遵守以下边界：

- **禁止修改**被测系统的业务 Prompt、工具实现或核心业务目录。
- 将所有适配器代码、评测 Manifest、Rubric、抓取的轨迹与本地账本全部放在 `eval_adapter/`（或被测仓库之外的独立目录）。

随时打印内置的接入规范（同样适合直接提供给 Coding Agent 阅读）：

```bash
agenteval onboarding show-skill
```

---

## 3. 生成外部适配器脚手架（Template A / B / C）

根据被测 Agent 的运行形态，选择一种观测点并拷贝对应模板：

```bash
agenteval onboarding init --template A --out eval_adapter
```

| 模板 | 适用场景 | 核心方式 |
| --- | --- | --- |
| **A（Zero-code Proxy）** | 使用标准 OpenAI 或 Anthropic HTTP 客户端的 CLI / 脚本 | 启动私有或共享本地代理，自动注入 `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL`，透明透传流式 SSE 并抓取完整 `llm_call`。共享代理时可通过目标命令已有参数传入 `{headers}` 占位符，适配器会自动替换为包含 `X-AgentEval-Trial-Id` 与 `X-AgentEval-Run-Id` 的 JSON。 |
| **B（Python External Wrapper + SDK Hook）** | 可 `import` 的 Python Agent / 引擎 / 图编排框架 | 在 `eval_adapter/` 中编写 `probe(trace)` 导入被测引擎，用 `trace.call_tool(...)` 与 `with trace.span("retrieval" \| "llm_call", turn, payload)` 包裹真实调用，通过 `--entry my_probe:probe` 启动；可与模板 A 组合抓模型流量。 |
| **C（HTTP/SSE/WS 黑盒服务）** | 运行中的独立 Web / Agent 服务 | 用 `--url`、重复 `--message` 与 `--sidecar` 驱动多轮会话，跨轮自动透传服务端返回的 `session_id`，并在结束时合并同 Trial 的旁路/代理 Span（WebSocket 服务可在外部轮次循环中替换为对应 WS 客户端）。 |

---

## 4. 独立运行透明抓包代理（`agenteval proxy`）

代理支持 **OpenAI Chat Completions**（`/chat/completions`）、**OpenAI Responses**（`/responses`）及 **Anthropic Messages**（`/messages`），自动解析流式 SSE、计算 `ttft_ms`、提取 Token / 缓存 / 推理用量与工具调用、识别连续重试与中断，并在落盘前自动脱敏凭据请求头与敏感文本。

```bash
# 启动本地代理并输出 UTP JSONL（也可加 --store-dir .agenteval 直接实时写入账本）
agenteval proxy \
  --upstream https://api.openai.com \
  --host 127.0.0.1 \
  --port 8787 \
  --run-id live-capture \
  --default-trial-id trial-1 \
  --output eval_adapter/calls.jsonl
```

将客户端指向本地代理：

- **OpenAI 客户端**: `OPENAI_BASE_URL=http://127.0.0.1:8787/v1`
- **Anthropic 客户端**: `ANTHROPIC_BASE_URL=http://127.0.0.1:8787`
- **健康检查**: `GET http://127.0.0.1:8787/health`

共享代理时的关联请求头（转发至上游前代理会自动剥离所有 `X-AgentEval-*` 请求头）：

- `X-AgentEval-Run-Id` / `X-AgentEval-Trial-Id` / `X-AgentEval-Turn-Idx`
- `X-AgentEval-Parent-Span-Id` / `X-AgentEval-Retry-Attempt`
- `X-AgentEval-Upstream`（仅在启动代理时显式传入 `--allow-upstream-header` 后生效）

常用可选参数：

- `--provider [auto|openai|anthropic]`：手动指定协议解析器（默认 `auto`）
- `--redact-pattern '<regex>'`：追加自定义敏感信息正则（可重复传入）
- `--no-default-redaction`：关闭内置文本敏感模式（注意：**代理模式下凭据请求头始终会被脱敏**）

---

## 5. 探针验收门禁（`agenteval verify-adapter`）

在大规模跑批前，先用 1 条真实调用验证接入质量：

```bash
# 方式一：执行探针命令并自动验收产出的轨迹（会将 AGENTEVAL_TRACE_OUT 注入探针进程）
agenteval verify-adapter \
  --adapter-cmd 'python eval_adapter/adapter.py --upstream https://api.openai.com -- your-agent' \
  --trace-out eval_adapter/probe.jsonl \
  --sut-repo .

# 方式二：离线验收已有的 JSONL 文件或目录
agenteval verify-adapter --trace eval_adapter/probe.jsonl --sut-repo .
```

常用参数：`--timeout 60`、`--allowed-path eval_adapter/`（可重复传入）、`--json`。

`verify-adapter` 会执行四道门禁（全部通过返回退出码 `0`，失败返回 `1`）：

| 门禁 | 检查内容 | 常见报错码与修复方向 |
| --- | --- | --- |
| `protocol` | JSONL 编码与 UTP v1 Schema 合法性，且本次探针至少产出 1 条有效 span | `PROTOCOL_ERROR` / `TRACE_NOT_PRODUCED` / `EMPTY_TRACE`：检查输出路径是否为 `AGENTEVAL_TRACE_OUT` 及字段类型 |
| `completeness` | `llm_call` 关键字段完整性（`system_prompt`、`messages`、`response_message`、`http_status`、`duration_ms` 等） | `INCOMPLETE_SPAN`：检查模型 Hook 或确认请求确实经过了 `agenteval proxy` |
| `causal_closure` | `parent_span_id` 同 Trial 存在且无环、时间戳单调、`tool_call` 显式闭合且具备布尔型 `is_error` | `UNCLOSED_SPAN` / `MISSING_IS_ERROR` / `CAUSAL_ERROR` / `TEMPORAL_ERROR`：在 `finally` 中闭合工具 Span 并显式写入布尔 `is_error` |
| `non_invasive` | 检查 `--sut-repo` 的 `git status`，确保未改动 `--allowed-path` 之外的业务文件 | `INVASIVE_EDIT`：回退核心业务改动，将适配器迁回 `eval_adapter/` |

---

## 6. 手动导入轨迹（`agenteval ingest`）

探针验收通过后，可将任意 UTP JSONL 文件或目录导入本地账本；也支持直接导入 Virgo 会话目录（`session.jsonl` + `responses/*.body`，`--format auto` 默认自动识别）：

```bash
agenteval ingest eval_adapter/probe.jsonl --store-dir eval_adapter/store

# 导入整个目录（递归扫描 *.jsonl）或覆写 run_id：
agenteval ingest eval_adapter/traces/ --store-dir eval_adapter/store --run-id imported-v1 --json

# 直接导入 Virgo session 目录（单个会话目录或 workspace 会话集合目录）
agenteval ingest ~/.virgo/sessions/<workspace-id> --store-dir .agenteval --format virgo
```

常用选项：`--format [auto|utp|virgo]`（默认 `auto`）、`--max-record-bytes`（单条最大字节数，默认 `16777216`）、`--redact-pattern`（可重复）、`--no-default-redaction`。入库时会自动完成敏感信息脱敏、大字段（> 32 KiB）内容寻址 Blob 剥离、FTS5 全文索引与 Trial 指标汇总。

---

## 7. UTP v1 轨迹协议速查

若自行产出 UTP JSONL 轨迹，每行需为一个 JSON 对象，包含 `schema_version: "utp/1.0"` 与 `record_type`（所有 ID 须匹配 `[A-Za-z0-9._-]+`）：

- **6 种 `record_type`**：
  - `run_meta`：`run_id`（及可选 `sut_name`、`sut_version`、`git_commit`、`redaction_applied`）
  - `trial_start`：`run_id`、`trial_id`、`task_id`（及可选 `input_payload`、`started_at`、`task_digest`）
  - `span`：`run_id`、`trial_id`、`turn_idx`（`>= 0`）、`span_id`、`span_type`、`payload`（及可选 `parent_span_id`、`status`、`started_at`、`ended_at`、`duration_ms`）
  - `trial_end`：`run_id`、`trial_id`、`outcome`（及可选 `partial`、`final_output`、`duration_ms`、`error_summary`）
  - `blob`：外置大文本内容（`sha256`、`content`、`content_type`、`encoding`）
  - `grade`：评分记录（`grade_id`、`run_id`、`trial_id`、`grader_name`、`grader_type`、`passed`、`score`、`dimensions`、`evidence_span_uris`）
- **6 种 `span_type`**：`llm_call`、`tool_call`、`retrieval`、`subagent`、`user_sim`、`guardrail`
- **5 种 `outcome`**：`PASS`、`FAIL`、`TIMEOUT`、`ERROR`、`UNSCORED`
- **统一寻址格式**：`eval://<run_id>/<trial_id>/turn/<turn_idx>/span/<span_id>`
- **诚实观测约定**：未观测到的指标（如 Token、成本、TTFT）保持 `null`，切勿补 `0`；真实测得的 `0` 原样保留。
- **默认脱敏**：自动识别并脱敏 `Authorization` / `x-api-key` / `Cookie` 等凭据请求头、常见密钥格式（`sk-*`、`AKIA*`、`ghp_*`、`Bearer ...` 等）以及敏感字段名（`api_key`、`password`、`secret`、`token` 等）。
