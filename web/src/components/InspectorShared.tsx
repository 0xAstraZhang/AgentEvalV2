import { useState, type ReactNode } from 'react'
import Markdown from 'react-markdown'
import { TriangleAlert } from 'lucide-react'
import { api } from '../api/client'
import type { FieldPage, Json, PromptDiff, Span, TextPage } from '../api/types'
import { CopyButton, errorText, Notice, num, useLoad } from './shared'
import { useI18n } from '../i18n'
import type { NoteDraft } from './AnnotationPanel'

export type Annotate = (draft: NoteDraft) => void
export type PageReader = (offset: number) => Promise<TextPage>

export type InspectorSelection =
  | {
      kind: 'system_prompt'
      itemId: string
      spanUri: string | null
      systemPromptRef: string | null
    }
  | {
      kind: 'user_message'
      itemId: string
      spanUri: string | null
      userText: string
      userMessageIndex: number | null
      userTurnNumber: number
    }
  | {
      kind: 'span'
      itemId: string
      span: Span
      userTurnNumber: number
      stepIndex: number
    }

export function isMessageSelection(selection: InspectorSelection): boolean {
  if (selection.kind === 'system_prompt' || selection.kind === 'user_message') return true
  return selection.span.span_type === 'llm_call' || selection.span.span_type === 'user_sim'
}

export function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return '-'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (n: number, len = 2) => String(n).padStart(len, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)}`
}

export function formatFullTimestamp(iso: string | null | undefined): string | undefined {
  if (!iso) return undefined
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (n: number, len = 2) => String(n).padStart(len, '0')
  const local = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)}`
  return `${local} (${iso})`
}

export function formatTps(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '-'
  return `${num(v, 1)} tok/s`
}

export function extractRawCommand(parsed: Json, rawText: string | null): string | null {
  const fromObject = (obj: Json): string | null => {
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return null
    for (const key of ['command', 'cmd']) {
      const value = obj[key]
      if (typeof value === 'string' && value.trim()) return value
    }
    return null
  }
  const direct = fromObject(parsed)
  if (direct !== null) return direct
  if (rawText) {
    try {
      return fromObject(JSON.parse(rawText) as Json)
    } catch {
      return null
    }
  }
  return null
}

function formatJsonObject(raw: string | null, complete: boolean): string | null {
  if (raw === null || !complete) return null
  try {
    const value: Json = JSON.parse(raw)
    if (value !== null && typeof value === 'object') return JSON.stringify(value, null, 2)
  } catch {
    /* Plain text is valid tool I/O. */
  }
  return null
}

export function formatText(raw: string | null, complete: boolean): string {
  if (raw === null) return '-'
  return formatJsonObject(raw, complete) ?? raw
}

export function MarkdownBlock({ text, className = '' }: { text: string; className?: string }) {
  const { m } = useI18n()
  return (
    <div className={'markdown ' + className}>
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

export function PagedText({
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

export function FieldBlock({
  title,
  initial,
  read,
  allowPreview = false,
}: {
  title: string
  initial: FieldPage
  read: PageReader
  allowPreview?: boolean
}) {
  const { m } = useI18n()
  const [mode, setMode] = useState<'rendered' | 'raw'>(() =>
    allowPreview && formatJsonObject(initial.text, !initial.truncated) !== null
      ? 'rendered'
      : 'raw',
  )
  return (
    <PagedText initial={initial} read={read}>
      {(text, complete) => {
        const formattedJson = text !== null ? formatJsonObject(text, complete) : null
        return (
          <div className="field-section">
            <div className="field-section-head">
              <h4>{title}</h4>
              <div className="field-head-actions">
                {allowPreview && text !== null && (
                  <div
                    className="segmented mini-segmented"
                    role="group"
                    aria-label={m.inspector.contentViewAria}
                  >
                    <button
                      type="button"
                      aria-pressed={mode === 'rendered'}
                      onClick={() => setMode('rendered')}
                    >
                      {m.inspector.contentViews.rendered}
                    </button>
                    <button
                      type="button"
                      aria-pressed={mode === 'raw'}
                      onClick={() => setMode('raw')}
                    >
                      {m.inspector.contentViews.raw}
                    </button>
                  </div>
                )}
                {text !== null && (
                  <CopyButton value={text} label={complete ? m.common.copy : m.common.copyLoaded} />
                )}
              </div>
            </div>
            {allowPreview ? (
              mode === 'rendered' && text !== null ? (
                formattedJson !== null ? (
                  <pre className="code-block">{formattedJson}</pre>
                ) : (
                  <div className="rendered-box">
                    <MarkdownBlock text={text} />
                  </div>
                )
              ) : (
                <pre className="code-block">{text ?? '-'}</pre>
              )
            ) : (
              <pre className="code-block">{formatText(text, complete)}</pre>
            )}
          </div>
        )
      }}
    </PagedText>
  )
}

export function RawBlob({ blobRef }: { blobRef: string }) {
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

export function Traceback({ uri, initial, limit }: { uri: string; initial: string; limit: number }) {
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

export function PromptDiffView({ uri, diff }: { uri: string; diff: PromptDiff | null }) {
  const { m } = useI18n()
  if (!diff) return <div className="empty-state">{m.inspector.noPrecedingPrompt}</div>
  if (diff.changed === null) return <p className="prose">{m.inspector.promptDiffReason(diff.reason)}</p>
  return (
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
            const next = (await api.detail(uri, offset)).system_prompt.diff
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
}
