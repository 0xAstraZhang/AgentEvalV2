import { useState } from 'react'
import { Crosshair, Download, Pencil } from 'lucide-react'
import { api } from '../api/client'
import type { Calibration, Dimension, Grade } from '../api/types'
import { errorText, Facts, Field, ms, num, usd } from './shared'

const verdict = (v: boolean | null) => (v === null ? '-' : v ? 'Pass' : 'Fail')

export default function JudgePanel({
  run,
  grades,
  jump,
  onSave,
}: {
  run: string
  grades: Grade[]
  jump: (uris: string[]) => void
  onSave: (c: Calibration) => void
}) {
  return (
    <section className="sheet" id="judges" style={{ scrollMarginTop: 72 }}>
      <div className="sheet-header">
        <h2>
          Judge review
          <span className="count-text">{grades.length}</span>
        </h2>
        <a className="btn compact" download href={api.calibrationDownload(run)}>
          <Download size={14} />
          Export calibrations
        </a>
      </div>

      {grades.map(g => (
        <article className="grade-block" key={g.grade_id}>
          <div className="grade-title">
            <h3>{g.grader_name}</h3>
            <span className="count-text">
              {g.grader_type === 'llm_judge' ? 'LLM judge' : 'Deterministic'}
            </span>
          </div>

          <Facts
            items={[
              ['Model', g.judge_accounting.model],
              ['Input tokens', num(g.judge_accounting.input_tokens)],
              ['Output tokens', num(g.judge_accounting.output_tokens)],
              ['Duration', ms(g.judge_accounting.duration_ms)],
              ['Cost', usd(g.judge_accounting.cost_usd)],
            ]}
          />

          {[null, ...g.dimensions].map((dim, i) => (
            <Review key={i} grade={g} dim={dim} jump={jump} onSave={onSave} />
          ))}
        </article>
      ))}

      {!grades.length && (
        <div className="empty-state">No grades recorded for this trial.</div>
      )}
    </section>
  )
}

function Review({
  grade,
  dim,
  jump,
  onSave,
}: {
  grade: Grade
  dim: Dimension | null
  jump: (uris: string[]) => void
  onSave: (c: Calibration) => void
}) {
  const [editing, setEditing] = useState(false)
  const [score, setScore] = useState('')
  const [passed, setPassed] = useState('')
  const [reason, setReason] = useState('')
  const [reviewer, setReviewer] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const original = dim ?? grade
  const history = grade.calibrations.filter(c => c.dimension_name === (dim?.name ?? null))
  const refs = [
    ...new Set(dim?.evidence_span_uris.length ? dim.evidence_span_uris : grade.evidence_span_uris),
  ]

  return (
    <div className="review-row">
      <div className="review-row-head">
        <h4>{dim?.name ?? 'Overall grade'}</h4>
        <div className="review-score">
          <span
            className={
              original.passed === true
                ? 'delta-positive'
                : original.passed === false
                  ? 'delta-negative'
                  : 'muted'
            }
          >
            {verdict(original.passed)}
          </span>
          <span>
            {num(original.score)}
            {dim?.max_score != null ? ' / ' + num(dim.max_score) : ''}
          </span>
          <button
            type="button"
            className="compact"
            aria-expanded={editing}
            onClick={() => setEditing(!editing)}
          >
            <Pencil size={12} />
            Calibrate
          </button>
        </div>
      </div>

      {dim?.rationale && <p className="prose">{dim.rationale}</p>}

      {refs.length > 0 && (
        <div className="evidence-row">
          {refs.map(uri => (
            <button
              key={uri}
              type="button"
              className="compact evidence-btn"
              title={uri}
              onClick={() => jump([uri])}
            >
              <Crosshair size={12} />
              {uri.split('/').slice(-4).join('/')}
            </button>
          ))}
          {refs.length > 1 && (
            <button type="button" className="compact quiet" onClick={() => jump(refs)}>
              Highlight all
            </button>
          )}
        </div>
      )}

      {editing && (
        <form
          className="inline-editor"
          onSubmit={async e => {
            e.preventDefault()
            if (busy) return
            setBusy(true)
            setError('')
            try {
              const result = await api.calibrate(grade.grade_id, {
                dimension_name: dim?.name ?? null,
                original_score: original.score,
                original_passed: original.passed,
                calibrated_score: score === '' ? null : Number(score),
                calibrated_passed: passed === '' ? null : passed === 'true',
                rationale: reason || null,
                reviewer: reviewer || null,
              })
              onSave(result)
              setEditing(false)
              setScore('')
              setPassed('')
              setReason('')
              setReviewer('')
            } catch (e) {
              setError(errorText(e))
            } finally {
              setBusy(false)
            }
          }}
        >
          <div className="form-row">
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
          <Field label="Rationale">
            <textarea rows={2} value={reason} onChange={e => setReason(e.target.value)} />
          </Field>
          <Field label="Reviewer">
            <input value={reviewer} onChange={e => setReviewer(e.target.value)} />
          </Field>
          {error && (
            <p className="error-text" role="alert">
              {error}
            </p>
          )}
          <div className="form-actions">
            <button
              type="submit"
              className="primary compact"
              disabled={busy || (score === '' && passed === '')}
            >
              Save calibration
            </button>
            <button
              type="button"
              className="compact quiet"
              disabled={busy}
              onClick={() => setEditing(false)}
            >
              Cancel
            </button>
          </div>
        </form>
      )}

      {history.length > 0 && (
        <div className="history-list">
          <strong>Calibration history</strong>
          {history.map(c => (
            <div className="history-entry" key={c.calibration_id}>
              <div>
                <strong>{c.reviewer || 'Unnamed reviewer'}</strong>{' '}
                <span className="muted">{c.created_at}</span>
              </div>
              <div className="mono">
                Score {num(c.original_score)} → {num(c.calibrated_score)} | Verdict{' '}
                {verdict(c.original_passed)} → {verdict(c.calibrated_passed)}
              </div>
              {c.rationale && <p className="prose">{c.rationale}</p>}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
