import { useMemo, useRef, useState } from 'react'
import {
  AlertCircle,
  ArrowLeft,
  ArrowLeftRight,
  Clock3,
  Cpu,
  Download,
  GitBranch,
  Layers3,
  MessageSquare,
  PanelRightClose,
  PanelRightOpen,
  Repeat2,
  Scale,
  Wrench,
  Zap,
} from 'lucide-react'
import { api } from '../api/client'
import type { Annotation, Calibration, Span, Waterfall } from '../api/types'
import {
  CopyButton,
  fmtCompactNum,
  fmtDuration,
  ms,
  Notice,
  num,
  OutcomeBadge,
  pct,
  type OpenReader,
  useLoad,
} from './shared'
import { useI18n } from '../i18n'
import AnnotationPanel, { NoteEditorModal, type NoteDraft } from './AnnotationPanel'
import BadcaseExportModal from './BadcaseExportModal'
import ConversationView from './ConversationView'
import { isMessageSelection, type InspectorSelection } from './InspectorShared'
import JudgePanel from './JudgePanel'
import MessageInspector from './MessageInspector'
import ToolInspector from './ToolInspector'
import TrajectoryStream from './TrajectoryStream'
import {
  buildTrajectoryModel,
  hasError,
  type Jump,
  type TrajectoryItem,
} from './trajectoryModel'

interface Props {
  trajectoryId: string
  initialUri: string | null
  backView: 'list' | 'compare'
  back: () => void
  onSelect: (uri: string | null) => void
  onOpenTrajectory: OpenReader
  onCompare: (trajectoryId: string) => void
  onMutation: () => void
}

export default function TrajectoryReader(props: Props) {
  const { m } = useI18n()
  const { trajectoryId } = props
  const result = useLoad(trajectoryId, signal => api.waterfall(trajectoryId, signal))
  const backText =
    props.backView === 'compare' ? m.reader.backToComparison : m.reader.backToList
  return (
    <>
      {result.data ? (
        <Reader {...props} data={result.data} />
      ) : (
        <>
          <div className="reader-nav-row">
            <button type="button" className="quiet back-link" onClick={props.back}>
              <ArrowLeft size={15} />
              {backText}
            </button>
          </div>
          <Notice {...result} loading={m.reader.loadingTrajectory} />
        </>
      )}
    </>
  )
}

export function selectionFromSpan(
  span: Span,
  spanMetaByUri: Map<string, { userTurnNumber: number; stepIndex: number }>,
): InspectorSelection {
  const meta = spanMetaByUri.get(span.uri)
  return {
    kind: 'span',
    itemId: span.uri,
    span,
    userTurnNumber: meta?.userTurnNumber ?? 1,
    stepIndex: meta?.stepIndex ?? 1,
  }
}

export function selectionFromItem(
  item: TrajectoryItem,
  spanMetaByUri: Map<string, { userTurnNumber: number; stepIndex: number }>,
): InspectorSelection | null {
  if (item.kind === 'system_prompt') {
    return {
      kind: 'system_prompt',
      itemId: item.id,
      spanUri: item.spanUri,
      systemPromptRef: item.systemPromptRef,
    }
  }
  if (item.kind === 'user_message') {
    return {
      kind: 'user_message',
      itemId: item.id,
      spanUri: item.spanUri,
      userText: item.fullUserText ?? item.primaryText ?? '',
      userMessageIndex: item.userMessageIndex,
      userTurnNumber: item.userTurnNumber || 1,
    }
  }
  if (item.span) {
    return selectionFromSpan(item.span, spanMetaByUri)
  }
  return null
}

