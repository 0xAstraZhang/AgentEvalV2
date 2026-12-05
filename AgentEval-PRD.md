# AgentEval 产品需求文档（PRD）

| 属性 | 内容 |
| :--- | :--- |
| **产品名称** | AgentEval（通用智能体评测与轨迹归因基础设施） |
| **文档版本** | v1.0 |
| **更新日期** | 2026-12-05 |
| **产品形态** | 本地优先 CLI 工具链 + 透明采集网关 + 全息可视化 Web 工作台 |
| **目标用户** | 算法与系统研发工程师、研发与分析智能体（如 Codex、Claude Code 等） |

---

## 1. 产品背景与核心定位

### 1.1 行业痛点

随着智能体应用从单一代码辅助走向智能客服、文献调研、企业自动化工作流等复杂业务场景，现有评测与可观测工具暴露出明显断层：
1. **领域锁死与接入成本高昂**：大量评测工具深度绑定单一场景（如仅支持特定沙箱容器中的命令行 Coding Agent），难以评估多轮对话客服、长链路异步检索等异构业务系统；同时往往要求研发人员手动入侵业务代码进行埋点或改造接口，接入周期长且容易污染原有业务逻辑。
2. **原始日志堆砌与模型上下文浪费**：传统 Tracing / APM 平台仅面向人类展示海量原始调用栈，未将大模型（LLM）视作一等公民分析者。当工程师借助研发智能体排查批量失败用例时，智能体不得不消耗大量上下文窗口编写临时解析脚本去过滤动辄数十 MB 的原始日志，严重挤占了真正用于根因推理的 Token 预算；反之，若为了节省 Token 在落盘时粗暴截断日志，又会导致人类工程师在排障时丢失完整的 System Prompt、网络报错与工具返回原文。
3. **人机协同与归因链路割裂**：自动评分（LLM-as-a-Judge）与人工复核缺乏统一的轨迹锚点。人类工程师在发现具体 Badcase 后，难以将问题现场低成本、高精度地传递给研发智能体做反向归因与回归沉淀。

### 1.2 产品定位与核心价值

**AgentEval** 是一套**面向“研发/分析智能体”与“人类工程师”双用户的底层通用智能体评测与轨迹归因框架**：
- **跨领域通用（Domain-Agnostic）**：聚焦于智能体的**真实执行轨迹（Trajectory）与交互证据**，不绑定任何特定开发框架或业务形态，统一支持智能客服、文献调研（Deep Research）、RAG 知识问答、企业工作流及 Coding Agent。
- **工程智能体驱动接入（Agent-Driven Onboarding）**：不要求被测业务系统具备自我改造能力，也无需人类工程师手写繁琐胶水代码——通过标准化的非侵入式接口规范、专属接入指南与诊断式自检 CLI，直接交由 **Codex、Claude Code 等研发智能体**阅读目标项目代码并自动生成外挂适配层完成对接。
- **双端异构最优体验（Dual-Interface Optimization）**：底层一次全量无损采集，向上同时提供**面向大模型的超低 Token 渐进式 CLI / Harness 接口**与**面向人类的全息可视化工作台（Web UI）**，依托全局统一轨迹坐标打通 **Human-in-the-Loop ↔ LLM-as-a-Judge ↔ 研发智能体反向归因** 的完整工程闭环。

---

## 2. 三方角色模型与端到端工作流

### 2.1 角色边界定义

系统严格区分“被测对象”、“施工/分析智能体”与“人类专家”三类角色，对被测业务系统不做任何自我演进能力假设：

| 角色 | 典型代表 | 核心职责与交互方式 |
| :--- | :--- | :--- |
| **被测业务系统（Target SUT）** | 智能客服服务、文献调研管线、RAG 应用、各类垂直 Agent | 按原有形态运行业务逻辑（Python 模块、HTTP/SSE 接口服务或命令行进程），无需理解评测协议。 |
| **研发与分析智能体（Builder / Analyst Agent）** | Codex、Claude Code 等工程智能体 | **接入期（Builder）**：阅读 AgentEval 接入规范，分析目标代码库，编写非侵入式外挂适配器并执行自检闭环；**分析期（Analyst）**：调用省流 CLI 获取分层统计、异常分诊卡与人类标注锚点，定位根因并提出修复方案。 |
| **人类工程师（Human-in-the-Loop）** | 算法工程师、AI 应用架构师 | 通过可视化 Web UI 审阅全量原始轨迹（System Prompt、网络请求、消息历史、工具调用明细），复核并校准 LLM Judge，原位标注问题现场，主导架构决策与 Badcase 回流。 |

