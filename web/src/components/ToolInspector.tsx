import { useState } from 'react'
import { ExternalLink, Info, Plus, Terminal, X } from 'lucide-react'
import { api } from '../api/client'
import type { BlobPage, JsonObject, Span, SpanDetail, ToolDefinition } from '../api/types'
import {
  CopyButton,
  Facts,
  fmtDuration,
  ms,
  Notice,
  num,
  printable,
  spanName,
  useLoad,
} from './shared'
import {
  extractRawCommand,
  FieldBlock,
  formatFullTimestamp,
  formatTimestamp,
  MarkdownBlock,
  Traceback,
  type Annotate,
} from './InspectorShared'
import { useI18n } from '../i18n'

function asObject(val: unknown): JsonObject | null {
  return val && typeof val === 'object' && !Array.isArray(val) ? (val as JsonObject) : null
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
  const [descMode, setDescMode] = useState<'rendered' | 'raw'>('rendered')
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
            <div className="tool-def-block">
              <div className="field-section-head">
                <span className="tool-def-sublabel">{m.inspector.toolDescription}</span>
                <div className="field-head-actions">
                  <div
                    className="segmented mini-segmented"
                    role="group"
                    aria-label={m.inspector.contentViewAria}
                  >
                    <button
                      type="button"
                      aria-pressed={descMode === 'rendered'}
                      onClick={() => setDescMode('rendered')}
                    >
                      {m.inspector.contentViews.rendered}
                    </button>
                    <button
                      type="button"
                      aria-pressed={descMode === 'raw'}
                      onClick={() => setDescMode('raw')}
                    >
                      {m.inspector.contentViews.raw}
                    </button>
                  </div>
                  <CopyButton value={def.description} />
                </div>
              </div>
              {descMode === 'rendered' ? (
                <div className="rendered-box">
                  <MarkdownBlock text={def.description} />
                </div>
              ) : (
                <pre className="code-block">{def.description}</pre>
              )}
            </div>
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
            {sourceFormat === 'virgo_session'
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
  onClose,
}: {
  span: Span
  userTurnNumber: number
  stepIndex: number
  sourceFormat: string | null
  annotate: Annotate
  onJumpSpan: (uri: string) => void
  onClose?: () => void
}) {
  const { m } = useI18n()
  const detailLoad = useLoad(span.uri, signal => api.detail(span.uri, 0, 16000, signal))
  const d = detailLoad.data

  const isToolCall = span.span_type === 'tool_call'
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
    d?.tool_io.is_error === true ||
    span.is_error === true ||
    span.status === 'error' ||
    span.status === 'timeout'
      ? 'error'
      : d?.tool_io.is_error === false || span.status === 'ok'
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

            <Facts
              items={[
                ...(isToolCall
                  ? ([
                      [m.inspector.toolName, d.tool_io.tool_name],
                      [m.inspector.callId, d.tool_io.call_id],
                    ] as [string, React.ReactNode][])
                  : ([[m.inspector.toolName, m.spanTypes[span.span_type]]] as [
                      string,
                      React.ReactNode,
                    ][])),
                ...(d.meta.parent_span_uri
                  ? ([
                      [
                        m.inspector.parentLlmCall,
                        <button
                          type="button"
                          className="compact quiet inline-jump-btn"
                          onClick={() => onJumpSpan(d.meta.parent_span_uri!)}
                        >
                          <ExternalLink size={12} />
                          <code className="mono">{d.meta.parent_span_id}</code>
                        </button>,
                      ],
                    ] as [string, React.ReactNode][])
                  : []),
                [m.inspector.underlyingTurnIdx, num(d.meta.turn_idx, 0)],
              ]}
            />

            {isToolCall ? (
              <>
                {/* Corresponding Tool System Prompt / Definition */}
                <ToolDefinitionSection
                  d={d}
                  toolName={d.tool_io.tool_name ?? span.tool_name ?? 'tool'}
                  sourceFormat={sourceFormat}
                  loadSchema={offset => load(d.tools_schema, offset, 'tools_schema')}
                  onJumpSpan={onJumpSpan}
                />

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
