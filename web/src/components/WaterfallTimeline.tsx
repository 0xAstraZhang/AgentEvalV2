import { useEffect, useMemo, useRef, useState } from 'react'
import { ChevronDown, ChevronRight, MessageSquare, Scale } from 'lucide-react'
import type { Annotation, Span, Turn, Waterfall } from '../api/types'
import { ms, spanName } from './shared'
import { useI18n } from '../i18n'

export const hasError = (s: Span) =>
  s.is_error === true ||
  s.error_signature !== null ||
  s.status === 'error' ||
  s.status === 'timeout'

export interface Jump {
  uris: string[]
  sequence: number
}

function spanDepths(turns: Turn[]) {
  const depths = new Map<string, number>()
  const prior = new Map<string, Span>()
  for (const turn of turns) {
    const local = new Map(turn.spans.map(s => [s.span_id, s]))
    for (const s of turn.spans) {
      let parent = s.parent_span_id
      let depth = 0
      const seen = new Set([s.uri])
      while (parent && depth < 6) {
        const ancestor = local.get(parent) ?? prior.get(parent)
        if (!ancestor || seen.has(ancestor.uri)) break
        seen.add(ancestor.uri)
        depth++
        parent = ancestor.parent_span_id
      }
      depths.set(s.uri, depth)
      prior.set(s.span_id, s)
    }
  }
  return depths
}

function Timing({ span: s, total }: { span: Span; total: number }) {
  const { m } = useI18n()
  const scale = (v: number) => Math.max(0, Math.min(100, total > 0 ? (v / total) * 100 : 0))
  const segmented = s.span_type === 'llm_call' && s.ttft_ms !== null && s.generation_ms !== null
  let barClass: string = s.span_type
  if (s.span_type === 'llm_call' && !segmented) barClass = 'llm-total'
  else if (s.span_type !== 'llm_call' && hasError(s)) barClass = 'span-error'

  return (
    <div
      className="timing-track"
      title={m.waterfall.timingTitle(ms(s.rel_start_ms), ms(s.duration_ms))}
    >
      {s.duration_ms !== null && total > 0 && (
        <div
          className={'timing-bar ' + barClass}
          style={{ left: scale(s.rel_start_ms) + '%', width: scale(s.duration_ms) + '%' }}
        >
          {segmented && (
            <div
              className="ttft"
              style={{ width: (s.duration_ms > 0 ? (s.ttft_ms! / s.duration_ms) * 100 : 0) + '%' }}
            />
          )}
        </div>
      )}
    </div>
  )
}

