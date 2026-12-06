import { useEffect, useState } from 'react'
import {
  ArrowDown,
  ArrowRight,
  ArrowUp,
  ChevronLeft,
  ChevronRight,
  GitCommitHorizontal,
  Search,
  SlidersHorizontal,
  TriangleAlert,
  X,
} from 'lucide-react'
import { api } from '../api/client'
import { outcomes, sortKeys, type Facets, type TrialFilters } from '../api/types'
import {
  Field,
  formatInterval,
  ms,
  Notice,
  num,
  OutcomeBadge,
  pct,
  usd,
  useLoad,
  type OpenReader,
} from './shared'
import { useI18n } from '../i18n'
import BadcaseExportModal from './BadcaseExportModal'

const pageSize = 25

export default function RunDashboard({
  run,
  revision,
  openReader,
}: {
  run: string
  revision: number
  openReader: OpenReader
}) {
  const { m } = useI18n()
  const summary = useLoad(JSON.stringify([run, revision]), signal => api.summary(run, signal))
  const [filters, setFilters] = useState<TrialFilters>({})
  const [search, setSearch] = useState('')
  const [advanced, setAdvanced] = useState(false)
  const [selected, setSelected] = useState<string[]>([])
  const [exporting, setExporting] = useState(false)
  const [offset, setOffset] = useState(0)

  useEffect(() => {
    const q = search.trim() || undefined
    if (q === filters.q) return
    const timer = window.setTimeout(() => {
      setOffset(0)
      setFilters(previous => ({ ...previous, q }))
    }, 200)
    return () => window.clearTimeout(timer)
  }, [search, filters.q])

  const page = useLoad(JSON.stringify([run, filters, offset, revision]), signal =>
    api.trials(run, { ...filters, limit: pageSize, offset }, signal),
  )

  function change(next: Partial<TrialFilters>) {
    setFilters(f => ({ ...f, ...next }))
    setOffset(0)
  }

  function clear() {
    setSearch('')
    setFilters({})
    setOffset(0)
  }

  if (!summary.data) return <Notice {...summary} loading={m.dashboard.loadingSummary} />

  const { summary: s, run: meta, facets } = summary.data
  const p = s.partial_trials
  const j = s.judge_accounting
  const total = s.duration_ms.total + p.count
  const data = page.data
  const ids = data?.items.map(t => t.trial_id) ?? []
  const allSelected = ids.length > 0 && ids.every(id => selected.includes(id))
  const chosen = filters.outcome?.split(',') ?? []

  function toggleOutcome(value: string) {
    const next = chosen.includes(value) ? chosen.filter(o => o !== value) : [...chosen, value]
    change({ outcome: next.join(',') || undefined })
  }

  const advancedCount = (
    [
      'partial',
      'annotated',
      'rubric_dim',
      'tool_error_sig',
      'tag',
      'min_score',
      'max_score',
      'min_duration_ms',
      'min_cache_hit_rate',
    ] as const
  ).filter(k => filters[k] !== undefined).length

  const hasAnyFilter =
    Boolean(search.trim()) ||
    Object.entries(filters).some(([k, v]) => v !== undefined && !k.startsWith('sort_'))

  return (
    <>
      <div className="page-header">
        <div className="page-title-group">
          <h1>{run}</h1>
          <div className="meta-line">
            {meta.sut_name && (
              <span>
                {meta.sut_name}
                {meta.sut_version ? ' ' + meta.sut_version : ''}
              </span>
            )}
            {meta.git_commit && (
              <span className="mono">
                <GitCommitHorizontal size={14} />
                {meta.git_commit}
              </span>
            )}
            <span className="tabular">{m.common.trialsCount(total)}</span>
          </div>
        </div>
      </div>

      <section className="sheet metrics-ledger" aria-label={m.dashboard.metricsAria}>
        <article className="metric-cell primary-metric">
          <div className="metric-label">{m.dashboard.passRate}</div>
          <div className="metric-value">{pct(s.pass_rate)}</div>
          <div className="metric-sub tabular">
            {m.dashboard.passedOfScored(s.outcomes.PASS, s.scored_trials, s.infra_excluded)}
          </div>
          <div className="metric-foot">
            {m.dashboard.wilsonCi(formatInterval(s.wilson_ci_95, pct))}
          </div>
        </article>

        <article className="metric-cell">
          <div className="metric-label">{m.dashboard.latencyP50}</div>
          <div className="metric-value">{ms(s.duration_ms.p50)}</div>
          <div className="metric-sub tabular">{m.dashboard.p95(ms(s.duration_ms.p95))}</div>
          <div className="metric-foot">
            {m.dashboard.completeObserved(s.duration_ms.observed, s.duration_ms.total)}
          </div>
        </article>

        <article className="metric-cell">
          <div className="metric-label">{m.dashboard.exactTokensP50}</div>
          <div className="metric-value">{num(s.total_tokens.p50)}</div>
          <div className="metric-sub tabular">{m.dashboard.p95(num(s.total_tokens.p95))}</div>
          <div className="metric-foot">
            {m.dashboard.tokensObserved(
              s.total_tokens.observed,
              s.total_tokens.incomplete_token_trials,
            )}
          </div>
        </article>

        <article className="metric-cell">
          <div className="metric-label">{m.dashboard.cacheHitMean}</div>
          <div className="metric-value">{pct(s.cache_hit_rate.mean)}</div>
          <div className="metric-sub">{m.dashboard.cachedOverInput}</div>
          <div className="metric-foot">
            {m.dashboard.completeObserved(s.cache_hit_rate.observed, s.cache_hit_rate.total)}
          </div>
        </article>
      </section>

      <section className="sheet overview-strip" aria-label={m.dashboard.overviewAria}>
        <div className="overview-section">
          <div className="overview-title">
            <h3>{m.dashboard.outcomeDistribution}</h3>
            <span className="count-text">{m.dashboard.completeTrials}</span>
          </div>
          <div className="distribution-bar" role="img" aria-label={m.dashboard.outcomeProportionsAria}>
            {outcomes
              .filter(o => s.outcomes[o] > 0)
              .map(o => (
                <i
                  key={o}
                  className={'tone-' + o}
                  style={{ flex: s.outcomes[o] }}
                  title={m.dashboard.outcomeTooltip(m.outcomes[o], s.outcomes[o])}
                />
              ))}
          </div>
          <div className="legend-row">
            {outcomes.map(o => (
              <span key={o} className="legend-item">
                <i className={'status-dot tone-' + o} />
                <span>{m.outcomes[o]}</span>
                <strong>{s.outcomes[o]}</strong>
              </span>
            ))}
          </div>
        </div>

        <div className="overview-section">
          <div className="overview-title">
            <h3>{m.dashboard.judgeAccounting}</h3>
            <span className="count-text">{m.dashboard.llmJudges}</span>
          </div>
          <dl className="inline-kv">
            <div>
              <dt>{m.dashboard.grades}</dt>
              <dd>{num(j.grades_count)}</dd>
            </div>
            <div>
              <dt>{m.dashboard.inputTokens}</dt>
              <dd>{num(j.judge_input_tokens)}</dd>
            </div>
            <div>
              <dt>{m.dashboard.outputTokens}</dt>
              <dd>{num(j.judge_output_tokens)}</dd>
            </div>
            <div>
              <dt>{m.dashboard.cost}</dt>
              <dd>{usd(j.judge_cost_usd)}</dd>
            </div>
          </dl>
        </div>
      </section>

      {p.count > 0 && (
        <div className="callout" role="status">
          <div className="callout-main">
            <TriangleAlert size={16} />
            <div>
              <strong>{m.dashboard.partialIsolated(p.count)}</strong>
              <span className="callout-sub tabular">
                {m.dashboard.partialLowerBounds(
                  num(p.observed_spans_lower_bound),
                  num(p.observed_tokens_lower_bound),
                  ms(p.observed_duration_ms_lower_bound),
                )}
              </span>
            </div>
          </div>
          <button
            type="button"
            className="compact"
            onClick={() => change({ partial: true })}
          >
            {m.dashboard.viewPartial}
            <ArrowRight size={13} />
          </button>
        </div>
      )}

      <section className="sheet">
        <div className="sheet-header">
          <h2>
            {m.dashboard.trialExplorer}
            <span className="count-text">{data ? m.common.trialsCount(data.total) : '...'}</span>
          </h2>
          {hasAnyFilter && (
            <button type="button" className="quiet compact" onClick={clear}>
              <X size={14} />
              {m.dashboard.clearFilters}
            </button>
          )}
        </div>

        <div className="toolbar-stack">
          <div className="toolbar-row">
            <div className="search-input">
              <Search size={15} />
              <input
                aria-label={m.dashboard.searchAria}
                type="search"
                placeholder={m.dashboard.searchPlaceholder}
                value={search}
                onChange={e => setSearch(e.target.value)}
              />
            </div>

            <div className="segmented" role="group" aria-label={m.dashboard.filterByOutcomeAria}>
              <button
                type="button"
                aria-pressed={chosen.length === 0}
                onClick={() => change({ outcome: undefined })}
              >
                {m.common.all}
              </button>
              {outcomes.map(o => (
                <button
                  key={o}
                  type="button"
                  aria-pressed={chosen.includes(o)}
                  disabled={!facets.outcomes.includes(o) && !chosen.includes(o)}
                  onClick={() => toggleOutcome(o)}
                >
                  <i className={'status-dot tone-' + o} />
                  {m.outcomes[o]}
                </button>
              ))}
            </div>

            <button
              type="button"
              aria-expanded={advanced}
              className={advanced || advancedCount > 0 ? 'active-control' : ''}
              onClick={() => setAdvanced(v => !v)}
            >
              <SlidersHorizontal size={14} />
              {m.dashboard.filtersButton(advancedCount)}
            </button>

            <div className="sort-group">
              <select
                aria-label={m.dashboard.sortByAria}
                value={filters.sort_by ?? 'trial_id'}
                onChange={e => change({ sort_by: e.target.value as TrialFilters['sort_by'] })}
              >
                {sortKeys.map(k => (
                  <option key={k} value={k}>
                    {m.dashboard.sortOption(m.sortLabels[k])}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="compact"
                aria-label={m.dashboard.toggleSortDirAria}
                onClick={() => change({ sort_dir: filters.sort_dir === 'desc' ? 'asc' : 'desc' })}
              >
                {filters.sort_dir === 'desc' ? <ArrowDown size={14} /> : <ArrowUp size={14} />}
                {filters.sort_dir === 'desc' ? m.dashboard.desc : m.dashboard.asc}
              </button>
            </div>
          </div>

          {advanced && <AdvancedFilters facets={facets} filters={filters} change={change} />}

          {s.top_errors.length > 0 && (
            <div className="error-strip">
              <span className="error-strip-label">{m.dashboard.topErrors}</span>
              {s.top_errors.map(e => (
                <button
                  key={e.error_signature}
                  type="button"
                  aria-pressed={filters.tool_error_sig === e.error_signature}
                  className="sig-link"
                  title={m.dashboard.affectedTrials(e.trials)}
                  onClick={() =>
                    change({
                      tool_error_sig:
                        filters.tool_error_sig === e.error_signature
                          ? undefined
                          : e.error_signature,
                    })
                  }
                >
                  <span>{e.error_signature}</span>
                  <span className="sig-count">({e.cnt})</span>
                </button>
              ))}
            </div>
          )}
        </div>

        {!data ? (
          <Notice {...page} loading={m.dashboard.loadingTrials} />
        ) : (
          <>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th style={{ width: 42 }}>
                      <input
                        type="checkbox"
                        aria-label={m.dashboard.selectAllPageAria}
                        checked={allSelected}
                        onChange={() =>
                          setSelected(old =>
                            allSelected
                              ? old.filter(id => !ids.includes(id))
                              : [...new Set([...old, ...ids])],
                          )
                        }
                      />
                    </th>
                    <th>{m.dashboard.colTrialTask}</th>
                    <th>{m.dashboard.colOutcome}</th>
                    <th className="num">{m.dashboard.colDuration}</th>
                    <th className="num">{m.dashboard.colTokens}</th>
                    <th className="num">{m.dashboard.colCacheHit}</th>
                    <th className="num">{m.dashboard.colToolErrors}</th>
                    <th className="num">{m.dashboard.colJudge}</th>
                    <th style={{ width: 32 }} aria-label={m.common.open} />
                  </tr>
                </thead>
                <tbody>
                  {data.items.map(t => (
                    <tr
                      key={t.trial_id}
                      className={selected.includes(t.trial_id) ? 'selected-row' : ''}
                      onClick={() => openReader(run, t.trial_id)}
                    >
                      <td onClick={e => e.stopPropagation()}>
                        <input
                          type="checkbox"
                          aria-label={m.dashboard.selectTrialAria(t.trial_id)}
                          checked={selected.includes(t.trial_id)}
                          onChange={() =>
                            setSelected(old =>
                              old.includes(t.trial_id)
                                ? old.filter(v => v !== t.trial_id)
                                : [...old, t.trial_id],
                            )
                          }
                        />
                      </td>
                      <td>
                        <button
                          type="button"
                          className="trial-cell-btn"
                          onClick={e => {
                            e.stopPropagation()
                            openReader(run, t.trial_id)
                          }}
                        >
                          {t.trial_id}
                        </button>
                        <span className="sub-cell">{t.task_id ?? '-'}</span>
                      </td>
                      <td>
                        <OutcomeBadge value={t.outcome} />
                        {t.partial && <span className="partial-flag">{m.common.partial}</span>}
                      </td>
                      <td className="num mono">{ms(t.duration_ms)}</td>
                      <td className="num mono">{num(t.total_tokens)}</td>
                      <td className="num mono">{pct(t.cache_hit_rate)}</td>
                      <td className={'num mono ' + (t.tool_error_count ? 'delta-negative' : '')}>
                        {t.tool_error_count}
                      </td>
                      <td className="num mono">{num(t.judge_score)}</td>
                      <td>
                        <ChevronRight size={15} className="muted" />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {!data.items.length && (
              <div className="empty-state">
                <span>{m.dashboard.noMatchingTrials}</span>
                {hasAnyFilter && (
                  <button type="button" className="compact" onClick={clear}>
                    {m.dashboard.clearFilters}
                  </button>
                )}
              </div>
            )}

            <div className="table-footer">
              <span className="tabular">
                {m.dashboard.showingRange(
                  offset + 1,
                  Math.min(offset + data.limit, data.total),
                  data.total,
                )}
              </span>
              <div className="pager-actions">
                <button
                  type="button"
                  className="compact"
                  aria-label={m.dashboard.prevPageAria}
                  disabled={!offset}
                  onClick={() => setOffset(offset - pageSize)}
                >
                  <ChevronLeft size={14} />
                  {m.dashboard.prev}
                </button>
                <button
                  type="button"
                  className="compact"
                  aria-label={m.dashboard.nextPageAria}
                  disabled={offset + pageSize >= data.total}
                  onClick={() => setOffset(offset + pageSize)}
                >
                  {m.dashboard.next}
                  <ChevronRight size={14} />
                </button>
              </div>
            </div>
          </>
        )}
      </section>

      {selected.length > 0 && (
        <div className="batch-bar" role="region" aria-label={m.dashboard.batchActionsAria}>
          <span className="tabular">{m.dashboard.selectedCount(selected.length)}</span>
          <button type="button" className="compact" onClick={() => setSelected([])}>
            {m.common.clear}
          </button>
          <button type="button" className="primary compact" onClick={() => setExporting(true)}>
            {m.dashboard.exportBadcasesCount(selected.length)}
          </button>
        </div>
      )}

      {exporting && (
        <BadcaseExportModal run={run} trials={selected} close={() => setExporting(false)} />
      )}
    </>
  )
}

function AdvancedFilters({
  facets,
  filters: f,
  change,
}: {
  facets: Facets
  filters: TrialFilters
  change: (values: Partial<TrialFilters>) => void
}) {
  const { m } = useI18n()
  return (
    <div className="filter-band">
      {(['partial', 'annotated'] as const).map(key => (
        <Field
          key={key}
          label={key === 'partial' ? m.dashboard.advCompletion : m.dashboard.advAnnotations}
        >
          <select
            value={String(f[key] ?? '')}
            onChange={e =>
              change({ [key]: e.target.value === '' ? undefined : e.target.value === 'true' })
            }
          >
            <option value="">{m.common.all}</option>
            <option value="false">
              {key === 'partial' ? m.dashboard.advComplete : m.dashboard.advUnannotated}
            </option>
            <option value="true">
              {key === 'partial' ? m.dashboard.advPartial : m.dashboard.advAnnotated}
            </option>
          </select>
        </Field>
      ))}
      {(
        [
          ['rubric_dim', m.dashboard.advRubricDim, facets.rubric_dimensions],
          ['tool_error_sig', m.dashboard.advErrorSig, facets.error_signatures],
          ['tag', m.dashboard.advTag, facets.annotation_tags],
        ] as const
      ).map(([key, label, values]) => (
        <Field key={key} label={label}>
          <select
            value={f[key] ?? ''}
            onChange={e => change({ [key]: e.target.value || undefined })}
          >
            <option value="">{m.common.all}</option>
            {values.map(v => (
              <option key={v} value={v}>
                {v}
              </option>
            ))}
          </select>
        </Field>
      ))}
      {(
        [
          ['min_score', m.dashboard.advMinScore],
          ['max_score', m.dashboard.advMaxScore],
          ['min_duration_ms', m.dashboard.advMinDuration],
          ['min_cache_hit_rate', m.dashboard.advMinCacheHit],
        ] as const
      ).map(([key, label]) => (
        <Field key={key} label={label}>
          <input
            type="number"
            step="any"
            min={key === 'min_duration_ms' || key === 'min_cache_hit_rate' ? 0 : undefined}
            max={key === 'min_cache_hit_rate' ? 1 : undefined}
            placeholder={m.common.any}
            value={f[key] ?? ''}
            onChange={e =>
              change({
                [key]: Number.isFinite(e.target.valueAsNumber) ? e.target.valueAsNumber : undefined,
              })
            }
          />
        </Field>
      ))}
    </div>
  )
}
