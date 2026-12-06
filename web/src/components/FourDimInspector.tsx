import { useRef, useState, type ReactNode } from 'react'
import Markdown from 'react-markdown'
import { Plus, TriangleAlert, X } from 'lucide-react'
import { api } from '../api/client'
import type {
  BlobPage,
  FieldPage,
  Json,
  Message,
  ResponseMessage,
  Span,
  SpanDetail,
  TextPage,
} from '../api/types'
import {
  CopyButton,
  errorText,
  Facts,
  fmtDuration,
  ms,
  Notice,
  num,
  pct,
  printable,
  spanName,
  usd,
  useLoad,
} from './shared'
import { useI18n } from '../i18n'
import type { NoteDraft } from './AnnotationPanel'

type Annotate = (draft: NoteDraft) => void
type PageReader = (offset: number) => Promise<TextPage>

function PagedText({
  initial,
  read,
  children,
}: {
  initial: TextPage
  read: PageReader
  children: (text: string | null, complete: boolean) => ReactNode
}) {
  const { m } = useI18n()
  const [page, setPage] = useState(initial)
  const [text, setText] = useState(initial.text)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  return (
    <>
      {children(text, !page.truncated)}
      {page.truncated && (
        <div className="paging-bar">
          <span>{m.inspector.loadedChars(num(page.next_offset), num(page.total_chars))}</span>
          <button
            type="button"
            className="compact"
            disabled={busy}
            onClick={async () => {
              if (page.next_offset === null || busy) return
              setBusy(true)
              setError('')
              try {
                const next = await read(page.next_offset)
                setText(old => (old ?? '') + (next.text ?? ''))
                setPage(next)
              } catch (e) {
                setError(errorText(e))
              } finally {
                setBusy(false)
              }
            }}
          >
            {busy ? m.common.loading : m.common.loadMore}
          </button>
        </div>
      )}
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}
    </>
  )
}

function formatText(raw: string | null, complete: boolean) {
  if (raw === null) return '-'
  if (complete) {
    try {
      const value: Json = JSON.parse(raw)
      if (value !== null && typeof value === 'object') return JSON.stringify(value, null, 2)
    } catch {
      /* Plain text is valid tool I/O. */
    }
  }
  return raw
}

function FieldBlock({
  title,
  initial,
  read,
}: {
  title: string
  initial: FieldPage
  read: PageReader
}) {
  const { m } = useI18n()
  return (
    <PagedText initial={initial} read={read}>
      {(text, complete) => (
        <div className="field-section">
          <div className="field-section-head">
            <h4>{title}</h4>
            {text !== null && (
              <CopyButton value={text} label={complete ? m.common.copy : m.common.copyLoaded} />
            )}
          </div>
          <pre className="code-block">{formatText(text, complete)}</pre>
        </div>
      )}
    </PagedText>
  )
}

function Prompt({ d }: { d: SpanDetail }) {
  const { m } = useI18n()
  const [view, setView] = useState<'rendered' | 'raw' | 'diff'>('rendered')
  const p = d.system_prompt
  const diff = p.diff

  return (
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

      {p.inherited_from_uri && (
        <div className="callout info-callout">
          <span>
            {m.inspector.inheritedFrom} <code className="mono">{p.inherited_from_uri}</code>
          </span>
        </div>
      )}

      {view === 'diff' ? (
        !diff ? (
          <div className="empty-state">{m.inspector.noPrecedingPrompt}</div>
        ) : diff.changed === null ? (
          <p className="prose">{m.inspector.promptDiffReason(diff.reason)}</p>
        ) : (
          <>
            <div className="callout info-callout">
              <span>
                {m.inspector.comparedWith} <code className="mono">{diff.previous_uri}</code>
              </span>
            </div>
            {!diff.changed ? (
              <p className="muted">{m.inspector.noPromptChanges}</p>
            ) : (
              <PagedText
                initial={diff}
                read={async offset => {
                  const next = (await api.detail(d.meta.uri, offset)).system_prompt.diff
                  if (!next || next.changed === null) {
                    throw new Error(m.inspector.promptDiffUnavailable)
                  }
                  return next
                }}
              >
                {text => (
                  <pre className="code-block diff-block">
                    {text?.split('\n').map((l, i) => (
                      <span
                        key={i}
                        className={
                          l.startsWith('+')
                            ? 'added'
                            : l.startsWith('-')
                              ? 'removed'
                              : l.startsWith('@@')
                                ? 'hunk'
                                : ''
                        }
                      >
                        {l || ' '}
                      </span>
                    ))}
                  </pre>
                )}
              </PagedText>
            )}
          </>
        )
      ) : (
        <PagedText initial={p} read={offset => api.blob(p.ref!, offset)}>
          {text =>
            text === null ? (
              <div className="empty-state">{m.inspector.promptUnobserved}</div>
            ) : view === 'raw' ? (
              <pre className="code-block">{text}</pre>
            ) : (
              <div className="markdown">
                <Markdown
                  skipHtml
                  components={{
                    img: ({ alt }) => <span>{alt || m.inspector.markdownImageFallback}</span>,
                    a: ({ children }) => <span className="markdown-link">{children}</span>,
                  }}
                >
                  {text}
                </Markdown>
              </div>
            )
          }
        </PagedText>
      )}
    </>
  )
}

