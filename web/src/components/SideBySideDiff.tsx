import { useEffect, useRef } from 'react'
import { ArrowDownToLine, ArrowRight, ChevronRight, ExternalLink, GitCompareArrows, GitFork, TriangleAlert } from 'lucide-react'
import { api } from '../api/client'
import type { Category, RunItem, TaskDiff } from '../api/types'
import { Field, ms, Notice, OutcomeBadge, pct, signed, spanName, useLoad, type OpenReader } from './shared'

const labels: Record<Category, string> = {
  fixed: 'Fixed',
  regressed: 'Regressed',
  still_failing: 'Still Failing',
  still_passing: 'Still Passing',
  infra_excluded: 'Infra excluded',
  partial_excluded: 'Partial excluded',
  digest_mismatch: 'Digest mismatch',
  unmatched: 'Unmatched / ambiguous',
}
const classifications = ['regressed', 'fixed', 'still_failing', 'still_passing'] as const
const excluded = 'Excluded / Mismatch'
const pp = (v: number | null) => v === null ? '—' : signed(v * 100) + ' pp'
interface Props {
  runs: RunItem[];
  base: string;
  cand: string;
  task: string | null;
  filter: string
  onChange: (changes: Record<string, string | null>) => void;
  openReader: OpenReader
}
export default function SideBySideDiff({ runs, base, cand, task, filter, onChange, openReader }: Props) {
  const paired = !!base && !!cand && base !== cand
  const result = useLoad(paired ? JSON.stringify([base, cand]) : null, sig => api.diff(base, cand, sig))
  const diff = result.data?.diff
  const comparison = useRef<HTMLElement>(null)
  const ambiguous = diff?.unmatched_or_ambiguous_tasks.find(t => t.task_id === task)
  const canAlign = !!diff && task !== null && !(ambiguous && (ambiguous.base_trial_ids.length > 1 || ambiguous.cand_trial_ids.length > 1))
  const visibleTasks = result.data?.task_rows.filter(row => {
    if (filter === 'All') return true
    if (filter === excluded) return !(classifications as readonly Category[]).includes(row.category)
    return labels[row.category] === filter
  }) ?? []
  const alignment = useLoad(paired && canAlign ? JSON.stringify([base, cand, task]) : null, sig => api.task(base, cand, task!, sig))
  useEffect(() => { if (task !== null) comparison.current?.scrollIntoView({ block: 'start' }) }, [task, result.data])
  return <>
    <div className="page-head">
      <div>
        <div className="eyebrow"><GitCompareArrows size={14} />Run comparison</div>
        <h1>Side-by-side diff</h1>
      </div>
    </div>
    <div className="panel compare-select">
      {(['base', 'cand'] as const).map(side => <Field key={side} label={side === 'base' ? 'Baseline run' : 'Candidate run'}>
        <select
          value={side === 'base' ? base : cand}
          onChange={e => onChange({ [side === 'base' ? 'run' : 'cand']: e.target.value, task: null, category: null })}
        >
          {!cand && side === 'cand' && <option value="">Select a run</option>}
          {runs.map(r => <option key={r.run_id}>{r.run_id}</option>)}
        </select>
      </Field>)}
    </div>
    {!paired ? <div className="blank panel"><GitCompareArrows />Select two different runs to compare their tasks.</div> : !diff ? <Notice {...result} /> : <>
      <section className="panel overview-card">
        <div className="diff-stats">
          <div><span className="caption">Paired tasks</span><strong>{diff.paired_tasks}</strong></div>
          <div>
            <span className="caption">Pass rate · baseline → candidate</span>
            <strong>{pct(diff.base_pass_rate)} <ArrowRight size={18} /> {pct(diff.cand_pass_rate)}</strong>
          </div>
          <div>
            <span className="caption">Pass rate delta</span>
            <strong className="mint">{pp(diff.pass_rate_delta)}</strong>
          </div>
          <div>
            <span className="caption">Paired bootstrap 95% CI</span>
            <strong>{diff.pass_rate_delta_ci_95.map(pp).join(' … ')}</strong>
          </div>
        </div>
        <div className="flow">
          {classifications.map(k => <span className={'badge change-' + k} key={k}>{labels[k]} <b>{diff[k].length}</b></span>)}
        </div>
      </section>
      <div className="flow audit">
        {([['Digest mismatches', diff.digest_mismatches.length], ['Partial excluded', diff.partial_excluded.length], ['Infra excluded', diff.infra_excluded.length],
        ['Unmatched / ambiguous', diff.unmatched_or_ambiguous_tasks.length]] as const).map(([label, n]) => <span key={label}>{label} <b>{n}</b></span>)}
      </div>
      <section className="panel overview-card">
        <h3><GitFork />Error signature deltas</h3>
        <div className="flow">
          {diff.error_deltas.map(e => <span className="sig" key={e.error_signature}>
            {e.error_signature} <b>{e.base_count} → {e.cand_count} ({signed(e.delta)})</b>
          </span>)}
          {!diff.error_deltas.length && <span className="muted">No observed error signatures.</span>}
        </div>
      </section>
      <section className="panel">
        <div className="section-head"><h2>Task comparison</h2></div>
        <div className="flow filter-block">
          {['All', ...classifications.map(k => labels[k]), excluded].map(f => <button
            key={f}
            aria-pressed={f === filter}
            onClick={() => onChange({ category: f, task: null })}
          >
            {f}
          </button>)}
        </div>
        <div className="table-scroll">
          <table>
            <thead><tr>{['Task', 'Change', 'Baseline', 'Candidate', ''].map(k => <th key={k}>{k}</th>)}</tr></thead>
            <tbody>
              {visibleTasks.map(r =>
                <tr
                  key={JSON.stringify(r.task_id)}
                  className={r.task_id !== null && task === r.task_id ? 'current' : ''}
                  onClick={() => r.task_id !== null && onChange({ task: r.task_id })}
                >
                  <td>
                    {r.task_id !== null ? <button className="cell-link" onClick={e => {
                      e.stopPropagation();
                      onChange({ task: r.task_id })
                    }}>
                      {r.task_id || '(empty ID)'}
                    </button> : <>
                      <span>Missing task ID</span>
                      {diff.unmatched_or_ambiguous_tasks.filter(a => a.task_id === null).map(a => <div key="unpaired"><TrialLinks base={base} cand={cand} item={a} openReader={openReader} /></div>)}
                    </>}
                  </td>
                  <td><span className={'badge change-' + r.category}>{labels[r.category]}</span></td>
                  <td><OutcomeBadge value={r.base_outcome} /></td>
                  <td><OutcomeBadge value={r.cand_outcome} /></td>
                  <td><ChevronRight size={14} /></td>
                </tr>)}
            </tbody>
          </table>
        </div>
        {!visibleTasks.length &&
          <div className="blank">No tasks in this category.</div>}
      </section>
      {task !== null && <section className="panel alignment" ref={comparison}>
        <div className="section-head"><h2><GitCompareArrows />Aligned turns</h2><code>{task}</code></div>
        {!canAlign && ambiguous ? <div className="pad">
          <p>Multiple trials match this task. Inspect an individual trajectory.</p>
          <TrialLinks base={base} cand={cand} item={ambiguous} openReader={openReader} />
        </div>
          : alignment.data ? <Aligned data={alignment.data} openReader={openReader} /> : <Notice {...alignment} />}
      </section>}
    </>}
  </>
}
function TrialLinks({ base, cand, item, openReader }: Pick<Props, 'base' | 'cand' | 'openReader'> & { item: { base_trial_ids: string[]; cand_trial_ids: string[] } }) {
  return <div className="flow">
    {([[base, item.base_trial_ids], [cand, item.cand_trial_ids]] as const).flatMap(([run, trials]) =>
      trials.map(t => <button key={JSON.stringify([run, t])} onClick={() => openReader(run, t)}>
        {run} / {t}
        <ExternalLink size={12} />
      </button>))}
  </div>
}
function Aligned({ data: d, openReader }: { data: TaskDiff; openReader: OpenReader }) {
  const first = useRef<HTMLElement>(null)
  return <div className="pad">
    {!d.digest_match && <div className="warning">
      <TriangleAlert size={16} />
      {d.base_trial && d.cand_trial ? 'Task digests differ. Inputs may have changed.' : 'Only one side has a trial. A digest comparison is unavailable.'}
    </div>}
    <div className="flow">
      {d.first_divergence_turn !== null ? <button
        className="jump"
        onClick={() => first.current?.scrollIntoView({ block: 'center', behavior: 'smooth' })}
      >
        <ArrowDownToLine size={14} />First divergence: Turn {d.first_divergence_turn}
      </button> : <span className="badge">No observed turn divergence</span>}
      {Object.entries(d.metric_deltas).map(([key, v]) => <span className="badge" key={key}>Δ {key.replaceAll('_', ' ')} <b>{key === 'cache_hit_rate' ? pp(v) : signed(v)}</b>
      </span>)}
    </div>
    <div className="split-head">
      {([['Baseline', d.base_trial], ['Candidate', d.cand_trial]] as const).map(([label, trial]) =>
        <h3 key={label}>
          {label}
          {trial ? <button
            className="compact"
            title={'Open trial in Reader · ' + trial.trial_id}
            onClick={() => openReader(trial.run_id, trial.trial_id)}
          >
            {trial.trial_id}
            <ExternalLink size={12} />
          </button> : ' —'}
        </h3>
      )}
    </div>
    {d.aligned_turns.map(t => <article
      key={t.turn_idx}
      ref={t.turn_idx === d.first_divergence_turn ? first : undefined}
      className={'aligned-turn ' + (t.diverged ? 'diverged' : '')}
    >
      <div className="turn-heading">
        <b>Turn {t.turn_idx}</b>
        {t.divergence_reasons.map(r => <span className="badge amber" key={r}>{r}</span>)}
      </div>
      <div className="split">
        {([['base', t.base_spans], ['cand', t.cand_spans]] as const).map(([side, spans]) => <div key={side}>
          {spans.length ? spans.map(s =>
            <button
              key={s.uri}
              className="align-span"
              title={'Open in Reader · ' + s.uri}
              onClick={() => {
                const trial = d[side === 'base' ? 'base_trial' : 'cand_trial']!
                openReader(trial.run_id, trial.trial_id, s.uri)
              }}
            >
              <i className={'type-dot ' + s.span_type} />
              <span>{spanName(s)}<small>{s.span_id} · {ms(s.duration_ms)}</small></span>
              <span className="open-label">Open in Reader <ExternalLink size={12} /></span>
            </button>) : <p className="muted">No spans in this turn</p>}
        </div>)}
      </div>
    </article>)}
    {!d.aligned_turns.length && <div className="blank">No spans recorded on either side.</div>}
  </div>
}
