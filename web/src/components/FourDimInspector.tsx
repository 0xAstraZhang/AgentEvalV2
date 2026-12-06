import { useRef, useState, type ReactNode } from 'react'
import Markdown from 'react-markdown'
import { Plus, TriangleAlert } from 'lucide-react'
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
  ms,
  Notice,
  num,
  pct,
  printable,
  spanName,
  spanTypeLabels,
  usd,
  useLoad,
} from './shared'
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
  const [page, setPage] = useState(initial)
  const [text, setText] = useState(initial.text)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  return (
    <>
      {children(text, !page.truncated)}
      {page.truncated && (
        <div className="paging-bar">
          <span>
            Loaded {num(page.next_offset)} of {num(page.total_chars)} characters
          </span>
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
            {busy ? 'Loading...' : 'Load more'}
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
  return (
    <PagedText initial={initial} read={read}>
      {(text, complete) => (
        <div className="field-section">
          <div className="field-section-head">
            <h4>{title}</h4>
            {text !== null && <CopyButton value={text} label={complete ? 'Copy' : 'Copy loaded'} />}
          </div>
          <pre className="code-block">{formatText(text, complete)}</pre>
        </div>
      )}
    </PagedText>
  )
}

function Prompt({ d }: { d: SpanDetail }) {
  const [view, setView] = useState<'Rendered' | 'Raw' | 'Turn diff'>('Rendered')
  const p = d.system_prompt
  const diff = p.diff

  return (
    <>
      <div className="segmented" role="group" aria-label="System prompt view mode">
        {(['Rendered', 'Raw', 'Turn diff'] as const).map(v => (
          <button
            key={v}
            type="button"
            aria-pressed={view === v}
            onClick={() => setView(v)}
          >
            {v}
          </button>
        ))}
      </div>

      {p.inherited_from_uri && (
        <div className="callout info-callout">
          <span>
            Inherited from <code className="mono">{p.inherited_from_uri}</code>
          </span>
        </div>
      )}

      {view === 'Turn diff' ? (
        !diff ? (
          <div className="empty-state">No preceding LLM prompt available for comparison.</div>
        ) : diff.changed === null ? (
          <p className="prose">{diff.reason}</p>
        ) : (
          <>
            <div className="callout info-callout">
              <span>
                Compared with <code className="mono">{diff.previous_uri}</code>
              </span>
            </div>
            {!diff.changed ? (
              <p className="muted">No prompt changes since previous LLM call.</p>
            ) : (
              <PagedText
                initial={diff}
                read={async offset => {
                  const next = (await api.detail(d.meta.uri, offset)).system_prompt.diff
                  if (!next || next.changed === null) {
                    throw new Error('The prompt comparison is no longer available.')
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
              <div className="empty-state">System prompt not observed for this span.</div>
            ) : view === 'Raw' ? (
              <pre className="code-block">{text}</pre>
            ) : (
              <div className="markdown">
                <Markdown
                  skipHtml
                  components={{
                    img: ({ alt }) => <span>{alt || 'Image'}</span>,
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
  const [opened, setOpened] = useState(false)
  const first = useLoad(opened ? blobRef : null, signal => api.blob(blobRef, 0, 16000, signal))

  return (
    <div className="field-section">
      <div>
        <button type="button" className="compact" onClick={() => setOpened(!opened)}>
          {opened ? 'Hide raw record' : 'Read full raw record'}
        </button>
      </div>
      {opened &&
        (first.data ? (
          <PagedText initial={first.data} read={offset => api.blob(blobRef, offset)}>
            {text => <pre className="code-block">{text}</pre>}
          </PagedText>
        ) : (
          <Notice {...first} loading="Loading raw blob..." />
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
  const response = 'reasoning_content' in msg
  const thinking = response ? msg.reasoning_content : msg.thinking
  const [expanded, setExpanded] = useState(false)
  const content = printable(msg.content)
  const ref = useRef<HTMLPreElement>(null)
  const selection = useRef('')
  const role = msg.role === null ? 'Unobserved role' : printable(msg.role)
  const roleLabel = response ? `Response (${role})` : role.charAt(0).toUpperCase() + role.slice(1)
  const entryClass = response
    ? 'role-response'
    : role === 'tool'
      ? 'role-tool'
      : role === 'assistant'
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
          Annotate
        </button>
      </div>

      <pre className="message-body" ref={ref}>
        {expanded || content.length <= 600 ? content : content.slice(0, 600) + '...'}
      </pre>

      {content.length > 600 && (
        <div>
          <button type="button" className="compact quiet" onClick={() => setExpanded(!expanded)}>
            {expanded ? 'Collapse message' : 'Expand full message'}
          </button>
        </div>
      )}

      {!response && msg.tool_call_id !== null && (
        <div className="muted">
          Tool call ID: <code className="mono">{printable(msg.tool_call_id)}</code>
        </div>
      )}

      {thinking !== null && (
        <details className="message-details">
          <summary>Thinking / reasoning</summary>
          <pre className="code-block">{printable(thinking)}</pre>
        </details>
      )}

      {msg.tool_calls !== null && (
        <details className="message-details">
          <summary>Tool calls</summary>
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
  const history = d.messages
  const response = d.response_message

  return (
    <div className="message-stream">
      <h3>
        Message history <span className="count-text">{history.total_count}</span>
      </h3>

      {history.items.map((m, i) => (
        <MessageCard
          key={i}
          msg={m}
          path={'messages[' + i + ']'}
          uri={d.meta.uri}
          annotate={annotate}
        />
      ))}

      {!history.total_count && <p className="muted">No recorded history items.</p>}

      {history.truncated && (
        <div className="callout info-callout">
          <div>
            <span>History preview truncated.</span>
            {history.raw_blob_ref && (
              <div style={{ marginTop: 8 }}>
                <RawBlob blobRef={history.raw_blob_ref} />
              </div>
            )}
          </div>
        </div>
      )}

      <MessageCard msg={response} path="response_message" uri={d.meta.uri} annotate={annotate} />
    </div>
  )
}

function ToolUse({ d }: { d: SpanDetail }) {
  const io = d.tool_io
  const status =
    io.is_error === true || d.meta.status === 'error' || d.meta.status === 'timeout'
      ? 'Error'
      : io.is_error === false
        ? 'OK'
        : 'Unobserved'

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
          ['Tool name', io.tool_name],
          ['Call ID', io.call_id],
          ['Duration', ms(d.meta.duration_ms)],
          [
            'Status',
            <span
              className={
                status === 'OK'
                  ? 'delta-positive'
                  : status === 'Error'
                    ? 'delta-negative'
                    : 'muted'
              }
            >
              {status}
            </span>,
          ],
        ]}
      />

      {io.error_traceback !== null && (
        <Traceback uri={d.meta.uri} initial={io.error_traceback} limit={io.raw_result.limit} />
      )}

      <FieldBlock
        title="Arguments"
        initial={io.raw_arguments}
        read={offset => load(io.raw_arguments, offset, 'raw_arguments')}
      />
      <FieldBlock
        title="Result"
        initial={io.raw_result}
        read={offset => load(io.raw_result, offset, 'raw_result')}
      />
      {d.tools_schema.text !== null && (
        <FieldBlock
          title="Tool schema"
          initial={d.tools_schema}
          read={offset => load(d.tools_schema, offset, 'tools_schema')}
        />
      )}
    </>
  )
}

function Traceback({ uri, initial, limit }: { uri: string; initial: string; limit: number }) {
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
          Error traceback
        </h4>
        <CopyButton value={trace} label={more ? 'Copy loaded' : 'Copy traceback'} />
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
            {busy ? 'Loading...' : 'Load more'}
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
  const n = d.network_usage
  const tokens = [
    ['Input', n.input_tokens],
    ['Cached input', n.cached_input_tokens],
    ['Cache write', n.cache_write_tokens],
    ['Output', n.output_tokens],
    ['Reasoning', n.reasoning_tokens],
  ] as const
  const largest = Math.max(1, ...tokens.map(([, v]) => v ?? 0))

  // A ledger can have been ingested with default redaction disabled.
  // An oversized header map is a text fragment, which cannot be safely masked by key.
  const headers =
    typeof n.request_headers === 'string'
      ? 'Header preview truncated'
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
          ['Endpoint', n.endpoint],
          ['Requested model', n.model],
          ['Response model', n.response_model],
          [
            'HTTP status',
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
          ['Response received', n.response_received === null ? '-' : String(n.response_received)],
          ['Retry attempt', num(n.retry_attempt)],
          ['TTFT', ms(n.ttft_ms)],
          ['Generation', ms(n.generation_ms)],
          ['Total duration', ms(n.duration_ms)],
          ['Provider cost', usd(n.provider_cost_usd)],
        ]}
      />

      <div className="field-section">
        <div className="field-section-head">
          <h3>Token and cache breakdown</h3>
          <span className="count-text tabular">Cache hit rate: {pct(n.cache_hit_rate)}</span>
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
          ['Sampling parameters', n.sampling_params],
          ['Request headers (redacted)', headers],
          ['Raw error', n.raw_error],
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

export default function FourDimInspector({ span, annotate }: { span: Span; annotate: Annotate }) {
  const extra = span.span_type !== 'llm_call' && span.span_type !== 'tool_call'
  const [tab, setTab] = useState(
    extra ? 'Extra' : span.span_type === 'tool_call' ? 'Tool use' : 'System prompt',
  )
  const data = useLoad(span.uri, signal => api.detail(span.uri, 0, 16000, signal))
  const d = data.data

  const tabs = [
    'System prompt',
    'Messages',
    'Tool use',
    'Network & usage',
    ...(extra ? ['Extra'] : []),
  ] as const

  return (
    <section className="sheet" aria-label="Span inspector">
      <div className="inspector-top">
        <div className="inspector-title-row">
          <h2>
            {spanName(span)}
            <span className="count-text">
              {spanTypeLabels[span.span_type]} · Turn {span.turn_idx} · {ms(span.duration_ms)}
            </span>
          </h2>
          <div className="inspector-actions">
            <CopyButton value={span.uri} label="Copy URI" />
            <button
              type="button"
              className="primary compact"
              onClick={() => annotate({ uri: span.uri })}
            >
              <Plus size={14} />
              Annotate
            </button>
          </div>
        </div>
        <div className="inspector-uri-row">
          <code className="mono">{span.uri}</code>
        </div>
      </div>

      <div className="underline-tabs" role="tablist" aria-label="Span detail dimensions">
        {tabs.map(v => (
          <button
            key={v}
            type="button"
            role="tab"
            aria-selected={tab === v}
            onClick={() => setTab(v)}
          >
            {v === 'Extra' ? `${spanTypeLabels[span.span_type]} payload` : v}
          </button>
        ))}
      </div>

      <div className="inspector-body">
        {!d ? (
          <Notice {...data} loading="Loading span details..." />
        ) : tab === 'System prompt' ? (
          <Prompt d={d} />
        ) : tab === 'Messages' ? (
          <Messages d={d} annotate={annotate} />
        ) : tab === 'Tool use' ? (
          <ToolUse d={d} />
        ) : tab === 'Network & usage' ? (
          <NetworkUsage d={d} />
        ) : (
          <div className="field-section">
            <h3>{spanTypeLabels[span.span_type]} payload</h3>
            <pre className="code-block">{printable(d.extra)}</pre>
          </div>
        )}
      </div>
    </section>
  )
}