function RawBlob({ blobRef }: { blobRef: string }) {
  const { m } = useI18n()
  const [opened, setOpened] = useState(false)
  const first = useLoad(opened ? blobRef : null, signal => api.blob(blobRef, 0, 16000, signal))

  return (
    <div className="field-section">
      <div>
        <button type="button" className="compact" onClick={() => setOpened(!opened)}>
          {opened ? m.inspector.hideRawRecord : m.inspector.readFullRawRecord}
        </button>
      </div>
      {opened &&
        (first.data ? (
          <PagedText initial={first.data} read={offset => api.blob(blobRef, offset)}>
            {text => <pre className="code-block">{text}</pre>}
          </PagedText>
        ) : (
          <Notice {...first} loading={m.inspector.loadingRawBlob} />
        ))}
    </div>
  )
}

function MessageCard({
  msg,
  path,
  uri,
  annotate,
}: {
  msg: Message | ResponseMessage
  path: string
  uri: string
  annotate: Annotate
}) {
  const { m } = useI18n()
  const response = 'reasoning_content' in msg
  const thinking = response ? msg.reasoning_content : msg.thinking
  const [expanded, setExpanded] = useState(false)
  const content = printable(msg.content)
  const ref = useRef<HTMLPreElement>(null)
  const selection = useRef('')
  const rawRole = msg.role === null ? null : printable(msg.role)
  const displayRole = rawRole === null ? m.inspector.unobservedRole : m.inspector.roleLabel(rawRole)
  const roleLabel = response ? m.inspector.responseRole(displayRole) : displayRole
  const entryClass = response
    ? 'role-response'
    : rawRole === 'tool'
      ? 'role-tool'
      : rawRole === 'assistant'
        ? 'role-assistant'
        : ''

  return (
    <article className={'message-entry ' + entryClass}>
      <div className="message-head">
        <span className="message-role">{roleLabel}</span>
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

      {(msg.content !== null || (thinking === null && msg.tool_calls === null)) && (
        <pre className="message-body" ref={ref}>
          {expanded || content.length <= 600 ? content : content.slice(0, 600) + '...'}
        </pre>
      )}

      {msg.content !== null && content.length > 600 && (
        <div>
          <button type="button" className="compact quiet" onClick={() => setExpanded(!expanded)}>
            {expanded ? m.inspector.collapseMessage : m.inspector.expandMessage}
          </button>
        </div>
      )}

      {!response && msg.tool_call_id !== null && (
        <div className="muted">
          {m.inspector.toolCallId} <code className="mono">{printable(msg.tool_call_id)}</code>
        </div>
      )}

      {thinking !== null && (
        <details className="message-details thinking-details" open={response}>
          <summary>{m.inspector.thinkingReasoning}</summary>
          <pre className="code-block">{printable(thinking)}</pre>
        </details>
      )}

      {msg.tool_calls !== null && (
        <details className="message-details" open={response && msg.content === null}>
          <summary>{m.inspector.toolCalls}</summary>
          {(Array.isArray(msg.tool_calls) ? msg.tool_calls : [msg.tool_calls]).map((call, i) => (
            <pre className="code-block" key={i}>
              {printable(call)}
            </pre>
          ))}
        </details>
      )}

      {response && msg.raw_blob_ref && <RawBlob blobRef={msg.raw_blob_ref} />}
    </article>
  )
}

