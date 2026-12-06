import { useState, type ReactNode } from 'react'
import { ExternalLink, GitBranch, Info, Plus, Terminal, X } from 'lucide-react'
import { api } from '../api/client'
import type { BlobPage, Json, JsonObject, Span, SpanDetail, TextPage, ToolDefinition } from '../api/types'
import {
  CopyButton,
  Facts,
  fmtDuration,
  isVirgoSession,
  ms,
  Notice,
  num,
  printable,
  spanName,
  useLoad,
  type OpenReader,
} from './shared'
import {
  extractRawCommand,
  FieldBlock,
  formatFullTimestamp,
  formatTimestamp,
  MarkdownBlock,
  PagedText,
  Traceback,
  type Annotate,
} from './InspectorShared'
import { useI18n } from '../i18n'

function asObject(val: unknown): JsonObject | null {
  return val && typeof val === 'object' && !Array.isArray(val) ? (val as JsonObject) : null
}

function MarkdownField({ label, text, copyLabel }: {
  label: ReactNode
  text: string
  copyLabel?: string
}) {
  const { m } = useI18n()
  const [mode, setMode] = useState<'rendered' | 'raw'>('rendered')
  return (
    <div className="field-section">
      <div className="field-section-head">
        {label}
        <div className="field-head-actions">
          <div
            className="segmented mini-segmented"
            role="group"
            aria-label={m.inspector.contentViewAria}
          >
            {(['rendered', 'raw'] as const).map(view => (
              <button
                type="button"
                key={view}
                aria-pressed={mode === view}
                onClick={() => setMode(view)}
              >
                {m.inspector.contentViews[view]}
              </button>
            ))}
          </div>
          <CopyButton value={text} label={copyLabel} />
        </div>
      </div>
      {mode === 'rendered' ? (
        <div className="rendered-box">
          <MarkdownBlock text={text} />
        </div>
      ) : (
        <pre className="code-block">{text}</pre>
      )}
    </div>
  )
}

function isTextPage(value: Json): value is TextPage & JsonObject {
  const page = asObject(value)
  return typeof page?.text === 'string' && typeof page.total_chars === 'number'
}

function SubagentTextField({ d, field, title }: {
  d: SpanDetail
  field: 'task_summary' | 'result_summary' | 'raw_error'
  title: string
}) {
  const { m } = useI18n()
  const value = d.extra[field]

  function render(text: string | null, complete: boolean) {
    if (!text) return null
    const copyLabel = complete ? m.common.copy : m.common.copyLoaded
    if (field !== 'raw_error') {
      return <MarkdownField label={<h4>{title}</h4>} text={text} copyLabel={copyLabel} />
    }
    return (
      <div className="traceback-box">
        <div className="field-section-head">
          <h4>{title}</h4>
          <CopyButton value={text} label={copyLabel} />
        </div>
        <pre>{text}</pre>
      </div>
    )
  }

  if (typeof value === 'string') return render(value, true)
  if (!isTextPage(value)) return null
  const read = async (offset: number) => {
    const next = (await api.detail(d.meta.uri, offset)).extra[field]
    if (isTextPage(next)) return next
    // Later projections can fit the full field in their shared character budget.
    if (typeof next === 'string') {
      return {
        ...value,
        offset,
        text: Array.from(next).slice(offset).join(''),
        truncated: false,
        next_offset: null,
      }
    }
    throw new Error(m.inspector.fieldUnavailable)
  }
  return <PagedText initial={value} read={read}>{render}</PagedText>
}