### 2.2 核心端到端工作流

```mermaid
flowchart LR
    subgraph Onboarding["1. 非侵入式自动接入"]
        Builder["研发智能体 (Codex / Claude Code)"] -->|"阅读接入规范 + 巡检源码"| Wrapper["生成外挂适配器 / 配置透明代理"]
        Wrapper -->|"agenteval verify-adapter"| SUT["被测业务系统 (客服/调研/编码)"]
    end

    subgraph Core["2. 无损采集与双视图存储"]
        SUT -->|"采集全量轨迹"| Store["统一轨迹账本 (SQLite + 去重 Blob)"]
        Judge["LLM-as-a-Judge / 规则评分"] <-->|"绑定 Span URI 证据"| Store
    end

    subgraph Loop["3. 双用户诊断与反向归因闭环"]
        Store -->|"L0/L1/L2 渐进式省流 CLI"| Analyst["分析智能体 (根因推理与修复)"]
        Store -->|"全量上下文瀑布流 Web UI"| Human["人类工程师 (审阅/纠偏/原位打标)"]
        Human -->|"写入标注锚点 (Span URI)"| Store
        Analyst -->|"拉取标注归因包 → 修复与回流"| Onboarding
    end
```

---

## 3. 核心设计原则

1. **无损采集，双端异构投影（Lossless Capture, Dual-View Projection）**  
   严禁在采集与落盘阶段截断上下文。底层 100% 保留完整 System Prompt、多轮 Messages、HTTP 网络请求明细与完整工具输入输出；在读取层分别为人类提供富交互全量视图，为大模型编译百级 Token 的高密度分诊摘要。
2. **外挂优先与非侵入红线（External Wrapper First）**  
   优先采用透明反向代理网关、SDK Hook 或独立外挂目录（如 `eval_adapter/`）采集数据，严禁研发智能体在对接过程中篡改被测系统的业务 Prompt、工具实现或核心状态流转。
3. **全局统一可寻址坐标（Canonical Span URI）**  
   为每次评测中的每个轮次与原子事件分配唯一确定性坐标：`eval://<run_id>/<trial_id>/turn/<turn_idx>/span/<span_id>`。LLM Judge 证据引用、人类 UI 原位打标与分析智能体现场拉取共享同一套寻址协议。
4. **运行调度与观测评判解耦（Runner-Evaluator Decoupling）**  
   既支持由内置轻量 Runner 驱动多轮评测（含动态模拟用户对练），也原生支持**纯离线轨迹导入模式（`agenteval ingest`）**——外部生产回放系统或异步调度平台导出的标准轨迹可直接入库，无缝使用全套分析、Judge 与可视化能力。
5. **遥测与统计诚实性准则（Metrics & Statistical Honesty）**  
   严格区分“业务判负（FAIL）”、“预算耗尽超时（TIMEOUT）”与“环境或基础设施故障（ERROR / UNSCORED）”；未观测到的指标字段一律保留为 `null`，严禁静默填充为 `0`；异常中断的半截轨迹标记为 `partial` 并单独输出观测下界，绝不混入正式版本对比均值。

---

## 4. 功能需求详述

### 4.1 通用轨迹协议（Universal Trace Protocol, UTP v1） `[P0]`

定义流式友好、语言无关的 JSONL 轨迹交换规范，逻辑层级为 `Run -> Trial -> Turn -> Span`：

- **内容寻址去重机制（Content-Addressed Blob）**：
  - 多轮交互中高频重复的超长 `system_prompt` 与 `tools_schema` 按 `sha256` 哈希在本地 Blob 仓中仅存储一份原文，Span 内仅记录哈希引用。
  - 大幅降低长链路轨迹存储开销，同时支持 UI 与 CLI 瞬间计算相邻轮次之间的 **System Prompt 动态变更 Diff**。