function Messages({ d, annotate }: { d: SpanDetail; annotate: Annotate }) {
  const { m } = useI18n()
  const history = d.messages
  const response = d.response_message
  const hasResponse =
    response.content !== null ||
    response.reasoning_content !== null ||
    response.tool_calls !== null ||
    response.raw_blob_ref !== null

  return (
    <div className="message-stream">
      {hasResponse && (
        <MessageCard
          msg={response}
          path="response_message"
          uri={d.meta.uri}
          annotate={annotate}
        />
      )}

      <details className="history-accordion" open={!hasResponse}>
        <summary>
          <span>{m.inspector.messageHistory}</span>
          <span className="count-text">{history.total_count}</span>
        </summary>

        <div className="history-accordion-body">
          {history.items.map((mItem, i) => (
            <MessageCard
              key={i}
              msg={mItem}
              path={'messages[' + i + ']'}
              uri={d.meta.uri}
              annotate={annotate}
            />
          ))}

          {!history.total_count && <p className="muted">{m.inspector.noHistoryItems}</p>}

          {history.truncated && (
            <div className="callout info-callout">
              <div>
                <span>{m.inspector.historyTruncated}</span>
                {history.raw_blob_ref && (
                  <div style={{ marginTop: 8 }}>
                    <RawBlob blobRef={history.raw_blob_ref} />
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      </details>

      {!hasResponse && (
        <MessageCard
          msg={response}
          path="response_message"
          uri={d.meta.uri}
          annotate={annotate}
        />
      )}
    </div>
  )
}

function ToolUse({ d }: { d: SpanDetail }) {
  const { m } = useI18n()
  const io = d.tool_io
  const status: 'error' | 'ok' | 'unobserved' =
    io.is_error === true || d.meta.status === 'error' || d.meta.status === 'timeout'
      ? 'error'
      : io.is_error === false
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
          .detail(d.meta.uri, offset)
          .then(next => (key === 'tools_schema' ? next.tools_schema : next.tool_io[key]))

  return (
    <>
      <Facts
        items={[
          [m.inspector.toolName, io.tool_name],
          [m.inspector.callId, io.call_id],
          [m.inspector.duration, ms(d.meta.duration_ms)],
          [
            m.inspector.status,
            <span
              className={
                status === 'ok'
                  ? 'delta-positive'
                  : status === 'error'
                    ? 'delta-negative'
                    : 'muted'
              }
            >
              {statusLabel}
            </span>,
          ],
        ]}
      />

      {io.error_traceback !== null && (
        <Traceback uri={d.meta.uri} initial={io.error_traceback} limit={io.raw_result.limit} />
      )}

      <FieldBlock
        title={m.inspector.arguments}
        initial={io.raw_arguments}
        read={offset => load(io.raw_arguments, offset, 'raw_arguments')}
      />
      <FieldBlock
        title={m.inspector.result}
        initial={io.raw_result}
        read={offset => load(io.raw_result, offset, 'raw_result')}
      />
      {d.tools_schema.text !== null && (
        <FieldBlock
          title={m.inspector.toolSchema}
          initial={d.tools_schema}
          read={offset => load(d.tools_schema, offset, 'tools_schema')}
        />
      )}
    </>
  )
}

function Traceback({ uri, initial, limit }: { uri: string; initial: string; limit: number }) {
  const { m } = useI18n()
  const [trace, setTrace] = useState(initial)
  const [offset, setOffset] = useState(limit)
  const [more, setMore] = useState(Array.from(initial).length >= limit)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  return (
    <div className="traceback-box">
      <div className="field-section-head">
        <h4>
          <TriangleAlert size={15} />
          {m.inspector.errorTraceback}
        </h4>
        <CopyButton
          value={trace}
          label={more ? m.common.copyLoaded : m.inspector.copyTraceback}
        />
      </div>
      <pre>{trace}</pre>
      {more && (
        <div>
          <button
            type="button"
            className="compact"
            disabled={busy}
            onClick={async () => {
              setBusy(true)
              setError('')
              try {
                const next = (await api.detail(uri, offset, limit)).tool_io.error_traceback ?? ''
                setTrace(old => old + next)
                setOffset(offset + limit)
                setMore(Array.from(next).length >= limit)
              } catch (e) {
                setError(errorText(e))
              } finally {
                setBusy(false)
              }
            }}
          >
            {busy ? m.common.loading : m.common.loadMore}
          </button>
        </div>
      )}
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}
    </div>
  )
}

function NetworkUsage({ d }: { d: SpanDetail }) {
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

  // A ledger can have been ingested with default redaction disabled.
  // An oversized header map is a text fragment, which cannot be safely masked by key.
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
    <>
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
          [m.inspector.ttft, ms(n.ttft_ms)],
          [m.inspector.generation, ms(n.generation_ms)],
          [m.inspector.totalDuration, ms(n.duration_ms)],
          [m.inspector.providerCost, usd(n.provider_cost_usd)],
        ]}
      />

      <div className="field-section">
        <div className="field-section-head">
          <h3>{m.inspector.tokenBreakdown}</h3>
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

      {(
        [
          [m.inspector.samplingParams, n.sampling_params],
          [m.inspector.requestHeadersRedacted, headers],
          [m.inspector.rawError, n.raw_error],
        ] as const
      ).map(([k, v]) => (
        <div className="field-section" key={k}>
          <h4>{k}</h4>
          <pre className="code-block">{printable(v)}</pre>
        </div>
      ))}
    </>
  )
}

