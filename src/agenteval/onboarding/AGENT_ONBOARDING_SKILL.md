# Connect one real trial

Read the SUT entrypoint and client configuration. NEVER edit business prompts, tool implementations, or core app directories. Place ALL adapter files in `eval_adapter/` or an external directory. Keep captures and the local store there too.

## Choose the observation point

- **A — Zero-code Proxy.** Standard OpenAI or Anthropic HTTP client? Launch a private proxy with the target command below. It sets `OPENAI_BASE_URL` to the proxy plus `/v1` and `ANTHROPIC_BASE_URL` to the proxy origin. On a shared proxy, pass `X-AgentEval-Trial-Id` and `X-AgentEval-Run-Id` through the client's existing extra-header setting. The wrapper expands a literal `{headers}` argument into header JSON. For clients without such a setting, the private proxy supplies the trial ID.
- **B — Python External Wrapper + SDK Hook.** Importable engine or graph with callbacks? Add a `probe(trace)` function alongside the copied adapter. Import the engine there. Wrap tool calls with `trace.call_tool`; use `with trace.span("retrieval", turn, payload)` or `trace.span("llm_call", turn, payload)` around the real SDK call. Fill the payload from its return or exception. Launch with `--entry my_probe:probe`. Combine B with A for model traffic and pass the same run and trial IDs.
- **C — HTTP/SSE/WS Black-Box Service.** Running service? Use the external client with `--url`, repeated `--message` and `--sidecar`. Carry the session ID across turns, including server-issued replacements. Map the request envelope to the service contract in the adapter. For WebSocket services, substitute the service's WS client in the external turn loop. Propagate correlation IDs using existing service configuration. Merge completed, redacted sidecar or proxy spans for that trial.

## Emit UTP v1 JSONL

Write one JSON object per line with `schema_version="utp/1.0"` and a `record_type`. All four records carry `run_id`; the last three also carry `trial_id`. IDs used in addresses match `[A-Za-z0-9._-]+`.

| record_type | Fields |
| --- | --- |
| run_meta | Identify the run. Set redaction_applied when redacting. |
| trial_start | task_id (string); optionally input_payload and started_at. |
| span | span_id, turn_idx (integer ≥ 0), span_type, payload (object). Include status and duration_ms. Link nested calls by parent_span_id in the same trial. |
| trial_end | outcome (PASS, FAIL, TIMEOUT, ERROR or UNSCORED). Mark interrupted trials partial=true. |

Address every span as `eval://<run_id>/<trial_id>/turn/<turn_idx>/span/<span_id>`. Use ISO-8601 timestamps and elapsed milliseconds.

- `llm_call` payload carries system_prompt, full messages, response_message, http_status and response_received. Blob alternatives are system_prompt_ref, messages_blob_ref and response_blob_ref. Include tools_schema, model, sampling_params, provider usage and streamed ttft_ms when observed. If no response arrives, record response_received=false, raw_error and status error or timeout.
- `tool_call` requires tool_name. Capture raw_arguments, raw_result, and an **explicit boolean is_error**. Close the span even on exceptions. Record the error type and traceback.
- `retrieval` requires query. Include source_id and documents with their observed doc_id, text, citation and score.
- Keep unobserved metrics **null**, including tokens, cost and TTFT. Preserve measured zeros. Redact credentials before writing any payload or header.

## Run the probe and check the trace

From the SUT root, scaffold once and substitute its real executable and upstream URL.

```sh
agenteval onboarding init --template A --out eval_adapter
agenteval verify-adapter --adapter-cmd 'python eval_adapter/adapter.py --upstream https://api.openai.com -- your-agent' --trace-out eval_adapter/probe.jsonl --sut-repo .
agenteval ingest eval_adapter/probe.jsonl --store-dir eval_adapter/store
```

For a shared capture, start the proxy in another terminal. Run the wrapper with matching IDs, `--proxy http://127.0.0.1:8787 --capture eval_adapter/calls.jsonl` and the target command. Inspect an existing trace directly with the second command.

```sh
agenteval proxy --upstream https://api.openai.com --run-id probe --default-trial-id t1 --output eval_adapter/calls.jsonl
agenteval verify-adapter --trace eval_adapter/probe.jsonl --sut-repo .
```

Fix the reported line or span URI, rerun the probe and ingest after it passes.

- **PROTOCOL_ERROR** — correct JSONL encoding, schema or field types.
- **INCOMPLETE_SPAN** — inspect the model hook or proxy route for the named missing fields.
- **UNCLOSED_SPAN / MISSING_IS_ERROR** — close the tool in finally, record timing and set its boolean result.
- **CAUSAL_ERROR / TEMPORAL_ERROR** — fix parent IDs, cycles or reversed timestamps.
- **INVASIVE_EDIT** — revert business core edits and move the adapter into the allowed directory.
