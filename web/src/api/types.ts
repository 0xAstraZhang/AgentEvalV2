// /ui/api.py returns ledger projections, not the UTP wire record envelopes.
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json }
export type JsonObject = { [key: string]: Json }
type N = number | null
type S = string | null
type B = boolean | null
export const outcomes = ['PASS', 'FAIL', 'TIMEOUT', 'ERROR', 'UNSCORED'] as const
export type Outcome = typeof outcomes[number]
export type SpanKind = 'llm_call' | 'tool_call' | 'retrieval' | 'subagent' | 'user_sim' | 'guardrail'
export type Interval = [N, N]
interface Coverage { observed: number; total: number }
interface Distribution extends Coverage { p50: N; p95: N }
export interface RunSummary {
  run_id: string
  outcomes: Record<Outcome, number>
  scored_trials: number
  infra_excluded: number
  pass_rate: N
  wilson_ci_95: Interval
  duration_ms: Distribution
  total_tokens: Distribution & { incomplete_token_trials: number }
  cost_usd: Distribution & { sum: N }
  cache_hit_rate: Coverage & { mean: N }
  top_errors: { error_signature: string; cnt: number; trials: number }[]
  partial_trials: {
    count: number;
    observed_spans_lower_bound: number;
    observed_tokens_lower_bound: N
    observed_duration_ms_lower_bound: N;
    tokens_observed: number;
    duration_observed: number;
    trial_ids: string[]
  }
  judge_accounting: {
    grades_count: number;
    judge_input_tokens: N;
    judge_output_tokens: N;
    judge_cost_usd: N
    judge_duration_ms: N;
    input_observed: number;
    output_observed: number;
    cost_observed: number
  }
}
export interface Run {
  run_id: string;
  created_at: S;
  sut_name: S;
  sut_version: S;
  git_commit: S
  redaction_applied: boolean;
  metadata: JsonObject
}
export interface RunItem extends Run {
  summary: RunSummary;
  annotation_count: number;
  calibration_count: number
}
export interface Facets {
  outcomes: Outcome[];
  error_signatures: string[];
  rubric_dimensions: string[];
  annotation_tags: string[];
  models: string[]
}
export interface SummaryResponse { run: Run; summary: RunSummary; facets: Facets }
interface TrialRollup {
  trial_id: string;
  task_id: S;
  task_digest: S;
  outcome: Outcome;
  partial: boolean
  duration_ms: N;
  total_tokens: N;
  cache_hit_rate: N;
  span_count: number;
  turn_count: number
  llm_call_count: number;
  tool_call_count: number;
  tool_error_count: number;
  llm_error_count: number
  total_input_tokens: N;
  total_cached_input_tokens: N;
  total_output_tokens: N;
  total_reasoning_tokens: N
  total_cost_usd: N;
  has_missing_tokens: boolean
}
export interface Trial extends TrialRollup {
  run_id: string;
  started_at: S;
  ended_at: S;
  has_trial_end: boolean;
  end_partial: boolean
  input_payload: Json;
  final_output: Json;
  error_summary: S;
  metadata: JsonObject
  max_turn_input_tokens: N;
  has_missing_duration: boolean
}
interface Scores { score: N; max_score: N; passed: B }
export interface TrialItem extends TrialRollup {
  error_signatures: string[];
  annotation_count: number;
  annotation_tags: string[]
  judge_dimensions: Record<string, Scores>;
  judge_score: N
}
export const sortKeys = ['trial_id', 'outcome', 'duration_ms', 'total_tokens', 'tool_error_count', 'cache_hit_rate', 'judge_score'] as const
export interface TrialFilters {
  outcome?: string;
  partial?: boolean;
  rubric_dim?: string;
  min_score?: number;
  max_score?: number
  tool_error_sig?: string;
  min_duration_ms?: number;
  max_duration_ms?: number
  min_cache_hit_rate?: number;
  max_cache_hit_rate?: number;
  annotated?: boolean;
  tag?: string;
  q?: string
  sort_by?: typeof sortKeys[number];
  sort_dir?: 'asc' | 'desc';
  offset?: number;
  limit?: number
}
export interface TrialsResponse {
  run_id: string;
  total: number;
  offset: number;
  limit: number;
  items: TrialItem[]
}

