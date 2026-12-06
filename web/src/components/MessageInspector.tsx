import { useMemo, useRef, useState } from 'react'
import { ExternalLink, Info, Plus, X } from 'lucide-react'
import { api } from '../api/client'
import type { Json, Message, Span, SpanDetail } from '../api/types'
import {
  CopyButton,
  Facts,
  fmtCompactNum,
  fmtDuration,
  isVirgoSession,
  ms,
  Notice,
  num,
  pct,
  printable,
  singleLine,
  usd,
  useLoad,
} from './shared'
import {
  formatFullTimestamp,
  formatTimestamp,
  formatTps,
  MarkdownBlock,
  PagedText,
  PromptDiffView,
  RawBlob,
  type Annotate,
  type InspectorSelection,
} from './InspectorShared'
import { useI18n } from '../i18n'

type ContentMode = 'rendered' | 'raw' | 'diff'

function MetricCell({
  label,
  value,
  hint,
  tone,
}: {
  label: string
  value: string
  hint?: string
  tone?: 'pos' | 'neg' | 'muted'
}) {
  return (
    <div className="metric-pill" title={hint}>
      <span className="metric-pill-label">{label}</span>
      <strong className={'metric-pill-val tabular ' + (tone ? `tone-${tone}` : '')}>{value}</strong>
    </div>
  )
}

function ContentView({
  text,
  mode,
  preRef,
}: {
  text: string
  mode: 'rendered' | 'raw'
  preRef?: React.RefObject<HTMLPreElement | null>
}) {
  if (mode === 'raw') {
    return (
      <pre className="message-body raw-content-block" ref={preRef}>
        {text}
      </pre>
    )
  }
  return (
    <div className="rendered-box">
      <MarkdownBlock text={text} />
    </div>
  )
}

function HistoryMessageCard({
  msg,
  path,
  uri,
  mode,
  annotate,
}: {
  msg: Message
  path: string
  uri: string
  mode: 'rendered' | 'raw'
  annotate: Annotate
}) {
  const { m } = useI18n()
  const [expanded, setExpanded] = useState(false)
  const content = printable(msg.content)
  const ref = useRef<HTMLPreElement>(null)
  const selection = useRef('')
  const rawRole = msg.role === null ? null : printable(msg.role)
  const displayRole = rawRole === null ? m.inspector.unobservedRole : m.inspector.roleLabel(rawRole)
  const entryClass =
    rawRole === 'tool' ? 'role-tool' : rawRole === 'assistant' ? 'role-assistant' : ''
  const isLong = content.length > 800
  const displayed = expanded || !isLong ? content : content.slice(0, 800) + '...'

  return (
    <article className={'message-entry ' + entryClass}>
      <div className="message-head">
        <span className="message-role">{displayRole}</span>
        <button
          type="button"
          className="compact quiet"
          onMouseDown={() => {
            const range = window.getSelection()
            selection.current =
              ref.current?.contains(range?.anchorNode ?? null) &&
              ref.current.contains(range?.focusNode ?? null)
                ? (range?.toString() ?? '')
                : ''
          }}
          onClick={() =>
            annotate({
              uri,
              field: path + '.content',
              snippet: selection.current || (msg.content === null ? '' : content.slice(0, 600)),
            })
          }
        >
          <Plus size={13} />
          {m.inspector.annotate}
        </button>
      </div>

      {(msg.content !== null || (msg.thinking === null && msg.tool_calls === null)) && (
        mode === 'rendered' && typeof msg.content === 'string' ? (
          <div className="history-rendered">
            <MarkdownBlock text={displayed} />
          </div>
        ) : (
          <pre className="message-body" ref={ref}>
            {displayed}
          </pre>
        )
      )}

      {msg.content !== null && isLong && (
        <div>
          <button type="button" className="compact quiet" onClick={() => setExpanded(!expanded)}>
            {expanded ? m.inspector.collapseMessage : m.inspector.expandMessage}
          </button>
        </div>
      )}

      {msg.tool_call_id !== null && (
        <div className="muted">
          {m.inspector.toolCallId} <code className="mono">{printable(msg.tool_call_id)}</code>
        </div>
      )}

      {msg.thinking !== null && (
        <details className="message-details thinking-details">
          <summary>{m.inspector.thinkingReasoning}</summary>
          <ContentView text={printable(msg.thinking)} mode={mode} />
        </details>
      )}

      {msg.tool_calls !== null && (
        <details className="message-details">
          <summary>{m.inspector.toolCalls}</summary>
          {(Array.isArray(msg.tool_calls) ? msg.tool_calls : [msg.tool_calls]).map((call, i) => (
            <pre className="code-block" key={i}>
              {printable(call)}
            </pre>
          ))}
        </details>
      )}
    </article>
  )
}

