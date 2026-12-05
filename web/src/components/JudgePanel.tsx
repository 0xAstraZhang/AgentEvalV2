import { useState } from 'react'
import { Crosshair, Download, Pencil, Scale } from 'lucide-react'
import { api } from '../api/client'
import type { Calibration, Dimension, Grade } from '../api/types'
import { errorText, Facts, Field, ms, num, usd } from './shared'

const verdict = (v: boolean | null) => v === null ? '—' : v ? 'Pass' : 'Fail'
export default function JudgePanel({ run, grades, jump, onSave }: {
  run: string;
  grades: Grade[];
  jump: (uris: string[]) => void;
  onSave: (c: Calibration) => void
}) {
  return <section className="panel" id="judges">
    <div className="section-head">
      <h2><Scale />Judge review <span className="count">{grades.length}</span></h2>
      <a className="button compact" download href={api.calibrationDownload(run)}>
        <Download size={13} />Export Calibration Set (.jsonl)</a>
    </div>
    {grades.map(g => <article className="grade pad" key={g.grade_id}>
      <h3>{g.grader_name}<span className="badge">{g.grader_type}</span></h3>
      <div className="caption">Judge accounting</div>
      <Facts
        items={[
          ['Model', g.judge_accounting.model], ['Input tokens', num(g.judge_accounting.input_tokens)], ['Output tokens', num(g.judge_accounting.output_tokens)],
          ['Duration', ms(g.judge_accounting.duration_ms)], ['Cost', usd(g.judge_accounting.cost_usd)],
        ]}
      />
      {[null, ...g.dimensions].map((dim, i) => <Review key={i} grade={g} dim={dim} jump={jump} onSave={onSave} />)}
    </article>)}
    {!grades.length && <div className="blank">No grades recorded for this trial.</div>}
  </section>
}
function Review({ grade, dim, jump, onSave }: {
  grade: Grade;
  dim: Dimension | null;
  jump: (uris: string[]) => void;
  onSave: (c: Calibration) => void
}) {
  const [editing, setEditing] = useState(false)
  const [score, setScore] = useState(''), [passed, setPassed] = useState('')
  const [reason, setReason] = useState(''), [reviewer, setReviewer] = useState('')
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  const original = dim ?? grade
  const history = grade.calibrations.filter(c => c.dimension_name === (dim?.name ?? null))
  const refs = [...new Set(dim?.evidence_span_uris.length ? dim.evidence_span_uris : grade.evidence_span_uris)]
  return <div className="review-item">
    <div className="section-head">
      <h4>{dim?.name ?? 'Overall grade'}</h4>
      <span className="mono">
        {verdict(original.passed)} · {num(original.score)}
        {dim?.max_score != null && ' / ' + num(dim.max_score)}
      </span>
      <button className="compact" onClick={() => setEditing(!editing)}><Pencil size={12} />Calibrate</button>
    </div>
    {dim?.rationale && <p>{dim.rationale}</p>}
    <div className="flow">
      {refs.map(uri => <button className="evidence compact" key={uri} title={uri} onClick={() => jump([uri])}>
        <Crosshair size={12} />
        {uri.split('/').slice(-4).join('/')}
      </button>)}
      {refs.length > 1 && <button className="compact" onClick={() => jump(refs)}>Highlight all</button>}
    </div>
    {editing && <form
      className="editor"
      onSubmit={async e => {
        e.preventDefault();
        if (busy) return
        setBusy(true);
        setError('')
        try {
          const result = await api.calibrate(grade.grade_id, {
            dimension_name: dim?.name ?? null,
            original_score: original.score,
            original_passed: original.passed,
            calibrated_score: score === '' ? null : Number(score),
            calibrated_passed: passed === '' ? null : passed === 'true',
            rationale: reason || null,
            reviewer: reviewer || null
          })
          onSave(result);
          setEditing(false);
          setScore('');
          setPassed('');
          setReason('');
          setReviewer('')
        } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
      }}
    >
      <div className="form-grid">
        <Field label="Calibrated score">
          <input
            type="number"
            step="any"
            max={dim?.max_score ?? undefined}
            value={score}
            onChange={e => setScore(e.target.value)}
          />
        </Field>
        <Field label="Calibrated verdict">
          <select value={passed} onChange={e => setPassed(e.target.value)}>
            <option value="">Unspecified</option>
            <option value="true">Pass</option>
            <option value="false">Fail</option>
          </select>
        </Field>
      </div>
      <Field label="Rationale"><textarea value={reason} onChange={e => setReason(e.target.value)} /></Field>
      <Field label="Reviewer"><input value={reviewer} onChange={e => setReviewer(e.target.value)} /></Field>
      {error && <p className="error" role="alert">{error}</p>}
      <button className="primary" disabled={busy || (score === '' && passed === '')}>Save calibration</button>
    </form>}
    {!!history.length && <div className="history">
      <h4>Calibration history</h4>
      {history.map(c => <div key={c.calibration_id}>
        <b>{c.reviewer || 'Unnamed reviewer'}</b> <small>{c.created_at}</small>
        <p>Score {num(c.original_score)} → {num(c.calibrated_score)} · Verdict {verdict(c.original_passed)} → {verdict(c.calibrated_passed)}
        </p>
        {c.rationale && <p>{c.rationale}</p>}
      </div>)}
    </div>}
  </div>
}