function ToolDefinitionSection({
  d,
  toolName,
  sourceFormat,
  loadSchema,
  onJumpSpan,
}: {
  d: SpanDetail
  toolName: string
  sourceFormat: string | null
  loadSchema: (offset: number) => Promise<BlobPage>
  onJumpSpan: (uri: string) => void
}) {
  const { m } = useI18n()
  const def: ToolDefinition | null | undefined = d.tool_io.tool_definition
  const hasSchema = d.tools_schema.text !== null

  return (
    <div className="field-section tool-def-section">
      <div className="field-section-head">
        <h4>{m.inspector.toolPromptTitle}</h4>
        {def?.inherited_from_uri && (
          <button
            type="button"
            className="compact quiet"
            onClick={() => onJumpSpan(def.inherited_from_uri!)}
          >
            <ExternalLink size={12} />
            {m.inspector.jumpToParentLlm}
          </button>
        )}
      </div>

      {def ? (
        <div className="tool-def-card">
          {def.description && (
            <MarkdownField
              label={<span className="tool-def-sublabel">{m.inspector.toolDescription}</span>}
              text={def.description}
            />
          )}

          {def.parameters !== null && def.parameters !== undefined && (
            <details className="inspector-collapsible" open={!def.description}>
              <summary>{m.inspector.toolParameters}</summary>
              <div className="inspector-collapsible-body">
                <div className="field-section-head">
                  <span />
                  <CopyButton value={printable(def.parameters)} />
                </div>
                <pre className="code-block">{printable(def.parameters)}</pre>
              </div>
            </details>
          )}

          {!def.description && (def.parameters === null || def.parameters === undefined) && (
            <pre className="code-block">{def.raw !== null ? printable(def.raw) : def.raw_text ?? '-'}</pre>
          )}

          {hasSchema && (
            <details className="inspector-collapsible">
              <summary>{m.inspector.viewFullToolsSchema}</summary>
              <div className="inspector-collapsible-body">
                <FieldBlock
                  title={m.inspector.toolSchema}
                  initial={d.tools_schema}
                  read={loadSchema}
                />
              </div>
            </details>
          )}
        </div>
      ) : !hasSchema ? (
        <div className="callout info-callout">
          <Info size={15} />
          <span>
            {isVirgoSession(sourceFormat)
              ? m.inspector.virgoToolSchemaMissingNote
              : m.inspector.toolSchemaUnobserved}
          </span>
        </div>
      ) : (
        <div className="tool-def-card">
          <p className="muted">{m.inspector.toolDefNotMatched(toolName)}</p>
          <details className="inspector-collapsible">
            <summary>{m.inspector.viewFullToolsSchema}</summary>
            <div className="inspector-collapsible-body">
              <FieldBlock
                title={m.inspector.toolSchema}
                initial={d.tools_schema}
                read={loadSchema}
              />
            </div>
          </details>
        </div>
      )}
    </div>
  )
}