function NetworkDetailsCollapsible({ d }: { d: SpanDetail }) {
  const { m } = useI18n()
  const n = d.network_usage
  const tokens = [
    [m.inspector.tokenInput, n.input_tokens],
    [m.inspector.tokenCachedInput, n.cached_input_tokens],
    [m.inspector.tokenCacheWrite, n.cache_write_tokens],
    [m.inspector.tokenOutput, n.output_tokens],
    [m.inspector.tokenReasoning, n.reasoning_tokens],
  ] as const
  const largest = Math.max(1, ...tokens.map(([, v]) => v ?? 0))

  const headers =
    typeof n.request_headers === 'string'
      ? m.inspector.headerPreviewTruncated
      : n.request_headers &&
        Object.fromEntries(
          Object.entries(n.request_headers).map(([name, value]) => [
            name,
            /^(authorization|proxy-authorization|x-api-key|api-key|cookie|set-cookie|x-auth-token)$/i.test(
              name,
            )
              ? '[REDACTED]'
              : value,
          ]),
        )

  return (
    <details className="inspector-collapsible">
      <summary>
        <span>{m.inspector.performanceAndNetwork}</span>
        <span className="count-text tabular">
          {n.model || '-'}
          {n.http_status !== null ? ` · HTTP ${n.http_status}` : ''}
        </span>
      </summary>
      <div className="inspector-collapsible-body">
        <div className="field-section">
          <div className="field-section-head">
            <h4>{m.inspector.tokenBreakdown}</h4>
            <span className="count-text tabular">
              {m.inspector.cacheHitRate(pct(n.cache_hit_rate))}
            </span>
          </div>
          <div className="token-chart">
            {tokens.map(([k, v]) => (
              <div key={k} className="token-row">
                <span>{k}</span>
                <div className="token-track">
                  {v !== null && (
                    <i className="token-fill" style={{ width: (v / largest) * 100 + '%' }} />
                  )}
                </div>
                <strong>{num(v)}</strong>
              </div>
            ))}
          </div>
        </div>

        <Facts
          items={[
            [m.inspector.endpoint, n.endpoint],
            [m.inspector.requestedModel, n.model],
            [m.inspector.responseModel, n.response_model],
            [
              m.inspector.httpStatus,
              <span
                className={
                  n.http_status === null
                    ? 'muted'
                    : n.http_status >= 400
                      ? 'delta-negative'
                      : 'delta-positive'
                }
              >
                {num(n.http_status)}
              </span>,
            ],
            [
              m.inspector.responseReceived,
              n.response_received === null ? '-' : n.response_received ? m.common.yes : m.common.no,
            ],
            [m.inspector.retryAttempt, num(n.retry_attempt)],
            [m.inspector.endTime, formatTimestamp(d.meta.ended_at)],
            [m.inspector.providerCost, usd(n.provider_cost_usd)],
            [m.inspector.underlyingTurnIdx, num(d.meta.turn_idx, 0)],
          ]}
        />

        {(
          [
            [m.inspector.samplingParams, n.sampling_params],
            [m.inspector.requestHeadersRedacted, headers],
            [m.inspector.rawError, n.raw_error],
          ] as const
        ).map(
          ([k, v]) =>
            v !== null &&
            !(typeof v === 'object' && !Array.isArray(v) && Object.keys(v).length === 0) && (
              <div className="field-section" key={k}>
                <h4>{k}</h4>
                <pre className="code-block">{printable(v)}</pre>
              </div>
            ),
        )}
      </div>
    </details>
  )
}

