# AgentEval

复制以下提示词发给你的 Coding Agent，让它自动为你的目标 Agent 仓库完成安装、非侵入式接入、探针验收与评测配置（详细文档位于 [docs/onboarding.md](docs/onboarding.md) 与 [docs/usage.md](docs/usage.md)）：

```text
请帮我把当前工作区的 Agent 项目接入 AgentEval，完成非侵入式评测配置并跑通首次验证。

要求与执行步骤：
1. 准备工具与文档：
   - 检查环境中是否已安装 `agenteval`；如未安装，请从 AgentEval 仓库（<填入本地路径或仓库地址，如已安装可省略>）执行 `uv pip install -e <AgentEval路径>` 或 `pip install -e <AgentEval路径>` 安装（要求 Python >= 3.11）。
   - 先阅读 AgentEval 仓库内的 `docs/onboarding.md`、`docs/usage.md`，并运行 `agenteval onboarding show-skill`，严格遵循 UTP v1 协议与配置规范。

2. 严守非侵入边界：
   - 先只读分析当前被测项目（SUT）的入口、LLM 客户端配置、工具调用或服务接口。
   - 严禁修改业务 Prompt、工具实现或任何核心业务代码。
   - 将所有适配器、评测清单（Manifest）、Rubric、探针轨迹与本地账本全部放在 `eval_adapter/` 目录下。

3. 选择最合适的接入方式并生成适配器：
   - 根据当前项目形态从模板 A（Zero-code OpenAI/Anthropic Proxy）、模板 B（Python 外部包装器 + SDK Hook）、模板 C（HTTP/SSE/WS 黑盒服务）中选择最匹配方案。
   - 运行 `agenteval onboarding init --template <A|B|C> --out eval_adapter` 生成脚手架，并在 `eval_adapter/` 内完成适配配置（确保捕获完整 `llm_call` / `tool_call` / `retrieval` 信息，未观测指标保持 null，凭据自动脱敏）。

4. 跑通 1 条真实探针并通过四道验收门禁：
   - 执行 `agenteval verify-adapter --adapter-cmd '<真实探针命令>' --trace-out eval_adapter/probe.jsonl --sut-repo .`。
   - 若 `protocol`、`completeness`、`causal_closure`、`non_invasive` 任一门禁未通过，根据报错修复后重跑，直到返回 PASS（退出码 0）。

5. 配置可复用的评测 Manifest 并执行冒烟评测：
   - 在 `eval_adapter/manifest.yaml` 中配置目标、首批代表性测试任务与合理的确定性评分器（如需主观质量评估，同时准备 `eval_adapter/rubric.yaml`）。
   - 执行 `agenteval run eval_adapter/manifest.yaml --store-dir eval_adapter/store` 跑通冒烟评测，并用 `agenteval summary <run_id> --store-dir eval_adapter/store` 验证指标落盘。

6. 完成后向我简洁汇报：
   - 选择的接入模板与原因、新增的文件清单；
   - `verify-adapter` 与冒烟评测 `summary` 的实际输出；
   - 后续日常运行的命令（批量评测、L0–L3 归因排查、导出 Badcase 以及启动本地工作台 `agenteval ui --store-dir eval_adapter/store --open`）。
```
