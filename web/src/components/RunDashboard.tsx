import { useEffect, useState, type ReactNode } from 'react'
import { Activity, ArrowDownUp, ArrowRight, Boxes, CheckCheck, ChevronLeft, ChevronRight, Database, Filter, Fingerprint, Gauge, GitCommitHorizontal, ListFilter, ScanLine, Search, SlidersHorizontal, Timer, TriangleAlert, X } from 'lucide-react'
import { api } from '../api/client'
import { outcomes, sortKeys, type Facets, type TrialFilters } from '../api/types'
import { Field, ms, Notice, num, OutcomeBadge, pct, usd, useLoad, type OpenReader } from './shared'
import BadcaseExportModal from './BadcaseExportModal'

function Metric({ label, icon, value, detail, foot, accent }: {
  label: string;
  icon: ReactNode;
  value: string;
  detail: ReactNode;
  foot: string;
  accent?: boolean
}) {
  return <article className={'metric panel ' + (accent ? 'accent-metric' : '')}>
    <div className="metric-label">{label}{icon}</div>
    <div className="metric-value">{value}</div>
    <div className="metric-detail">{detail}</div>
    <div className="metric-foot">{foot}</div>
  </article>
}
const pageSize = 25
export default function RunDashboard({ run, revision, openReader }: { run: string; revision: number; openReader: OpenReader }) {
  const summary = useLoad(JSON.stringify([run, revision]), signal => api.summary(run, signal))
  const [filters, setFilters] = useState<TrialFilters>({})
  const [search, setSearch] = useState('')
  useEffect(() => {
    const q = search.trim() || undefined
    if (q === filters.q) return
    const timer = window.setTimeout(() => {
      setOffset(0)
      setFilters(previous => ({ ...previous, q }))
    }, 200)
    return () => window.clearTimeout(timer)
  }, [search, filters.q])
  const [advanced, setAdvanced] = useState(false)
  const [selected, setSelected] = useState<string[]>([])
  const [exporting, setExporting] = useState(false)
  const [offset, setOffset] = useState(0)
  const page = useLoad(JSON.stringify([run, filters, offset, revision]), signal =>
    api.trials(run, { ...filters, limit: pageSize, offset }, signal))
  function change(next: Partial<TrialFilters>) {
    setFilters(f => ({ ...f, ...next }))
    setOffset(0)
  }
  const clear = () => {
    setSearch('');
    setFilters({});
    setOffset(0)
  }
  if (!summary.data) return <Notice {...summary} />
  const { summary: s, run: meta, facets } = summary.data
  const p = s.partial_trials, j = s.judge_accounting
  const total = s.duration_ms.total + p.count
  const data = page.data
  const ids = data?.items.map(t => t.trial_id) ?? []
  const allSelected = ids.length > 0 && ids.every(id => selected.includes(id))
  const chosen = filters.outcome?.split(',') ?? []
  function toggleOutcome(value: string) {
    const next = chosen.includes(value) ? chosen.filter(o => o !== value) : [...chosen, value]
    change({ outcome: next.join(',') || undefined })
  }
  const activeFilters = Object.entries(filters).filter(([k, v]) => v !== undefined && !k.startsWith('sort_')).length
  return <>
    <div className="page-head">
      <div>
        <div className="eyebrow"><Database size={13} /> Run · {run}</div>
        <h1>Run dashboard</h1>
        <div className="metadata">
          {meta.sut_name && <span>{meta.sut_name} {meta.sut_version}</span>}
          {meta.git_commit && <span><GitCommitHorizontal size={14} />{meta.git_commit}</span>}
        </div>
      </div>
      <div className="run-total"><span className="status-dot" /><b>{num(total)}</b> trials in run</div>
    </div>
    <section className="metrics">
      <Metric
        label="Pass rate"
        icon={<CheckCheck />}
        value={pct(s.pass_rate)}
        accent
        detail={<>{s.outcomes.PASS} PASS / {s.scored_trials} scored · {s.infra_excluded} infra excluded</>}
        foot={'Wilson 95% CI  ' + s.wilson_ci_95.map(pct).join(' – ')}
      />
      <Metric
        label="Latency · P50"
        icon={<Timer />}
        value={ms(s.duration_ms.p50)}
        detail={'P95  ' + ms(s.duration_ms.p95)}
        foot={s.duration_ms.observed + ' / ' + s.duration_ms.total + ' complete trials observed'}
      />
      <Metric
        label="Exact tokens · P50"
        icon={<Boxes />}
        value={num(s.total_tokens.p50)}
        detail={'P95  ' + num(s.total_tokens.p95)}
        foot={s.total_tokens.observed + ' observed · ' + s.total_tokens.incomplete_token_trials + ' incomplete'}
      />
      <Metric
        label="Cache hit mean"
        icon={<Gauge />}
        value={pct(s.cache_hit_rate.mean)}
        detail="Cached input / input tokens"
        foot={s.cache_hit_rate.observed + ' / ' + s.cache_hit_rate.total + ' complete trials observed'}
      />
    </section>
    <div className="overview-grid">
      <section className="panel overview-card">
        <h3><Activity />Outcome distribution <small>complete trials</small></h3>
        <div className="distribution">
          {outcomes.filter(o => s.outcomes[o] > 0).map(o => <i key={o} className={o} style={{ flex: s.outcomes[o] }} title={o + ' ' + s.outcomes[o]} />)}
        </div>
        <div className="flow">
          {outcomes.map(o => <span key={o} className={'badge outcome ' + o}><i />{o} <b>{s.outcomes[o]}</b></span>)}
        </div>
      </section>
      <section className="panel overview-card">
        <h3><ScanLine />Judge accounting <small>LLM judges</small></h3>
        <dl className="inline-stats">
          {[['Grades', num(j.grades_count)], ['Input tokens', num(j.judge_input_tokens)], ['Output tokens', num(j.judge_output_tokens)], ['Cost', usd(j.judge_cost_usd)]].map(([k, v]) =>
            <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}
        </dl>
      </section>
    </div>
    {p.count > 0 && <div className="warning">
      <TriangleAlert size={18} />
      <div>
        <b>{p.count} partial {p.count === 1 ? 'trial' : 'trials'} isolated</b>
        <span>Observed lower bounds · {num(p.observed_spans_lower_bound)} spans · {num(p.observed_tokens_lower_bound)} tokens · {ms(p.observed_duration_ms_lower_bound)}
        </span>
      </div>
      <button onClick={() => change({ partial: true })}>View partial <ArrowRight size={13} /></button>
    </div>}
    <section className="panel trials-panel">
      <div className="section-head">
        <h2><ListFilter />Trial explorer <span className="count">{data?.total ?? '…'}</span></h2>
        <button
          onClick={clear}
          className="quiet"
          disabled={!search && !Object.values(filters).some(v => v !== undefined)}
        >
          <X size={13} />Clear filters</button>
      </div>
      <div className="filter-block">
        <div className="toolbar">
          <div className="search-box">
            <Search size={15} />
            <input
              aria-label="Full-text search"
              type="search"
              placeholder="Search trace content…"
              value={search}
              onChange={e => setSearch(e.target.value)}
            />
          </div>
          <button
            aria-expanded={advanced}
            className={advanced ? 'selected' : ''}
            onClick={() => setAdvanced(v => !v)}
          >
            <SlidersHorizontal size={15} />Filters{activeFilters > 0 && <b>{activeFilters}</b>}
          </button>
          <label className="sort">
            <ArrowDownUp size={14} />
            <select
              aria-label="Sort trials by"
              value={filters.sort_by ?? 'trial_id'}
              onChange={e => change({ sort_by: e.target.value as TrialFilters['sort_by'] })}
            >
              {sortKeys.map(k => <option key={k} value={k}>{k.replaceAll('_', ' ')}</option>)}
            </select>
          </label>
          <button
            aria-label="Toggle sort direction"
            onClick={() => change({ sort_dir: filters.sort_dir === 'desc' ? 'asc' : 'desc' })}
          >
            {filters.sort_dir === 'desc' ? 'Descending' : 'Ascending'}
          </button>
        </div>
        <div className="flow">
          <span className="caption">Outcome</span>
          {outcomes.map(o => <button
            key={o}
            aria-pressed={chosen.includes(o)}
            className={'outcome toggle ' + o + (chosen.includes(o) ? ' selected' : '')}
            onClick={() => toggleOutcome(o)}
            disabled={!facets.outcomes.includes(o) && !chosen.includes(o)}
          >
            <i />
            {o}
          </button>)}
        </div>
        {advanced && <AdvancedFilters facets={facets} filters={filters} change={change} />}
        {s.top_errors.length > 0 && <div className="flow signatures">
          <span className="caption"><Fingerprint size={14} />Top global errors</span>
          {s.top_errors.map(e => <button
            key={e.error_signature}
            aria-pressed={filters.tool_error_sig === e.error_signature}
            className="sig"
            title={e.trials + ' affected trials'}
            onClick={() => change({ tool_error_sig: filters.tool_error_sig === e.error_signature ? undefined : e.error_signature })}
          >
            {e.error_signature}
            <b>{e.cnt}</b>
          </button>)}
        </div>}
      </div>
      {!data ? <Notice {...page} loading="Loading trials…" /> : <>
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th>
                  <input
                    type="checkbox"
                    aria-label="Select all trials on this page"
                    checked={allSelected}
                    onChange={() => setSelected(old => allSelected ? old.filter(id => !ids.includes(id)) : [...new Set([...old, ...ids])])}
                  />
                </th>
                {['Trial / task', 'Outcome', 'Duration', 'Tokens', 'Cache hit', 'Tool errors', 'Judge', ''].map(k => <th key={k}>{k}</th>)}
              </tr>
            </thead>
            <tbody>
              {data.items.map(t => <tr key={t.trial_id} onClick={() => openReader(run, t.trial_id)}>
                <td onClick={e => e.stopPropagation()}>
                  <input
                    type="checkbox"
                    aria-label={'Select ' + t.trial_id}
                    checked={selected.includes(t.trial_id)}
                    onChange={() => setSelected(old => old.includes(t.trial_id) ? old.filter(v => v !== t.trial_id) : [...old, t.trial_id])}
                  />
                </td>
                <td>
                  <button className="cell-link" onClick={e => {
                    e.stopPropagation();
                    openReader(run, t.trial_id)
                  }}>
                    {t.trial_id}
                  </button>
                  <small>{t.task_id ?? '—'}</small>
                </td>
                <td><OutcomeBadge value={t.outcome} />{t.partial && <span className="badge amber">PARTIAL</span>}</td>
                <td>{ms(t.duration_ms)}</td>
                <td>{num(t.total_tokens)}</td>
                <td>{pct(t.cache_hit_rate)}</td>
                <td className={t.tool_error_count ? 'rose' : ''}>{t.tool_error_count}</td>
                <td>{num(t.judge_score)}</td>
                <td><ChevronRight size={15} /></td>
              </tr>)}
            </tbody>
          </table>
        </div>
        {!data.items.length && <div className="blank">
          <Filter />No matching trials{activeFilters > 0 && <button onClick={clear}>Clear filters</button>}
        </div>}
        <div className="pager">
          <span>
            {data.total ? offset + 1 : 0}–{Math.min(offset + data.limit, data.total)} of {num(data.total)} trials</span>
          <button aria-label="Previous page" disabled={!offset} onClick={() => setOffset(offset - pageSize)}>
            <ChevronLeft size={14} />
          </button>
          <button
            aria-label="Next page"
            disabled={offset + pageSize >= data.total}
            onClick={() => setOffset(offset + pageSize)}
          >
            <ChevronRight size={14} />
          </button>
        </div>
      </>}
    </section>
    {selected.length > 0 && <div className="batch-bar">
      <b>{selected.length} trials selected</b>
      <button onClick={() => setSelected([])}>Clear selection</button>
      <button className="primary" onClick={() => setExporting(true)}>Export Badcases ({selected.length})</button>
    </div>}
    {exporting && <BadcaseExportModal run={run} trials={selected} close={() => setExporting(false)} />}
  </>
}
function AdvancedFilters({ facets, filters: f, change }: { facets: Facets; filters: TrialFilters; change: (values: Partial<TrialFilters>) => void }) {
  return <div className="filter-grid">
    {(['partial', 'annotated'] as const).map(key => <Field key={key} label={key === 'partial' ? 'Completion' : 'Annotations'}>
      <select
        value={String(f[key] ?? '')}
        onChange={e => change({ [key]: e.target.value === '' ? undefined : e.target.value === 'true' })}
      >
        <option value="">All</option>
        <option value="false">{key === 'partial' ? 'Complete' : 'Unannotated'}</option>
        <option value="true">{key === 'partial' ? 'Partial' : 'Annotated'}</option>
      </select>
    </Field>)}
    {([['rubric_dim', 'Rubric dimension', facets.rubric_dimensions], ['tool_error_sig', 'Error signature', facets.error_signatures],
    ['tag', 'Annotation tag', facets.annotation_tags]] as const).map(([key, label, values]) =>
      <Field key={key} label={label}>
        <select value={f[key] ?? ''} onChange={e => change({ [key]: e.target.value || undefined })}>
          <option value="">All</option>
          {values.map(v => <option key={v}>{v}</option>)}
        </select>
      </Field>)}
    {([['min_score', 'Min score'], ['max_score', 'Max score'], ['min_duration_ms', 'Min duration (ms)'], ['min_cache_hit_rate', 'Min cache hit (0–1)']] as const).map(([key, label]) =>
      <Field key={key} label={label}>
        <input
          type="number"
          step="any"
          min={key === 'min_duration_ms' || key === 'min_cache_hit_rate' ? 0 : undefined}
          max={key === 'min_cache_hit_rate' ? 1 : undefined}
          placeholder="Any"
          value={f[key] ?? ''}
          onChange={e => change({ [key]: Number.isFinite(e.target.valueAsNumber) ? e.target.valueAsNumber : undefined })}
        />
      </Field>)}
  </div>
}
