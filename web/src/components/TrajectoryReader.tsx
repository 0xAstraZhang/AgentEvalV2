import { useMemo, useState } from 'react'
import { ArrowLeft, Clock3, Download, GitBranch, Layers3, ListTree, MessageSquare, Repeat2, Scale, Wrench, Zap } from 'lucide-react'
import { api } from '../api/client'
import type { Annotation, Calibration, Waterfall } from '../api/types'
import { ms, Notice, num, OutcomeBadge, useLoad } from './shared'
import AnnotationPanel, { type NoteDraft } from './AnnotationPanel'
import BadcaseExportModal from './BadcaseExportModal'
import FourDimInspector from './FourDimInspector'
import JudgePanel from './JudgePanel'
import WaterfallTimeline, { hasError, type Jump } from './WaterfallTimeline'

interface Props {
  run: string;
  trial: string;
  initialUri: string | null;
  backLabel: string;
  back: () => void
  onSelect: (uri: string) => void;
  onMutation: () => void
}
export default function TrajectoryReader(props: Props) {
  const { run, trial } = props
  const result = useLoad(JSON.stringify([run, trial]), signal => api.waterfall(run, trial, signal))
  return <>
    <button className="quiet back" onClick={props.back}>
      <ArrowLeft size={14} />Back to {props.backLabel}
    </button>
    {result.data ? <Reader {...props} data={result.data} /> : <Notice {...result} />}
  </>
}
function Reader({ run, trial, initialUri, data, onSelect, onMutation }: Props & { data: Waterfall }) {
  const [grades, setGrades] = useState(data.grades), [notes, setNotes] = useState(data.annotations)
  const [draft, setDraft] = useState<NoteDraft | null>(null), [exporting, setExporting] = useState(false)
  const spans = useMemo(() => data.turns.flatMap(t => t.spans), [data.turns])
  const [requested, setRequested] = useState<Jump | null>(null)
  const match = spans.find(s => s.uri === initialUri)
  const active = match ?? spans.find(hasError) ?? spans[0]
  const routeJump = useMemo(() => initialUri && match ? { uris: [initialUri], sequence: 0 } : null, [initialUri, match])
  const jump = requested?.uris[0] === initialUri ? requested : routeJump
  function select(uris: string[]) {
    const found = uris.filter(uri => spans.some(s => s.uri === uri))
    if (!found.length) {
      onSelect(uris[0]);
      return
    }
    setRequested(old => ({ uris: found, sequence: (old?.sequence ?? 0) + 1 }))
    onSelect(found[0])
  }
  function saveNote(note: Annotation) {
    setNotes(old => old.some(n => n.annotation_id === note.annotation_id) ? old.map(n => n.annotation_id === note.annotation_id ? note : n) : [...old, note])
    onMutation()
  }
  function saveGrade(c: Calibration) {
    setGrades(old => old.map(g => g.grade_id === c.grade_id ? { ...g, calibrations: [...g.calibrations, c] } : g));
    onMutation()
  }
  const t = data.trial, q = t.triage
  return <>
    <div className="page-head">
      <div>
        <div className="eyebrow"><ListTree size={14} />Trajectory reader</div>
        <h1>{trial}</h1>
        <div className="metadata">
          <code>eval://{run}/{trial}</code>
          <OutcomeBadge value={t.outcome} />
          {t.partial && <span className="badge amber">PARTIAL</span>}
        </div>
      </div>
      <button onClick={() => setExporting(true)}><Download size={15} />Export Badcase</button>
    </div>
    <div className="reader-strip">
      <span><Layers3 />{t.turn_count} turns · {t.span_count} spans</span>
      <span><Clock3 />{ms(t.duration_ms)}</span>
      <button className="quiet" onClick={() => document.getElementById('judges')?.scrollIntoView()}>
        <Scale />
        {grades.length} {grades.length === 1 ? 'grade' : 'grades'}
      </button>
      <button className="quiet" onClick={() => document.getElementById('annotations')?.scrollIntoView()}>
        <MessageSquare />
        {notes.length} {notes.length === 1 ? 'annotation' : 'annotations'}
      </button>
    </div>
    <div className="quick-jumps">
      <span className="caption"><Zap size={14} />Triage jumps</span>
      {q.slowest_llm && <button className="compact" onClick={() => select([q.slowest_llm!.uri])}>
        <Clock3 size={12} />Slowest LLM · {ms(q.slowest_llm.duration_ms)}
      </button>}
      {q.slowest_tool && <button className="compact" onClick={() => select([q.slowest_tool!.uri])}>
        <Wrench size={12} />Slowest tool · {ms(q.slowest_tool.duration_ms)}
      </button>}
      {q.spin_loops.map((l, i) => <button className="compact jump" key={i} onClick={() => select([l.start_uri, l.end_uri])}>
        <Repeat2 size={12} />Spin loop · {l.kind} ×{l.count}
      </button>)}
      {q.context_jumps.map(j => <button className="compact jump" key={j.span_uri} onClick={() => select([j.span_uri])}>
        <GitBranch size={12} />Context jump +{num(j.delta_tokens)} tokens</button>)}
      {!q.slowest_llm && !q.slowest_tool && !q.spin_loops.length && !q.context_jumps.length && <span className="muted">No observed triage signals</span>}
    </div>
    {initialUri && !match && <div className="warning">Span unavailable in this trial · {initialUri}</div>}
    <div className="reader-grid">
      <WaterfallTimeline
        data={data}
        active={active?.uri ?? null}
        notes={notes}
        jump={jump}
        select={uri => select([uri])}
      />
      {active ? <FourDimInspector key={active.uri} span={active} annotate={setDraft} /> : <div className="panel blank">Span details will appear when a span is recorded.</div>}
    </div>
    <div className="review-grid">
      <JudgePanel run={run} grades={grades} jump={select} onSave={saveGrade} />
      <AnnotationPanel
        run={run}
        trial={trial}
        active={active?.uri ?? null}
        notes={notes}
        draft={draft}
        edit={setDraft}
        saved={saveNote}
        jump={select}
        removed={id => {
          setNotes(old => old.filter(n => n.annotation_id !== id));
          onMutation()
        }}
      />
    </div>
    {exporting && <BadcaseExportModal run={run} trials={[trial]} close={() => setExporting(false)} />}
  </>
}
