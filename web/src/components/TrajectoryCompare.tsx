import { useEffect, useMemo, useState } from 'react'
import {
  AlertCircle,
  ArrowLeftRight,
  ArrowRight,
  Clock3,
  Cpu,
  ExternalLink,
  Layers3,
  X,
} from 'lucide-react'
import { api } from '../api/client'
import type { Annotation, GroupSummary, Span, TrajectoryFilters, TrajectoryItem, Waterfall } from '../api/types'
import {
  Field,
  fmtCompactNum,
  fmtDuration,
  Notice,
  OutcomeBadge,
  pct,
  signed,
  usd,
  useLoad,
  type OpenReader,
} from './shared'
import { useI18n } from '../i18n'
import { NoteEditorModal, type NoteDraft } from './AnnotationPanel'
import ConversationView from './ConversationView'
import { isMessageSelection, type InspectorSelection } from './InspectorShared'
import MessageInspector from './MessageInspector'
import ToolInspector from './ToolInspector'
import { selectionFromItem, selectionFromSpan } from './TrajectoryReader'
import TrajectoryStream from './TrajectoryStream'
import { buildTrajectoryModel, type TrajectoryItem as StreamItem } from './trajectoryModel'

type Side = 'left' | 'right'
type GroupScope = '__all__' | '__ungrouped__' | string

const ALL_GROUPS = '__all__'
const UNGROUPED = '__ungrouped__'

function scopeToFilter(scope: GroupScope): Pick<TrajectoryFilters, 'group_name' | 'ungrouped'> {
  if (scope === ALL_GROUPS) return {}
  if (scope === UNGROUPED) return { ungrouped: true }
  return { group_name: scope }
}

function groupOptionLabel(group: GroupSummary): string {
  return `${group.group_name} (${group.total})`
}

interface ActiveInspection {
  side: Side
  trajectoryId: string
  selection: InspectorSelection
  spans: Span[]
  sourceFormat: string | null
}

function optionLabel(item: TrajectoryItem): string {
  const title = item.title || item.task_id
  if (!title || title === item.trajectory_id) return item.trajectory_id
  const clipped = title.length > 52 ? title.slice(0, 52) + '…' : title
  return `${clipped} (${item.trajectory_id})`
}

function signedDurationDelta(a: number | null, b: number | null): { text: string; tone: string } {
  if (a === null || b === null) return { text: '-', tone: '' }
  const delta = b - a
  const sign = delta > 0 ? '+' : delta < 0 ? '-' : ''
  const text = delta === 0 ? '0 ms' : `${sign}${fmtDuration(Math.abs(delta))}`
  const tone = delta < 0 ? 'delta-positive' : delta > 0 ? 'delta-negative' : ''
  return { text, tone }
}

function signedCompactDelta(
  a: number | null,
  b: number | null,
  lowerIsBetter = true,
): { text: string; tone: string } {
  if (a === null || b === null) return { text: '-', tone: '' }
  const delta = b - a
  const sign = delta > 0 ? '+' : delta < 0 ? '-' : ''
  const text = delta === 0 ? '0' : `${sign}${fmtCompactNum(Math.abs(delta))}`
  const tone =
    delta === 0
      ? ''
      : (lowerIsBetter ? delta < 0 : delta > 0)
        ? 'delta-positive'
        : 'delta-negative'
  return { text, tone }
}

function signedPpDelta(a: number | null, b: number | null): { text: string; tone: string } {
  if (a === null || b === null) return { text: '-', tone: '' }
  const delta = (b - a) * 100
  const text = signed(delta, 1) + ' pp'
  const tone = delta > 0 ? 'delta-positive' : delta < 0 ? 'delta-negative' : ''
  return { text, tone }
}

