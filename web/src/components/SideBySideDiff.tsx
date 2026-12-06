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
import { useI18n, type DiffFilter } from '../i18n'

const classifications = ['regressed', 'fixed', 'still_failing', 'still_passing'] as const
const validFilters = new Set<DiffFilter>([
  'all',
  'regressed',
  'fixed',
  'still_failing',
  'still_passing',
  'excluded',
])
const legacyFilterMap: Record<string, DiffFilter> = {
  All: 'all',
  Regressed: 'regressed',
  Fixed: 'fixed',
  'Still failing': 'still_failing',
  'Still passing': 'still_passing',
  'Excluded / mismatch': 'excluded',
}
const normalizeFilter = (raw: string): DiffFilter =>
  validFilters.has(raw as DiffFilter) ? (raw as DiffFilter) : (legacyFilterMap[raw] ?? 'all')

const pp = (v: number | null) => (v === null ? '-' : signed(v * 100, 1) + ' pp')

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
  const { m } = useI18n()
  const activeFilter = normalizeFilter(filter)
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
    if (activeFilter === 'all') return true
    if (activeFilter === 'excluded') {
      return !(classifications as readonly Category[]).includes(row.category)
    }
    return row.category === activeFilter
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

  const tabs: [DiffFilter, number][] = [
    ['all', taskRows.length],
    ...classifications.map(k => [k, diff ? diff[k].length : 0] as [DiffFilter, number]),
    ['excluded', excludedCount],
  ]

  return (
    <>
      <div className="page-header">
        <div className="page-title-group">
          <h1>{m.diff.title}</h1>
          <div className="meta-line">
            <span>{m.diff.subtitle}</span>
          </div>
        </div>
      </div>

      <section className="sheet compare-bar" aria-label={m.diff.runSelectionAria}>
        <Field label={m.diff.baselineRun}>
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
          title={m.diff.swapAria}
          aria-label={m.diff.swapAria}
          disabled={!paired}
          onClick={() => onChange({ run: cand, cand: base, task: null })}
        >
          <ArrowLeftRight size={15} />
        </button>

        <Field label={m.diff.candidateRun}>
          <select
            value={cand}
            onChange={e => onChange({ cand: e.target.value, task: null, category: null })}
          >
            {!cand && <option value="">{m.diff.selectRun}</option>}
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
          <span>{m.diff.selectTwoPrompt}</span>
        </section>
      ) : !diff ? (
        <Notice {...result} loading={m.diff.computingDiff} />
      ) : (
        <>
          <section className="sheet" aria-label={m.diff.summaryAria}>
            <div className="metrics-ledger">
              <article className="metric-cell">
                <div className="metric-label">{m.diff.pairedTasks}</div>
                <div className="metric-value">{num(diff.paired_tasks)}</div>
                <div className="metric-sub tabular">
                  <span className="delta-positive">{m.diff.fixedCount(diff.fixed.length)}</span>,{' '}
                  <span className="delta-negative">
                    {m.diff.regressedCount(diff.regressed.length)}
                  </span>
                </div>
              </article>

              <article className="metric-cell">
                <div className="metric-label">{m.diff.passRateTransition}</div>
                <div className="metric-value" style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span>{pct(diff.base_pass_rate)}</span>
                  <ArrowRight size={18} className="muted" />
                  <span>{pct(diff.cand_pass_rate)}</span>
                </div>
                <div className="metric-sub tabular">
                  {m.diff.stillPassingFailing(
                    diff.still_passing.length,
                    diff.still_failing.length,
                  )}
                </div>
              </article>

              <article className="metric-cell">
                <div className="metric-label">{m.diff.passRateDelta}</div>
                <div className={'metric-value ' + deltaClass}>{pp(diff.pass_rate_delta)}</div>
                <div className="metric-sub">{m.diff.candMinusBase}</div>
              </article>

              <article className="metric-cell">
                <div className="metric-label">{m.diff.bootstrapCi}</div>
                <div className="metric-value">
                  {formatInterval(diff.pass_rate_delta_ci_95, pp)}
                </div>
                <div className="metric-sub">{m.diff.pairedResampling}</div>
              </article>
            </div>

            <div className="audit-strip">
              <span>
                {m.diff.digestMismatches}
                <strong>{diff.digest_mismatches.length}</strong>
              </span>
              <span>
                {m.diff.partialExcluded}
                <strong>{diff.partial_excluded.length}</strong>
              </span>
              <span>
                {m.diff.infraExcluded}
                <strong>{diff.infra_excluded.length}</strong>
              </span>
              <span>
                {m.diff.unmatchedAmbiguous}
                <strong>{diff.unmatched_or_ambiguous_tasks.length}</strong>
              </span>
            </div>
          </section>

          {diff.error_deltas.length > 0 && (
            <section className="sheet">
              <div className="sheet-header">
                <h2>
                  {m.diff.errorSigDeltas}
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
                {m.diff.taskComparison}
                <span className="count-text">{m.diff.tasksCount(visibleTasks.length)}</span>
              </h2>
            </div>

            <div className="underline-tabs" role="tablist" aria-label={m.diff.filterTasksAria}>
              {tabs.map(([key, count]) => (
                <button
                  key={key}
                  type="button"
                  role="tab"
                  aria-selected={key === activeFilter}
                  onClick={() => onChange({ category: key, task: null })}
                >
                  <span>{m.diffTabs[key]}</span>
                  <span className="tab-count">{count}</span>
                </button>
              ))}
            </div>

            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>{m.diff.colTask}</th>
                    <th>{m.diff.colChange}</th>
                    <th>{m.diff.colBaseline}</th>
                    <th>{m.diff.colCandidate}</th>
                    <th className="num">{m.diff.colDuration}</th>
                    <th className="num">{m.diff.colTokens}</th>
                    <th style={{ width: 32 }} aria-label={m.diff.colInspectAria} />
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
                            {r.task_id || m.diff.emptyId}
                          </button>
                        ) : (
                          <div>
                            <span className="muted">{m.diff.missingTaskId}</span>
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
                          {m.categories[r.category]}
                        </span>
                      </td>
                      <td>
                        <OutcomeBadge value={r.base_outcome} />
                        {r.base_partial && <span className="partial-flag">{m.common.partial}</span>}
                      </td>
                      <td>
                        <OutcomeBadge value={r.cand_outcome} />
                        {r.cand_partial && <span className="partial-flag">{m.common.partial}</span>}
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

            {!visibleTasks.length && <div className="empty-state">{m.diff.noTasksInCategory}</div>}
          </section>

          {task !== null && (
            <section className="sheet" ref={comparison} style={{ scrollMarginTop: 72 }}>
              <div className="aligned-header-bar">
                <h2>
                  {m.diff.alignedTurns}
                  <span className="count-text mono">{task}</span>
                </h2>
              </div>

              {!canAlign && ambiguous ? (
                <div className="sheet-body" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  <p>{m.diff.multipleTrialsNotice}</p>
                  <TrialLinks base={base} cand={cand} item={ambiguous} openReader={openReader} />
                </div>
              ) : alignment.data ? (
                <Aligned data={alignment.data} openReader={openReader} />
              ) : (
                <Notice {...alignment} loading={m.diff.loadingAligned} />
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
  const { m } = useI18n()
  const first = useRef<HTMLElement>(null)

  return (
    <div>
      {!d.digest_match && (
        <div style={{ padding: '14px 20px 0' }}>
          <div className="callout" role="status">
            <div className="callout-main">
              <TriangleAlert size={16} />
              <span>
                {d.base_trial && d.cand_trial ? m.diff.digestDifferNotice : m.diff.singleSideNotice}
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
            {m.diff.jumpToDivergence(d.first_divergence_turn)}
          </button>
        ) : (
          <span className="muted">{m.diff.noDivergence}</span>
        )}
      </div>

      <dl className="delta-strip">
        {Object.entries(d.metric_deltas).map(([key, v]) => (
          <div key={key}>
            <dt>{m.diff.metricDeltas[key] ?? key.replaceAll('_', ' ')}</dt>
            <dd>{key === 'cache_hit_rate' ? pp(v) : signed(v)}</dd>
          </div>
        ))}
      </dl>

      <div className="split-columns-head">
        {(
          [
            ['base', m.diff.baseline, d.base_trial],
            ['cand', m.diff.candidate, d.cand_trial],
          ] as const
        ).map(([key, label, trial]) => (
          <div key={key}>
            <h3>{label}</h3>
            {trial ? (
              <button
                type="button"
                className="compact"
                title={m.diff.openTrialTitle(trial.trial_id)}
                onClick={() => openReader(trial.run_id, trial.trial_id)}
              >
                <span className="mono">{trial.trial_id}</span>
                <ExternalLink size={12} />
              </button>
            ) : (
              <span className="muted">{m.diff.noTrial}</span>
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
            <strong>{m.common.turn(t.turn_idx)}</strong>
            {t.divergence_reasons.length > 0 && (
              <span className="divergence-note">
                {m.diff.divergedLabel(t.divergence_reasons.map(m.diff.divergenceReason))}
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
                      title={m.diff.openSpanTitle(s.uri)}
                      onClick={() => {
                        const trial = d[side === 'base' ? 'base_trial' : 'cand_trial']!
                        openReader(trial.run_id, trial.trial_id, s.uri)
                      }}
                    >
                      <i className={'type-dot ' + s.span_type} />
                      <span className="align-span-meta">
                        <span className="align-span-title">{spanName(s, m.spanTypes)}</span>
                        <span className="align-span-sub">
                          {s.span_id} · {ms(s.duration_ms)}
                        </span>
                      </span>
                      <span className="align-open">
                        {m.common.open}
                        <ExternalLink size={12} />
                      </span>
                    </button>
                  ))
                ) : (
                  <p className="muted">{m.diff.noSpansInTurn}</p>
                )}
              </div>
            ))}
          </div>
        </article>
      ))}

      {!d.aligned_turns.length && <div className="empty-state">{m.diff.noSpansEitherSide}</div>}
    </div>
  )
}