export default function ToolInspector({
  span,
  userTurnNumber,
  stepIndex,
  sourceFormat,
  annotate,
  onJumpSpan,
  onOpenTrajectory,
  onClose,
}: {
  span: Span
  userTurnNumber: number
  stepIndex: number
  sourceFormat: string | null
  annotate: Annotate
  onJumpSpan: (uri: string) => void
  onOpenTrajectory?: OpenReader
  onClose?: () => void
}) {
  const { m } = useI18n()
  const detailLoad = useLoad(span.uri, signal => api.detail(span.uri, 0, 16000, signal))
  const d = detailLoad.data

  const isToolCall = span.span_type === 'tool_call'
  const subagent = span.span_type === 'subagent' ? d?.extra : undefined
  const { agent_name: agentName, child_trajectory_id: childId } = subagent ?? {}
  const detailsObj = asObject(d?.metadata?.details)
  const exitCode =
    detailsObj && typeof detailsObj.exit_code === 'number' ? detailsObj.exit_code : null
  const shellLabel =
    detailsObj && (typeof detailsObj.shell === 'string' || typeof detailsObj.executable === 'string')
      ? [detailsObj.shell, detailsObj.executable]
          .filter((x): x is string => typeof x === 'string' && Boolean(x))
          .join(' · ')
      : null

  const status: 'error' | 'ok' | 'unobserved' =
    subagent?.is_error === true ||
    d?.tool_io.is_error === true ||
    span.is_error === true ||
    span.status === 'error' ||
    span.status === 'timeout'
      ? 'error'
      : subagent?.is_error === false || d?.tool_io.is_error === false || span.status === 'ok'
        ? 'ok'
        : 'unobserved'
  const statusLabel =
    status === 'ok' ? m.common.ok : status === 'error' ? m.common.error : m.common.unobserved

  const load = (
    page: BlobPage,
    offset: number,
    key: 'raw_arguments' | 'raw_result' | 'tools_schema',
  ) =>
    page.ref
      ? api.blob(page.ref, offset)
      : api
          .detail(span.uri, offset)
          .then(next => (key === 'tools_schema' ? next.tools_schema : next.tool_io[key]))

  const rawCommand =
    isToolCall && d
      ? extractRawCommand(d.tool_io.raw_arguments.parsed, d.tool_io.raw_arguments.text)
      : null

  const facts: [string, ReactNode][] = []
  if (subagent) {
    facts.push([m.spanTypes.subagent, typeof agentName === 'string' ? agentName : null])
  }
  if (isToolCall || subagent) {
    if (isToolCall || d?.tool_io.tool_name) facts.push([m.inspector.toolName, d?.tool_io.tool_name])
    if (isToolCall || d?.tool_io.call_id) facts.push([m.inspector.callId, d?.tool_io.call_id])
  } else {
    facts.push([m.inspector.toolName, m.spanTypes[span.span_type]])
  }
  const parentUri = d?.meta.parent_span_uri
  if (parentUri) {
    facts.push([
      m.inspector.parentLlmCall,
      <button
        type="button"
        className="compact quiet inline-jump-btn"
        onClick={() => onJumpSpan(parentUri)}
      >
        <ExternalLink size={12} />
        <code className="mono">{d?.meta.parent_span_id}</code>
      </button>,
    ])
  }
  facts.push([m.inspector.underlyingTurnIdx, num(span.turn_idx, 0)])
  if (typeof childId === 'string' && childId.trim()) {
    facts.push([
      m.inspector.childTrajectory,
      <div className="subagent-child">
        <code>{childId}</code>
        {onOpenTrajectory && (
          <button
            type="button"
            className="primary compact"
            onClick={() => onOpenTrajectory(childId)}
          >
            <GitBranch size={14} />
            {m.inspector.openChildTrajectory}
          </button>
        )}
      </div>,
    ])
  }
  const toolDefinition = d && (
    <ToolDefinitionSection
      d={d}
      toolName={d.tool_io.tool_name ?? span.tool_name ?? 'tool'}
      sourceFormat={sourceFormat}
      loadSchema={offset => load(d.tools_schema, offset, 'tools_schema')}
      onJumpSpan={onJumpSpan}
    />
  )

  const metadataFacts: [string, string][] = []
  if (detailsObj) {
    for (const [k, label] of [
      ['exit_code', m.inspector.exitCode],
      ['shell', 'Shell'],
      ['executable', 'Executable'],
      ['path', 'Path'],
      ['backend', 'Backend'],
      ['output_bytes', 'Output bytes'],
      ['characters', 'Characters'],
      ['count', 'Count'],
      ['truncated', 'Truncated'],
    ] as const) {
      const val = detailsObj[k]
      if (val !== undefined && val !== null) {
        metadataFacts.push([
          label,
          typeof val === 'boolean' ? (val ? m.common.yes : m.common.no) : String(val),
        ])
      }
    }
    if (Array.isArray(detailsObj.lines)) {
      metadataFacts.push(['Lines', detailsObj.lines.join('–')])
    }
  }

  return (
    <section className="sheet inspector-sheet" aria-label={m.inspector.toolInspectorAria}>
      <div className="inspector-top">
        <div className="inspector-title-row">
          <h2>
            {spanName(span, m.spanTypes)}
            <span className="count-text" title={ms(span.duration_ms)}>
              {m.trajectory.turnAndStep(userTurnNumber, stepIndex)} · {fmtDuration(span.duration_ms)}
            </span>
          </h2>
          <div className="inspector-actions">
            <CopyButton value={span.uri} label={m.common.copyUri} />
            <button
              type="button"
              className="primary compact"
              onClick={() => annotate({ uri: span.uri })}
            >
              <Plus size={14} />
              {m.inspector.annotate}
            </button>
            {onClose && (
              <button
                type="button"
                className="quiet icon-only compact"
                aria-label={m.trajectory.closeInspector}
                title={m.trajectory.closeInspector}
                onClick={onClose}
              >
                <X size={16} />
              </button>
            )}
          </div>
        </div>
        <div className="inspector-uri-row">
          <code className="mono">{span.uri}</code>
        </div>
      </div>

      <div className="inspector-body">
        {!d ? (
          <Notice {...detailLoad} loading={m.inspector.loadingDetails} />
        ) : (
          <>
            {/* Compact Timing & Status Metrics */}
            <div className="inspector-metrics-grid">
              <div className="metric-pill">
                <span className="metric-pill-label">{m.inspector.status}</span>
                <strong
                  className={
                    'metric-pill-val ' +
                    (status === 'ok' ? 'tone-pos' : status === 'error' ? 'tone-neg' : 'tone-muted')
                  }
                >
                  {statusLabel}
                  {exitCode !== null ? ` (exit ${exitCode})` : ''}
                </strong>
              </div>
              <div className="metric-pill" title={formatFullTimestamp(d.meta.started_at)}>
                <span className="metric-pill-label">{m.inspector.startTime}</span>
                <strong className="metric-pill-val tabular">
                  {formatTimestamp(d.meta.started_at)}
                </strong>
              </div>
              <div className="metric-pill" title={formatFullTimestamp(d.meta.ended_at)}>
                <span className="metric-pill-label">{m.inspector.endTime}</span>
                <strong className="metric-pill-val tabular">
                  {formatTimestamp(d.meta.ended_at)}
                </strong>
              </div>
              <div className="metric-pill" title={ms(d.meta.duration_ms)}>
                <span className="metric-pill-label">{m.inspector.duration}</span>
                <strong className="metric-pill-val tabular">
                  {fmtDuration(d.meta.duration_ms)}
                </strong>
              </div>
            </div>

            <Facts items={facts} />

            {isToolCall ? (
              <>
                {/* Corresponding Tool System Prompt / Definition */}
                {toolDefinition}

                {/* Raw Command Block (for shell/command tools) */}
                {rawCommand !== null && (
                  <div className="field-section command-section">
                    <div className="field-section-head">
                      <h4>
                        <Terminal size={14} />
                        {m.inspector.rawCommand}
                        {shellLabel && <span className="shell-pill mono">{shellLabel}</span>}
                      </h4>
                      <CopyButton value={rawCommand} label={m.inspector.copyCommand} />
                    </div>
                    <pre className="command-block">{rawCommand}</pre>
                  </div>
                )}

                {/* Arguments */}
                <FieldBlock
                  title={m.inspector.arguments}
                  initial={d.tool_io.raw_arguments}
                  read={offset => load(d.tool_io.raw_arguments, offset, 'raw_arguments')}
                />

                {/* Error Traceback */}
                {d.tool_io.error_traceback !== null && (
                  <Traceback
                    uri={d.meta.uri}
                    initial={d.tool_io.error_traceback}
                    limit={d.tool_io.raw_result.limit}
                  />
                )}

                {/* Result */}
                <FieldBlock
                  title={m.inspector.result}
                  initial={d.tool_io.raw_result}
                  read={offset => load(d.tool_io.raw_result, offset, 'raw_result')}
                  allowPreview
                />
              </>
            ) : subagent ? (
              <>
                <SubagentTextField d={d} field="task_summary" title={m.inspector.taskSummary} />
                <SubagentTextField d={d} field="result_summary" title={m.inspector.resultSummary} />
                <SubagentTextField d={d} field="raw_error" title={m.inspector.rawError} />
                {(d.tool_io.tool_definition || d.tools_schema.text !== null) && (
                  <details className="inspector-collapsible">
                    <summary>{m.inspector.delegatedToolDefinition}</summary>
                    <div className="inspector-collapsible-body">{toolDefinition}</div>
                  </details>
                )}
                {d.metadata?.raw_arguments != null && (
                  <details className="inspector-collapsible">
                    <summary>{m.inspector.delegationArguments}</summary>
                    <div className="inspector-collapsible-body">
                      <pre className="code-block">{printable(d.metadata.raw_arguments)}</pre>
                    </div>
                  </details>
                )}
              </>
            ) : (
              <div className="field-section">
                <div className="field-section-head">
                  <h4>{m.inspector.extraPayload(m.spanTypes[span.span_type])}</h4>
                  <CopyButton value={printable(d.extra)} />
                </div>
                <pre className="code-block">{printable(d.extra)}</pre>
              </div>
            )}

            {/* Execution Metadata (Virgo details / sandbox / etc.) */}
            {d.metadata && Object.keys(d.metadata).length > 0 && (
              <details className="inspector-collapsible">
                <summary>
                  <span>{m.inspector.executionMetadata}</span>
                  <span className="count-text tabular">
                    {exitCode !== null
                      ? `exit ${exitCode}`
                      : `${Object.keys(d.metadata).length}`}
                  </span>
                </summary>
                <div className="inspector-collapsible-body">
                  {metadataFacts.length > 0 && <Facts items={metadataFacts} />}
                  <div className="field-section">
                    <div className="field-section-head">
                      <h4>JSON</h4>
                      <CopyButton value={printable(d.metadata)} />
                    </div>
                    <pre className="code-block">{printable(d.metadata)}</pre>
                  </div>
                </div>
              </details>
            )}
          </>
        )}
      </div>
    </section>
  )
}
