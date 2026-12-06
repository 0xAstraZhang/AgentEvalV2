import { useMemo, useRef, useState } from 'react'
import {
  ArrowLeft,
  Clock3,
  Download,
  GitBranch,
  Layers3,
  MessageSquare,
  Repeat2,
  Scale,
  Wrench,
  Zap,
} from 'lucide-react'
import { api } from '../api/client'
import type { Annotation, Calibration, Waterfall } from '../api/types'
import { CopyButton, ms, Notice, num, OutcomeBadge, useLoad } from './shared'
import AnnotationPanel, { NoteEditorModal, type NoteDraft } from './AnnotationPanel'
import BadcaseExportModal from './BadcaseExportModal'
import FourDimInspector from './FourDimInspector'
import JudgePanel from './JudgePanel'
import WaterfallTimeline, { hasError, type Jump } from './WaterfallTimeline'

interface Props {
  run: string
  trial: string
  initialUri: string | null
  backLabel: string
  back: () => void
  onSelect: (uri: string) => void
  onMutation: () => void
}

export default function TrajectoryReader(props: Props) {
  const { run, trial } = props
  const result = useLoad(JSON.stringify([run, trial]), signal => api.waterfall(run, trial, signal))
  return (
    <>
      {result.data ? (
        <Reader {...props} data={result.data} />
      ) : (
        <>
          <div className="reader-nav-row">
            <button type="button" className="quiet back-link" onClick={props.back}>
              <ArrowLeft size={15} />
              Back to {props.backLabel}
            </button>
          </div>
          <Notice {...result} loading="Loading trajectory..." />
        </>
      )}
    </>
  )
}

function Reader({
  run,
  trial,
  initialUri,
  data,
  back,
  backLabel,
  onSelect,
  onMutation,
}: Props & { data: Waterfall }) {
  const [grades, setGrades] = useState(data.grades)
  const [notes, setNotes] = useState(data.annotations)
  const [draft, setDraft] = useState<NoteDraft | null>(null)
  const [exporting, setExporting] = useState(false)
  const workspaceRef = useRef<HTMLDivElement>(null)

  const spans = useMemo(() => data.turns.flatMap(t => t.spans), [data.turns])
  const [requested, setRequested] = useState<Jump | null>(null)
  const match = spans.find(s => s.uri === initialUri)
  const active = match ?? spans.find(hasError) ?? spans[0]
  const routeJump = useMemo(
    () => (initialUri && match ? { uris: [initialUri], sequence: 0 } : null),
    [initialUri, match],
  )
  const jump = requested?.uris[0] === initialUri ? requested : routeJump

  function select(uris: string[], scrollToWorkspace = false) {
    const found = uris.filter(uri => spans.some(s => s.uri === uri))
    if (!found.length) {
      onSelect(uris[0])
      return
    }
    setRequested(old => ({ uris: found, sequence: (old?.sequence ?? 0) + 1 }))
    onSelect(found[0])
    if (scrollToWorkspace && workspaceRef.current) {
      const rect = workspaceRef.current.getBoundingClientRect()
      if (rect.top < 56 || rect.top > window.innerHeight * 0.6) {
        workspaceRef.current.scrollIntoView({ block: 'start', behavior: 'smooth' })
      }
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

  const t = data.trial
  const q = t.triage
  const trialUri = `eval://${run}/${trial}`
  const hasTriage =
    Boolean(q.slowest_llm) ||
    Boolean(q.slowest_tool) ||
    q.spin_loops.length > 0 ||
    q.context_jumps.length > 0

  return (
    <>
      <div className="reader-nav-row">
        <button type="button" className="quiet back-link" onClick={back}>
          <ArrowLeft size={15} />
          Back to {backLabel}
        </button>
        <button type="button" className="compact" onClick={() => setExporting(true)}>
          <Download size={14} />
          Export badcase
        </button>
      </div>

      <div className="page-header">
        <div className="page-title-group">
          <div className="page-title-row">
            <h1>{trial}</h1>
            <OutcomeBadge value={t.outcome} />
            {t.partial && <span className="partial-flag">Partial</span>}
          </div>
          <div className="meta-line">
            <code className="mono">{trialUri}</code>
            <CopyButton value={trialUri} label="Copy URI" />
          </div>
        </div>
      </div>

      <div className="reader-summary-bar">
        <div className="reader-facts">
          <span>
            <Layers3 size={14} className="muted" />
            {t.turn_count} {t.turn_count === 1 ? 'turn' : 'turns'}, {t.span_count}{' '}
            {t.span_count === 1 ? 'span' : 'spans'}
          </span>
          <span>
            <Clock3 size={14} className="muted" />
            {ms(t.duration_ms)}
          </span>
          {t.total_tokens !== null && <span>{num(t.total_tokens)} tokens</span>}
        </div>

        <div className="reader-anchors">
          <button
            type="button"
            className="quiet compact"
            onClick={() => document.getElementById('judges')?.scrollIntoView({ behavior: 'smooth' })}
          >
            <Scale size={14} />
            {grades.length} {grades.length === 1 ? 'grade' : 'grades'}
          </button>
          <button
            type="button"
            className="quiet compact"
            onClick={() =>
              document.getElementById('annotations')?.scrollIntoView({ behavior: 'smooth' })
            }
          >
            <MessageSquare size={14} />
            {notes.length} {notes.length === 1 ? 'annotation' : 'annotations'}
          </button>
        </div>
      </div>

      {hasTriage && (
        <div className="triage-bar" role="region" aria-label="Triage jump targets">
          <span className="triage-label">
            <Zap size={14} />
            Triage jumps
          </span>
          {q.slowest_llm && (
            <button
              type="button"
              className="compact"
              onClick={() => select([q.slowest_llm!.uri])}
            >
              <Clock3 size={13} />
              Slowest LLM ({ms(q.slowest_llm.duration_ms)})
            </button>
          )}
          {q.slowest_tool && (
            <button
              type="button"
              className="compact"
              onClick={() => select([q.slowest_tool!.uri])}
            >
              <Wrench size={13} />
              Slowest tool ({ms(q.slowest_tool.duration_ms)})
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
              Spin loop: {l.kind} ×{l.count}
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
              Context jump +{num(j.delta_tokens)} tokens
            </button>
          ))}
        </div>
      )}

      {initialUri && !match && (
        <div className="callout" role="status">
          <div className="callout-main">
            <span>Span unavailable in this trial: {initialUri}</span>
          </div>
        </div>
      )}

      <div className="reader-workspace" ref={workspaceRef} style={{ scrollMarginTop: 72 }}>
        <WaterfallTimeline
          data={data}
          active={active?.uri ?? null}
          notes={notes}
          jump={jump}
          select={uri => select([uri])}
        />
        {active ? (
          <FourDimInspector key={active.uri} span={active} annotate={setDraft} />
        ) : (
          <section className="sheet empty-state">
            <span>Span details will appear once a span is recorded.</span>
          </section>
        )}
      </div>

      <div className="review-workspace">
        <JudgePanel
          run={run}
          grades={grades}
          jump={uris => select(uris, true)}
          onSave={saveGrade}
        />
        <AnnotationPanel
          run={run}
          active={active?.uri ?? null}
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
          run={run}
          trial={trial}
          draft={draft}
          close={() => setDraft(null)}
          save={note => {
            saveNote(note)
            setDraft(null)
          }}
        />
      )}

      {exporting && (
        <BadcaseExportModal run={run} trials={[trial]} close={() => setExporting(false)} />
      )}
    </>
  )
}
