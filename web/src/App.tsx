import { useEffect, useState } from 'react'
import { ChevronRight, Download, RefreshCw, Upload } from 'lucide-react'
import { api } from './api/client'
import RunDashboard from './components/RunDashboard'
import SideBySideDiff from './components/SideBySideDiff'
import TraceImportModal from './components/TraceImportModal'
import TrajectoryReader from './components/TrajectoryReader'
import { CopyButton, Notice, useLoad, type OpenReader } from './components/shared'
import { useI18n, type Locale } from './i18n'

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
  const { locale, setLocale, m } = useI18n()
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
  const [importing, setImporting] = useState(false)

  function handleImported() {
    runs.retry()
    setRevision(v => v + 1)
  }

  function openImportedRun(runId: string) {
    setImporting(false)
    navigate({
      run: runId,
      view: 'dashboard',
      cand: null,
      task: null,
      category: null,
      readerRun: null,
      trial: null,
      span: null,
    })
  }

  function openImportedTrial(runId: string, trialId: string) {
    setImporting(false)
    navigate({
      run: runId,
      view: 'dashboard',
      cand: null,
      task: null,
      category: null,
      readerRun: runId,
      trial: trialId,
      span: null,
    })
  }

  return (
    <div className="app">
      <header className="topbar">
        <div className="topbar-inner">
          <div className="topbar-left">
            <button
              type="button"
              className="brand"
              title={health.data ? m.topbar.localStoreTitle(health.data.store_dir) : m.appTitle}
              onClick={() => mode('dashboard')}
            >
              <BrandMark />
              <span className="brand-wordmark">AgentEval</span>
            </button>
            <span className="topbar-divider" aria-hidden="true" />
            <nav className="topbar-nav" aria-label={m.topbar.viewsAria}>
              <button
                type="button"
                className={!diff ? 'nav-active' : ''}
                onClick={() => mode('dashboard')}
              >
                {m.topbar.dashboard}
              </button>
              <button
                type="button"
                className={diff ? 'nav-active' : ''}
                onClick={() => mode('diff')}
              >
                {m.topbar.compare}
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
              <span>{m.topbar.runLabel}</span>
              <select
                aria-label={m.topbar.activeRunAria}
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
                {!items.length && <option value="">{m.topbar.noRuns}</option>}
                {items.map(item => (
                  <option key={item.run_id} value={item.run_id}>
                    {item.run_id}
                  </option>
                ))}
              </select>
            </label>
            <button type="button" className="compact" onClick={() => setImporting(true)}>
              <Upload size={14} />
              <span>
                {m.topbar.importTraces}
                <span className="export-label-extra">{m.topbar.importTracesExtra}</span>
              </span>
            </button>
            <a
              className={'btn compact ' + (!items.length ? 'disabled' : '')}
              aria-disabled={!items.length}
              href={items.length ? api.calibrationDownload(activeRun) : undefined}
              download
            >
              <Download size={14} />
              <span>
                {m.topbar.exportPrefix}
                <span className="export-label-extra">{m.topbar.exportExtra}</span>
              </span>
            </a>
            <div className="lang-switch" role="group" aria-label={m.topbar.languageAria}>
              {(
                [
                  ['zh', '中文'],
                  ['en', 'EN'],
                ] as readonly [Locale, string][]
              ).map(([code, label]) => (
                <button
                  key={code}
                  type="button"
                  aria-pressed={locale === code}
                  onClick={() => setLocale(code)}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
        </div>
      </header>

      <main className="workspace">
        {!runs.data ? (
          <Notice {...runs} loading={m.topbar.openingLedger} />
        ) : !items.length ? (
          <EmptyStore
            retry={runs.retry}
            storeDir={health.data?.store_dir}
            onImport={() => setImporting(true)}
          />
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
                filter={route.get('category') ?? 'all'}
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
                backView={diff ? 'diff' : 'dashboard'}
                onMutation={() => setRevision(v => v + 1)}
              />
            )}
          </>
        )}
      </main>

      {importing && (
        <TraceImportModal
          onClose={() => setImporting(false)}
          onImported={handleImported}
          onOpenRun={openImportedRun}
          onOpenTrial={openImportedTrial}
        />
      )}
    </div>
  )
}

function EmptyStore({
  retry,
  storeDir,
  onImport,
}: {
  retry: () => void
  storeDir?: string
  onImport: () => void
}) {
  const { m } = useI18n()
  const cmd = 'agenteval ingest path/to/traces.jsonl'
  return (
    <>
      <div className="page-header">
        <div className="page-title-group">
          <h1>{m.emptyStore.heading}</h1>
          {storeDir && (
            <div className="meta-line">
              <span className="mono">{storeDir}</span>
            </div>
          )}
        </div>
      </div>
      <section className="sheet empty-store">
        <h2>{m.emptyStore.title}</h2>
        <p>{m.emptyStore.description}</p>
        <div className="form-actions">
          <button type="button" className="primary" onClick={onImport}>
            <Upload size={14} />
            {m.emptyStore.importAction}
          </button>
          <button type="button" onClick={retry}>
            <RefreshCw size={14} />
            {m.emptyStore.refresh}
          </button>
        </div>
        <p className="muted empty-store-sub">{m.emptyStore.orUseCli}</p>
        <div className="command-box">
          <code>{cmd}</code>
          <CopyButton value={cmd} />
        </div>
      </section>
    </>
  )
}
