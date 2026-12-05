import { useRef, useState, type ReactNode } from 'react'
import Markdown from 'react-markdown'
import { Braces, Code2, FileText, MessagesSquare, Network, Plus, ScanLine, Terminal, TriangleAlert } from 'lucide-react'
import { api } from '../api/client'
import type { BlobPage, FieldPage, Json, Message, ResponseMessage, Span, SpanDetail, TextPage } from '../api/types'
import { CopyButton, errorText, Facts, ms, Notice, num, pct, printable, usd, useLoad } from './shared'
import type { NoteDraft } from './AnnotationPanel'

type Annotate = (draft: NoteDraft) => void
type PageReader = (offset: number) => Promise<TextPage>
function PagedText({ initial, read, children }: {
  initial: TextPage;
  read: PageReader;
  children: (text: string | null, complete: boolean) => ReactNode
}) {
  const [page, setPage] = useState(initial)
  const [text, setText] = useState(initial.text)
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  return <>
    {children(text, !page.truncated)}
    {page.truncated && <div className="paging">
      <span>{num(page.next_offset)} / {num(page.total_chars)} characters</span>
      <button
        disabled={busy}
        onClick={async () => {
          if (page.next_offset === null || busy) return
          setBusy(true);
          setError('')
          try {
            const next = await read(page.next_offset);
            setText(old => (old ?? '') + (next.text ?? ''));
            setPage(next)
          }
          catch (e) { setError(errorText(e)) } finally { setBusy(false) }
        }}
      >
        {busy ? 'Loading…' : 'Load more'}
      </button>
    </div>}
    {error && <p className="error" role="alert">{error}</p>}
  </>
}
function formatText(raw: string | null, complete: boolean) {
  if (raw === null) return '—'
  if (complete) {
    try {
      const value: Json = JSON.parse(raw);
      if (value !== null && typeof value === 'object') return JSON.stringify(value, null, 2)
    }
    catch { /* Plain text is valid tool I/O. */ }
  }
  return raw
}
function FieldBlock({ title, initial, read }: { title: string; initial: FieldPage; read: PageReader }) {
  return <PagedText initial={initial} read={read}>
    {(text, complete) => <div className="inspect-field">
      <div className="section-head">
        <h4>{title}</h4>
        {text !== null && <CopyButton value={text} label={complete ? 'Copy' : 'Copy loaded'} />}
      </div>
      <pre>{formatText(text, complete)}</pre>
    </div>}
  </PagedText>
}
function Prompt({ d }: { d: SpanDetail }) {
  const [view, setView] = useState('Rendered')
  const p = d.system_prompt, diff = p.diff
  return <>
    <div className="segmented">
      {['Rendered', 'Raw', 'Turn diff'].map(v => <button key={v} aria-pressed={view === v} onClick={() => setView(v)}>{v}</button>)}
    </div>
    {p.inherited_from_uri && <p className="inherited">Inherited from <code>{p.inherited_from_uri}</code></p>}
    {view === 'Turn diff' ? !diff ? <div className="blank">No preceding LLM prompt for comparison.</div> : diff.changed === null ? <p>{diff.reason}</p> : <>
      <div className="inherited">Compared with <code>{diff.previous_uri}</code></div>
      {!diff.changed ? <p>No prompt changes.</p> :
        <PagedText
          initial={diff}
          read={async offset => {
            const next = (await api.detail(d.meta.uri, offset)).system_prompt.diff
            if (!next || next.changed === null) throw new Error('The prompt comparison is no longer available.')
            return next
          }}
        >
          {text => <pre className="prompt-diff">
            {text?.split('\n').map((l, i) =>
              <span
                key={i}
                className={l.startsWith('+') ? 'added' : l.startsWith('-') ? 'removed' : l.startsWith('@@') ? 'hunk' : ''}
              >
                {l || ' '}
              </span>)}
          </pre>}
        </PagedText>}
    </>
      : <PagedText initial={p} read={offset => api.blob(p.ref!, offset)}>
        {text => text === null ? <div className="blank">System prompt unobserved.</div> :
          view === 'Raw' ? <pre className="code-box">{text}</pre> : <div className="markdown">
            <Markdown
              skipHtml
              components={{
                img: ({ alt }) => <span>{alt || 'Image'}</span>,
                a: ({ children }) => <span className="mint">{children}</span>,
              }}
            >
              {text}
            </Markdown>
          </div>}
      </PagedText>}
  </>
}
function RawBlob({ blobRef }: { blobRef: string }) {
  const [opened, setOpened] = useState(false)
  const first = useLoad(opened ? blobRef : null, signal => api.blob(blobRef, 0, 16000, signal))
  return <>
    <button className="compact" onClick={() => setOpened(!opened)}>
      {opened ? 'Hide raw record' : 'Read full raw record'}
    </button>
    {opened && (first.data ? <PagedText initial={first.data} read={offset => api.blob(blobRef, offset)}>
      {text => <pre>{text}</pre>}
    </PagedText> : <Notice {...first} />)}
  </>
}
function MessageCard({ msg, path, uri, annotate }: { msg: Message | ResponseMessage; path: string; uri: string; annotate: Annotate }) {
  const response = 'reasoning_content' in msg
  const thinking = response ? msg.reasoning_content : msg.thinking
  const [expanded, setExpanded] = useState(false)
  const content = printable(msg.content)
  const ref = useRef<HTMLPreElement>(null)
  const selection = useRef('')
  const role = msg.role === null ? 'Unobserved role' : printable(msg.role)
  return <article className={'message ' + (response ? 'response' : role === 'tool' ? 'tool-message' : '')}>
    <div className="section-head">
      <h4>{response && 'Response · '}{role}</h4>
      <button
        className="compact"
        onMouseDown={() => {
          const range = window.getSelection()
          selection.current = ref.current?.contains(range?.anchorNode ?? null) && ref.current.contains(range?.focusNode ?? null) ? range?.toString() ?? '' : ''
        }}
        onClick={() => annotate({ uri, field: path + '.content', snippet: selection.current || (msg.content === null ? '' : content.slice(0, 600)) })}
      >
        <Plus size={12} />Annotate</button>
    </div>
    <pre ref={ref}>{expanded || content.length <= 600 ? content : content.slice(0, 600) + '…'}</pre>
    {content.length > 600 && <button className="compact" onClick={() => setExpanded(!expanded)}>
      {expanded ? 'Collapse message' : 'Expand message'}
    </button>}
    {!response && msg.tool_call_id !== null && <code>Tool call ID · {printable(msg.tool_call_id)}</code>}
    {thinking !== null && <details><summary>Thinking / Reasoning</summary><pre>{printable(thinking)}</pre></details>}
    {msg.tool_calls !== null && <details>
      <summary>Tool calls</summary>
      {(Array.isArray(msg.tool_calls) ? msg.tool_calls : [msg.tool_calls]).map((call, i) =>
        <pre className="code-box" key={i}>{printable(call)}</pre>)}
    </details>}
    {response && msg.raw_blob_ref && <RawBlob blobRef={msg.raw_blob_ref} />}
  </article>
}
function Messages({ d, annotate }: { d: SpanDetail; annotate: Annotate }) {
  const history = d.messages, response = d.response_message
  return <>
    <h3>Message history <span className="count">{history.total_count}</span></h3>
    {history.items.map((m, i) => <MessageCard key={i} msg={m} path={'messages[' + i + ']'} uri={d.meta.uri} annotate={annotate} />)}
    {!history.total_count && <p className="muted">No recorded history items.</p>}
    {history.truncated && <div className="inherited">History preview truncated. {history.raw_blob_ref && <RawBlob blobRef={history.raw_blob_ref} />}
    </div>}
    <MessageCard msg={response} path="response_message" uri={d.meta.uri} annotate={annotate} />
  </>
}
function ToolUse({ d }: { d: SpanDetail }) {
  const io = d.tool_io
  const status = io.is_error === true || d.meta.status === 'error' || d.meta.status === 'timeout' ? 'ERROR' : io.is_error === false ? 'OK' : 'UNOBSERVED'
  const load = (page: BlobPage, offset: number, key: 'raw_arguments' | 'raw_result' | 'tools_schema') => page.ref ? api.blob(page.ref, offset)
    : api.detail(d.meta.uri, offset).then(next => key === 'tools_schema' ? next.tools_schema : next.tool_io[key])
  return <>
    <Facts
      items={[['Tool name', io.tool_name], ['Call ID', io.call_id], ['Duration', ms(d.meta.duration_ms)], ['Status', <span className={'badge ' + (status === 'OK' ? 'PASS' : status === 'ERROR' ? 'FAIL' : '')}>
        {status}
      </span>]]}
    />
    {io.error_traceback !== null && <Traceback uri={d.meta.uri} initial={io.error_traceback} limit={io.raw_result.limit} />}
    {(['raw_arguments', 'raw_result'] as const).map(key => <FieldBlock key={key} title={key} initial={io[key]} read={offset => load(io[key], offset, key)} />)}
    {d.tools_schema.text !== null && <FieldBlock
      title="Tool schema"
      initial={d.tools_schema}
      read={offset => load(d.tools_schema, offset, 'tools_schema')}
    />}
  </>
}
function Traceback({ uri, initial, limit }: { uri: string; initial: string; limit: number }) {
  const [trace, setTrace] = useState(initial), [offset, setOffset] = useState(limit)
  const [more, setMore] = useState(Array.from(initial).length >= limit), [busy, setBusy] = useState(false), [error, setError] = useState('')
  return <div className="traceback">
    <div className="section-head">
      <h4><TriangleAlert size={14} />Error traceback</h4>
      <CopyButton value={trace} label={more ? 'Copy loaded traceback' : 'Copy Traceback'} />
    </div>
    <pre>{trace}</pre>
    {more && <button
      disabled={busy}
      onClick={async () => {
        setBusy(true);
        setError('')
        try {
          const next = (await api.detail(uri, offset, limit)).tool_io.error_traceback ?? ''
          setTrace(old => old + next);
          setOffset(offset + limit);
          setMore(Array.from(next).length >= limit)
        }
        catch (e) { setError(errorText(e)) } finally { setBusy(false) }
      }}
    >Load more</button>}
    {error && <p role="alert">{error}</p>}
  </div>
}
function NetworkUsage({ d }: { d: SpanDetail }) {
  const n = d.network_usage
  const tokens = [['Input', n.input_tokens], ['Cached input', n.cached_input_tokens], ['Cache write', n.cache_write_tokens], ['Output', n.output_tokens], ['Reasoning', n.reasoning_tokens]] as const
  const largest = Math.max(1, ...tokens.map(([, v]) => v ?? 0))
  // A ledger can have been ingested with default redaction disabled.
  // An oversized header map is a text fragment, which cannot be safely masked by key.
  const headers = typeof n.request_headers === 'string' ? 'Header preview truncated' :
    n.request_headers && Object.fromEntries(Object.entries(n.request_headers).map(([name, value]) => [
      name, /^(authorization|proxy-authorization|x-api-key|api-key|cookie|set-cookie|x-auth-token)$/i.test(name) ? '[REDACTED]' : value,
    ]))
  return <>
    <Facts
      items={[['Endpoint', n.endpoint], ['Requested model', n.model], ['Response model', n.response_model],
      ['HTTP status', <span className={'badge ' + (n.http_status === null ? '' : n.http_status >= 400 ? 'FAIL' : 'PASS')}>
        {num(n.http_status)}
      </span>],
      ['Response received', n.response_received === null ? '—' : String(n.response_received)], ['Retry attempt', num(n.retry_attempt)],
      ['TTFT', ms(n.ttft_ms)], ['Generation', ms(n.generation_ms)], ['Total duration', ms(n.duration_ms)], ['Provider cost', usd(n.provider_cost_usd)]]}
    />
    <h3>Token &amp; cache breakdown</h3>
    <div className="token-chart">
      {tokens.map(([k, v]) => <div key={k}>
        <span>{k}</span>
        <div>{v !== null && <i style={{ width: v / largest * 100 + '%' }} />}</div>
        <b>{num(v)}</b>
      </div>)}
    </div>
    <p className="inherited">Cache hit rate <b>{pct(n.cache_hit_rate)}</b></p>
    {([['Sampling parameters', n.sampling_params], ['Request headers · redacted', headers], ['Raw error', n.raw_error]] as const).map(([k, v]) => <div className="inspect-field" key={k}><h4>{k}</h4><pre>{printable(v)}</pre></div>)}
  </>
}
export default function FourDimInspector({ span, annotate }: { span: Span; annotate: Annotate }) {
  const extra = span.span_type !== 'llm_call' && span.span_type !== 'tool_call'
  const [tab, setTab] = useState(extra ? 'Extra / Retrieval' : span.span_type === 'tool_call' ? 'Tool Use' : 'System Prompt')
  const data = useLoad(span.uri, signal => api.detail(span.uri, 0, 16000, signal))
  const d = data.data
  const tabs = [['System Prompt', FileText], ['Messages', MessagesSquare], ['Tool Use', Terminal], ['Network & Usage', Network], ...(extra ? [['Extra / Retrieval', Braces] as const] : [])] as const
  return <section className="panel inspector">
    <div className="section-head">
      <h2><ScanLine />Span inspector</h2>
      <span className="badge">{span.span_type}</span>
    </div>
    <div className="inspector-uri">
      <code>{span.uri}</code>
      <CopyButton value={span.uri} label="Copy URI" />
      <button className="primary compact" onClick={() => annotate({ uri: span.uri })}>
        <Plus size={13} />Annotate</button>
    </div>
    <div className="inspect-tabs">
      {tabs.map(([v, Icon]) => <button key={v} aria-pressed={tab === v} onClick={() => setTab(v)}><Icon size={14} />{v}</button>)}
    </div>
    <div className="inspect-content">
      {!d ? <Notice {...data} /> : tab === 'System Prompt' ? <Prompt d={d} /> : tab === 'Messages' ? <Messages d={d} annotate={annotate} />
        : tab === 'Tool Use' ? <ToolUse d={d} /> : tab === 'Network & Usage' ? <NetworkUsage d={d} /> : <><h3><Code2 />{span.span_type} payload</h3><pre className="code-box">{printable(d.extra)}</pre></>}
    </div>
  </section>
}