function RequestSystemPromptCollapsible({
  d,
  promptChanged,
  sourceFormat,
}: {
  d: SpanDetail
  promptChanged: boolean
  sourceFormat: string | null
}) {
  const { m } = useI18n()
  const [view, setView] = useState<'rendered' | 'raw' | 'diff'>(promptChanged ? 'diff' : 'rendered')
  const p = d.system_prompt

  return (
    <details className="inspector-collapsible" open={promptChanged}>
      <summary>
        <span>
          {m.inspector.requestSystemPrompt}
          {promptChanged && <span className="tab-dot inline-dot" title={m.waterfall.promptChanged} />}
        </span>
        <span className="count-text">
          {p.text !== null ? m.inspector.charsCount(num(p.total_chars, 0)) : m.common.unobserved}
        </span>
      </summary>
      <div className="inspector-collapsible-body">
        {p.text === null ? (
          <div className="callout info-callout">
            <Info size={15} />
            <span>
              {isVirgoSession(sourceFormat)
                ? m.inspector.virgoPromptMissingNote
                : m.inspector.promptUnobserved}
            </span>
          </div>
        ) : (
          <>
            <div className="segmented" role="group" aria-label={m.inspector.promptViewAria}>
              {(['rendered', 'raw', 'diff'] as const).map(v => (
                <button
                  key={v}
                  type="button"
                  aria-pressed={view === v}
                  onClick={() => setView(v)}
                >
                  {m.inspector.promptViews[v]}
                </button>
              ))}
            </div>
            {view === 'diff' ? (
              <PromptDiffView uri={d.meta.uri} diff={p.diff} />
            ) : (
              <PagedText initial={p} read={offset => api.blob(p.ref!, offset)}>
                {text =>
                  text === null ? (
                    <div className="empty-state">{m.inspector.promptUnobserved}</div>
                  ) : (
                    <ContentView text={text} mode={view} />
                  )
                }
              </PagedText>
            )}
          </>
        )}
      </div>
    </details>
  )
}

function formatCallArguments(rawArgs: Json): string | null {
  if (rawArgs === null || rawArgs === undefined) return null
  if (typeof rawArgs === 'string') {
    const trimmed = rawArgs.trim()
    if (!trimmed) return null
    try {
      const parsed: Json = JSON.parse(trimmed)
      if (parsed !== null && typeof parsed === 'object') {
        return JSON.stringify(parsed, null, 2)
      }
    } catch {
      /* Preserve raw string if not valid JSON. */
    }
    return trimmed
  }
  return printable(rawArgs)
}

function extractCallInfo(call: Json): {
  id: string | null
  name: string
  formattedArgs: string | null
} {
  if (!call || typeof call !== 'object' || Array.isArray(call)) {
    return { id: null, name: 'tool', formattedArgs: printable(call) }
  }
  const fn =
    call['function'] && typeof call['function'] === 'object' && !Array.isArray(call['function'])
      ? call['function']
      : call
  const id = typeof call['id'] === 'string' ? call['id'] : null
  const name = typeof fn['name'] === 'string' ? fn['name'] : 'tool'
  const rawArgs = fn['arguments'] ?? call['arguments'] ?? call['input'] ?? null
  const formattedArgs = formatCallArguments(rawArgs)
  return { id, name, formattedArgs }
}