export default function TrajectoryCompare({
  revision,
  leftId,
  rightId,
  onChange,
  openReader,
  onMutation,
}: {
  revision: number
  leftId: string
  rightId: string
  onChange: (changes: Record<string, string | null>) => void
  openReader: OpenReader
  onMutation: () => void
}) {
  const { m } = useI18n()
  const [view, setView] = useState<'trajectory' | 'conversation'>('trajectory')
  const [leftGroup, setLeftGroup] = useState<GroupScope>(ALL_GROUPS)
  const [rightGroup, setRightGroup] = useState<GroupScope>(ALL_GROUPS)
  const [includeSubagents, setIncludeSubagents] = useState(false)
  const [inspected, setInspected] = useState<ActiveInspection | null>(null)
  const [draft, setDraft] = useState<{ trajectoryId: string; draft: NoteDraft } | null>(null)
  const [notesById, setNotesById] = useState<Record<string, Annotation[]>>({})

  const groupsRes = useLoad(`compare-groups:${revision}:${includeSubagents}`, sig =>
    api.groups(includeSubagents, sig),
  )
  const leftListRes = useLoad(`compare-list:L:${leftGroup}:${includeSubagents}:${revision}`, sig =>
    api.trajectories(
      {
        ...scopeToFilter(leftGroup),
        include_subagents: includeSubagents,
        limit: 500,
        sort_by: 'started_at',
        sort_dir: 'desc',
      },
      sig,
    ),
  )
  const rightListRes = useLoad(
    `compare-list:R:${rightGroup}:${includeSubagents}:${revision}`,
    sig =>
      api.trajectories(
        {
          ...scopeToFilter(rightGroup),
          include_subagents: includeSubagents,
          limit: 500,
          sort_by: 'started_at',
          sort_dir: 'desc',
        },
        sig,
      ),
  )

  const groups = groupsRes.data?.groups ?? []
  const ungroupedTotal = groupsRes.data?.ungrouped.total ?? 0
  const totalAll = groupsRes.data?.total_all ?? 0
  const leftItems = leftListRes.data?.items ?? []
  const rightItems = rightListRes.data?.items ?? []

  const paired = Boolean(leftId && rightId && leftId !== rightId)
  const leftRes = useLoad(leftId || null, sig => api.waterfall(leftId, sig))
  const rightRes = useLoad(rightId || null, sig => api.waterfall(rightId, sig))

  useEffect(() => {
    setInspected(null)
  }, [leftId, rightId])

  const leftData = leftRes.data
  const rightData = rightRes.data

  const leftTaskId =
    leftData?.trajectory.task_id ?? leftItems.find(t => t.trajectory_id === leftId)?.task_id ?? null
  const matchedRight = useMemo(() => {
    if (!leftTaskId) return null
    return rightItems.find(t => t.task_id === leftTaskId && t.trajectory_id !== leftId) ?? null
  }, [leftTaskId, leftId, rightItems])

  const leftNotes = notesById[leftId] ?? leftData?.annotations ?? []
  const rightNotes = notesById[rightId] ?? rightData?.annotations ?? []

  function saveNote(trajectoryId: string, note: Annotation, fallback: Annotation[]) {
    setNotesById(prev => {
      const current = prev[trajectoryId] ?? fallback
      const next = current.some(n => n.annotation_id === note.annotation_id)
        ? current.map(n => (n.annotation_id === note.annotation_id ? note : n))
        : [...current, note]
      return { ...prev, [trajectoryId]: next }
    })
    onMutation()
  }

  function renderGroupOptions() {
    return (
      <>
        <option value={ALL_GROUPS}>
          {m.compare.allGroups}
          {groupsRes.data ? ` (${totalAll})` : ''}
        </option>
        {ungroupedTotal > 0 && (
          <option value={UNGROUPED}>
            {m.compare.ungrouped} ({ungroupedTotal})
          </option>
        )}
        {groups.map(
          g =>
            g.group_name && (
              <option key={g.group_name} value={g.group_name}>
                {groupOptionLabel(g)}
              </option>
            ),
        )}
      </>
    )
  }

  const leftHasActive = !leftId || leftItems.some(t => t.trajectory_id === leftId)
  const rightHasActive = !rightId || rightItems.some(t => t.trajectory_id === rightId)

  return (
    <>
      <section className="sheet compare-bar compare-bar-enhanced" aria-label={m.compare.selectionAria}>
        <div className="compare-side-picker">
          <Field label={m.compare.groupA}>
            <select
              aria-label={m.compare.groupA}
              value={leftGroup}
              onChange={e => setLeftGroup(e.target.value)}
            >
              {renderGroupOptions()}
            </select>
          </Field>
          <Field label={m.compare.trajectoryA}>
            <select
              aria-label={m.compare.trajectoryA}
              value={leftId}
              onChange={e => onChange({ left: e.target.value })}
            >
              {!leftId && <option value="">{m.compare.selectTrajectory}</option>}
              {leftId && !leftHasActive && <option value={leftId}>{leftId}</option>}
              {leftItems.map(t => (
                <option key={t.trajectory_id} value={t.trajectory_id}>
                  {optionLabel(t)}
                </option>
              ))}
            </select>
          </Field>
        </div>

        <button
          type="button"
          className="compare-swap icon-only"
          title={m.compare.swapAria}
          aria-label={m.compare.swapAria}
          disabled={!paired}
          onClick={() => {
            setLeftGroup(rightGroup)
            setRightGroup(leftGroup)
            onChange({ left: rightId, right: leftId })
          }}
        >
          <ArrowLeftRight size={15} />
        </button>

        <div className="compare-side-picker">
          <Field label={m.compare.groupB}>
            <select
              aria-label={m.compare.groupB}
              value={rightGroup}
              onChange={e => setRightGroup(e.target.value)}
            >
              {renderGroupOptions()}
            </select>
          </Field>
          <div className="field">
            <span>{m.compare.trajectoryB}</span>
            <div className="compare-traj-row">
              <select
                aria-label={m.compare.trajectoryB}
                value={rightId}
                onChange={e => onChange({ right: e.target.value })}
              >
                {!rightId && <option value="">{m.compare.selectTrajectory}</option>}
                {rightId && !rightHasActive && <option value={rightId}>{rightId}</option>}
                {rightItems.map(t => (
                  <option key={t.trajectory_id} value={t.trajectory_id}>
                    {optionLabel(t)}
                  </option>
                ))}
              </select>
              {matchedRight && matchedRight.trajectory_id !== rightId && leftTaskId && (
                <button
                  type="button"
                  className="compact"
                  title={m.compare.matchTaskTitle(leftTaskId)}
                  onClick={() => onChange({ right: matchedRight.trajectory_id })}
                >
                  {m.compare.matchTask}
                </button>
              )}
            </div>
          </div>
        </div>

        <div className="compare-mode-control">
          <div className="segmented" role="group" aria-label={m.trajectory.viewModeAria}>
            <button
              type="button"
              aria-pressed={view === 'trajectory'}
              onClick={() => setView('trajectory')}
            >
              {m.trajectory.tabTrajectory}
            </button>
            <button
              type="button"
              aria-pressed={view === 'conversation'}
              onClick={() => setView('conversation')}
            >
              {m.trajectory.tabConversation}
            </button>
          </div>
          <label className="subagent-toggle">
            <input
              type="checkbox"
              checked={includeSubagents}
              onChange={e => setIncludeSubagents(e.target.checked)}
            />
            <span>{m.compare.showSubagents}</span>
          </label>
        </div>
      </section>

      {!paired ? (
        <section className="sheet empty-state">
          <span>{m.compare.selectTwoPrompt}</span>
        </section>
      ) : (
        <>
          {leftData && rightData && <MetricsCompareBar left={leftData} right={rightData} />}

          <div className={'compare-stage ' + (inspected ? 'with-inspector' : '')}>
            <div className="compare-panes">
              <ComparePane
                side="left"
                sideLabel={m.compare.badgeA}
                trajectoryId={leftId}
                result={leftRes}
                notes={leftNotes}
                view={view}
                activeSelection={inspected?.side === 'left' ? inspected.selection : null}
                onInspect={(selection, spans, sourceFormat) =>
                  setInspected({ side: 'left', trajectoryId: leftId, selection, spans, sourceFormat })
                }
                onCloseInspector={() => setInspected(null)}
                openReader={openReader}
              />

              <ComparePane
                side="right"
                sideLabel={m.compare.badgeB}
                trajectoryId={rightId}
                result={rightRes}
                notes={rightNotes}
                view={view}
                activeSelection={inspected?.side === 'right' ? inspected.selection : null}
                onInspect={(selection, spans, sourceFormat) =>
                  setInspected({
                    side: 'right',
                    trajectoryId: rightId,
                    selection,
                    spans,
                    sourceFormat,
                  })
                }
                onCloseInspector={() => setInspected(null)}
                openReader={openReader}
              />
            </div>

            {inspected && (
              <aside
                className="compare-inspector-drawer"
                aria-label={m.compare.inspectorDrawerAria}
              >
                <div className="compare-inspector-banner">
                  <div className="compare-inspector-banner-left">
                    <span className={'compare-side-pill side-' + inspected.side}>
                      {inspected.side === 'left' ? m.compare.badgeA : m.compare.badgeB}
                    </span>
                    <span className="mono compare-inspector-tid" title={inspected.trajectoryId}>
                      {inspected.trajectoryId}
                    </span>
                  </div>
                  <button
                    type="button"
                    className="quiet icon-only compact"
                    aria-label={m.common.closeDialog}
                    onClick={() => setInspected(null)}
                  >
                    <X size={15} />
                  </button>
                </div>

                {isMessageSelection(inspected.selection) ? (
                  <MessageInspector
                    key={inspected.side + ':' + inspected.selection.itemId}
                    selection={inspected.selection}
                    spans={inspected.spans}
                    sourceFormat={inspected.sourceFormat}
                    annotate={d => setDraft({ trajectoryId: inspected.trajectoryId, draft: d })}
                    onJumpSpan={uri => {
                      const target = inspected.spans.find(s => s.uri === uri)
                      if (!target) return
                      const data = inspected.side === 'left' ? leftData : rightData
                      const notes = inspected.side === 'left' ? leftNotes : rightNotes
                      if (!data) return
                      const model = buildTrajectoryModel(data, notes)
                      setInspected({
                        ...inspected,
                        selection: selectionFromSpan(target, model.spanMetaByUri),
                      })
                    }}
                  />
                ) : (
                  inspected.selection.kind === 'span' && (
                    <ToolInspector
                      key={inspected.side + ':' + inspected.selection.itemId}
                      span={inspected.selection.span}
                      userTurnNumber={inspected.selection.userTurnNumber}
                      stepIndex={inspected.selection.stepIndex}
                      onOpenTrajectory={openReader}
                      sourceFormat={inspected.sourceFormat}
                      annotate={d => setDraft({ trajectoryId: inspected.trajectoryId, draft: d })}
                      onJumpSpan={uri => {
                        const target = inspected.spans.find(s => s.uri === uri)
                        if (!target) return
                        const data = inspected.side === 'left' ? leftData : rightData
                        const notes = inspected.side === 'left' ? leftNotes : rightNotes
                        if (!data) return
                        const model = buildTrajectoryModel(data, notes)
                        setInspected({
                          ...inspected,
                          selection: selectionFromSpan(target, model.spanMetaByUri),
                        })
                      }}
                    />
                  )
                )}
              </aside>
            )}
          </div>
        </>
      )}

      {draft && (
        <NoteEditorModal
          trajectoryId={draft.trajectoryId}
          draft={draft.draft}
          close={() => setDraft(null)}
          save={note => {
            const fallback =
              draft.trajectoryId === leftId
                ? leftData?.annotations ?? []
                : rightData?.annotations ?? []
            saveNote(draft.trajectoryId, note, fallback)
            setDraft(null)
          }}
        />
      )}
    </>
  )
}