function Reader({
  trajectoryId,
  initialUri,
  data,
  back,
  backView,
  onSelect,
  onOpenTrajectory,
  onCompare,
  onMutation,
}: Props & { data: Waterfall }) {
  const { m } = useI18n()
  const backText = backView === 'compare' ? m.reader.backToComparison : m.reader.backToList
  const [grades, setGrades] = useState(data.grades)
  const [notes, setNotes] = useState(data.annotations)
  const [draft, setDraft] = useState<NoteDraft | null>(null)
  const [exporting, setExporting] = useState(false)
  const [view, setView] = useState<'trajectory' | 'conversation'>('trajectory')
  const [inspectorOpen, setInspectorOpen] = useState(Boolean(initialUri))
  const [manualSelection, setManualSelection] = useState<InspectorSelection | null>(null)
  const workspaceRef = useRef<HTMLDivElement>(null)

  const spans = useMemo(() => data.turns.flatMap(t => t.spans), [data.turns])
  const model = useMemo(() => buildTrajectoryModel(data, notes), [data, notes])
  const [requested, setRequested] = useState<Jump | null>(null)

  const sourceFormat =
    data.trajectory.source_format ??
    (typeof data.trajectory.metadata?.source_format === 'string'
      ? data.trajectory.metadata.source_format
      : null)

  const match = spans.find(s => s.uri === initialUri)
  const fallbackSpan = match ?? spans.find(hasError) ?? spans[0] ?? null
  const routeJump = useMemo(
    () => (initialUri && match ? { uris: [initialUri], sequence: 0 } : null),
    [initialUri, match],
  )
  const jump = requested?.uris[0] === initialUri ? requested : routeJump

  const activeSelection: InspectorSelection | null = useMemo(() => {
    if (!inspectorOpen) return null
    if (manualSelection) return manualSelection
    if (fallbackSpan) return selectionFromSpan(fallbackSpan, model.spanMetaByUri)
    return null
  }, [inspectorOpen, manualSelection, fallbackSpan, model.spanMetaByUri])

  const activeSpanUri =
    activeSelection?.kind === 'span'
      ? activeSelection.span.uri
      : activeSelection?.spanUri ?? fallbackSpan?.uri ?? null

  function select(uris: string[], scrollToWorkspace = false) {
    const found = uris.filter(uri => spans.some(s => s.uri === uri))
    if (!found.length) {
      onSelect(uris[0])
      return
    }
    const targetSpan = spans.find(s => s.uri === found[0])!
    setView('trajectory')
    setInspectorOpen(true)
    setManualSelection(selectionFromSpan(targetSpan, model.spanMetaByUri))
    setRequested(old => ({ uris: found, sequence: (old?.sequence ?? 0) + 1 }))
    onSelect(found[0])
    if (scrollToWorkspace && workspaceRef.current) {
      const rect = workspaceRef.current.getBoundingClientRect()
      if (rect.top < 56 || rect.top > window.innerHeight * 0.6) {
        workspaceRef.current.scrollIntoView({ block: 'start', behavior: 'smooth' })
      }
    }
  }

  function handleSelectItem(item: TrajectoryItem) {
    const next = selectionFromItem(item, model.spanMetaByUri)
    if (!next) return
    setManualSelection(next)
    setInspectorOpen(true)
    if (next.kind === 'span') {
      onSelect(next.span.uri)
    } else {
      onSelect(null)
    }
  }

  function handleInspectFromConversation(uri: string) {
    const targetSpan = spans.find(s => s.uri === uri)
    if (!targetSpan) return
    setManualSelection(selectionFromSpan(targetSpan, model.spanMetaByUri))
    setInspectorOpen(true)
    onSelect(uri)
  }

  function closeInspector() {
    setInspectorOpen(false)
    setManualSelection(null)
    onSelect(null)
  }

  function toggleInspector() {
    if (inspectorOpen) {
      closeInspector()
    } else if (fallbackSpan) {
      setInspectorOpen(true)
      setManualSelection(selectionFromSpan(fallbackSpan, model.spanMetaByUri))
      onSelect(fallbackSpan.uri)
    }
  }

  function saveNote(note: Annotation) {
    setNotes(old =>
      old.some(n => n.annotation_id === note.annotation_id)
        ? old.map(n => (n.annotation_id === note.annotation_id ? note : n))
        : [...old, note],
    )
    onMutation()
  }

  function saveGrade(c: Calibration) {
    setGrades(old =>
      old.map(g => (g.grade_id === c.grade_id ? { ...g, calibrations: [...g.calibrations, c] } : g)),
    )
    onMutation()
  }

  const t = data.trajectory
  const parentId = t.metadata?.parent_trajectory_id
  const q = t.triage
  const trajectoryUri = `eval://${trajectoryId}`
  const displayTitle = t.title || t.task_id || trajectoryId
  const hasTriage =
    Boolean(q.slowest_llm) ||
    Boolean(q.slowest_tool) ||
    q.spin_loops.length > 0 ||
    q.context_jumps.length > 0
  const showInspector = inspectorOpen && Boolean(activeSelection)

  const tokenTitle =
    t.total_tokens !== null
      ? [
          `${m.inspector.tokenInput}: ${num(t.total_input_tokens)}`,
          `${m.inspector.tokenOutput}: ${num(t.total_output_tokens)}`,
          t.total_reasoning_tokens !== null
            ? `${m.inspector.tokenReasoning}: ${num(t.total_reasoning_tokens)}`
            : null,
        ]
          .filter(Boolean)
          .join(' · ')
      : undefined

  return (
    <>
      <div className="reader-nav-row">
        <div className="form-actions">
          <button type="button" className="quiet back-link" onClick={back}>
            <ArrowLeft size={15} />
            {backText}
          </button>
          {typeof parentId === 'string' && parentId && (
            <button
              type="button"
              className="compact"
              title={parentId}
              onClick={() => onOpenTrajectory(parentId)}
            >
              <GitBranch size={14} />
              {m.reader.parentTrajectory}
            </button>
          )}
        </div>
        <div className="form-actions">
          <button type="button" className="compact" onClick={() => onCompare(trajectoryId)}>
            <ArrowLeftRight size={14} />
            {m.reader.compareWithAnother}
          </button>
          <button type="button" className="compact" onClick={() => setExporting(true)}>
            <Download size={14} />
            {m.reader.exportBadcase}
          </button>
        </div>
      </div>

      <div className="page-header">
        <div className="page-title-group">
          <div className="page-title-row">
            <h1>{displayTitle}</h1>
            <OutcomeBadge value={t.outcome} />
            {t.partial && <span className="partial-flag">{m.common.partial}</span>}
          </div>
          {displayTitle !== trajectoryId && (
            <p className="reader-task-subtitle mono">{trajectoryId}</p>
          )}
          <div className="meta-line">
            <code className="mono">{trajectoryUri}</code>
            <CopyButton value={trajectoryUri} label={m.common.copyUri} />
            {t.group_name && <span className="traj-meta-tag">{t.group_name}</span>}
          </div>
        </div>
      </div>

      <div className="reader-summary-bar">
        <div className="reader-facts">
          <span title={m.common.turnsAndSpans(t.turn_count, t.span_count)}>
            <Layers3 size={14} className="muted" />
            {model.userTurnCount > 0
              ? m.trajectory.turnsAndSteps(model.userTurnCount, model.stepCount)
              : m.common.turnsAndSpans(t.turn_count, t.span_count)}
          </span>
          <span title={ms(t.duration_ms)}>
            <Clock3 size={14} className="muted" />
            {fmtDuration(t.duration_ms)}
          </span>
          {t.total_tokens !== null && (
            <span title={tokenTitle}>
              <Cpu size={14} className="muted" />
              {m.common.tokensValue(fmtCompactNum(t.total_tokens))}
            </span>
          )}
          {t.cache_hit_rate !== null && (
            <span>{m.trajectory.cacheHitSummary(pct(t.cache_hit_rate))}</span>
          )}
          {model.errorCount > 0 && (
            <span className="reader-fact-err">
              <AlertCircle size={14} />
              {m.trajectory.errorsOnly(model.errorCount)}
            </span>
          )}
        </div>

        <div className="reader-anchors">
          <button
            type="button"
            className="quiet compact"
            onClick={() => document.getElementById('judges')?.scrollIntoView({ behavior: 'smooth' })}
          >
            <Scale size={14} />
            {m.reader.gradesCount(grades.length)}
          </button>
          <button
            type="button"
            className="quiet compact"
            onClick={() =>
              document.getElementById('annotations')?.scrollIntoView({ behavior: 'smooth' })
            }
          >
            <MessageSquare size={14} />
            {m.reader.annotationsCount(notes.length)}
          </button>
        </div>
      </div>

      {hasTriage && (
        <div className="triage-bar" role="region" aria-label={m.reader.triageAria}>
          <span className="triage-label">
            <Zap size={14} />
            {m.reader.triageJumps}
          </span>
          {q.slowest_llm && (
            <button
              type="button"
              className="compact"
              onClick={() => select([q.slowest_llm!.uri])}
            >
              <Clock3 size={13} />
              {m.reader.slowestLlm(fmtDuration(q.slowest_llm.duration_ms))}
            </button>
          )}
          {q.slowest_tool && (
            <button
              type="button"
              className="compact"
              onClick={() => select([q.slowest_tool!.uri])}
            >
              <Wrench size={13} />
              {m.reader.slowestTool(fmtDuration(q.slowest_tool.duration_ms))}
            </button>
          )}
          {q.spin_loops.map((l, i) => (
            <button
              key={i}
              type="button"
              className="compact triage-alert-btn"
              onClick={() => select([l.start_uri, l.end_uri])}
            >
              <Repeat2 size={13} />
              {m.reader.spinLoop(m.reader.spinLoopKinds[l.kind] ?? l.kind, l.count)}
            </button>
          ))}
          {q.context_jumps.map(j => (
            <button
              key={j.span_uri}
              type="button"
              className="compact triage-alert-btn"
              onClick={() => select([j.span_uri])}
            >
              <GitBranch size={13} />
              {m.reader.contextJump(num(j.delta_tokens))}
            </button>
          ))}
        </div>
      )}

      {initialUri && !match && (
        <div className="callout" role="status">
          <div className="callout-main">
            <span>{m.reader.spanUnavailable(initialUri)}</span>
          </div>
        </div>
      )}

      <div
        className={'reader-stage ' + (showInspector ? 'with-inspector' : '')}
        ref={workspaceRef}
        style={{ scrollMarginTop: 72 }}
      >
        <section className="sheet traj-sheet" aria-label={m.trajectory.sheetAria}>
          <div className="reader-mode-bar">
            <div
              className="underline-tabs reader-mode-tabs"
              role="tablist"
              aria-label={m.trajectory.viewModeAria}
            >
              <button
                type="button"
                role="tab"
                aria-selected={view === 'trajectory'}
                onClick={() => setView('trajectory')}
              >
                {m.trajectory.tabTrajectory}
                <span className="count-text tabular">{model.stepCount}</span>
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={view === 'conversation'}
                onClick={() => setView('conversation')}
              >
                {m.trajectory.tabConversation}
                {model.userTurnCount > 0 && (
                  <span className="count-text tabular">{model.userTurnCount}</span>
                )}
              </button>
            </div>

            {fallbackSpan && (
              <button
                type="button"
                className={'compact quiet inspector-toggle-btn ' + (showInspector ? 'is-open' : '')}
                aria-pressed={showInspector}
                onClick={toggleInspector}
              >
                {showInspector ? <PanelRightClose size={15} /> : <PanelRightOpen size={15} />}
                <span>
                  {showInspector ? m.trajectory.hideInspector : m.trajectory.openInspector}
                </span>
              </button>
            )}
          </div>

          {view === 'trajectory' ? (
            <TrajectoryStream
              model={model}
              totalDurationMs={data.timeline.total_duration_ms}
              sourceFormat={sourceFormat}
              activeItemId={showInspector ? activeSelection?.itemId ?? null : null}
              activeSpanUri={showInspector ? activeSpanUri : null}
              notes={notes}
              jump={jump}
              inspectorOpen={showInspector}
              onSelect={handleSelectItem}
              onCloseInspector={closeInspector}
            />
          ) : (
            <ConversationView
              data={data}
              model={model}
              sourceFormat={sourceFormat}
              activeItemId={showInspector ? activeSelection?.itemId ?? null : null}
              activeSpanUri={showInspector ? activeSpanUri : null}
              onSelectItem={handleSelectItem}
              onInspectSpan={handleInspectFromConversation}
            />
          )}
        </section>

        {showInspector && activeSelection && (
          isMessageSelection(activeSelection) ? (
            <MessageInspector
              key={activeSelection.itemId}
              selection={activeSelection}
              spans={spans}
              sourceFormat={sourceFormat}
              annotate={setDraft}
              onJumpSpan={uri => select([uri])}
              onClose={closeInspector}
            />
          ) : (
            activeSelection.kind === 'span' && (
              <ToolInspector
                key={activeSelection.itemId}
                span={activeSelection.span}
                userTurnNumber={activeSelection.userTurnNumber}
                stepIndex={activeSelection.stepIndex}
                onOpenTrajectory={onOpenTrajectory}
                sourceFormat={sourceFormat}
                annotate={setDraft}
                onJumpSpan={uri => select([uri])}
                onClose={closeInspector}
              />
            )
          )
        )}
      </div>

      <div className="review-workspace">
        <JudgePanel
          trajectoryId={trajectoryId}
          grades={grades}
          jump={uris => select(uris, true)}
          onSave={saveGrade}
        />
        <AnnotationPanel
          trajectoryId={trajectoryId}
          active={activeSpanUri}
          notes={notes}
          edit={setDraft}
          jump={uris => select(uris, true)}
          removed={id => {
            setNotes(old => old.filter(n => n.annotation_id !== id))
            onMutation()
          }}
        />
      </div>

      {draft && (
        <NoteEditorModal
          trajectoryId={trajectoryId}
          draft={draft}
          close={() => setDraft(null)}
          save={note => {
            saveNote(note)
            setDraft(null)
          }}
        />
      )}

      {exporting && (
        <BadcaseExportModal trajectoryIds={[trajectoryId]} close={() => setExporting(false)} />
      )}
    </>
  )
}