- **原子 Span 类型与核心观测字段**：
  - `llm_call`：
    - **上下文载荷**：`system_prompt_ref`、`tools_schema_ref`、完整输入 `messages` 数组（含 role / content / tool_calls / tool_call_id）、模型返回 `response_message`（含思维链 `reasoning_content`）、采样超参（`model`、`temperature`、`max_tokens` 等）。
    - **网络与传输层指标**：`endpoint`、`http_status`、首字延迟 `ttft_ms`、总耗时 `duration_ms`、重试次数 `retry_attempt`、`response_received`、服务端或网络原始异常详情 `raw_error`。
    - **Token 与计费明细**：`input_tokens`、`cached_input_tokens`、`cache_write_tokens`、`output_tokens`、`reasoning_tokens`、`provider_cost_usd`。
  - `tool_call`：
    - `tool_name`、`call_id`、父级调用链 `parent_span_id`、未截断的完整 `raw_arguments`、完整 `raw_result`、是否报错布尔值 `is_error`、异常类型 `error_type`、完整报错堆栈 `error_traceback`、起止时间戳及耗时 `duration_ms`。
  - `retrieval`（面向文献调研、RAG 与知识库问答）：
    - 检索 `query`、数据源标识、召回文档片段列表（文档 ID、原文切片或引用定位、相关性得分）、耗时及异常信息。
  - `subagent` / `user_sim` / `guardrail`：
    - 支持多智能体父子嵌套轨迹关联、动态模拟用户发言记录及输入输出安全护栏拦截记录。

### 4.2 面向研发智能体的自动化接入套件（Onboarding Kit） `[P0]`

将接入流程标准化为研发智能体（如 Codex、Claude Code）可独立闭环执行的工程套件：

1. **研发智能体专属接入指南（`AGENT_ONBOARDING_SKILL.md`）**
   - 篇幅精炼在 1,500 Token 以内，内置目标代码库架构识别决策树、外挂隔离约束以及三套标准接入模板：
     - **模板 A（零改码透明代理模式）**：适用于调用标准大模型 HTTP API（OpenAI / Anthropic 等兼容接口）的系统，仅通过环境变量切换网关地址并注入追踪请求头。
     - **模板 B（Python 进程外挂 Wrapper + SDK Hook）**：适用于本地可导入的对话引擎、图编排工作流或检索脚本，在独立目录封装评测入口并挂载事件回调。
     - **模板 C（HTTP / SSE / WebSocket 服务黑盒适配）**：适用于已独立部署运行的微服务后端，负责维护多轮会话状态并汇集旁路遥测日志。
2. **本地透明大模型代理网关（`agenteval proxy`）**
   - 一键启动支持 SSE 流式透传的本地反向代理；通过 `X-AgentEval-Trial-Id` 请求头自动归集同一任务的多次模型调用，在不触碰任何业务代码的前提下无损捕获完整 System Prompt、Messages、HTTP 状态码、TTFT、重试过程及网络报错。
3. **诊断式闭环验收命令（`agenteval verify-adapter`）**
   - 供研发智能体在编写完适配层后自动调用执行。使用最小探针样本运行一遍端到端链路，执行四重检查并返回结构化修复指引：
     - **协议合规检查**：校验 JSONL 语法、字段类型与枚举值合法性；
     - **观测完备度审计**：检测核心字段缺失并给出定位建议（例如提示：`[INCOMPLETE_SPAN] llm_call 缺少 system_prompt 或 network.http_status，请检查模型客户端拦截点`）；
     - **因果与时序闭合**：验证所有 `tool_call` 均具备闭合状态、非负耗时及明确的 `is_error` 标记；
     - **非侵入性保护检查**：比对版本控制工作区状态，若发现目标业务核心目录被意外改动则直接阻断告警。

### 4.3 评测调度与多范式评判引擎（Runner & Judge） `[P0/P1]`

- **双路径轨迹入库 `[P0]`**：
  - `agenteval ingest <path>`：校验并导入外部平台已产出的 UTP v1 轨迹文件或目录，构建本地结构化索引。
  - `agenteval run <manifest>`：内置轻量并发调度器，支持超时熔断、断点续跑、隔离工作区，以及面向客服等对话场景的 **动态 User Simulator 多轮对练器**（按预设用户画像、目标诉求与终止条件自动完成多轮交互）。
