import { useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertCircle,
  Clock3,
  FileDiff,
  MessageSquare,
  RotateCw,
  Scale,
  Search,
  X,
} from 'lucide-react'
import type { Annotation } from '../api/types'
import { fmtDuration, isVirgoSession, ms } from './shared'
import SwimlaneMinimap, { badgeLabelForItem, badgeToneClass } from './SwimlaneMinimap'
import type { Jump, TrajectoryItem, TrajectoryModel } from './trajectoryModel'
import { useI18n } from '../i18n'

export default function TrajectoryStream({
  model,
  totalDurationMs,
  sourceFormat,
  activeItemId,
  activeSpanUri,
  notes,
  jump,
  inspectorOpen,
  onSelect,
  onCloseInspector,
}: {
  model: TrajectoryModel
  totalDurationMs: number
  sourceFormat: string | null
  activeItemId: string | null
  activeSpanUri: string | null
  notes: Annotation[]
  jump: Jump | null
  inspectorOpen: boolean
  onSelect: (item: TrajectoryItem) => void
  onCloseInspector: () => void
}) {
  const { m } = useI18n()
  const t = m.trajectory

  const [byDuration, setByDuration] = useState(model.hasTiming)
  const [showTurns, setShowTurns] = useState(true)
  const [showCalls, setShowCalls] = useState(true)
  const [showSubcalls, setShowSubcalls] = useState(true)
  const [errorsOnly, setErrorsOnly] = useState(false)
  const [query, setQuery] = useState('')
  const [hoveredId, setHoveredId] = useState<string | null>(null)
  const [flashed, setFlashed] = useState<string[]>([])
  const listRef = useRef<HTMLDivElement>(null)

  const notesByUri = useMemo(() => {
    const counts = new Map<string, number>()
    for (const n of notes) {
      if (n.span_uri) counts.set(n.span_uri, (counts.get(n.span_uri) ?? 0) + 1)
    }
    return counts
  }, [notes])

  const trimmedQuery = query.trim().toLowerCase()

  const visibleItems = useMemo(() => {
    return model.items.filter(item => {
      if (errorsOnly && !item.isError) return false
      if (item.group === 'turn' && !showTurns) return false
      if (item.group === 'call' && !showCalls) return false
      if (item.group === 'subcall' && !showSubcalls) return false
      if (trimmedQuery && !item.searchHaystack.includes(trimmedQuery)) return false
      return true
    })
  }, [model.items, errorsOnly, showTurns, showCalls, showSubcalls, trimmedQuery])

  const minimapItems = useMemo(
    () => model.items.filter(item => item.kind !== 'system_prompt' || item.hasSystemPrompt),
    [model.items],
  )

  const visibleIds = useMemo(() => new Set(visibleItems.map(i => i.id)), [visibleItems])

  const resolvedActiveId = useMemo(() => {
    if (activeItemId && model.items.some(i => i.id === activeItemId)) return activeItemId
    if (activeSpanUri) {
      return model.items.find(i => i.kind === 'span' && i.spanUri === activeSpanUri)?.id ?? null
    }
    return null
  }, [activeItemId, activeSpanUri, model.items])

  useEffect(() => {
    if (!jump) return
    const targetUri = jump.uris[0]
    const targetItem = model.items.find(i => i.kind === 'span' && i.spanUri === targetUri)
    if (targetItem) {
      if (targetItem.group === 'turn') setShowTurns(true)
      if (targetItem.group === 'call') setShowCalls(true)
      if (targetItem.group === 'subcall') setShowSubcalls(true)
      if (!targetItem.isError) setErrorsOnly(false)
      if (trimmedQuery && !targetItem.searchHaystack.includes(trimmedQuery)) setQuery('')
    }
    setFlashed(jump.uris)
    const frame = requestAnimationFrame(() => {
      listRef.current
        ?.querySelector<HTMLElement>('[data-uri="' + CSS.escape(targetUri) + '"]')
        ?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
    })
    const timer = window.setTimeout(() => setFlashed([]), 1800)
    return () => {
      cancelAnimationFrame(frame)
      window.clearTimeout(timer)
    }
  }, [jump, model.items])

  function handleSelectFromMinimap(item: TrajectoryItem) {
    if (!visibleIds.has(item.id)) {
      if (item.group === 'turn') setShowTurns(true)
      if (item.group === 'call') setShowCalls(true)
      if (item.group === 'subcall') setShowSubcalls(true)
      if (errorsOnly && !item.isError) setErrorsOnly(false)
      if (trimmedQuery && !item.searchHaystack.includes(trimmedQuery)) setQuery('')
    }
    onSelect(item)
    requestAnimationFrame(() => {
      listRef.current
        ?.querySelector<HTMLElement>('[data-item-id="' + CSS.escape(item.id) + '"]')
        ?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
    })
  }

  function handleListKeyDown(e: React.KeyboardEvent) {
    if (e.key === 'Escape' && inspectorOpen) {
      e.preventDefault()
      onCloseInspector()
      return
    }
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
    if (!visibleItems.length) return
    e.preventDefault()
    const currentIdx = visibleItems.findIndex(i => i.id === resolvedActiveId)
    const nextIdx =
      e.key === 'ArrowDown'
        ? currentIdx < 0
          ? 0
          : Math.min(visibleItems.length - 1, currentIdx + 1)
        : currentIdx <= 0
          ? 0
          : currentIdx - 1
    const next = visibleItems[nextIdx]
    onSelect(next)
    requestAnimationFrame(() => {
      listRef.current
        ?.querySelector<HTMLElement>('[data-item-id="' + CSS.escape(next.id) + '"]')
        ?.scrollIntoView({ block: 'nearest' })
    })
  }

  const hasFilters = !showTurns || !showCalls || !showSubcalls || errorsOnly || Boolean(trimmedQuery)

  return (
    <div className="traj-stream-pane" onKeyDown={handleListKeyDown}>
      <div className="traj-toolbar" role="toolbar" aria-label={t.toolbarAria}>
        <div className="traj-toolbar-left">
          <button
            type="button"
            className={'compact traj-scale-btn ' + (byDuration && model.hasTiming ? 'active-control' : '')}
            aria-pressed={byDuration && model.hasTiming}
            disabled={!model.hasTiming}
            title={model.hasTiming ? t.durationToggleTitle : t.noTimingData}
            onClick={() => setByDuration(v => !v)}
          >
            <Clock3 size={13} />
            {t.durationMode}
          </button>

          <span className="traj-toolbar-sep" aria-hidden="true" />

          <label className="traj-check">
            <input
              type="checkbox"
              checked={showTurns}
              onChange={e => setShowTurns(e.target.checked)}
            />
            <span>{t.filterTurns}</span>
            {model.userTurnCount > 0 && <em className="tabular">{model.userTurnCount}</em>}
          </label>

          <label className="traj-check">
            <input
              type="checkbox"
              checked={showCalls}
              onChange={e => setShowCalls(e.target.checked)}
            />
            <span>{t.filterCalls}</span>
            <em className="tabular">{model.callCount}</em>
          </label>

          <label className={'traj-check ' + (model.subcallCount === 0 ? 'muted' : '')}>
            <input
              type="checkbox"
              checked={showSubcalls}
              onChange={e => setShowSubcalls(e.target.checked)}
            />
            <span>{t.filterSubcalls}</span>
            <em className="tabular">{model.subcallCount}</em>
          </label>

          {model.errorCount > 0 && (
            <button
              type="button"
              className={'compact traj-err-toggle ' + (errorsOnly ? 'is-active' : '')}
              aria-pressed={errorsOnly}
              onClick={() => setErrorsOnly(v => !v)}
            >
              <AlertCircle size={13} />
              {t.errorsOnly(model.errorCount)}
            </button>
          )}
        </div>

        <div className="traj-toolbar-right">
          <div className="traj-search-box">
            <Search size={14} className="muted" />
            <input
              type="search"
              value={query}
              aria-label={t.searchAria}
              placeholder={t.searchPlaceholder}
              onChange={e => setQuery(e.target.value)}
            />
            {query && (
              <button
                type="button"
                className="quiet traj-search-clear"
                aria-label={m.common.clear}
                onClick={() => setQuery('')}
              >
                <X size={13} />
              </button>
            )}
          </div>
          {hasFilters && (
            <span className="count-text tabular">
              {visibleItems.length}/{model.items.length}
            </span>
          )}
        </div>
      </div>

      {minimapItems.length > 0 && (
        <SwimlaneMinimap
          items={minimapItems}
          visibleIds={visibleIds}
          activeItemId={resolvedActiveId}
          hoveredId={hoveredId}
          flashedUris={flashed}
          byDuration={byDuration}
          totalDurationMs={totalDurationMs}
          onHover={setHoveredId}
          onSelect={handleSelectFromMinimap}
        />
      )}

      <div className="traj-list" ref={listRef} role="listbox" aria-label={t.listAria}>
        {visibleItems.map(item => {
          const isActive = item.id === resolvedActiveId
          const isHovered = item.id === hoveredId
          const isFlashed =
            item.kind === 'span' && item.spanUri !== null && flashed.includes(item.spanUri)
          const noteCount =
            item.spanUri && item.kind === 'span' ? notesByUri.get(item.spanUri) ?? 0 : 0
          const showTurnDivider = item.startsUserTurn
          const isSystemRow = item.kind === 'system_prompt'
          const isIoRow =
            item.kind === 'span' &&
            item.span !== null &&
            item.span.span_type !== 'llm_call' &&
            item.span.span_type !== 'user_sim'
          const indentLevel = item.isSubcall ? Math.max(1, Math.min(3, item.depth - 1)) : 0

          return (
            <div key={item.id}>
              {showTurnDivider && (
                <div className="traj-turn-divider" aria-hidden="true">
                  <span>{t.turnDivider(item.userTurnNumber)}</span>
                </div>
              )}
              <button
                type="button"
                role="option"
                aria-selected={isActive}
                data-item-id={item.id}
                data-uri={item.kind === 'span' ? item.spanUri ?? undefined : undefined}
                className={
                  'traj-row ' +
                  (isActive ? 'active ' : '') +
                  (isHovered ? 'hovered ' : '') +
                  (isFlashed ? 'flash ' : '') +
                  (item.isError ? 'is-error ' : '') +
                  (item.badgeTone === 'assistant_reply' ? 'is-reply ' : '') +
                  (isSystemRow && !item.hasSystemPrompt ? 'is-unobserved ' : '') +
                  (indentLevel > 0 ? 'is-subcall ' : '') +
                  (inspectorOpen ? 'is-compact' : '')
                }
                style={indentLevel > 0 ? { paddingLeft: 14 + indentLevel * 18 } : undefined}
                onMouseEnter={() => setHoveredId(item.id)}
                onMouseLeave={() => setHoveredId(null)}
                onClick={() => onSelect(item)}
              >
                <span className={'traj-badge ' + badgeToneClass(item.badgeTone)}>
                  {badgeLabelForItem(item, t)}
                </span>

                <div className="traj-body">
                  {isSystemRow ? (
                    <div className="traj-line">
                      {item.hasSystemPrompt ? (
                        <span className="traj-text">{item.primaryText ?? t.systemPromptEntry}</span>
                      ) : (
                        <span className="traj-text muted">
                          {isVirgoSession(sourceFormat)
                            ? t.systemPromptVirgoUnobserved
                            : t.systemPromptUnobserved}
                        </span>
                      )}
                    </div>
                  ) : isIoRow ? (
                    <div className="traj-io">
                      <span className="traj-io-in">
                        {item.title && <strong className="traj-tool-name">{item.title}</strong>}
                        {item.primaryText && (
                          <span className="traj-io-args">{item.primaryText}</span>
                        )}
                      </span>
                      <span className="traj-io-arrow" aria-hidden="true">
                        →
                      </span>
                      <span className={'traj-io-out ' + (item.isError ? 'err-text' : '')}>
                        {item.secondaryText ?? '-'}
                      </span>
                    </div>
                  ) : (
                    <div className="traj-line">
                      {item.span?.span_type === 'llm_call' && item.span.purpose && (
                        <span className="traj-mini-tag" title={m.inspector.callPurpose}>
                          {item.span.purpose}
                        </span>
                      )}
                      {item.primaryText ? (
                        <span
                          className={
                            'traj-text ' +
                            (item.isError
                              ? 'err-text'
                              : item.badgeTone === 'assistant_reply' || item.badgeTone === 'user'
                                ? 'strong-text'
                                : '')
                          }
                        >
                          {item.primaryText}
                        </span>
                      ) : item.toolCallNames.length > 0 ? (
                        <span className="traj-text">
                          {item.toolCallNames.map(name => `${name}()`).join('; ')}
                        </span>
                      ) : (
                        <span className="traj-text muted">{item.title ?? '-'}</span>
                      )}
                      {item.hasReasoningWithReply && (
                        <span className="traj-mini-tag">{t.withReasoning}</span>
                      )}
                    </div>
                  )}
                </div>

                <div className="traj-signals">
                  {item.span && item.span.retry_attempt !== null && item.span.retry_attempt > 0 && (
                    <span
                      className="traj-sig warn"
                      title={m.waterfall.retry(item.span.retry_attempt)}
                    >
                      <RotateCw size={12} />×{item.span.retry_attempt}
                    </span>
                  )}
                  {item.span?.prompt_changed && (
                    <span className="traj-sig prompt" title={m.waterfall.promptChanged}>
                      <FileDiff size={12} />
                    </span>
                  )}
                  {item.span && item.span.judge_evidence_refs.length > 0 && (
                    <span className="traj-sig evidence" title={m.waterfall.evidence}>
                      <Scale size={12} />
                    </span>
                  )}
                  {noteCount > 0 && (
                    <span className="traj-sig note" title={m.reader.annotationsCount(noteCount)}>
                      <MessageSquare size={12} />
                      {noteCount}
                    </span>
                  )}
                  <span
                    className="traj-dur tabular"
                    title={item.durationMs !== null ? ms(item.durationMs) : undefined}
                  >
                    {item.durationMs !== null ? fmtDuration(item.durationMs) : ''}
                  </span>
                </div>
              </button>
            </div>
          )
        })}

        {!model.items.length && <div className="empty-state">{m.waterfall.empty}</div>}
        {model.items.length > 0 && !visibleItems.length && (
          <div className="empty-state traj-empty-filtered">
            <span>{t.noMatchingSteps}</span>
            <button
              type="button"
              className="compact"
              onClick={() => {
                setShowTurns(true)
                setShowCalls(true)
                setShowSubcalls(true)
                setErrorsOnly(false)
                setQuery('')
              }}
            >
              {m.explorer.clearFilters}
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
