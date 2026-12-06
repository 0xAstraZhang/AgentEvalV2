import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { AlertCircle, Check, Copy, LoaderCircle, X } from 'lucide-react'
import type { Interval, Json, Outcome, Span, SpanKind } from '../api/types'
import { useI18n } from '../i18n'

export const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e))

export const num = (v: number | null, precision = 2) =>
  v === null ? '-' : v.toLocaleString('en-US', { maximumFractionDigits: precision })

export const pct = (v: number | null) => (v === null ? '-' : num(v * 100, 1) + '%')

export const ms = (v: number | null) => (v === null ? '-' : num(v) + ' ms')

export const fmtDuration = (v: number | null) => {
  if (v === null) return '-'
  if (v < 1000) return `${Math.round(v)} ms`
  const sec = v / 1000
  if (sec < 60) return `${sec >= 10 ? sec.toFixed(1) : sec.toFixed(2)} s`
  const mins = Math.floor(sec / 60)
  const rem = Math.round(sec % 60)
  return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`
}

export const fmtCompactNum = (v: number | null) => {
  if (v === null) return '-'
  const abs = Math.abs(v)
  if (abs >= 1_000_000) return (v / 1_000_000).toFixed(2).replace(/\.?0+$/, '') + 'M'
  if (abs >= 1_000) return (v / 1_000).toFixed(1).replace(/\.0$/, '') + 'K'
  return num(v, 0)
}

export const singleLine = (s: string | null | undefined) =>
  s ? s.replace(/\s+/g, ' ').trim() : ''

export const usd = (v: number | null) => (v === null ? '-' : '$' + num(v, 6))

export const printable = (v: Json) =>
  v === null ? '-' : typeof v === 'string' ? v : JSON.stringify(v, null, 2)

export const signed = (v: number | null, precision = 2) =>
  v === null ? '-' : (v > 0 ? '+' : '') + num(v, precision)

export const formatInterval = (interval: Interval, fmt: (v: number | null) => string) =>
  interval[0] === null && interval[1] === null ? '-' : `[${fmt(interval[0])}, ${fmt(interval[1])}]`

export const fmtTimestamp = (iso: string | null) => {
  if (!iso) return '-'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (v: number) => String(v).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export const spanName = (span: Span, spanTypes: Record<SpanKind, string>) =>
  span.tool_name || span.model || spanTypes[span.span_type]

export type OpenReader = (trajectoryId: string, spanUri?: string | null) => void

export const isVirgoSession = (sourceFormat: string | null) =>
  sourceFormat === 'virgo_session' || sourceFormat === 'virgo_subagent_session'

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
  loading,
}: {
  error?: string
  retry?: () => void
  loading?: string
}) {
  const { m } = useI18n()
  return (
    <div className={'notice ' + (error ? 'error' : '')} role={error ? 'alert' : 'status'}>
      {error ? <AlertCircle size={16} /> : <LoaderCircle size={16} className="spin" />}
      <span>{error || loading || m.common.loading}</span>
      {error && retry && (
        <button className="compact" onClick={retry}>
          {m.common.retry}
        </button>
      )}
    </div>
  )
}

export function OutcomeBadge({ value }: { value: Outcome | null }) {
  const { m } = useI18n()
  if (!value) return <span className="muted">-</span>
  return (
    <span className={'status-pill tone-' + value}>
      <i className="status-dot" />
      {m.outcomes[value]}
    </span>
  )
}

export function CopyButton({ value, label }: { value: string; label?: string }) {
  const { m } = useI18n()
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle')
  useEffect(() => {
    if (state === 'idle') return
    const timer = window.setTimeout(() => setState('idle'), 2000)
    return () => clearTimeout(timer)
  }, [state])
  const text =
    state === 'copied'
      ? m.common.copied
      : state === 'failed'
        ? m.common.copyFailed
        : (label ?? m.common.copy)
  return (
    <button
      type="button"
      className="compact"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(value)
          setState('copied')
        } catch {
          setState('failed')
        }
      }}
    >
      {state === 'copied' ? <Check size={14} /> : <Copy size={14} />}
      {text}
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
  const { m } = useI18n()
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
        <button
          type="button"
          className="quiet icon-only"
          aria-label={m.common.closeDialog}
          onClick={onClose}
        >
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