- **可插拔评判器体系（Composable Graders） `[P0/P1]`**：
  - **确定性规则评判 `[P0]`**：精确文本/正则匹配、JSON Schema 校验、关键事实召回率与准确率、必经工具调用断言、引用链接有效性校验及自定义断言函数。
  - **证据绑定的 LLM-as-a-Judge `[P1]`**：
    - 支持配置多维度量表（Rubric），覆盖复杂语义质量评估（如智能客服的业务政策遵循度与安抚话术、文献调研的引用忠实度与综合全面性）。
    - **强制证据锚点输出**：Judge 评分结果必须符合受限结构，每一项扣分或异常判定均须携带指向具体轨迹节点的 `evidence_span_uris` 数组与判词理由；Judge 自身的模型 Token 与耗时独立记账，绝不混入被测系统指标。

### 4.4 面向分析智能体的低 Token 渐进式 CLI `[P0]`

把聚合计算、异常聚类与切片逻辑全部内置于底层引擎，使分析智能体用极少 Token 即可完成从全局体检到单步深挖的完整诊断（所有命令均支持高密度紧凑文本与 `--json` 输出）：

| 诊断层级 | CLI 命令接口 | 典型输出规模 | 提供的核心信息与决策支撑 |
| :--- | :--- | :--- | :--- |
| **L0 全局概览与对比** | `agenteval summary <run>` / `agenteval diff <base> <cand>` | 150–400 Token | 通过率及 Wilson 95% 置信区间、耗时与 Token 的 P50/P95 分位数、经任务内容摘要校验的修复/退化任务清单、Bootstrap 95% 置信区间及全局高频错误模式 |
| **L1 轨迹分诊卡** | `agenteval triage <run> [--failures] [--limit N]` | 200–350 Token / 条 | 单条轨迹的紧凑动作拓扑序列、连续报错死循环检测（`spin_loops`）、最慢模型/工具调用瓶颈、上下文 Token 激增跳变轮次、Judge 扣分摘要及关联 `Span URI` |
| **L2 定点原文显微镜** | `agenteval inspect <uri_or_trial> [--turns M:N] [--select ...]` | 按需精确裁剪 | 通过 `--select system_prompt,messages,tool_io,network` 仅拉取目标步骤的指定原始字段（针对超大工具返回自动分页并支持按偏移量读取） |
| **L3 全文检索与归因包** | `agenteval search <run> -q <kw>` / `agenteval attribution-pack <id>` | 受控有界返回 | 基于全文索引毫秒级定位包含特定报错或关键词的 `Span URI`；或按标注 ID/标签一键导出组装好的人类问题归因上下文包 |

### 4.5 面向人类的全息可视化工作台与双向归因协同 `[P1]`

通过 `agenteval ui [--port 8765]` 一键启动本地零配置 Web 界面，消除工程师翻阅原始日志的心智负担：

1. **评测批次看板与对比工作台**：
   - 支持按结果状态（PASS / FAIL / TIMEOUT / ERROR）、Judge 细分维度得分、工具错误签名、耗时与缓存命中率、以及人工标注状态进行多维筛选；
   - 提供 **双版本并排对照视图（Side-by-Side Diff）**：将同一任务在基线版本与候选版本下的执行轨迹左右对齐，直观展示行为分叉轮次与指标增减。
2. **全息轨迹阅读器（Trajectory Waterfall & Inspector）**：
   - **左栏时间轴瀑布流**：按时序清晰呈现多轮 Turn 与嵌套子 Span；通过分段色条直观展示每次模型请求的排队/首字延迟（TTFT）/生成耗时以及每次工具调用耗时；高亮标记网络重试、工具异常（`is_error`）与 Judge 证据位置。
   - **右栏四维结构化详情面板**：
     - **System Prompt 视图**：支持 Markdown 清晰排版与“跨轮次动态变更 Diff”高亮；
     - **Messages 视图**：按角色分层展示完整对话流，支持折叠超长历史消息并独立展开模型推理过程（Thinking）与工具调用请求；
     - **Tool Use 视图**：结构化格式化工具调用入参、返回结果、耗时、成败状态及完整异常堆栈（支持一键复制）；
     - **Network & Usage 视图**：展示请求 Endpoint、实际响应模型、HTTP 状态码、重试明细、Token 缓存命中结构与单步成本。