export interface SpinLoop {
  kind: string;
  tool_name: S;
  error_signature: S;
  count: number;
  start_uri: string;
  end_uri: string
}
interface SlowSpan { uri: string; turn_idx: number; duration_ms: number }
export interface Triage {
  spin_loops: SpinLoop[]
  context_jumps: {
    turn_idx: number;
    prev_tokens: number;
    curr_tokens: number;
    delta_tokens: number;
    ratio: N;
    span_uri: string
  }[]
  slowest_llm: (SlowSpan & { ttft_ms: N; model: S }) | null
  slowest_tool: (SlowSpan & { tool_name: S; is_error: B }) | null
}
interface SpanBase {
  uri: string;
  span_id: string;
  parent_span_id: S;
  span_type: SpanKind;
  turn_idx: number;
  seq_idx: number
  started_at: S;
  ended_at: S;
  status: 'ok' | 'error' | 'timeout' | 'cancelled' | 'incomplete'
  duration_ms: N;
  ttft_ms: N;
  generation_ms: N;
  is_error: B;
  error_type: S;
  error_signature: S
}
interface Usage {
  model: S;
  response_model: S;
  http_status: N;
  retry_attempt: N;
  input_tokens: N;
  cached_input_tokens: N
  cache_write_tokens: N;
  output_tokens: N;
  reasoning_tokens: N;
  provider_cost_usd: N
}
interface JudgeReference extends Scores { grade_id: string; grader_name: string; dimension: S }
export interface SpanPreview {
  input: S
  output: S
  reasoning: S
  text: S
  error: S
  tool_calls: string[]
  tool_calls_preview?: S
  input_messages: string[]
  has_more_text: boolean
}
export interface Span extends SpanBase, Usage {
  tool_name: S;
  system_prompt_ref: S;
  tools_schema_ref: S;
  rel_start_ms: number;
  prompt_changed: boolean
  judge_evidence_refs: JudgeReference[];
  annotation_ids: string[];
  annotation_tags: string[]
  preview?: SpanPreview
}
export interface Turn { turn_idx: number; spans: Span[] }
export interface InitialSystemPrompt {
  ref: S
  span_uri: S
  preview: S
  has_more: boolean
}
export interface ToolDefinition {
  name: string
  description: S
  parameters: Json
  raw: Json
  raw_text: S
  truncated: boolean
  inherited_from_uri: S
}
export interface Waterfall {
  trial: Trial & { triage: Triage };
  timeline: { origin_iso: S; total_duration_ms: number }
  initial_system_prompt?: InitialSystemPrompt
  turns: Turn[];
  grades: Grade[];
  annotations: Annotation[]
}
export interface TextPage {
  text: S;
  total_chars: number;
  offset: number;
  limit: number;
  truncated: boolean;
  next_offset: N
}
export interface BlobPage extends TextPage { ref: S }
export interface FieldPage extends BlobPage { parsed: Json }
export type PromptDiff = ({ changed: boolean; previous_uri: string } & TextPage) |
{ changed: null; previous_uri: string; reason: string }
interface MessageFields { role: Json; content: Json; tool_calls: Json }
export interface Message extends MessageFields { thinking: Json; tool_call_id: Json }
export interface ResponseMessage extends MessageFields {
  reasoning_content: Json;
  raw_blob_ref: S
}
export interface SpanDetail {
  meta: SpanBase & { run_id: string; trial_id: string; parent_span_uri?: S }
  system_prompt: BlobPage & { inherited_from_uri: S; diff: PromptDiff | null }
  tools_schema: FieldPage & { inherited_from_uri?: S }
  messages: { items: Message[]; total_count: number; truncated: boolean; raw_blob_ref: S }
  response_message: ResponseMessage
  tool_io: {
    tool_name: S;
    call_id: S;
    is_error: B;
    error_type: S;
    error_traceback: S
    tool_definition?: ToolDefinition | null
    raw_arguments: FieldPage;
    raw_result: FieldPage
  }
  network_usage: Usage & {
    endpoint: S;
    response_received: B;
    ttft_ms: N;
    generation_ms: N;
    generation_tps?: N;
    total_tps?: N;
    duration_ms: N;
    cache_hit_rate: N
    sampling_params: JsonObject | string | null;
    request_headers: Record<string, string> | string | null;
    raw_error: JsonObject | string | null
  }
  metadata?: JsonObject;
  extra: JsonObject;
  annotations: Annotation[];
  judge_references: JudgeReference[]
}
export interface CalibrationInput {
  dimension_name?: S;
  original_score?: N;
  original_passed?: B;
  calibrated_score?: N
  calibrated_passed?: B;
  rationale?: S;
  reviewer?: S;
  evidence_span_uris?: string[]
}
export interface Calibration extends Required<CalibrationInput> {
  calibration_id: string;
  grade_id: string;
  run_id: string;
  trial_id: string;
  created_at: S
}
export interface Dimension extends Scores {
  name: string;
  rationale: S;
  evidence_span_uris: string[]
}
export interface Grade {
  grade_id: string;
  run_id: string;
  trial_id: string;
  grader_name: string;
  grader_type: 'deterministic' | 'llm_judge'
  created_at: S;
  score: N;
  passed: B;
  evidence_span_uris: string[];
  dimensions: Dimension[]
  judge_accounting: { model: S; input_tokens: N; output_tokens: N; duration_ms: N; cost_usd: N }
  calibrations: Calibration[]
}
export interface EditAnnotation {
  note?: S;
  tags?: string[];
  status?: string;
  author?: S;
  field_path?: S;
  snippet?: S
}
export interface NewAnnotation extends EditAnnotation {
  run_id: string;
  trial_id: string;
  span_uri?: S;
  turn_idx?: N
}
interface StoredAnnotation extends Required<NewAnnotation> {
  annotation_id: string;
  created_at: S;
  updated_at: S
}
export interface Annotation extends StoredAnnotation { cli_command: string }
interface Deduction extends Scores {
  grader_name: string;
  dimension: string;
  rationale: S;
  evidence_span_uris: string[]
}
export type PackQuery = { annotation_id: string; tag?: never } | { annotation_id?: never; tag: string }
export interface AttributionPack {
  cli_command: string;
  text: string;
  max_chars: number
  items: {
    annotation: StoredAnnotation;
    target_span: JsonObject | null;
    turn_system_prompt: S;
    prompt_span_uri: S
    prompt_diff: PromptDiff | null;
    relevant_tools_schema: Json
    causal_context: { action_topology: string; spin_loops: SpinLoop[]; judge_deductions: Deduction[] }
    inspect_hint: string
  }[]
}
export type ExportFormat = 'yaml' | 'json' | 'jsonl'
export interface BadcaseInput {
  run_id: string;
  trial_ids?: string[] | null;
  outcomes?: Outcome[];
  tag?: S
  max_turn_by_trial?: Record<string, number> | null;
  format?: ExportFormat
}
export interface BadcaseExport {
  count: number;
  format: ExportFormat;
  filename: string;
  content: string
  cases: {
    case_id: string;
    source_run_id: string;
    source_trial_id: string;
    task_id: S;
    task_digest: S
    original_outcome: Outcome;
    partial: boolean;
    input_payload: Json;
    snapshot_turn_idx: N;
    snapshot_span_uri: S
    pre_step_snapshot: { system_prompt: S; messages: Json }
    failure_context: {
      error_signatures: string[];
      spin_loops: SpinLoop[];
      annotations: StoredAnnotation[];
      judge_deductions: Deduction[]
    }
    suggested_checks: ({ type: 'no_tool_errors' } | { type: 'rubric_dimension'; grader_name: string; dimension: string } | { type: 'outcome'; expected: 'PASS' })[]
  }[]
}
type Delta = Coverage & { mean: N; ci_95: Interval }
export interface RunDiff {
  base_run_id: string;
  cand_run_id: string;
  paired_tasks: number
  unmatched_or_ambiguous_tasks: { task_id: S; base_trial_ids: string[]; cand_trial_ids: string[] }[]
  digest_mismatches: { task_id: string; base_digest: S; cand_digest: S }[]
  partial_excluded: string[];
  infra_excluded: string[];
  fixed: string[];
  regressed: string[]
  still_failing: string[];
  still_passing: string[];
  base_pass_rate: N;
  cand_pass_rate: N
  pass_rate_delta: N;
  pass_rate_delta_ci_95: Interval;
  duration_ms_delta: Delta;
  total_tokens_delta: Delta
  error_deltas: { error_signature: string; base_count: number; cand_count: number; delta: number }[]
}
export type Category = 'fixed' | 'regressed' | 'still_failing' | 'still_passing' | 'digest_mismatch' | 'infra_excluded' | 'partial_excluded' | 'unmatched'
export interface TaskRow {
  task_id: S;
  category: Category;
  base_trial_id: S;
  cand_trial_id: S;
  base_outcome: Outcome | null;
  cand_outcome: Outcome | null
  base_partial: B;
  cand_partial: B;
  base_duration_ms: N;
  cand_duration_ms: N;
  base_tokens: N;
  cand_tokens: N
}
export interface TaskDiff {
  base_trial: Trial | null;
  cand_trial: Trial | null;
  digest_match: boolean;
  first_divergence_turn: N
  metric_deltas: Pick<TrialRollup, 'duration_ms' | 'total_tokens' | 'cache_hit_rate'> & { tool_error_count: N }
  aligned_turns: {
    turn_idx: number;
    diverged: boolean;
    divergence_reasons: string[];
    base_spans: Span[];
    cand_spans: Span[]
  }[]
}
export type IngestFormat = 'auto' | 'utp' | 'virgo'
export interface IngestPathInput {
  path: string
  format?: IngestFormat
  run_id?: S
  redact_patterns?: string[]
  use_default_redaction?: boolean
}
export interface IngestUploadFile {
  file: File
  relativePath: string
}
export interface IngestUploadInput {
  files: IngestUploadFile[]
  format?: IngestFormat
  run_id?: S
  redact_patterns?: string[]
  use_default_redaction?: boolean
}
export interface IngestDiagnosticSample {
  source_path: string
  line_number: number
  severity: string
  code: string
  message: string
  run_id: S
  trial_id: S
}
export interface IngestResponse {
  files: number
  records: number
  spans: number
  diagnostics: number
  trials: number
  partial_trials: number
  detected_format: 'utp' | 'virgo'
  run_ids: string[]
  imported_trials: { run_id: string; trial_id: string }[]
  diagnostic_samples: IngestDiagnosticSample[]
  skipped_files: number
}
