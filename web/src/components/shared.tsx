import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { AlertCircle, Check, Copy, LoaderCircle, X } from 'lucide-react'
import type { Interval, Json, Outcome, Span, SpanKind } from '../api/types'

export const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e))

export const num = (v: number | null, precision = 2) =>
  v === null ? '-' : v.toLocaleString('en-US', { maximumFractionDigits: precision })

export const pct = (v: number | null) => (v === null ? '-' : num(v * 100, 1) + '%')

export const ms = (v: number | null) => (v === null ? '-' : num(v) + ' ms')

export const usd = (v: number | null) => (v === null ? '-' : '$' + num(v, 6))

export const printable = (v: Json) =>
  v === null ? '-' : typeof v === 'string' ? v : JSON.stringify(v, null, 2)

export const signed = (v: number | null, precision = 2) =>
  v === null ? '-' : (v > 0 ? '+' : '') + num(v, precision)

export const formatInterval = (interval: Interval, fmt: (v: number | null) => string) =>
  interval[0] === null && interval[1] === null ? '-' : `[${fmt(interval[0])}, ${fmt(interval[1])}]`

export const outcomeLabels: Record<Outcome, string> = {
  PASS: 'Pass',
  FAIL: 'Fail',
  TIMEOUT: 'Timeout',
  ERROR: 'Error',
  UNSCORED: 'Unscored',
}

export const spanTypeLabels: Record<SpanKind, string> = {
  llm_call: 'LLM call',
  tool_call: 'Tool call',
  retrieval: 'Retrieval',
  subagent: 'Subagent',
  user_sim: 'User sim',
  guardrail: 'Guardrail',
}

export const spanName = (span: Span) =>
  span.tool_name || span.model || spanTypeLabels[span.span_type]

export type OpenReader = (run: string, trial: string, span?: string) => void

// Associate results with their request identity even during the render before effect cleanup.
export function useLoad<T>(key: string | null, read: (signal: AbortSignal) => Promise<T>) {
  const reader = useRef(read)
  reader.current = read
  const [version, setVersion] = useState(0)
  const [result, setResult] = useState<{ key: string; version: number; data?: T; error?: string }>()
  useEffect(() => {
    if (key === null) return
    const controller = new AbortController()
    reader.current(controller.signal).then(
      data => {
        if (!controller.signal.aborted) setResult({ key, version, data })
      },
      e => {
        if (!controller.signal.aborted) setResult({ key, version, error: errorText(e) })
      },
    )
    return () => controller.abort()
  }, [key, version])
  return {
    ...(result?.key === key && result.version === version ? result : {}),
    retry: () => setVersion(v => v + 1),
  }
}

export function Notice({
  error,
  retry,
  loading = 'Loading...',
}: {
  error?: string
  retry?: () => void
  loading?: string
}) {
  return (
    <div className={'notice ' + (error ? 'error' : '')} role={error ? 'alert' : 'status'}>
      {error ? <AlertCircle size={16} /> : <LoaderCircle size={16} className="spin" />}
      <span>{error || loading}</span>
      {error && retry && (
        <button className="compact" onClick={retry}>
          Retry
        </button>
      )}
    </div>
  )
}

export function OutcomeBadge({ value }: { value: Outcome | null }) {
  if (!value) return <span className="muted">-</span>
  return (
    <span className={'status-pill tone-' + value}>
      <i className="status-dot" />
      {outcomeLabels[value]}
    </span>
  )
}

export function CopyButton({ value, label = 'Copy' }: { value: string; label?: string }) {
  const [state, setState] = useState('')
  useEffect(() => {
    if (!state) return
    const timer = window.setTimeout(() => setState(''), 2000)
    return () => clearTimeout(timer)
  }, [state])
  return (
    <button
      type="button"
      className="compact"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(value)
          setState('Copied')
        } catch {
          setState('Copy failed')
        }
      }}
    >
      {state === 'Copied' ? <Check size={14} /> : <Copy size={14} />}
      {state || label}
    </button>
  )
}

export function Modal({
  title,
  onClose,
  children,
}: {
  title: string
  onClose: () => void
  children: ReactNode
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const titleId = useId()
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId}
      onCancel={onClose}
      onClick={e => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="modal-header">
        <h2 id={titleId}>{title}</h2>
        <button type="button" className="quiet icon-only" aria-label="Close dialog" onClick={onClose}>
          <X size={16} />
        </button>
      </div>
      <div className="modal-content">{children}</div>
    </dialog>
  )
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="field">
      <span>{label}</span>
      {children}
    </label>
  )
}

export function Facts({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="facts-grid">
      {items.map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd>{v ?? '-'}</dd>
        </div>
      ))}
    </dl>
  )
}
