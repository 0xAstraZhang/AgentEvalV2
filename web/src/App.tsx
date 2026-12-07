import { useEffect, useState } from 'react'
import { ChevronRight, Download, RefreshCw, Upload } from 'lucide-react'
import { api } from './api/client'
import TraceImportModal from './components/TraceImportModal'
import TrajectoryCompare from './components/TrajectoryCompare'
import TrajectoryList from './components/TrajectoryList'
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
  const [revision, setRevision] = useState(0)
  const [importing, setImporting] = useState(false)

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

  const catalog = useLoad(`catalog:${revision}`, signal =>
    api.trajectories(
      { limit: 50, include_subagents: true, sort_by: 'started_at', sort_dir: 'desc' },
      signal,
    ),
  )
  const health = useLoad('health', api.health)
  const items = catalog.data?.items ?? []
  const primaryItems = items.filter(item => !item.parent_trajectory_id)
  const defaultPool = primaryItems.length ? primaryItems : items
  const existingGroups = (catalog.data?.facets.groups ?? [])
    .map(g => g.group_name)
    .filter((name): name is string => Boolean(name))

  const trajectoryId = route.get('trajectory')
  const span = route.get('span')
  const compareMode = route.get('view') === 'compare'
  const leftId = route.get('left') ?? defaultPool[0]?.trajectory_id ?? ''
  const rightId =
    route.get('right') ??
    defaultPool.find(item => item.trajectory_id !== leftId)?.trajectory_id ??
    ''

  const openReader: OpenReader = (tid, s) =>
    navigate({
      trajectory: tid,
      span: s ?? null,
    })

  const back = () => navigate({ trajectory: null, span: null })

  function switchView(view: 'list' | 'compare') {
    if (view === 'list') {
      navigate({ view: null, trajectory: null, span: null })
    } else {
      navigate({
        view: 'compare',
        trajectory: null,
        span: null,
        left: leftId || null,
        right: rightId || null,
      })
    }
  }

  function openCompare(left: string, right?: string) {
    const resolvedRight =
      right ?? defaultPool.find(item => item.trajectory_id !== left)?.trajectory_id ?? null
    setImporting(false)
    navigate({
      view: 'compare',
      trajectory: null,
      span: null,
      left,
      right: resolvedRight,
    })
  }

  function handleMutated() {
    setRevision(v => v + 1)
  }

  function openImportedTrajectory(tid: string) {
    setImporting(false)
    navigate({ view: null, trajectory: tid, span: null })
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
              onClick={() => switchView('list')}
            >
              <BrandMark />
              <span className="brand-wordmark">AgentEval</span>
            </button>
            <span className="topbar-divider" aria-hidden="true" />
            <nav className="topbar-nav" aria-label={m.topbar.viewsAria}>
              <button
                type="button"
                className={!compareMode ? 'nav-active' : ''}
                onClick={() => switchView('list')}
              >
                {m.topbar.trajectories}
              </button>
              <button
                type="button"
                className={compareMode ? 'nav-active' : ''}
                onClick={() => switchView('compare')}
              >
                {m.topbar.compare}
              </button>
            </nav>
            {trajectoryId && (
              <span className="topbar-crumb" title={trajectoryId}>
                <ChevronRight size={14} />
                <span className="mono">{trajectoryId}</span>
              </span>
            )}
          </div>

          <div className="topbar-right">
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
              href={items.length ? api.calibrationDownload(trajectoryId ?? undefined) : undefined}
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

      <main className={'workspace' + (compareMode && !trajectoryId ? ' compare-workspace' : '')}>
        {!catalog.data ? (
          <Notice {...catalog} loading={m.topbar.openingLedger} />
        ) : !items.length ? (
          <EmptyStore
            retry={catalog.retry}
            storeDir={health.data?.store_dir}
            onImport={() => setImporting(true)}
          />
        ) : (
          <>
            {!compareMode && (
              <div hidden={!!trajectoryId} style={{ display: trajectoryId ? 'none' : 'contents' }}>
                <TrajectoryList
                  revision={revision}
                  openReader={openReader}
                  onCompare={(a, b) => openCompare(a, b)}
                  onMutated={handleMutated}
                />
              </div>
            )}
            {compareMode && !trajectoryId && (
              <TrajectoryCompare
                revision={revision}
                leftId={leftId}
                rightId={rightId}
                onChange={navigate}
                openReader={openReader}
                onMutation={handleMutated}
              />
            )}
            {trajectoryId && (
              <TrajectoryReader
                key={trajectoryId}
                trajectoryId={trajectoryId}
                initialUri={span}
                onSelect={uri => navigate({ span: uri }, true)}
                back={back}
                backView={compareMode ? 'compare' : 'list'}
                onOpenTrajectory={openReader}
                onCompare={tid => openCompare(tid)}
                onMutation={handleMutated}
              />
            )}
          </>
        )}
      </main>

      {importing && (
        <TraceImportModal
          existingGroups={existingGroups}
          onClose={() => setImporting(false)}
          onImported={handleMutated}
          onOpenTrajectory={openImportedTrajectory}
          onCompareTrajectories={(a, b) => openCompare(a, b)}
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
  const cmd = 'agenteval ingest path/to/traces'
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