export default function MessageInspector({
  selection,
  spans,
  sourceFormat,
  annotate,
  onJumpSpan,
  onClose,
}: {
  selection: InspectorSelection
  spans: Span[]
  sourceFormat: string | null
  annotate: Annotate
  onJumpSpan: (uri: string) => void
  onClose?: () => void
}) {
  const { m } = useI18n()
  const isSystem = selection.kind === 'system_prompt'
  const isUserMsg = selection.kind === 'user_message'
  const span = selection.kind === 'span' ? selection.span : null
  const targetUri = selection.kind === 'span' ? selection.span.uri : selection.spanUri

  const [mode, setMode] = useState<ContentMode>('rendered')
  const contentPreRef = useRef<HTMLPreElement>(null)
  const textSelectionRef = useRef('')

  const detailLoad = useLoad(targetUri, signal => api.detail(targetUri!, 0, 16000, signal))
  const d = detailLoad.data
  const purpose = d?.metadata?.purpose

  const childToolSpans = useMemo(() => {
    if (!span || span.span_type !== 'llm_call') return []
    return spans.filter(s => s.span_type === 'tool_call' && s.parent_span_id === span.span_id)
  }, [span, spans])

  const llmMessage = useMemo(() => {
    if (!d) return null
    const r = d.response_message
    const hasContent =
      r.content !== null && (typeof r.content !== 'string' || r.content.trim() !== '')
    const hasReasoning =
      r.reasoning_content !== null &&
      (typeof r.reasoning_content !== 'string' || r.reasoning_content.trim() !== '')
    const hasToolCalls =
      r.tool_calls !== null && (!Array.isArray(r.tool_calls) || r.tool_calls.length > 0)
    const hasOutput = hasContent || hasReasoning || hasToolCalls
    const role = typeof r.role === 'string' && r.role.trim() ? r.role.trim() : 'assistant'
    const rawObj: Record<string, Json> = { role }
    if (r.content !== null) rawObj.content = r.content
    if (r.reasoning_content !== null) rawObj.reasoning_content = r.reasoning_content
    if (r.tool_calls !== null) rawObj.tool_calls = r.tool_calls
    const rawJson = hasOutput ? JSON.stringify(rawObj, null, 2) : null
    const calls = hasToolCalls
      ? Array.isArray(r.tool_calls)
        ? r.tool_calls
        : [r.tool_calls]
      : []
    const primaryCopyText = hasContent ? printable(r.content) : rawJson
    const primaryAnnotateField = hasContent
      ? 'response_message.content'
      : hasToolCalls
        ? 'response_message.tool_calls'
        : 'response_message.reasoning_content'
    return {
      role,
      hasContent,
      hasReasoning,
      hasToolCalls,
      hasOutput,
      rawJson,
      calls,
      primaryCopyText,
      primaryAnnotateField,
    }
  }, [d])

  // Header metadata
  const headerTitle = isSystem
    ? m.inspector.systemPromptTitle
    : isUserMsg
      ? m.inspector.userMessageTitle
      : span?.span_type === 'user_sim'
        ? m.spanTypes.user_sim
        : span?.model || m.spanTypes.llm_call

  const headerSubtitle = isSystem
    ? m.trajectory.sessionInit
    : isUserMsg
      ? m.trajectory.turnDivider(selection.userTurnNumber)
      : span
        ? `${m.trajectory.turnAndStep(selection.userTurnNumber, selection.stepIndex)} · ${fmtDuration(span.duration_ms)}`
        : ''

  const modeChoices: ContentMode[] = isSystem ? ['rendered', 'raw', 'diff'] : ['rendered', 'raw']
  const effectiveTextMode: 'rendered' | 'raw' = mode === 'raw' ? 'raw' : 'rendered'

  // Resolve full user message text if this is a synthetic user row
  const resolvedUserMessage = useMemo(() => {
    if (!isUserMsg) return null
    let text = selection.userText
    let fieldPath = 'messages'
    if (d && d.messages.items.length > 0) {
      const userEntries = d.messages.items
        .map((item, idx) => ({ item, idx }))
        .filter(({ item }) => item.role === 'user')
      const byIndex =
        selection.userMessageIndex !== null ? userEntries[selection.userMessageIndex] : null
      const match =
        byIndex ??
        userEntries.find(({ item }) =>
          singleLine(printable(item.content)).startsWith(singleLine(selection.userText).slice(0, 40)),
        ) ??
        userEntries[userEntries.length - 1]
      if (match && typeof match.item.content === 'string' && match.item.content.length >= text.length) {
        text = match.item.content
        fieldPath = `messages[${match.idx}].content`
      } else if (match) {
        fieldPath = `messages[${match.idx}].content`
      }
    }
    return { text, fieldPath }
  }, [isUserMsg, selection, d])

  return (
    <section className="sheet inspector-sheet" aria-label={m.inspector.messageInspectorAria}>
      <div className="inspector-top">
        <div className="inspector-title-row">
          <h2>
            {headerTitle}
            {headerSubtitle && <span className="count-text">{headerSubtitle}</span>}
          </h2>
          <div className="inspector-actions">
            {targetUri && <CopyButton value={targetUri} label={m.common.copyUri} />}
            {targetUri && (
              <button
                type="button"
                className="primary compact"
                onClick={() => annotate({ uri: targetUri })}
              >
                <Plus size={14} />
                {m.inspector.annotate}
              </button>
            )}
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
        {targetUri && (
          <div className="inspector-uri-row">
            <code className="mono">{targetUri}</code>
            {span?.span_type === 'llm_call' && typeof purpose === 'string' && purpose && purpose !== 'agent' && (
              <span className="traj-mini-tag">{m.inspector.callPurpose} · {purpose}</span>
            )}
          </div>
        )}
      </div>

      <div className="inspector-body">
        {/* SYSTEM PROMPT MODE */}
        {isSystem && (
          <>
            <div className="inspector-metrics-grid">
              <MetricCell
                label={m.inspector.observationStatus}
                value={selection.systemPromptRef ? m.inspector.observed : m.common.unobserved}
                tone={selection.systemPromptRef ? 'pos' : 'muted'}
              />
              <MetricCell
                label={m.inspector.sourceSpan}
                value={targetUri ? targetUri.split('/span/')[1] ?? targetUri : '-'}
                hint={targetUri ?? undefined}
              />
              <MetricCell
                label={m.inspector.systemPromptTitle}
                value={
                  d?.system_prompt.text !== null && d?.system_prompt.total_chars
                    ? m.inspector.charsCount(num(d.system_prompt.total_chars, 0))
                    : '-'
                }
              />
            </div>

            {!selection.systemPromptRef ? (
              <div className="callout info-callout">
                <Info size={16} />
                <div>
                  <strong>{m.trajectory.systemPromptUnobserved}</strong>
                  <p className="muted" style={{ marginTop: 4 }}>
                    {isVirgoSession(sourceFormat)
                      ? m.inspector.virgoPromptMissingNote
                      : m.inspector.promptUnobserved}
                  </p>
                </div>
              </div>
            ) : !d ? (
              <Notice {...detailLoad} loading={m.inspector.loadingDetails} />
            ) : (
              <>
                <div className="inspector-toolbar-row">
                  <div className="segmented" role="group" aria-label={m.inspector.promptViewAria}>
                    {modeChoices.map(v => (
                      <button
                        key={v}
                        type="button"
                        aria-pressed={mode === v}
                        onClick={() => setMode(v)}
                      >
                        {m.inspector.promptViews[v]}
                      </button>
                    ))}
                  </div>
                  {d.system_prompt.text !== null && (
                    <CopyButton
                      value={d.system_prompt.text}
                      label={d.system_prompt.truncated ? m.common.copyLoaded : m.common.copy}
                    />
                  )}
                </div>

                {mode === 'diff' ? (
                  <PromptDiffView uri={d.meta.uri} diff={d.system_prompt.diff} />
                ) : (
                  <PagedText
                    initial={d.system_prompt}
                    read={offset => api.blob(d.system_prompt.ref!, offset)}
                  >
                    {text =>
                      text === null ? (
                        <div className="empty-state">{m.inspector.promptUnobserved}</div>
                      ) : (
                        <ContentView text={text} mode={effectiveTextMode} />
                      )
                    }
                  </PagedText>
                )}
              </>
            )}
          </>
        )}

        {/* SYNTHETIC USER MESSAGE MODE */}
        {isUserMsg && resolvedUserMessage && (
          <>
            <div className="inspector-metrics-grid">
              <MetricCell
                label={m.trajectory.filterTurns}
                value={m.trajectory.turnDivider(selection.userTurnNumber)}
              />
              <MetricCell
                label={m.inspector.startTime}
                value={formatTimestamp(d?.meta.started_at)}
                hint={formatFullTimestamp(d?.meta.started_at)}
              />
              <MetricCell
                label={m.inspector.userMessageTitle}
                value={m.inspector.charsCount(num(resolvedUserMessage.text.length, 0))}
              />
            </div>

            <div className="inspector-toolbar-row">
              <div className="segmented" role="group" aria-label={m.inspector.contentViewAria}>
                {(['rendered', 'raw'] as const).map(v => (
                  <button
                    key={v}
                    type="button"
                    aria-pressed={effectiveTextMode === v}
                    onClick={() => setMode(v)}
                  >
                    {m.inspector.contentViews[v]}
                  </button>
                ))}
              </div>
              <div className="field-head-actions">
                <CopyButton value={resolvedUserMessage.text} />
                {targetUri && (
                  <button
                    type="button"
                    className="compact quiet"
                    onMouseDown={() => {
                      const range = window.getSelection()
                      textSelectionRef.current =
                        contentPreRef.current?.contains(range?.anchorNode ?? null) &&
                        contentPreRef.current.contains(range?.focusNode ?? null)
                          ? (range?.toString() ?? '')
                          : ''
                    }}
                    onClick={() =>
                      annotate({
                        uri: targetUri,
                        field: resolvedUserMessage.fieldPath,
                        snippet:
                          textSelectionRef.current || resolvedUserMessage.text.slice(0, 600),
                      })
                    }
                  >
                    <Plus size={13} />
                    {m.inspector.annotate}
                  </button>
                )}
              </div>
            </div>

            <ContentView
              text={resolvedUserMessage.text}
              mode={effectiveTextMode}
              preRef={contentPreRef}
            />
          </>
        )}

        {/* USER SIM SPAN MODE */}
        {span && span.span_type === 'user_sim' && (
          <>
            <div className="inspector-metrics-grid">
              <MetricCell
                label={m.inspector.startTime}
                value={formatTimestamp(span.started_at)}
                hint={formatFullTimestamp(span.started_at)}
              />
              <MetricCell
                label={m.inspector.duration}
                value={fmtDuration(span.duration_ms)}
                hint={ms(span.duration_ms)}
              />
              <MetricCell label={m.inspector.status} value={span.status} />
            </div>

            {!d ? (
              <Notice {...detailLoad} loading={m.inspector.loadingDetails} />
            ) : (
              <>
                <div className="inspector-toolbar-row">
                  <div className="segmented" role="group" aria-label={m.inspector.contentViewAria}>
                    {(['rendered', 'raw'] as const).map(v => (
                      <button
                        key={v}
                        type="button"
                        aria-pressed={effectiveTextMode === v}
                        onClick={() => setMode(v)}
                      >
                        {m.inspector.contentViews[v]}
                      </button>
                    ))}
                  </div>
                  {typeof d.extra.utterance === 'string' && (
                    <CopyButton value={d.extra.utterance} />
                  )}
                </div>

                {typeof d.extra.utterance === 'string' ? (
                  <ContentView text={d.extra.utterance} mode={effectiveTextMode} />
                ) : (
                  <pre className="code-block">{printable(d.extra)}</pre>
                )}

                <details className="inspector-collapsible">
                  <summary>{m.inspector.extraPayload(m.spanTypes.user_sim)}</summary>
                  <div className="inspector-collapsible-body">
                    <pre className="code-block">{printable(d.extra)}</pre>
                  </div>
                </details>
              </>
            )}
          </>
        )}

        {/* LLM CALL MODE */}
        {span && span.span_type === 'llm_call' && (
          <>
            {!d ? (
              <Notice {...detailLoad} loading={m.inspector.loadingDetails} />
            ) : (
              <>
                <div className="inspector-metrics-grid">
                  <MetricCell
                    label={m.inspector.startTime}
                    value={formatTimestamp(d.meta.started_at)}
                    hint={formatFullTimestamp(d.meta.started_at)}
                  />
                  <MetricCell
                    label={m.inspector.duration}
                    value={fmtDuration(d.network_usage.duration_ms)}
                    hint={ms(d.network_usage.duration_ms)}
                  />
                  <MetricCell
                    label={m.inspector.ttft}
                    value={ms(d.network_usage.ttft_ms)}
                  />
                  <MetricCell
                    label={m.inspector.generation}
                    value={ms(d.network_usage.generation_ms)}
                  />
                  <MetricCell
                    label={m.inspector.generationTps}
                    value={formatTps(d.network_usage.generation_tps)}
                    hint={m.inspector.generationTpsHint}
                  />
                  <MetricCell
                    label={m.inspector.totalTps}
                    value={formatTps(d.network_usage.total_tps)}
                    hint={m.inspector.totalTpsHint}
                  />
                  <MetricCell
                    label={m.inspector.tokenInput + ' / ' + m.inspector.tokenOutput}
                    value={`${fmtCompactNum(d.network_usage.input_tokens)} / ${fmtCompactNum(d.network_usage.output_tokens)}`}
                    hint={`${m.inspector.tokenInput}: ${num(d.network_usage.input_tokens)} · ${m.inspector.tokenOutput}: ${num(d.network_usage.output_tokens)}${d.network_usage.reasoning_tokens !== null ? ` · ${m.inspector.tokenReasoning}: ${num(d.network_usage.reasoning_tokens)}` : ''}`}
                  />
                  <MetricCell
                    label={m.compare.metricCacheHit}
                    value={pct(d.network_usage.cache_hit_rate)}
                  />
                </div>

                {d.network_usage.raw_error !== null && (
                  <div className="traceback-box">
                    <div className="field-section-head">
                      <h4>{m.inspector.rawError}</h4>
                      <CopyButton value={printable(d.network_usage.raw_error)} />
                    </div>
                    <pre>{printable(d.network_usage.raw_error)}</pre>
                  </div>
                )}

                <div className="inspector-toolbar-row">
                  <div className="segmented" role="group" aria-label={m.inspector.contentViewAria}>
                    {(['rendered', 'raw'] as const).map(v => (
                      <button
                        key={v}
                        type="button"
                        aria-pressed={effectiveTextMode === v}
                        onClick={() => setMode(v)}
                      >
                        {m.inspector.contentViews[v]}
                      </button>
                    ))}
                  </div>
                  {llmMessage?.primaryCopyText && (
                    <div className="field-head-actions">
                      <CopyButton value={llmMessage.primaryCopyText} />
                      <button
                        type="button"
                        className="compact quiet"
                        onMouseDown={() => {
                          const range = window.getSelection()
                          textSelectionRef.current =
                            contentPreRef.current?.contains(range?.anchorNode ?? null) &&
                            contentPreRef.current.contains(range?.focusNode ?? null)
                              ? (range?.toString() ?? '')
                              : ''
                        }}
                        onClick={() =>
                          annotate({
                            uri: d.meta.uri,
                            field: llmMessage.primaryAnnotateField,
                            snippet:
                              textSelectionRef.current ||
                              llmMessage.primaryCopyText!.slice(0, 600),
                          })
                        }
                      >
                        <Plus size={13} />
                        {m.inspector.annotate}
                      </button>
                    </div>
                  )}
                </div>

                {/* Unified model message (text reply, thinking, and/or tool call requests) */}
                {llmMessage?.hasOutput ? (
                  <div className="field-section model-message-section">
                    <div className="field-section-head">
                      <h4>
                        {m.inspector.modelMessage}
                        <span className="model-role-pill">
                          {m.inspector.roleLabel(llmMessage.role)}
                        </span>
                      </h4>
                    </div>

                    {effectiveTextMode === 'raw' &&
                    !llmMessage.hasContent &&
                    !llmMessage.hasReasoning &&
                    llmMessage.rawJson ? (
                      <pre className="message-body raw-content-block" ref={contentPreRef}>
                        {llmMessage.rawJson}
                      </pre>
                    ) : (
                      <div className="model-message-stack">
                        {llmMessage.hasContent && (
                          <ContentView
                            text={printable(d.response_message.content)}
                            mode={effectiveTextMode}
                            preRef={contentPreRef}
                          />
                        )}

                        {llmMessage.hasReasoning && (
                          <details className="inspector-collapsible thinking-collapsible" open>
                            <summary>
                              <span>{m.inspector.thinkingReasoning}</span>
                              <span className="count-text tabular">
                                {m.inspector.charsCount(
                                  num(printable(d.response_message.reasoning_content).length, 0),
                                )}
                              </span>
                            </summary>
                            <div className="inspector-collapsible-body">
                              <div className="field-section-head">
                                <span />
                                <div className="field-head-actions">
                                  <CopyButton
                                    value={printable(d.response_message.reasoning_content)}
                                  />
                                  <button
                                    type="button"
                                    className="compact quiet"
                                    onClick={() =>
                                      annotate({
                                        uri: d.meta.uri,
                                        field: 'response_message.reasoning_content',
                                        snippet: printable(
                                          d.response_message.reasoning_content,
                                        ).slice(0, 600),
                                      })
                                    }
                                  >
                                    <Plus size={13} />
                                    {m.inspector.annotate}
                                  </button>
                                </div>
                              </div>
                              <ContentView
                                text={printable(d.response_message.reasoning_content)}
                                mode={effectiveTextMode}
                              />
                            </div>
                          </details>
                        )}

                        {llmMessage.hasToolCalls && (
                          <div className="model-tool-requests">
                            <div className="field-section-head">
                              <span className="tool-def-sublabel">
                                {m.inspector.toolCallRequests}
                                {llmMessage.calls.length > 1
                                  ? ` (${llmMessage.calls.length})`
                                  : ''}
                              </span>
                            </div>
                            <div className="llm-tool-calls-list">
                              {llmMessage.calls.map((call, idx) => {
                                const info = extractCallInfo(call)
                                const matchedSpan =
                                  (info.id
                                    ? childToolSpans.find(
                                        s =>
                                          s.span_id.includes(info.id!) ||
                                          s.uri.includes(info.id!),
                                      )
                                    : null) ??
                                  childToolSpans.filter(s => s.tool_name === info.name)[idx] ??
                                  childToolSpans.find(s => s.tool_name === info.name) ??
                                  null
                                const callBody =
                                  effectiveTextMode === 'raw'
                                    ? printable(call)
                                    : info.formattedArgs ?? printable(call)
                                return (
                                  <div key={info.id ?? idx} className="llm-tool-call-item">
                                    <div className="llm-tool-call-head">
                                      <strong className="mono">{info.name}</strong>
                                      {info.id && <code className="mono muted">{info.id}</code>}
                                      {matchedSpan && (
                                        <button
                                          type="button"
                                          className="compact quiet"
                                          onClick={() => onJumpSpan(matchedSpan.uri)}
                                        >
                                          <ExternalLink size={12} />
                                          {m.inspector.jumpToTool}
                                        </button>
                                      )}
                                    </div>
                                    {callBody && (
                                      <pre className="code-block compact-code">{callBody}</pre>
                                    )}
                                  </div>
                                )
                              })}
                            </div>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                ) : (
                  d.network_usage.raw_error === null && (
                    <div className="empty-state">{m.inspector.noTextContent}</div>
                  )
                )}

                {d.response_message.raw_blob_ref && (
                  <RawBlob blobRef={d.response_message.raw_blob_ref} />
                )}

                {/* Collapsible Performance & Network */}
                <NetworkDetailsCollapsible d={d} />

                {/* Collapsible Message History */}
                <details className="inspector-collapsible">
                  <summary>
                    <span>{m.inspector.messageHistory}</span>
                    <span className="count-text tabular">{d.messages.total_count}</span>
                  </summary>
                  <div className="inspector-collapsible-body message-stream">
                    {d.messages.items.map((mItem, i) => (
                      <HistoryMessageCard
                        key={i}
                        msg={mItem}
                        path={'messages[' + i + ']'}
                        uri={d.meta.uri}
                        mode={effectiveTextMode}
                        annotate={annotate}
                      />
                    ))}
                    {!d.messages.total_count && (
                      <p className="muted">{m.inspector.noHistoryItems}</p>
                    )}
                    {d.messages.truncated && (
                      <div className="callout info-callout">
                        <div>
                          <span>{m.inspector.historyTruncated}</span>
                          {d.messages.raw_blob_ref && (
                            <div style={{ marginTop: 8 }}>
                              <RawBlob blobRef={d.messages.raw_blob_ref} />
                            </div>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                </details>

                {/* Collapsible Request System Prompt for this step */}
                <RequestSystemPromptCollapsible
                  d={d}
                  promptChanged={span.prompt_changed}
                  sourceFormat={sourceFormat}
                />
              </>
            )}
          </>
        )}
      </div>
    </section>
  )
}