function MetricsCompareBar({ left, right }: { left: Waterfall; right: Waterfall }) {
  const { m } = useI18n()
  const a = left.trajectory
  const b = right.trajectory
  const durDelta = signedDurationDelta(a.duration_ms, b.duration_ms)
  const tokDelta = signedCompactDelta(a.total_tokens, b.total_tokens, true)
  const stepDelta = signedCompactDelta(a.span_count, b.span_count, true)
  const cacheDelta = signedPpDelta(a.cache_hit_rate, b.cache_hit_rate)
  const errA = a.tool_error_count + a.llm_error_count
  const errB = b.tool_error_count + b.llm_error_count
  const errDelta = signedCompactDelta(errA, errB, true)
  const hasCost = a.total_cost_usd !== null || b.total_cost_usd !== null

  return (
    <section className="sheet compare-metrics-strip" aria-label={m.compare.metricsAria}>
      <div className="compare-metric-item">
        <div className="compare-metric-label">{m.explorer.colOutcome}</div>
        <div className="compare-metric-pair">
          <OutcomeBadge value={a.outcome} />
          <ArrowRight size={13} className="muted" />
          <OutcomeBadge value={b.outcome} />
        </div>
      </div>

      <div className="compare-metric-item">
        <div className="compare-metric-label">{m.compare.metricSteps}</div>
        <div className="compare-metric-pair mono tabular">
          <span>
            {a.turn_count}t/{a.span_count}s
          </span>
          <ArrowRight size={13} className="muted" />
          <span>
            {b.turn_count}t/{b.span_count}s
          </span>
        </div>
        <div className={'compare-metric-delta mono tabular ' + stepDelta.tone}>
          {m.compare.stepsDelta(stepDelta.text)}
        </div>
      </div>

      <div className="compare-metric-item">
        <div className="compare-metric-label">{m.explorer.colDuration}</div>
        <div className="compare-metric-pair mono tabular">
          <span>{fmtDuration(a.duration_ms)}</span>
          <ArrowRight size={13} className="muted" />
          <span>{fmtDuration(b.duration_ms)}</span>
        </div>
        <div className={'compare-metric-delta mono tabular ' + durDelta.tone}>{durDelta.text}</div>
      </div>

      <div className="compare-metric-item">
        <div className="compare-metric-label">{m.explorer.colTokens}</div>
        <div className="compare-metric-pair mono tabular">
          <span>{fmtCompactNum(a.total_tokens)}</span>
          <ArrowRight size={13} className="muted" />
          <span>{fmtCompactNum(b.total_tokens)}</span>
        </div>
        <div className={'compare-metric-delta mono tabular ' + tokDelta.tone}>{tokDelta.text}</div>
      </div>

      <div className="compare-metric-item">
        <div className="compare-metric-label">{m.compare.metricCacheHit}</div>
        <div className="compare-metric-pair mono tabular">
          <span>{pct(a.cache_hit_rate)}</span>
          <ArrowRight size={13} className="muted" />
          <span>{pct(b.cache_hit_rate)}</span>
        </div>
        <div className={'compare-metric-delta mono tabular ' + cacheDelta.tone}>
          {cacheDelta.text}
        </div>
      </div>

      <div className="compare-metric-item">
        <div className="compare-metric-label">
          {hasCost ? m.compare.metricErrorsAndCost : m.compare.metricErrors}
        </div>
        <div className="compare-metric-pair mono tabular">
          <span>{errA}</span>
          <ArrowRight size={13} className="muted" />
          <span>{errB}</span>
        </div>
        <div className={'compare-metric-delta mono tabular ' + errDelta.tone}>
          {errDelta.text}
          {hasCost ? ` · ${usd(a.total_cost_usd)} → ${usd(b.total_cost_usd)}` : ''}
        </div>
      </div>
    </section>
  )
}

