import { useMemo } from 'react'
import { fmtDuration, ms } from './shared'
import type { BadgeTone, Swimlane, TrajectoryItem } from './trajectoryModel'
import { useI18n, type Messages } from '../i18n'

const LANES: Swimlane[] = ['input', 'model', 'tool']

export function badgeLabelForItem(item: TrajectoryItem, t: Messages['trajectory']): string {
  if (item.kind === 'system_prompt') return t.badges.system
  if (item.isSyntheticUser || item.span?.span_type === 'user_sim') return t.badges.user
  const kind = item.span?.span_type
  if (kind === 'llm_call') return t.badges.assistant
  if (kind === 'tool_call') return item.isSubcall ? t.badges.subtool : t.badges.tool
  if (kind === 'retrieval') return t.badges.retrieval
  if (kind === 'subagent') return t.badges.subagent
  if (kind === 'guardrail') return t.badges.guardrail
  return t.badges.tool
}

export function badgeToneClass(tone: BadgeTone): string {
  return 'tone-' + tone
}

export default function SwimlaneMinimap({
  items,
  visibleIds,
  activeItemId,
  hoveredId,
  flashedUris,
  byDuration,
  totalDurationMs,
  onHover,
  onSelect,
}: {
  items: TrajectoryItem[]
  visibleIds: Set<string>
  activeItemId: string | null
  hoveredId: string | null
  flashedUris: string[]
  byDuration: boolean
  totalDurationMs: number
  onHover: (id: string | null) => void
  onSelect: (item: TrajectoryItem) => void
}) {
  const { m } = useI18n()
  const t = m.trajectory
  const useDurationScale = byDuration && totalDurationMs > 0

  const geometry = useMemo(() => {
    const count = Math.max(1, items.length)
    return items.map((item, idx) => {
      if (!useDurationScale) {
        const left = (idx / count) * 100
        const width = 100 / count
        return { item, left, width, ttftPct: 0 }
      }
      const left = Math.max(0, Math.min(99.6, (item.relStartMs / totalDurationMs) * 100))
      const rawWidth =
        item.durationMs !== null && item.durationMs > 0
          ? (item.durationMs / totalDurationMs) * 100
          : 0
      const width = Math.min(100 - left, rawWidth)
      const ttftPct =
        item.span?.span_type === 'llm_call' &&
        item.ttftMs !== null &&
        item.durationMs !== null &&
        item.durationMs > 0
          ? Math.max(0, Math.min(100, (item.ttftMs / item.durationMs) * 100))
          : 0
      return { item, left, width, ttftPct }
    })
  }, [items, useDurationScale, totalDurationMs])

  const byLane = useMemo(() => {
    const grouped: Record<Swimlane, typeof geometry> = { input: [], model: [], tool: [] }
    for (const entry of geometry) grouped[entry.item.lane].push(entry)
    return grouped
  }, [geometry])

  const activeEntry = useMemo(
    () => geometry.find(g => g.item.id === activeItemId) ?? null,
    [geometry, activeItemId],
  )
  const hoveredEntry = useMemo(
    () => (hoveredId ? geometry.find(g => g.item.id === hoveredId) ?? null : null),
    [geometry, hoveredId],
  )

  const readoutItem = hoveredEntry?.item ?? null
  const readoutSummary = readoutItem
    ? readoutItem.title
      ? `${readoutItem.title}${readoutItem.primaryText ? ' ' + readoutItem.primaryText : ''}`
      : readoutItem.primaryText ||
        (readoutItem.toolCallNames.length
          ? readoutItem.toolCallNames.map(name => `${name}()`).join('; ')
          : '-')
    : null

  return (
    <div className="minimap-wrap" aria-label={t.minimapAria}>
      <div className="minimap-grid">
        {LANES.map(lane => (
          <div className="minimap-lane" key={lane}>
            <span className="minimap-lane-label">{t.lanes[lane]}</span>
            <div className="minimap-track">
              {activeEntry && (
                <span
                  className="minimap-playhead"
                  aria-hidden="true"
                  style={{ left: activeEntry.left + '%' }}
                />
              )}
              {byLane[lane].map(({ item, left, width, ttftPct }) => {
                const isVisible = visibleIds.has(item.id)
                const isActive = item.id === activeItemId
                const isHovered = item.id === hoveredId
                const isFlashed = item.spanUri !== null && flashedUris.includes(item.spanUri)
                const segTone = item.isError
                  ? 'seg-error'
                  : item.badgeTone === 'assistant_reply'
                    ? 'seg-reply'
                    : item.isSubcall
                      ? 'seg-subtool'
                      : 'seg-' + lane
                return (
                  <button
                    key={item.id}
                    type="button"
                    tabIndex={-1}
                    className={
                      'minimap-seg ' +
                      segTone +
                      (item.isSyntheticUser || item.kind === 'system_prompt' ? ' is-tick' : '') +
                      (useDurationScale ? '' : ' is-uniform') +
                      (isActive ? ' active' : '') +
                      (isHovered ? ' hovered' : '') +
                      (isFlashed ? ' flash' : '') +
                      (!isVisible ? ' dimmed' : '')
                    }
                    style={{
                      left: left + '%',
                      width: width > 0 ? width + '%' : undefined,
                    }}
                    title={
                      `${badgeLabelForItem(item, t)}` +
                      (item.title ? ` ${item.title}` : '') +
                      (item.durationMs !== null ? ` · ${ms(item.durationMs)}` : '')
                    }
                    onMouseEnter={() => onHover(item.id)}
                    onMouseLeave={() => onHover(null)}
                    onClick={() => onSelect(item)}
                  >
                    {ttftPct > 0 && (
                      <span className="minimap-ttft" style={{ width: ttftPct + '%' }} />
                    )}
                  </button>
                )
              })}
            </div>
          </div>
        ))}
      </div>

      <div className="minimap-foot">
        {readoutItem ? (
          <div className="minimap-readout">
            <span className={'traj-badge mini ' + badgeToneClass(readoutItem.badgeTone)}>
              {badgeLabelForItem(readoutItem, t)}
            </span>
            <span className="minimap-readout-text">{readoutSummary}</span>
            <span className="minimap-readout-meta tabular">
              {readoutItem.durationMs !== null && fmtDuration(readoutItem.durationMs)}
              {useDurationScale && ` · @${fmtDuration(readoutItem.relStartMs)}`}
            </span>
          </div>
        ) : (
          <div className="minimap-axis">
            <span>{useDurationScale ? '0 ms' : t.stepScaleStart}</span>
            <span className="minimap-axis-hint">
              {useDurationScale ? t.durationScaleHint : t.stepScaleHint}
            </span>
            <span className="tabular">
              {useDurationScale ? fmtDuration(totalDurationMs) : t.stepsCount(items.length)}
            </span>
          </div>
        )}
      </div>
    </div>
  )
}