export default function WaterfallTimeline({
  data,
  active,
  jump,
  notes,
  select,
}: {
  data: Waterfall
  active: string | null
  jump: Jump | null
  notes: Annotation[]
  select: (uri: string) => void
}) {
  const { m } = useI18n()
  const [closed, setClosed] = useState<Set<number>>(new Set())
  const [flashed, setFlashed] = useState<string[]>([])
  const list = useRef<HTMLDivElement>(null)
  const depths = useMemo(() => spanDepths(data.turns), [data.turns])

  const hasUnsplitLlm = data.turns.some(t =>
    t.spans.some(s => s.span_type === 'llm_call' && s.duration_ms !== null && s.generation_ms === null),
  )

  const byUri = useMemo(() => {
    const counts = new Map<string, number>()
    for (const n of notes) {
      if (n.span_uri) counts.set(n.span_uri, (counts.get(n.span_uri) ?? 0) + 1)
    }
    return counts
  }, [notes])

  useEffect(() => {
    if (!jump) return
    const targets = new Set(jump.uris)
    setClosed(old => {
      const next = new Set(old)
      for (const t of data.turns) {
        if (t.spans.some(s => targets.has(s.uri))) next.delete(t.turn_idx)
      }
      return next
    })
    setFlashed(jump.uris)
    const frame = requestAnimationFrame(() =>
      list.current
        ?.querySelector<HTMLElement>('[data-uri="' + CSS.escape(jump.uris[0]) + '"]')
        ?.scrollIntoView({ block: 'nearest' }),
    )
    const timer = setTimeout(() => setFlashed([]), 1800)
    return () => {
      cancelAnimationFrame(frame)
      clearTimeout(timer)
    }
  }, [jump, data.turns])

  return (
    <section className="sheet timeline-sheet" aria-label={m.waterfall.aria}>
      <div className="sheet-header">
        <h2>{m.waterfall.title}</h2>
        <span className="count-text mono">{ms(data.timeline.total_duration_ms)}</span>
      </div>

      <div className="timeline-legend">
        <span>
          <i className="type-dot ttft" />
          {m.waterfall.ttft}
        </span>
        <span>
          <i className="type-dot llm_call" />
          {m.waterfall.generation}
        </span>
        {hasUnsplitLlm && (
          <span>
            <i className="type-dot llm-total" />
            {m.waterfall.llmTotal}
          </span>
        )}
        <span>
          <i className="type-dot tool_call" />
          {m.waterfall.tool}
        </span>
        <span>
          <i className="type-dot span-error" />
          {m.waterfall.error}
        </span>
      </div>

      <div className="timeline-list" ref={list}>
        {data.turns.map(t => {
          const isClosed = closed.has(t.turn_idx)
          return (
            <div key={t.turn_idx}>
              <button
                type="button"
                className="turn-toggle"
                aria-expanded={!isClosed}
                onClick={() =>
                  setClosed(old => {
                    const next = new Set(old)
                    if (next.has(t.turn_idx)) next.delete(t.turn_idx)
                    else next.add(t.turn_idx)
                    return next
                  })
                }
              >
                {isClosed ? <ChevronRight size={15} /> : <ChevronDown size={15} />}
                <span className="mono">{m.common.turn(t.turn_idx)}</span>
                <span className="turn-count">{m.common.spansCount(t.spans.length)}</span>
              </button>

              {!isClosed &&
                t.spans.map(s => (
                  <button
                    key={s.uri}
                    type="button"
                    data-uri={s.uri}
                    aria-pressed={s.uri === active}
                    className={
                      'span-row ' +
                      (s.uri === active ? 'active ' : '') +
                      (flashed.includes(s.uri) ? 'flash' : '')
                    }
                    onClick={() => select(s.uri)}
                  >
                    <div
                      className="span-head"
                      style={{ paddingLeft: (depths.get(s.uri) ?? 0) * 12 }}
                    >
                      <i className={'type-dot ' + (hasError(s) ? 'span-error' : s.span_type)} />
                      <span className="span-title">{spanName(s, m.spanTypes)}</span>
                      <span className="span-id">{s.span_id}</span>
                      <span className="span-dur">{ms(s.duration_ms)}</span>
                    </div>

                    <Timing span={s} total={data.timeline.total_duration_ms} />

                    <div className="span-meta">
                      <span>{m.spanTypes[s.span_type]}</span>
                      {s.span_type === 'llm_call' && s.ttft_ms !== null && (
                        <span className="tabular">{m.waterfall.ttftValue(ms(s.ttft_ms))}</span>
                      )}
                      {hasError(s) && <span className="span-signal-err">{m.waterfall.error}</span>}
                      {s.retry_attempt !== null && s.retry_attempt > 0 && (
                        <span className="span-signal-warn">{m.waterfall.retry(s.retry_attempt)}</span>
                      )}
                      {s.prompt_changed && (
                        <span className="span-signal-prompt">{m.waterfall.promptChanged}</span>
                      )}
                      {s.judge_evidence_refs.length > 0 && (
                        <span className="span-signal-evidence">
                          <Scale size={12} />
                          {m.waterfall.evidence}
                        </span>
                      )}
                      {byUri.has(s.uri) && (
                        <span className="span-signal-note">
                          <MessageSquare size={12} />
                          {byUri.get(s.uri)}
                        </span>
                      )}
                    </div>
                  </button>
                ))}
            </div>
          )
        })}

        {!data.turns.length && <div className="empty-state">{m.waterfall.empty}</div>}
      </div>
    </section>
  )
}