function ComparePane({
  side,
  sideLabel,
  trajectoryId,
  result,
  notes,
  view,
  activeSelection,
  onInspect,
  onCloseInspector,
  openReader,
}: {
  side: Side
  sideLabel: string
  trajectoryId: string
  result: { data?: Waterfall; error?: string; retry: () => void }
  notes: Annotation[]
  view: 'trajectory' | 'conversation'
  activeSelection: InspectorSelection | null
  onInspect: (selection: InspectorSelection, spans: Span[], sourceFormat: string | null) => void
  onCloseInspector: () => void
  openReader: OpenReader
}) {
  const { m } = useI18n()
  const data = result.data

  const spans = useMemo(() => (data ? data.turns.flatMap(t => t.spans) : []), [data])
  const model = useMemo(() => (data ? buildTrajectoryModel(data, notes) : null), [data, notes])

  if (!data || !model) {
    return (
      <section className="sheet compare-pane">
        <div className="compare-pane-head">
          <div className="compare-pane-title-row">
            <span className={'compare-side-pill side-' + side}>{sideLabel}</span>
            <span className="mono">{trajectoryId}</span>
          </div>
        </div>
        <div className="compare-pane-notice">
          <Notice {...result} loading={m.reader.loadingTrajectory} />
        </div>
      </section>
    )
  }

  const t = data.trajectory
  const displayTitle = t.title || t.task_id || trajectoryId
  const sourceFormat =
    t.source_format ??
    (typeof t.metadata?.source_format === 'string' ? t.metadata.source_format : null)
  const activeSpanUri =
    activeSelection?.kind === 'span'
      ? activeSelection.span.uri
      : activeSelection?.spanUri ?? null

  function handleSelectItem(item: StreamItem) {
    const next = selectionFromItem(item, model!.spanMetaByUri)
    if (next) onInspect(next, spans, sourceFormat)
  }

  function handleInspectSpan(uri: string) {
    const target = spans.find(s => s.uri === uri)
    if (!target) return
    onInspect(selectionFromSpan(target, model!.spanMetaByUri), spans, sourceFormat)
  }

  return (
    <section className="sheet compare-pane" aria-label={`${sideLabel}: ${displayTitle}`}>
      <header className="compare-pane-head">
        <div className="compare-pane-head-top">
          <div className="compare-pane-title-row">
            <span className={'compare-side-pill side-' + side}>{sideLabel}</span>
            <h2 className="compare-pane-title" title={displayTitle}>
              {displayTitle}
            </h2>
          </div>
          <button
            type="button"
            className="compact quiet"
            title={m.compare.openFullReader}
            onClick={() => openReader(trajectoryId)}
          >
            <span>{m.compare.openFullReader}</span>
            <ExternalLink size={12} />
          </button>
        </div>

        <div className="compare-pane-facts">
          <OutcomeBadge value={t.outcome} />
          {t.partial && <span className="partial-flag">{m.common.partial}</span>}
          {t.group_name && <span className="traj-meta-tag">{t.group_name}</span>}
          <span className="mono muted">{trajectoryId}</span>
          <span>
            <Layers3 size={13} className="muted" />
            {model.userTurnCount > 0
              ? m.trajectory.turnsAndSteps(model.userTurnCount, model.stepCount)
              : m.common.turnsAndSpans(t.turn_count, t.span_count)}
          </span>
          <span>
            <Clock3 size={13} className="muted" />
            {fmtDuration(t.duration_ms)}
          </span>
          {t.total_tokens !== null && (
            <span>
              <Cpu size={13} className="muted" />
              {fmtCompactNum(t.total_tokens)}
            </span>
          )}
          {model.errorCount > 0 && (
            <span className="reader-fact-err">
              <AlertCircle size={13} />
              {m.trajectory.errorsOnly(model.errorCount)}
            </span>
          )}
        </div>
      </header>

      <div className="compare-pane-scroll">
        {view === 'trajectory' ? (
          <TrajectoryStream
            model={model}
            totalDurationMs={data.timeline.total_duration_ms}
            sourceFormat={sourceFormat}
            activeItemId={activeSelection?.itemId ?? null}
            activeSpanUri={activeSpanUri}
            notes={notes}
            jump={null}
            inspectorOpen={Boolean(activeSelection)}
            onSelect={handleSelectItem}
            onCloseInspector={onCloseInspector}
          />
        ) : (
          <ConversationView
            data={data}
            model={model}
            sourceFormat={sourceFormat}
            activeItemId={activeSelection?.itemId ?? null}
            activeSpanUri={activeSpanUri}
            onSelectItem={handleSelectItem}
            onInspectSpan={handleInspectSpan}
          />
        )}
      </div>
    </section>
  )
}
