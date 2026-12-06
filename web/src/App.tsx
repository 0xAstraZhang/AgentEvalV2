import { useEffect, useState } from 'react'
import { ChevronRight, Download, RefreshCw } from 'lucide-react'
import { api } from './api/client'
import RunDashboard from './components/RunDashboard'
import SideBySideDiff from './components/SideBySideDiff'
import TrajectoryReader from './components/TrajectoryReader'
import { CopyButton, Notice, useLoad, type OpenReader } from './components/shared'

const readRoute = () => new URLSearchParams(window.location.hash.slice(1))

function BrandMark() {
  return (
    <span className="brand-mark" aria-hidden="true">
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
        <path
          d="M3 8.4L6.3 11.7L13 4.8"
          stroke="currentColor"
          strokeWidth="2.1"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    </span>
  )
}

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
  const openReader: OpenReader = (r, t, s) =>
    navigate({ run, cand: diff ? cand : null, readerRun: r, trial: t, span: s ?? null })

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

  return (
    <div className="app">
      <header className="topbar">
        <div className="topbar-inner">
          <div className="topbar-left">
            <button
              type="button"
              className="brand"
              title={health.data ? 'Local store: ' + health.data.store_dir : 'AgentEval Workbench'}
              onClick={() => mode('dashboard')}
            >
              <BrandMark />
              <span className="brand-wordmark">AgentEval</span>
            </button>
            <span className="topbar-divider" aria-hidden="true" />
            <nav className="topbar-nav" aria-label="Workbench views">
              <button
                type="button"
                className={!diff ? 'nav-active' : ''}
                onClick={() => mode('dashboard')}
              >
                Dashboard
              </button>
              <button
                type="button"
                className={diff ? 'nav-active' : ''}
                onClick={() => mode('diff')}
              >
                Compare
              </button>
            </nav>
            {trial && (
              <span className="topbar-crumb" title={trial}>
                <ChevronRight size={14} />
                <span className="mono">{trial}</span>
              </span>
            )}
          </div>

          <div className="topbar-right">
            <label className="run-picker">
              <span>Run</span>
              <select
                aria-label="Active run"
                value={activeRun}
                disabled={!items.length}
                onChange={e =>
                  navigate({
                    run: e.target.value,
                    cand: null,
                    task: null,
                    trial: null,
                    readerRun: null,
                    span: null,
                  })
                }
              >
                {!items.length && <option value="">No runs</option>}
                {items.map(item => (
                  <option key={item.run_id} value={item.run_id}>
                    {item.run_id}
                  </option>
                ))}
              </select>
            </label>
            <a
              className={'btn compact ' + (!items.length ? 'disabled' : '')}
              aria-disabled={!items.length}
              href={items.length ? api.calibrationDownload(activeRun) : undefined}
              download
            >
              <Download size={14} />
              <span>
                Export<span className="export-label-extra"> calibrations (.jsonl)</span>
              </span>
            </a>
          </div>
        </div>
      </header>

      <main className="workspace">
        {!runs.data ? (
          <Notice {...runs} loading="Opening local ledger..." />
        ) : !items.length ? (
          <EmptyStore retry={runs.retry} storeDir={health.data?.store_dir} />
        ) : (
          <>
            {!diff && (
              <div hidden={!!trial} style={{ display: trial ? 'none' : 'contents' }}>
                <RunDashboard key={run} run={run} revision={revision} openReader={openReader} />
              </div>
            )}
            {diff && !trial && (
              <SideBySideDiff
                runs={items}
                base={run}
                cand={cand}
                task={route.get('task')}
                filter={route.get('category') ?? 'All'}
                onChange={navigate}
                openReader={openReader}
              />
            )}
            {trial && (
              <TrajectoryReader
                key={JSON.stringify([readerRun, trial])}
                run={readerRun}
                trial={trial}
                initialUri={span}
                onSelect={uri => navigate({ span: uri }, true)}
                back={back}
                backLabel={diff ? 'Comparison' : 'Dashboard'}
                onMutation={() => setRevision(v => v + 1)}
              />
            )}
          </>
        )}
      </main>
    </div>
  )
}

function EmptyStore({ retry, storeDir }: { retry: () => void; storeDir?: string }) {
  const cmd = 'agenteval ingest path/to/traces.jsonl'
  return (
    <>
      <div className="page-header">
        <div className="page-title-group">
          <h1>AgentEval workbench</h1>
          {storeDir && (
            <div className="meta-line">
              <span className="mono">{storeDir}</span>
            </div>
          )}
        </div>
      </div>
      <section className="sheet empty-store">
        <h2>No evaluation runs in this store</h2>
        <p>
          Ingest a UTP trace or run an evaluation manifest to inspect trial metrics, compare runs,
          and review judge evidence.
        </p>
        <div className="command-box">
          <code>{cmd}</code>
          <CopyButton value={cmd} />
        </div>
        <button type="button" className="primary" onClick={retry}>
          <RefreshCw size={14} />
          Refresh runs
        </button>
      </section>
    </>
  )
}
