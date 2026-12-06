import { useEffect, useRef } from 'react'
import {
  ArrowDownToLine,
  ArrowLeftRight,
  ArrowRight,
  ChevronRight,
  ExternalLink,
  TriangleAlert,
} from 'lucide-react'
import { api } from '../api/client'
import type { Category, RunItem, TaskDiff } from '../api/types'
import {
  Field,
  formatInterval,
  ms,
  Notice,
  num,
  OutcomeBadge,
  pct,
  signed,
  spanName,
  useLoad,
  type OpenReader,
} from './shared'

const labels: Record<Category, string> = {
  fixed: 'Fixed',
  regressed: 'Regressed',
  still_failing: 'Still failing',
  still_passing: 'Still passing',
  infra_excluded: 'Infra excluded',
  partial_excluded: 'Partial excluded',
  digest_mismatch: 'Digest mismatch',
  unmatched: 'Unmatched / ambiguous',
}

const classifications = ['regressed', 'fixed', 'still_failing', 'still_passing'] as const
const excludedLabel = 'Excluded / mismatch'
const pp = (v: number | null) => (v === null ? '-' : signed(v * 100, 1) + ' pp')

const metricDeltaLabels: Record<string, string> = {
  duration_ms: 'Duration (ms)',
  total_tokens: 'Tokens',
  cache_hit_rate: 'Cache hit',
  tool_error_count: 'Tool errors',
}

interface Props {
  runs: RunItem[]
  base: string
  cand: string
  task: string | null
  filter: string
  onChange: (changes: Record<string, string | null>) => void
  openReader: OpenReader
}