type InspectorTab = 'system_prompt' | 'messages' | 'tool_use' | 'network_usage' | 'extra'

export default function FourDimInspector({
  span,
  annotate,
  onClose,
}: {
  span: Span
  annotate: Annotate
  onClose?: () => void
}) {
  const { m } = useI18n()
  const extra = span.span_type !== 'llm_call' && span.span_type !== 'tool_call'
  const [tab, setTab] = useState<InspectorTab>(
    extra ? 'extra' : span.span_type === 'tool_call' ? 'tool_use' : 'messages',
  )
  const data = useLoad(span.uri, signal => api.detail(span.uri, 0, 16000, signal))
  const d = data.data

  const tabs: InspectorTab[] = [
    ...(extra ? (['extra'] as const) : []),
    'messages',
    'tool_use',
    'system_prompt',
    'network_usage',
  ]
  const extraLabel = m.inspector.extraPayload(m.spanTypes[span.span_type])

  return (
    <section className="sheet inspector-sheet" aria-label={m.inspector.aria}>
      <div className="inspector-top">
        <div className="inspector-title-row">
          <h2>
            {spanName(span, m.spanTypes)}
            <span className="count-text" title={ms(span.duration_ms)}>
              {m.spanTypes[span.span_type]} · {m.common.turn(span.turn_idx)} ·{' '}
              {fmtDuration(span.duration_ms)}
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

      <div className="underline-tabs" role="tablist" aria-label={m.inspector.dimensionsAria}>
        {tabs.map(v => (
          <button
            key={v}
            type="button"
            role="tab"
            aria-selected={tab === v}
            onClick={() => setTab(v)}
          >
            {v === 'extra' ? extraLabel : m.inspector.tabs[v]}
            {v === 'system_prompt' && span.prompt_changed && (
              <span className="tab-dot" title={m.waterfall.promptChanged} />
            )}
          </button>
        ))}
      </div>

      <div className="inspector-body">
        {!d ? (
          <Notice {...data} loading={m.inspector.loadingDetails} />
        ) : tab === 'system_prompt' ? (
          <Prompt d={d} />
        ) : tab === 'messages' ? (
          <Messages d={d} annotate={annotate} />
        ) : tab === 'tool_use' ? (
          <ToolUse d={d} />
        ) : tab === 'network_usage' ? (
          <NetworkUsage d={d} />
        ) : (
          <div className="field-section">
            <h3>{extraLabel}</h3>
            <pre className="code-block">{printable(d.extra)}</pre>
          </div>
        )}
      </div>
    </section>
  )
}
