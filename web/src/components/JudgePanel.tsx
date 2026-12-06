import { useState } from 'react'
import { Crosshair, Download, Pencil } from 'lucide-react'
import { api } from '../api/client'
import type { Calibration, Dimension, Grade } from '../api/types'
import { errorText, Facts, Field, ms, num, usd } from './shared'
import { useI18n } from '../i18n'

export default function JudgePanel({
  trajectoryId,
  grades,
  jump,
  onSave,
}: {
  trajectoryId: string
  grades: Grade[]
  jump: (uris: string[]) => void
  onSave: (c: Calibration) => void
}) {
  const { m } = useI18n()
  return (
    <section className="sheet" id="judges" style={{ scrollMarginTop: 72 }}>
      <div className="sheet-header">
        <h2>
          {m.judge.title}
          <span className="count-text">{grades.length}</span>
        </h2>
        <a className="btn compact" download href={api.calibrationDownload(trajectoryId)}>
          <Download size={14} />
          {m.judge.exportCalibrations}
        </a>
      </div>

      {grades.map(g => (
        <article className="grade-block" key={g.grade_id}>
          <div className="grade-title">
            <h3>{g.grader_name}</h3>
            <span className="count-text">
              {g.grader_type === 'llm_judge' ? m.judge.llmJudge : m.judge.deterministic}
            </span>
          </div>

          <Facts
            items={[
              [m.judge.model, g.judge_accounting.model],
              [m.judge.inputTokens, num(g.judge_accounting.input_tokens)],
              [m.judge.outputTokens, num(g.judge_accounting.output_tokens)],
              [m.judge.duration, ms(g.judge_accounting.duration_ms)],
              [m.judge.cost, usd(g.judge_accounting.cost_usd)],
            ]}
          />

          {[null, ...g.dimensions].map((dim, i) => (
            <Review key={i} grade={g} dim={dim} jump={jump} onSave={onSave} />
          ))}
        </article>
      ))}

      {!grades.length && <div className="empty-state">{m.judge.empty}</div>}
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
  const { m } = useI18n()
  const verdict = (v: boolean | null) => (v === null ? '-' : v ? m.common.pass : m.common.fail)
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
        <h4>{dim?.name ?? m.judge.overallGrade}</h4>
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
            {m.judge.calibrate}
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
              {m.judge.highlightAll}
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
            <Field label={m.judge.calibratedScore}>
              <input
                type="number"
                step="any"
                max={dim?.max_score ?? undefined}
                value={score}
                onChange={e => setScore(e.target.value)}
              />
            </Field>
            <Field label={m.judge.calibratedVerdict}>
              <select value={passed} onChange={e => setPassed(e.target.value)}>
                <option value="">{m.judge.unspecified}</option>
                <option value="true">{m.common.pass}</option>
                <option value="false">{m.common.fail}</option>
              </select>
            </Field>
          </div>
          <Field label={m.judge.rationale}>
            <textarea rows={2} value={reason} onChange={e => setReason(e.target.value)} />
          </Field>
          <Field label={m.judge.reviewer}>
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
              {m.judge.saveCalibration}
            </button>
            <button
              type="button"
              className="compact quiet"
              disabled={busy}
              onClick={() => setEditing(false)}
            >
              {m.common.cancel}
            </button>
          </div>
        </form>
      )}

      {history.length > 0 && (
        <div className="history-list">
          <strong>{m.judge.calibrationHistory}</strong>
          {history.map(c => (
            <div className="history-entry" key={c.calibration_id}>
              <div>
                <strong>{c.reviewer || m.judge.unnamedReviewer}</strong>{' '}
                <span className="muted">{c.created_at}</span>
              </div>
              <div className="mono">
                {m.judge.historyDiff(
                  num(c.original_score),
                  num(c.calibrated_score),
                  verdict(c.original_passed),
                  verdict(c.calibrated_passed),
                )}
              </div>
              {c.rationale && <p className="prose">{c.rationale}</p>}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
