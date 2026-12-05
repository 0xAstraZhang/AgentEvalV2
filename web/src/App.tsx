import { useEffect, useState } from 'react'
import { Activity, ArrowRight, Cable, ChevronRight, Database, Download, GitCompareArrows, Layers3, LayoutDashboard, RefreshCw, Terminal } from 'lucide-react'
import { api } from './api/client'
import RunDashboard from './components/RunDashboard'
import SideBySideDiff from './components/SideBySideDiff'
import TrajectoryReader from './components/TrajectoryReader'
import { CopyButton, Notice, useLoad, type OpenReader } from './components/shared'

const readRoute = () => new URLSearchParams(window.location.hash.slice(1))
export default function App() {
  const [route, setRoute] = useState(readRoute)
  useEffect(() => {
    const read = () => setRoute(readRoute())
    window.addEventListener('hashchange', read)
    return () => window.removeEventListener('hashchange', read)
  }, [])
  function navigate(changes: Record<string, string | null>, replace = false) {
    const next = readRoute()
    for (const [k, v] of Object.entries(changes)) {
      if (v === null) next.delete(k)
      else next.set(k, v)
    }
    window.history[replace ? 'replaceState' : 'pushState'](null, '', '#' + next.toString())
    setRoute(next)
  }
  const runs = useLoad('runs', api.runs)
  const health = useLoad('health', api.health)
  const items = runs.data?.runs ?? []
  const run = route.get('run') ?? items[0]?.run_id ?? ''
  const trial = route.get('trial')
  const span = route.get('span')
  const diff = route.get('view') === 'diff'
  const cand = route.get('cand') ?? items.find(item => item.run_id !== run)?.run_id ?? ''
  const readerRun = route.get('readerRun') ?? run
  const activeRun = trial ? readerRun : run
  const back = () => navigate({ trial: null, span: null, readerRun: null })
  const openReader: OpenReader = (r, t, s) => navigate({ run, cand: diff ? cand : null, readerRun: r, trial: t, span: s ?? null })
  function mode(view: string) {
    const selectedRun = view === 'dashboard' ? activeRun : run
    navigate({
      run: selectedRun,
      view,
      readerRun: null,
      trial: null,
      span: null,
      ...(selectedRun !== run ? { cand: null, task: null, category: null } : {}),
    })
  }
  const [revision, setRevision] = useState(0)
  return <div className="app">
    <header className="masthead">
      <div className="brand">
        <span className="brand-mark"><Activity size={24} strokeWidth={2.7} /></span>
        <strong>AgentEval</strong>
        <span className="brand-divider" />
        <span className="brand-sub">Workbench</span>
      </div>
      <div className="header-tools">
        {health.data && <span className="connection" title={health.data.store_dir}><i />Local store</span>}
        <a
          className={'button export ' + (!items.length ? 'disabled' : '')}
          aria-disabled={!items.length}
          href={items.length ? api.calibrationDownload(activeRun) : undefined}
          download
        >
          <Download size={15} />Export Calibrations <small>(.jsonl)</small>
        </a>
      </div>
    </header>
    <div className="nav-bar">
      <nav aria-label="Workbench views">
        <button className={!diff ? 'nav-active' : ''} onClick={() => mode('dashboard')}>
          <LayoutDashboard size={16} />Dashboard</button>
        <button className={diff ? 'nav-active' : ''} onClick={() => mode('diff')}>
          <GitCompareArrows size={17} />Side-by-Side Diff</button>
        {trial && <span className="crumb">
          <ChevronRight size={14} />Trajectory Reader <span className="mono">{trial}</span>
        </span>}
      </nav>
      <label className="run-select">
        <Database size={14} />
        <span>Run</span>
        <select
          aria-label="Active run"
          value={activeRun}
          disabled={!items.length}
          onChange={e => navigate({ run: e.target.value, cand: null, task: null, trial: null, readerRun: null, span: null })}
        >
          {!items.length && <option value="">No runs</option>}
          {items.map(item => <option key={item.run_id}>{item.run_id}</option>)}
        </select>
      </label>
    </div>
    <main>
      {!runs.data ? <Notice {...runs} loading="Opening local ledger…" /> : !items.length ? <EmptyStore retry={runs.retry} /> : <>
        {!diff && <div hidden={!!trial}>
          <RunDashboard key={run} run={run} revision={revision} openReader={openReader} />
        </div>}
        {diff && !trial && <SideBySideDiff
          runs={items}
          base={run}
          cand={cand}
          task={route.get('task')}
          filter={route.get('category') ?? 'All'}
          onChange={navigate}
          openReader={openReader}
        />}
        {trial && <TrajectoryReader
          key={JSON.stringify([readerRun, trial])}
          run={readerRun}
          trial={trial}
          initialUri={span}
          onSelect={uri => navigate({ span: uri }, true)}
          back={back}
          backLabel={diff ? 'Comparison' : 'Dashboard'}
          onMutation={() => setRevision(v => v + 1)}
        />}
      </>}
    </main>
  </div>
}
function EmptyStore({ retry }: { retry: () => void }) {
  const cmd = 'agenteval ingest path/to/traces.jsonl'
  return <>
    <div className="page-head">
      <div><div className="eyebrow"><Database size={13} /> Local workspace</div><h1>Run dashboard</h1></div>
    </div>
    <section className="empty-store panel">
      <div className="empty-art" aria-hidden="true"><Terminal /><span /><Cable /><span /><Layers3 /></div>
      <h2>No evaluation runs yet</h2>
      <p>Import a UTP trace to inspect trials, compare runs, and review judge evidence.</p>
      <div className="terminal"><Terminal size={15} /><code>{cmd}</code><CopyButton value={cmd} /></div>
      <button className="primary" onClick={retry}>
        <RefreshCw size={14} />Refresh runs <ArrowRight size={14} />
      </button>
    </section>
  </>
}