export default function SideBySideDiff({
  runs,
  base,
  cand,
  task,
  filter,
  onChange,
  openReader,
}: Props) {
  const paired = !!base && !!cand && base !== cand
  const result = useLoad(paired ? JSON.stringify([base, cand]) : null, sig =>
    api.diff(base, cand, sig),
  )
  const diff = result.data?.diff
  const taskRows = result.data?.task_rows ?? []
  const comparison = useRef<HTMLElement>(null)

  const ambiguous = diff?.unmatched_or_ambiguous_tasks.find(t => t.task_id === task)
  const canAlign =
    !!diff &&
    task !== null &&
    !(ambiguous && (ambiguous.base_trial_ids.length > 1 || ambiguous.cand_trial_ids.length > 1))

  const excludedCount = taskRows.filter(
    row => !(classifications as readonly Category[]).includes(row.category),
  ).length

  const visibleTasks = taskRows.filter(row => {
    if (filter === 'All') return true
    if (filter === excludedLabel) {
      return !(classifications as readonly Category[]).includes(row.category)
    }
    return labels[row.category] === filter
  })

  const alignment = useLoad(paired && canAlign ? JSON.stringify([base, cand, task]) : null, sig =>
    api.task(base, cand, task!, sig),
  )

  useEffect(() => {
    if (task !== null) comparison.current?.scrollIntoView({ block: 'start', behavior: 'smooth' })
  }, [task, result.data])

  const deltaClass =
    diff?.pass_rate_delta == null
      ? ''
      : diff.pass_rate_delta > 0
        ? 'delta-positive'
        : diff.pass_rate_delta < 0
          ? 'delta-negative'
          : ''

  const tabs: [string, number][] = [
    ['All', taskRows.length],
    ...classifications.map(k => [labels[k], diff ? diff[k].length : 0] as [string, number]),
    [excludedLabel, excludedCount],
  ]

  return (
    <>
      <div className="page-header">
        <div className="page-title-group">
          <h1>Compare runs</h1>
          <div className="meta-line">
            <span>Paired task comparison with bootstrap 95% confidence interval</span>
          </div>
        </div>
      </div>

      <section className="sheet compare-bar" aria-label="Run selection">
        <Field label="Baseline run">
          <select
            value={base}
            onChange={e => onChange({ run: e.target.value, task: null, category: null })}
          >
            {runs.map(r => (
              <option key={r.run_id} value={r.run_id}>
                {r.run_id}
              </option>
            ))}
          </select>
        </Field>

        <button
          type="button"
          className="compare-swap icon-only"
          title="Swap baseline and candidate runs"
          aria-label="Swap baseline and candidate runs"
          disabled={!paired}
          onClick={() => onChange({ run: cand, cand: base, task: null })}
        >
          <ArrowLeftRight size={15} />
        </button>

        <Field label="Candidate run">
          <select
            value={cand}
            onChange={e => onChange({ cand: e.target.value, task: null, category: null })}
          >
            {!cand && <option value="">Select a run</option>}
            {runs.map(r => (
              <option key={r.run_id} value={r.run_id}>
                {r.run_id}
              </option>
            ))}
          </select>
        </Field>
      </section>

      {!paired ? (
        <section className="sheet empty-state">
          <span>Select two different runs above to compare paired tasks.</span>
        </section>
      ) : !diff ? (
        <Notice {...result} loading="Computing paired diff..." />
      ) : (
        <>
          <section className="sheet" aria-label="Comparison summary">
            <div className="metrics-ledger">
              <article className="metric-cell">
                <div className="metric-label">Paired tasks</div>
                <div className="metric-value">{num(diff.paired_tasks)}</div>
                <div className="metric-sub tabular">
                  <span className="delta-positive">{diff.fixed.length} fixed</span>,{' '}
                  <span className="delta-negative">{diff.regressed.length} regressed</span>
                </div>
              </article>

              <article className="metric-cell">
                <div className="metric-label">Pass rate (baseline to candidate)</div>
                <div className="metric-value" style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span>{pct(diff.base_pass_rate)}</span>
                  <ArrowRight size={18} className="muted" />
                  <span>{pct(diff.cand_pass_rate)}</span>
                </div>
                <div className="metric-sub tabular">
                  {diff.still_passing.length} still passing, {diff.still_failing.length} still
                  failing
                </div>
              </article>

              <article className="metric-cell">
                <div className="metric-label">Pass rate delta</div>
                <div className={'metric-value ' + deltaClass}>{pp(diff.pass_rate_delta)}</div>
                <div className="metric-sub">Candidate minus baseline</div>
              </article>

              <article className="metric-cell">
                <div className="metric-label">Paired bootstrap 95% CI</div>
                <div className="metric-value">
                  {formatInterval(diff.pass_rate_delta_ci_95, pp)}
                </div>
                <div className="metric-sub">Paired task resampling</div>
              </article>
            </div>

            <div className="audit-strip">
              <span>
                Digest mismatches<strong>{diff.digest_mismatches.length}</strong>
              </span>
              <span>
                Partial excluded<strong>{diff.partial_excluded.length}</strong>
              </span>
              <span>
                Infra excluded<strong>{diff.infra_excluded.length}</strong>
              </span>
              <span>
                Unmatched / ambiguous<strong>{diff.unmatched_or_ambiguous_tasks.length}</strong>
              </span>
            </div>
          </section>

          {diff.error_deltas.length > 0 && (
            <section className="sheet">
              <div className="sheet-header">
                <h2>
                  Error signature deltas
                  <span className="count-text">{diff.error_deltas.length}</span>
                </h2>
              </div>
              <div className="sheet-body error-delta-list">
                {diff.error_deltas.map(e => (
                  <span className="error-delta-item" key={e.error_signature}>
                    <span>{e.error_signature}</span>
                    <strong
                      className={
                        e.delta < 0 ? 'delta-positive' : e.delta > 0 ? 'delta-negative' : 'muted'
                      }
                    >
                      {e.base_count} → {e.cand_count} ({signed(e.delta)})
                    </strong>
                  </span>
                ))}
              </div>
            </section>
          )}

          <section className="sheet">
            <div className="sheet-header">
              <h2>
                Task comparison
                <span className="count-text">
                  {visibleTasks.length} {visibleTasks.length === 1 ? 'task' : 'tasks'}
                </span>
              </h2>
            </div>

            <div className="underline-tabs" role="tablist" aria-label="Filter tasks by change">
              {tabs.map(([label, count]) => (
                <button
                  key={label}
                  type="button"
                  role="tab"
                  aria-selected={label === filter}
                  onClick={() => onChange({ category: label, task: null })}
                >
                  <span>{label}</span>
                  <span className="tab-count">{count}</span>
                </button>
              ))}
            </div>

            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Task</th>
                    <th>Change</th>
                    <th>Baseline</th>
                    <th>Candidate</th>
                    <th className="num">Duration</th>
                    <th className="num">Tokens</th>
                    <th style={{ width: 32 }} aria-label="Inspect" />
                  </tr>
                </thead>
                <tbody>
                  {visibleTasks.map(r => (
                    <tr
                      key={JSON.stringify(r.task_id)}
                      className={r.task_id !== null && task === r.task_id ? 'selected-row' : ''}
                      onClick={() => r.task_id !== null && onChange({ task: r.task_id })}
                    >
                      <td>
                        {r.task_id !== null ? (
                          <button
                            type="button"
                            className="trial-cell-btn"
                            onClick={e => {
                              e.stopPropagation()
                              onChange({ task: r.task_id })
                            }}
                          >
                            {r.task_id || '(empty ID)'}
                          </button>
                        ) : (
                          <div>
                            <span className="muted">Missing task ID</span>
                            {diff.unmatched_or_ambiguous_tasks
                              .filter(a => a.task_id === null)
                              .map((a, i) => (
                                <div key={i} style={{ marginTop: 6 }}>
                                  <TrialLinks
                                    base={base}
                                    cand={cand}
                                    item={a}
                                    openReader={openReader}
                                  />
                                </div>
                              ))}
                          </div>
                        )}
                      </td>
                      <td>
                        <span className={'status-pill tone-' + r.category}>
                          <i className="status-dot" />
                          {labels[r.category]}
                        </span>
                      </td>
                      <td>
                        <OutcomeBadge value={r.base_outcome} />
                        {r.base_partial && <span className="partial-flag">Partial</span>}
                      </td>
                      <td>
                        <OutcomeBadge value={r.cand_outcome} />
                        {r.cand_partial && <span className="partial-flag">Partial</span>}
                      </td>
                      <td className="num mono">
                        {r.base_duration_ms !== null || r.cand_duration_ms !== null
                          ? `${ms(r.base_duration_ms)} → ${ms(r.cand_duration_ms)}`
                          : '-'}
                      </td>
                      <td className="num mono">
                        {r.base_tokens !== null || r.cand_tokens !== null
                          ? `${num(r.base_tokens)} → ${num(r.cand_tokens)}`
                          : '-'}
                      </td>
                      <td>
                        <ChevronRight size={15} className="muted" />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {!visibleTasks.length && (
              <div className="empty-state">No tasks in this category.</div>
            )}
          </section>

          {task !== null && (
            <section className="sheet" ref={comparison} style={{ scrollMarginTop: 72 }}>
              <div className="aligned-header-bar">
                <h2>
                  Aligned turns
                  <span className="count-text mono">{task}</span>
                </h2>
              </div>

              {!canAlign && ambiguous ? (
                <div className="sheet-body" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  <p>Multiple trials match this task. Open an individual trajectory below.</p>
                  <TrialLinks base={base} cand={cand} item={ambiguous} openReader={openReader} />
                </div>
              ) : alignment.data ? (
                <Aligned data={alignment.data} openReader={openReader} />
              ) : (
                <Notice {...alignment} loading="Loading aligned turns..." />
              )}
            </section>
          )}
        </>
      )}
    </>
  )
}

function TrialLinks({
  base,
  cand,
  item,
  openReader,
}: Pick<Props, 'base' | 'cand' | 'openReader'> & {
  item: { base_trial_ids: string[]; cand_trial_ids: string[] }
}) {
  return (
    <div className="form-actions">
      {(
        [
          [base, item.base_trial_ids],
          [cand, item.cand_trial_ids],
        ] as const
      ).flatMap(([run, trials]) =>
        trials.map(t => (
          <button
            key={JSON.stringify([run, t])}
            type="button"
            className="compact"
            onClick={e => {
              e.stopPropagation()
              openReader(run, t)
            }}
          >
            <span className="mono">
              {run} / {t}
            </span>
            <ExternalLink size={12} />
          </button>
        )),
      )}
    </div>
  )
}

function Aligned({ data: d, openReader }: { data: TaskDiff; openReader: OpenReader }) {
  const first = useRef<HTMLElement>(null)

  return (
    <div>
      {!d.digest_match && (
        <div style={{ padding: '14px 20px 0' }}>
          <div className="callout" role="status">
            <div className="callout-main">
              <TriangleAlert size={16} />
              <span>
                {d.base_trial && d.cand_trial
                  ? 'Task digests differ. Inputs may have changed between runs.'
                  : 'Only one run contains a trial for this task. Digest comparison is unavailable.'}
              </span>
            </div>
          </div>
        </div>
      )}

      <div className="aligned-header-bar">
        {d.first_divergence_turn !== null ? (
          <button
            type="button"
            className="compact triage-alert-btn"
            onClick={() => first.current?.scrollIntoView({ block: 'center', behavior: 'smooth' })}
          >
            <ArrowDownToLine size={14} />
            Jump to first divergence (Turn {d.first_divergence_turn})
          </button>
        ) : (
          <span className="muted">No turn divergence observed</span>
        )}
      </div>

      <dl className="delta-strip">
        {Object.entries(d.metric_deltas).map(([key, v]) => (
          <div key={key}>
            <dt>{metricDeltaLabels[key] ?? key.replaceAll('_', ' ')}</dt>
            <dd>{key === 'cache_hit_rate' ? pp(v) : signed(v)}</dd>
          </div>
        ))}
      </dl>

      <div className="split-columns-head">
        {(
          [
            ['Baseline', d.base_trial],
            ['Candidate', d.cand_trial],
          ] as const
        ).map(([label, trial]) => (
          <div key={label}>
            <h3>{label}</h3>
            {trial ? (
              <button
                type="button"
                className="compact"
                title={'Open trial in Trajectory Reader: ' + trial.trial_id}
                onClick={() => openReader(trial.run_id, trial.trial_id)}
              >
                <span className="mono">{trial.trial_id}</span>
                <ExternalLink size={12} />
              </button>
            ) : (
              <span className="muted">No trial</span>
            )}
          </div>
        ))}
      </div>

      {d.aligned_turns.map(t => (
        <article
          key={t.turn_idx}
          ref={t.turn_idx === d.first_divergence_turn ? first : undefined}
          className={'aligned-turn ' + (t.diverged ? 'diverged' : '')}
        >
          <div className="aligned-turn-head">
            <strong>Turn {t.turn_idx}</strong>
            {t.divergence_reasons.length > 0 && (
              <span className="divergence-note">
                Diverged: {t.divergence_reasons.join(', ')}
              </span>
            )}
          </div>
          <div className="split-grid">
            {(
              [
                ['base', t.base_spans],
                ['cand', t.cand_spans],
              ] as const
            ).map(([side, spans]) => (
              <div key={side} className="split-col">
                {spans.length ? (
                  spans.map(s => (
                    <button
                      key={s.uri}
                      type="button"
                      className="align-span-btn"
                      title={'Open in Trajectory Reader: ' + s.uri}
                      onClick={() => {
                        const trial = d[side === 'base' ? 'base_trial' : 'cand_trial']!
                        openReader(trial.run_id, trial.trial_id, s.uri)
                      }}
                    >
                      <i className={'type-dot ' + s.span_type} />
                      <span className="align-span-meta">
                        <span className="align-span-title">{spanName(s)}</span>
                        <span className="align-span-sub">
                          {s.span_id} · {ms(s.duration_ms)}
                        </span>
                      </span>
                      <span className="align-open">
                        Open
                        <ExternalLink size={12} />
                      </span>
                    </button>
                  ))
                ) : (
                  <p className="muted">No spans in this turn.</p>
                )}
              </div>
            ))}
          </div>
        </article>
      ))}

      {!d.aligned_turns.length && (
        <div className="empty-state">No spans recorded on either side.</div>
      )}
    </div>
  )
}
