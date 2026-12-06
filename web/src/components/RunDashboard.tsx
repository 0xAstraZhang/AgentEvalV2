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
  outcomeLabels,
  pct,
  usd,
  useLoad,
  type OpenReader,
} from './shared'
import BadcaseExportModal from './BadcaseExportModal'

const pageSize = 25

const sortLabels: Record<(typeof sortKeys)[number], string> = {
  trial_id: 'Trial ID',
  outcome: 'Outcome',
  duration_ms: 'Duration',
  total_tokens: 'Tokens',
  tool_error_count: 'Tool errors',
  cache_hit_rate: 'Cache hit',
  judge_score: 'Judge score',
}

export default function RunDashboard({
  run,
  revision,
  openReader,
}: {
  run: string
  revision: number
  openReader: OpenReader
}) {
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

  if (!summary.data) return <Notice {...summary} loading="Loading run summary..." />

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
            <span className="tabular">
              {num(total)} {total === 1 ? 'trial' : 'trials'}
            </span>
          </div>
        </div>
      </div>

      <section className="sheet metrics-ledger" aria-label="Run summary metrics">
        <article className="metric-cell primary-metric">
          <div className="metric-label">Pass rate</div>
          <div className="metric-value">{pct(s.pass_rate)}</div>
          <div className="metric-sub tabular">
            {s.outcomes.PASS} passed of {s.scored_trials} scored
            {s.infra_excluded > 0 ? ` (${s.infra_excluded} infra excluded)` : ''}
          </div>
          <div className="metric-foot">Wilson 95% CI {formatInterval(s.wilson_ci_95, pct)}</div>
        </article>

        <article className="metric-cell">
          <div className="metric-label">Latency P50</div>
          <div className="metric-value">{ms(s.duration_ms.p50)}</div>
          <div className="metric-sub tabular">P95 {ms(s.duration_ms.p95)}</div>
          <div className="metric-foot">
            {s.duration_ms.observed} / {s.duration_ms.total} complete trials observed
          </div>
        </article>

        <article className="metric-cell">
          <div className="metric-label">Exact tokens P50</div>
          <div className="metric-value">{num(s.total_tokens.p50)}</div>
          <div className="metric-sub tabular">P95 {num(s.total_tokens.p95)}</div>
          <div className="metric-foot">
            {s.total_tokens.observed} observed, {s.total_tokens.incomplete_token_trials} incomplete
          </div>
        </article>

        <article className="metric-cell">
          <div className="metric-label">Cache hit mean</div>
          <div className="metric-value">{pct(s.cache_hit_rate.mean)}</div>
          <div className="metric-sub">Cached / input tokens</div>
          <div className="metric-foot">
            {s.cache_hit_rate.observed} / {s.cache_hit_rate.total} complete trials observed
          </div>
        </article>
      </section>

      <section className="sheet overview-strip" aria-label="Outcomes and judge accounting">
        <div className="overview-section">
          <div className="overview-title">
            <h3>Outcome distribution</h3>
            <span className="count-text">Complete trials</span>
          </div>
          <div className="distribution-bar" role="img" aria-label="Outcome proportions">
            {outcomes
              .filter(o => s.outcomes[o] > 0)
              .map(o => (
                <i
                  key={o}
                  className={'tone-' + o}
                  style={{ flex: s.outcomes[o] }}
                  title={`${outcomeLabels[o]}: ${s.outcomes[o]}`}
                />
              ))}
          </div>
          <div className="legend-row">
            {outcomes.map(o => (
              <span key={o} className="legend-item">
                <i className={'status-dot tone-' + o} />
                <span>{outcomeLabels[o]}</span>
                <strong>{s.outcomes[o]}</strong>
              </span>
            ))}
          </div>
        </div>

        <div className="overview-section">
          <div className="overview-title">
            <h3>Judge accounting</h3>
            <span className="count-text">LLM judges</span>
          </div>
          <dl className="inline-kv">
            <div>
              <dt>Grades</dt>
              <dd>{num(j.grades_count)}</dd>
            </div>
            <div>
              <dt>Input tokens</dt>
              <dd>{num(j.judge_input_tokens)}</dd>
            </div>
            <div>
              <dt>Output tokens</dt>
              <dd>{num(j.judge_output_tokens)}</dd>
            </div>
            <div>
              <dt>Cost</dt>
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
              <strong>
                {p.count} partial {p.count === 1 ? 'trial' : 'trials'} isolated from headline
                metrics
              </strong>
              <span className="callout-sub tabular">
                Observed lower bounds: {num(p.observed_spans_lower_bound)} spans,{' '}
                {num(p.observed_tokens_lower_bound)} tokens, {ms(p.observed_duration_ms_lower_bound)}
              </span>
            </div>
          </div>
          <button
            type="button"
            className="compact"
            onClick={() => change({ partial: true })}
          >
            View partial
            <ArrowRight size={13} />
          </button>
        </div>
      )}

      <section className="sheet">
        <div className="sheet-header">
          <h2>
            Trial explorer
            <span className="count-text">
              {data ? `${num(data.total)} ${data.total === 1 ? 'trial' : 'trials'}` : '...'}
            </span>
          </h2>
          {hasAnyFilter && (
            <button type="button" className="quiet compact" onClick={clear}>
              <X size={14} />
              Clear filters
            </button>
          )}
        </div>

        <div className="toolbar-stack">
          <div className="toolbar-row">
            <div className="search-input">
              <Search size={15} />
              <input
                aria-label="Full-text search"
                type="search"
                placeholder="Search trace content..."
                value={search}
                onChange={e => setSearch(e.target.value)}
              />
            </div>

            <div className="segmented" role="group" aria-label="Filter by outcome">
              <button
                type="button"
                aria-pressed={chosen.length === 0}
                onClick={() => change({ outcome: undefined })}
              >
                All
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
                  {outcomeLabels[o]}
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
              Filters{advancedCount > 0 ? ` (${advancedCount})` : ''}
            </button>

            <div className="sort-group">
              <select
                aria-label="Sort trials by"
                value={filters.sort_by ?? 'trial_id'}
                onChange={e => change({ sort_by: e.target.value as TrialFilters['sort_by'] })}
              >
                {sortKeys.map(k => (
                  <option key={k} value={k}>
                    Sort: {sortLabels[k]}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="compact"
                aria-label="Toggle sort direction"
                onClick={() => change({ sort_dir: filters.sort_dir === 'desc' ? 'asc' : 'desc' })}
              >
                {filters.sort_dir === 'desc' ? <ArrowDown size={14} /> : <ArrowUp size={14} />}
                {filters.sort_dir === 'desc' ? 'Desc' : 'Asc'}
              </button>
            </div>
          </div>

          {advanced && <AdvancedFilters facets={facets} filters={filters} change={change} />}

          {s.top_errors.length > 0 && (
            <div className="error-strip">
              <span className="error-strip-label">Top errors</span>
              {s.top_errors.map(e => (
                <button
                  key={e.error_signature}
                  type="button"
                  aria-pressed={filters.tool_error_sig === e.error_signature}
                  className="sig-link"
                  title={`${e.trials} affected ${e.trials === 1 ? 'trial' : 'trials'}`}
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
          <Notice {...page} loading="Loading trials..." />
        ) : (
          <>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th style={{ width: 42 }}>
                      <input
                        type="checkbox"
                        aria-label="Select all trials on this page"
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
                    <th>Trial / task</th>
                    <th>Outcome</th>
                    <th className="num">Duration</th>
                    <th className="num">Tokens</th>
                    <th className="num">Cache hit</th>
                    <th className="num">Tool errors</th>
                    <th className="num">Judge</th>
                    <th style={{ width: 32 }} aria-label="Open" />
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
                          aria-label={'Select ' + t.trial_id}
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
                        {t.partial && <span className="partial-flag">Partial</span>}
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
                <span>No matching trials.</span>
                {hasAnyFilter && (
                  <button type="button" className="compact" onClick={clear}>
                    Clear filters
                  </button>
                )}
              </div>
            )}

            <div className="table-footer">
              <span className="tabular">
                {data.total ? `${offset + 1}-${Math.min(offset + data.limit, data.total)}` : '0'} of{' '}
                {num(data.total)} trials
              </span>
              <div className="pager-actions">
                <button
                  type="button"
                  className="compact"
                  aria-label="Previous page"
                  disabled={!offset}
                  onClick={() => setOffset(offset - pageSize)}
                >
                  <ChevronLeft size={14} />
                  Prev
                </button>
                <button
                  type="button"
                  className="compact"
                  aria-label="Next page"
                  disabled={offset + pageSize >= data.total}
                  onClick={() => setOffset(offset + pageSize)}
                >
                  Next
                  <ChevronRight size={14} />
                </button>
              </div>
            </div>
          </>
        )}
      </section>

      {selected.length > 0 && (
        <div className="batch-bar" role="region" aria-label="Selected trials actions">
          <span className="tabular">
            <strong>{selected.length}</strong> {selected.length === 1 ? 'trial' : 'trials'} selected
          </span>
          <button type="button" className="compact" onClick={() => setSelected([])}>
            Clear
          </button>
          <button type="button" className="primary compact" onClick={() => setExporting(true)}>
            Export badcases ({selected.length})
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
  return (
    <div className="filter-band">
      {(['partial', 'annotated'] as const).map(key => (
        <Field key={key} label={key === 'partial' ? 'Completion' : 'Annotations'}>
          <select
            value={String(f[key] ?? '')}
            onChange={e =>
              change({ [key]: e.target.value === '' ? undefined : e.target.value === 'true' })
            }
          >
            <option value="">All</option>
            <option value="false">{key === 'partial' ? 'Complete' : 'Unannotated'}</option>
            <option value="true">{key === 'partial' ? 'Partial' : 'Annotated'}</option>
          </select>
        </Field>
      ))}
      {(
        [
          ['rubric_dim', 'Rubric dimension', facets.rubric_dimensions],
          ['tool_error_sig', 'Error signature', facets.error_signatures],
          ['tag', 'Annotation tag', facets.annotation_tags],
        ] as const
      ).map(([key, label, values]) => (
        <Field key={key} label={label}>
          <select
            value={f[key] ?? ''}
            onChange={e => change({ [key]: e.target.value || undefined })}
          >
            <option value="">All</option>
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
          ['min_score', 'Min score'],
          ['max_score', 'Max score'],
          ['min_duration_ms', 'Min duration (ms)'],
          ['min_cache_hit_rate', 'Min cache hit (0 to 1)'],
        ] as const
      ).map(([key, label]) => (
        <Field key={key} label={label}>
          <input
            type="number"
            step="any"
            min={key === 'min_duration_ms' || key === 'min_cache_hit_rate' ? 0 : undefined}
            max={key === 'min_cache_hit_rate' ? 1 : undefined}
            placeholder="Any"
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