3. **Human ↔ LLM Judge ↔ 研发智能体双向协同机制**：
   - **Judge 联动复核与校准**：点击 Judge 评价条目，时间轴自动定位并高亮其引用的 `evidence_span_uris`；当工程师发现 Judge 评判偏差时，可直接在界面修正得分并填写依据，沉淀为 Judge 校准基准集。
   - **原位问题打标（Inline Annotation）**：工程师可在任意 Span 或消息片段上框选添加分类标签（如 `prompt_conflict`、`tool_schema_ambiguous`、`hallucination`、`retrieval_miss`、`infra_error`）及文字批注，持久化至本地标注账本。
   - **一键反向归因派单（Reverse Attribution）**：打标后可在 UI 一键复制归因命令（如 `agenteval attribution-pack --annotation <id>` 或 `--tag <tag>`）交给 Codex / Claude Code。系统自动打包“人类批注 + 目标步骤完整原文 + 当轮完整 System Prompt + 相关工具 Schema + 前序因果路径摘要”，让研发智能体直接定位根因并生成修复方案。
   - **Badcase 回归回流 `[P2]`**：支持勾选高价值失败轨迹及其前置对话状态快照，一键导出为标准化回归测试用例集。

---

## 5. 技术架构约束与非功能性指标

1. **本地优先单机存储架构**：采用 **SQLite（开启 WAL 并发读写模式 + FTS5 全文检索引擎）+ 内容寻址压缩 Blob 存储**，无需额外部署数据库服务；在单批次 50,000+ Span 规模下，L0/L1 统计与分诊查询延迟控制在 100ms 以内。
2. **轻量单包分发体验**：核心服务基于 Python 3.11+ 构建，Web UI 前端编译为静态资源内嵌至 Python 安装包中；用户执行单条 `uv tool install agenteval` 或 `pip install agenteval` 即可同时使用 CLI、透明代理与可视化界面，无运行时 Node.js 或容器引擎强依赖。
3. **大载荷有界流式防护**：针对百万字符级网页抓取、长文档检索等超大单步载荷，入库与读取全程采用流式有界缓冲（单记录上限与损坏行容错恢复），杜绝单条异常日志撑爆服务端内存、浏览器页面或大模型上下文。
4. **数据隐私与敏感信息脱敏**：默认全量数据离线存储于本地环境；采集与入库管道内置可配置脱敏过滤器，自动掩码 `Authorization` 请求头、API 密钥及自定义隐私正则匹配项。

---

## 6. 里程碑规划与验收标准（DoD）

### M1：核心底座与自动化无侵入接入闭环

- **交付范围**：项目基础工程骨架、UTP v1 轨迹协议与校验器、SQLite + Blob 存储引擎、`agenteval proxy` 透明代理网关、`agenteval verify-adapter` 自检 CLI 及 `AGENT_ONBOARDING_SKILL.md` 接入指南。
- **验收标准**：分别选取 1 个多轮智能客服系统与 1 个文献调研系统，交由 Codex / Claude Code 阅读接入指南独立完成适配——**全程人类零手写适配代码、被测业务核心逻辑零修改**，成功采集包含完整 System Prompt、网络指标与工具明细的标准轨迹并通过 `verify-adapter` 全项检查。

### M2：省流分析 CLI、多轮对练与证据绑定评判

- **交付范围**：统计对比引擎（含置信区间与半截遥测防污染机制）、L0–L3 渐进式省流 CLI、动态 User Simulator 多轮运行器，以及强制绑定 `evidence_span_uris` 的 Rubric LLM Judge。
- **验收标准**：使用分析智能体对包含 30 条不同故障类型的评测批次做全量根因归类，**模型平均消耗 Token 较直接读取原始轨迹降低 85% 以上**，且所有中断或缺失观测项均严格隔离，零统计失真。

### M3：全息可视化工作台与人机反向归因闭环

- **交付范围**：`agenteval ui` 本地 Web 工作台（批次多维筛选、双版本并排轨迹 Diff、耗时瀑布流与四维详情检视器）、原位问题标注账本、`attribution-pack` 反向归因包生成及 Badcase 一键回流导出。
- **验收标准**：人类工程师在 **30 秒内** 即可在界面中查清任意异常步骤的完整 System Prompt（含轮次 Diff）、网络状态与工具报错堆栈并完成原位打标；研发智能体读取对应标注锚点后，无需额外编写日志解析脚本即可一步定位具体的提示词冲突、工具描述缺陷或检索噪声根因。
