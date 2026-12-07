import { useEffect, useState, type FormEvent } from 'react'
import {
  ArrowDown,
  ArrowLeftRight,
  ArrowUp,
  ChevronLeft,
  ChevronRight,
  FolderOpen,
  FolderPlus,
  MessageSquare,
  Pencil,
  Search,
  SlidersHorizontal,
  Trash2,
  X,
} from 'lucide-react'
import { api } from '../api/client'
import {
  outcomes,
  sortKeys,
  type Facets,
  type GroupSummary,
  type TrajectoryFilters,
} from '../api/types'
import {
  errorText,
  Field,
  fmtCompactNum,
  fmtDuration,
  fmtTimestamp,
  Modal,
  Notice,
  OutcomeBadge,
  pct,
  useLoad,
  type OpenReader,
} from './shared'
import { useI18n } from '../i18n'
import BadcaseExportModal from './BadcaseExportModal'

const pageSize = 25

export default function TrajectoryList({
  revision,
  openReader,
  onCompare,
  onMutated,
}: {
  revision: number
  openReader: OpenReader
  onCompare: (leftId: string, rightId: string) => void
  onMutated: () => void
}) {
  const { m } = useI18n()
  const [filters, setFilters] = useState<TrajectoryFilters>({
    sort_by: 'started_at',
    sort_dir: 'desc',
    include_subagents: false,
  })
  const [search, setSearch] = useState('')
  const [advanced, setAdvanced] = useState(false)
  const [selected, setSelected] = useState<string[]>([])
  const [exporting, setExporting] = useState(false)
  const [confirmDeleteIds, setConfirmDeleteIds] = useState<string[] | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState('')
  const [assignOpen, setAssignOpen] = useState(false)
  const [assignTarget, setAssignTarget] = useState('')
  const [assignSaving, setAssignSaving] = useState(false)
  const [assignError, setAssignError] = useState('')
  const [renamingGroup, setRenamingGroup] = useState<string | null>(null)
  const [renameValue, setRenameValue] = useState('')
  const [renameSaving, setRenameSaving] = useState(false)
  const [renameError, setRenameError] = useState('')
  const [deletingGroup, setDeletingGroup] = useState<GroupSummary | null>(null)
  const [deleteGroupSaving, setDeleteGroupSaving] = useState(false)
  const [deleteGroupError, setDeleteGroupError] = useState('')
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

  const page = useLoad(JSON.stringify([filters, offset, revision]), signal =>
    api.trajectories({ ...filters, limit: pageSize, offset }, signal),
  )

  function change(next: Partial<TrajectoryFilters>) {
    setFilters(f => ({ ...f, ...next }))
    setOffset(0)
  }

  function clear() {
    setSearch('')
    setFilters({ sort_by: 'started_at', sort_dir: 'desc', include_subagents: false })
    setOffset(0)
  }

  const data = page.data
  const facets: Facets = data?.facets ?? {
    outcomes: [],
    error_signatures: [],
    rubric_dimensions: [],
    annotation_tags: [],
    models: [],
    source_formats: [],
    groups: [],
    ungrouped_count: 0,
  }
  const activeGroupSummary = filters.group_name
    ? facets.groups.find(g => g.group_name === filters.group_name) ?? null
    : null
  const showGroupStrip =
    facets.groups.length > 0 || Boolean(filters.group_name) || Boolean(filters.ungrouped)
  const ids = data?.items.map(t => t.trajectory_id) ?? []
  const allSelected = ids.length > 0 && ids.every(id => selected.includes(id))
  const chosen = filters.outcome?.split(',') ?? []

  function toggleOutcome(value: string) {
    const next = chosen.includes(value) ? chosen.filter(o => o !== value) : [...chosen, value]
    change({ outcome: next.join(',') || undefined })
  }

  async function executeDelete() {
    if (!confirmDeleteIds || !confirmDeleteIds.length || deleting) return
    setDeleting(true)
    setDeleteError('')
    try {
      if (confirmDeleteIds.length === 1) {
        await api.deleteTrajectory(confirmDeleteIds[0])
      } else {
        await api.batchDeleteTrajectories(confirmDeleteIds)
      }
      const deletedSet = new Set(confirmDeleteIds)
      setSelected(old => old.filter(id => !deletedSet.has(id)))
      setConfirmDeleteIds(null)
      onMutated()
    } catch (e) {
      setDeleteError(errorText(e))
    } finally {
      setDeleting(false)
    }
  }

  async function executeAssignGroup(targetName: string | null) {
    if (!selected.length || assignSaving) return
    setAssignSaving(true)
    setAssignError('')
    try {
      await api.assignGroup(selected, targetName)
      setAssignOpen(false)
      setAssignTarget('')
      setSelected([])
      onMutated()
    } catch (e) {
      setAssignError(errorText(e))
    } finally {
      setAssignSaving(false)
    }
  }

  function handleAssignSubmit(e: FormEvent) {
    e.preventDefault()
    void executeAssignGroup(assignTarget.trim() || null)
  }

  async function handleRenameSubmit(e: FormEvent) {
    e.preventDefault()
    if (!renamingGroup || renameSaving) return
    const nextName = renameValue.trim()
    if (!nextName) return
    setRenameSaving(true)
    setRenameError('')
    try {
      const res = await api.renameGroup(renamingGroup, nextName)
      if (filters.group_name === renamingGroup) {
        change({ group_name: res.new_name, ungrouped: undefined })
      }
      setRenamingGroup(null)
      onMutated()
    } catch (e) {
      setRenameError(errorText(e))
    } finally {
      setRenameSaving(false)
    }
  }

  async function executeDeleteGroup() {
    if (!deletingGroup?.group_name || deleteGroupSaving) return
    setDeleteGroupSaving(true)
    setDeleteGroupError('')
    try {
      const res = await api.deleteGroup(deletingGroup.group_name)
      const deletedSet = new Set(res.deleted)
      setSelected(old => old.filter(id => !deletedSet.has(id)))
      if (filters.group_name === deletingGroup.group_name) {
        change({ group_name: undefined, ungrouped: undefined })
      }
      setDeletingGroup(null)
      onMutated()
    } catch (e) {
      setDeleteGroupError(errorText(e))
    } finally {
      setDeleteGroupSaving(false)
    }
  }

  const advancedCount = (
    [
      'partial',
      'annotated',
      'model',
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
    Object.entries(filters).some(([k, v]) => {
      if (k.startsWith('sort_')) return false
      if (k === 'include_subagents') return v === true
      return v !== undefined
    })

  return (
    <>
      <section className="sheet">
        <div className="sheet-header">
          <h2>
            {m.explorer.title}
            <span className="count-text tabular">
              {data ? m.common.trajectoriesCount(data.total) : '...'}
            </span>
          </h2>
          {hasAnyFilter && (
            <button type="button" className="quiet compact" onClick={clear}>
              <X size={14} />
              {m.explorer.clearFilters}
            </button>
          )}
        </div>

        {showGroupStrip && (
          <div className="group-strip">
            <div className="group-pills" role="group" aria-label={m.explorer.groupsAria}>
              <button
                type="button"
                className="group-pill"
                aria-pressed={!filters.group_name && !filters.ungrouped}
                onClick={() => change({ group_name: undefined, ungrouped: undefined })}
              >
                <span>{m.explorer.allGroups}</span>
                {data && <span className="group-pill-count tabular">{data.total_all}</span>}
              </button>
              {(facets.ungrouped_count > 0 || filters.ungrouped) && (
                <button
                  type="button"
                  className="group-pill"
                  aria-pressed={Boolean(filters.ungrouped)}
                  onClick={() => change({ group_name: undefined, ungrouped: true })}
                >
                  <span>{m.explorer.ungrouped}</span>
                  <span className="group-pill-count tabular">{facets.ungrouped_count}</span>
                </button>
              )}
              {facets.groups.map(g => {
                if (!g.group_name) return null
                const scored = g.passed + g.failed + g.timeout + g.error
                return (
                  <button
                    key={g.group_name}
                    type="button"
                    className="group-pill"
                    aria-pressed={filters.group_name === g.group_name}
                    onClick={() => change({ group_name: g.group_name!, ungrouped: undefined })}
                  >
                    <FolderOpen size={13} />
                    <span>{g.group_name}</span>
                    <span className="group-pill-count tabular">{g.total}</span>
                    {scored > 0 && (
                      <span
                        className={
                          'tabular ' +
                          (g.failed + g.timeout + g.error > 0 ? 'delta-negative' : 'group-pill-pass')
                        }
                      >
                        {m.explorer.passSummary(g.passed, g.total)}
                      </span>
                    )}
                  </button>
                )
              })}
            </div>

            {activeGroupSummary?.group_name && (
              <div className="group-actions">
                <button
                  type="button"
                  className="compact quiet"
                  onClick={() => {
                    setRenameError('')
                    setRenamingGroup(activeGroupSummary.group_name!)
                    setRenameValue(activeGroupSummary.group_name!)
                  }}
                >
                  <Pencil size={13} />
                  {m.explorer.renameGroup}
                </button>
                <button
                  type="button"
                  className="compact quiet danger"
                  onClick={() => {
                    setDeleteGroupError('')
                    setDeletingGroup(activeGroupSummary)
                  }}
                >
                  <Trash2 size={13} />
                  {m.explorer.deleteGroup}
                </button>
              </div>
            )}
          </div>
        )}

        <div className="toolbar-stack">
          <div className="toolbar-row">
            <div className="search-input">
              <Search size={15} />
              <input
                aria-label={m.explorer.searchAria}
                type="search"
                placeholder={m.explorer.searchPlaceholder}
                value={search}
                onChange={e => setSearch(e.target.value)}
              />
            </div>

            <div className="segmented" role="group" aria-label={m.explorer.filterByOutcomeAria}>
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
              {m.explorer.filtersButton(advancedCount)}
            </button>

            <label className="subagent-toggle">
              <input
                type="checkbox"
                checked={Boolean(filters.include_subagents)}
                onChange={e => change({ include_subagents: e.target.checked })}
              />
              <span>{m.explorer.showSubagents}</span>
            </label>

            <div className="sort-group">
              <select
                aria-label={m.explorer.sortByAria}
                value={filters.sort_by ?? 'started_at'}
                onChange={e =>
                  change({ sort_by: e.target.value as TrajectoryFilters['sort_by'] })
                }
              >
                {sortKeys.map(k => (
                  <option key={k} value={k}>
                    {m.explorer.sortOption(m.sortLabels[k])}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="compact"
                aria-label={m.explorer.toggleSortDirAria}
                onClick={() => change({ sort_dir: filters.sort_dir === 'desc' ? 'asc' : 'desc' })}
              >
                {filters.sort_dir === 'desc' ? <ArrowDown size={14} /> : <ArrowUp size={14} />}
                {filters.sort_dir === 'desc' ? m.explorer.desc : m.explorer.asc}
              </button>
            </div>
          </div>

          {advanced && <AdvancedFilters facets={facets} filters={filters} change={change} />}
        </div>

        {!data ? (
          <Notice {...page} loading={m.explorer.loadingTrajectories} />
        ) : (
          <>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th style={{ width: 42 }}>
                      <input
                        type="checkbox"
                        aria-label={m.explorer.selectAllPageAria}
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
                    <th>{m.explorer.colTrajectory}</th>
                    <th>{m.explorer.colOutcome}</th>
                    <th className="num">{m.explorer.colSteps}</th>
                    <th className="num">{m.explorer.colDuration}</th>
                    <th className="num">{m.explorer.colTokens}</th>
                    <th className="num">{m.explorer.colToolErrors}</th>
                    <th className="num">{m.explorer.colNotes}</th>
                    <th>{m.explorer.colTime}</th>
                    <th style={{ width: 68 }} aria-label={m.common.open} />
                  </tr>
                </thead>
                <tbody>
                  {data.items.map(t => {
                    const label = t.title || t.task_id || t.trajectory_id
                    const checked = selected.includes(t.trajectory_id)
                    return (
                      <tr
                        key={t.trajectory_id}
                        className={checked ? 'selected-row' : ''}
                        onClick={() => openReader(t.trajectory_id)}
                      >
                        <td onClick={e => e.stopPropagation()}>
                          <input
                            type="checkbox"
                            aria-label={m.explorer.selectTrajectoryAria(t.trajectory_id)}
                            checked={checked}
                            onChange={() =>
                              setSelected(old =>
                                old.includes(t.trajectory_id)
                                  ? old.filter(v => v !== t.trajectory_id)
                                  : [...old, t.trajectory_id],
                              )
                            }
                          />
                        </td>
                        <td className="traj-title-cell">
                          <button
                            type="button"
                            className="trial-cell-btn"
                            onClick={e => {
                              e.stopPropagation()
                              openReader(t.trajectory_id)
                            }}
                          >
                            {label}
                          </button>
                          <span className="sub-cell traj-sub-meta">
                            <span className="mono">{t.trajectory_id}</span>
                            {t.group_name && (
                              <button
                                type="button"
                                className="group-badge-btn"
                                title={t.group_name}
                                onClick={e => {
                                  e.stopPropagation()
                                  change({ group_name: t.group_name!, ungrouped: undefined })
                                }}
                              >
                                <FolderOpen size={11} />
                                {t.group_name}
                              </button>
                            )}
                            {t.parent_trajectory_id && (
                              <span
                                className="traj-meta-tag subagent-meta-tag"
                                title={t.parent_trajectory_id}
                              >
                                {m.explorer.subagentBadge}
                              </span>
                            )}
                            {t.models[0] && <span className="traj-meta-tag">{t.models[0]}</span>}
                            {t.sut_name && <span className="traj-meta-tag">{t.sut_name}</span>}
                          </span>
                        </td>
                        <td>
                          <OutcomeBadge value={t.outcome} />
                          {t.partial && <span className="partial-flag">{m.common.partial}</span>}
                        </td>
                        <td className="num mono">
                          {t.turn_count} / {t.span_count}
                        </td>
                        <td className="num mono">{fmtDuration(t.duration_ms)}</td>
                        <td className="num mono">
                          <div>{fmtCompactNum(t.total_tokens)}</div>
                          {t.cache_hit_rate !== null && (
                            <span className="sub-cell">{pct(t.cache_hit_rate)}</span>
                          )}
                        </td>
                        <td
                          className={
                            'num mono ' +
                            (t.tool_error_count + t.llm_error_count ? 'delta-negative' : '')
                          }
                          title={`tool: ${t.tool_error_count}, llm: ${t.llm_error_count}`}
                        >
                          {t.tool_error_count + t.llm_error_count}
                        </td>
                        <td className="num mono">
                          {t.annotation_count > 0 ? (
                            <span className="note-count-pill">
                              <MessageSquare size={12} />
                              {t.annotation_count}
                            </span>
                          ) : (
                            <span className="muted">-</span>
                          )}
                        </td>
                        <td className="mono muted traj-time-cell">
                          {fmtTimestamp(t.started_at ?? t.created_at)}
                        </td>
                        <td onClick={e => e.stopPropagation()}>
                          <div className="row-actions">
                            <button
                              type="button"
                              className="quiet icon-only compact row-delete-btn"
                              aria-label={m.explorer.deleteTrajectoryAria(t.trajectory_id)}
                              title={m.common.delete}
                              onClick={() => {
                                setDeleteError('')
                                setConfirmDeleteIds([t.trajectory_id])
                              }}
                            >
                              <Trash2 size={14} />
                            </button>
                            <ChevronRight
                              size={15}
                              className="muted"
                              onClick={() => openReader(t.trajectory_id)}
                              style={{ cursor: 'pointer' }}
                            />
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>

            {!data.items.length && (
              <div className="empty-state">
                <span>{m.explorer.noMatchingTrajectories}</span>
                {hasAnyFilter && (
                  <button type="button" className="compact" onClick={clear}>
                    {m.explorer.clearFilters}
                  </button>
                )}
              </div>
            )}

            <div className="table-footer">
              <span className="tabular">
                {m.explorer.showingRange(
                  offset + 1,
                  Math.min(offset + data.limit, data.total),
                  data.total,
                )}
              </span>
              <div className="pager-actions">
                <button
                  type="button"
                  className="compact"
                  aria-label={m.explorer.prevPageAria}
                  disabled={!offset}
                  onClick={() => setOffset(offset - pageSize)}
                >
                  <ChevronLeft size={14} />
                  {m.explorer.prev}
                </button>
                <button
                  type="button"
                  className="compact"
                  aria-label={m.explorer.nextPageAria}
                  disabled={offset + pageSize >= data.total}
                  onClick={() => setOffset(offset + pageSize)}
                >
                  {m.explorer.next}
                  <ChevronRight size={14} />
                </button>
              </div>
            </div>
          </>
        )}
      </section>

      {selected.length > 0 && (
        <div className="batch-bar" role="region" aria-label={m.explorer.batchActionsAria}>
          <span className="tabular">{m.explorer.selectedCount(selected.length)}</span>
          {selected.length === 2 ? (
            <button
              type="button"
              className="primary compact"
              onClick={() => onCompare(selected[0], selected[1])}
            >
              <ArrowLeftRight size={14} />
              {m.explorer.compareSelectedTwo}
            </button>
          ) : (
            <button
              type="button"
              className="compact"
              disabled
              title={m.explorer.selectTwoToCompareHint}
            >
              <ArrowLeftRight size={14} />
              {m.explorer.compareSelectedTwo}
            </button>
          )}
          <button
            type="button"
            className="compact"
            onClick={() => {
              setAssignError('')
              setAssignTarget(filters.group_name ?? '')
              setAssignOpen(true)
            }}
          >
            <FolderPlus size={14} />
            {m.explorer.moveToGroup(selected.length)}
          </button>
          <button type="button" className="compact" onClick={() => setExporting(true)}>
            {m.explorer.exportBadcasesCount(selected.length)}
          </button>
          <button
            type="button"
            className="compact danger"
            onClick={() => {
              setDeleteError('')
              setConfirmDeleteIds([...selected])
            }}
          >
            <Trash2 size={14} />
            {m.explorer.deleteSelectedCount(selected.length)}
          </button>
          <button type="button" className="compact quiet" onClick={() => setSelected([])}>
            {m.common.clear}
          </button>
        </div>
      )}

      {exporting && (
        <BadcaseExportModal trajectoryIds={selected} close={() => setExporting(false)} />
      )}

      {assignOpen && (
        <Modal
          title={m.explorer.moveToGroupTitle}
          onClose={() => !assignSaving && setAssignOpen(false)}
        >
          <form className="modal-form" onSubmit={handleAssignSubmit}>
            <Field label={m.explorer.moveToGroupLabel}>
              <input
                type="text"
                list="existing-group-names"
                placeholder={m.explorer.moveToGroupPlaceholder}
                value={assignTarget}
                disabled={assignSaving}
                onChange={e => {
                  setAssignTarget(e.target.value)
                  setAssignError('')
                }}
              />
            </Field>
            <datalist id="existing-group-names">
              {facets.groups.map(
                g => g.group_name && <option key={g.group_name} value={g.group_name} />,
              )}
            </datalist>
            <p className="import-field-hint">{m.explorer.moveToGroupHint}</p>
            {assignError && (
              <p className="error-text" role="alert">
                {assignError}
              </p>
            )}
            <div className="form-actions">
              <button type="submit" className="primary" disabled={assignSaving}>
                {assignSaving ? m.explorer.savingGroup : m.explorer.saveGroup}
              </button>
              <button
                type="button"
                disabled={assignSaving}
                onClick={() => void executeAssignGroup(null)}
              >
                {m.explorer.setUngroupedAction}
              </button>
              <button
                type="button"
                className="quiet"
                disabled={assignSaving}
                onClick={() => setAssignOpen(false)}
              >
                {m.common.cancel}
              </button>
            </div>
          </form>
        </Modal>
      )}

      {renamingGroup && (
        <Modal
          title={m.explorer.renameGroupTitle}
          onClose={() => !renameSaving && setRenamingGroup(null)}
        >
          <form className="modal-form" onSubmit={handleRenameSubmit}>
            <Field label={m.explorer.renameGroupLabel}>
              <input
                type="text"
                value={renameValue}
                disabled={renameSaving}
                onChange={e => {
                  setRenameValue(e.target.value)
                  setRenameError('')
                }}
              />
            </Field>
            {renameError && (
              <p className="error-text" role="alert">
                {renameError}
              </p>
            )}
            <div className="form-actions">
              <button
                type="submit"
                className="primary"
                disabled={renameSaving || !renameValue.trim() || renameValue.trim() === renamingGroup}
              >
                {renameSaving ? m.explorer.savingGroup : m.explorer.renameGroup}
              </button>
              <button
                type="button"
                className="quiet"
                disabled={renameSaving}
                onClick={() => setRenamingGroup(null)}
              >
                {m.common.cancel}
              </button>
            </div>
          </form>
        </Modal>
      )}

      {deletingGroup?.group_name && (
        <Modal
          title={m.explorer.deleteGroupTitle}
          onClose={() => !deleteGroupSaving && setDeletingGroup(null)}
        >
          <div className="modal-form">
            <p>
              {m.explorer.deleteGroupBody(
                deletingGroup.group_name,
                filters.include_subagents
                  ? deletingGroup.total - deletingGroup.subagent_count
                  : deletingGroup.total,
                deletingGroup.subagent_count,
              )}
            </p>
            {deleteGroupError && (
              <p className="error-text" role="alert">
                {deleteGroupError}
              </p>
            )}
            <div className="form-actions">
              <button
                type="button"
                className="danger"
                disabled={deleteGroupSaving}
                onClick={executeDeleteGroup}
              >
                <Trash2 size={14} />
                {deleteGroupSaving ? m.explorer.deleting : m.explorer.deleteGroup}
              </button>
              <button
                type="button"
                className="quiet"
                disabled={deleteGroupSaving}
                onClick={() => setDeletingGroup(null)}
              >
                {m.common.cancel}
              </button>
            </div>
          </div>
        </Modal>
      )}

      {confirmDeleteIds && (
        <Modal
          title={m.explorer.confirmDeleteTitle}
          onClose={() => !deleting && setConfirmDeleteIds(null)}
        >
          <div className="modal-form">
            <p>{m.explorer.confirmDeleteBody(confirmDeleteIds.length)}</p>
            <div className="delete-id-list mono">
              {confirmDeleteIds.slice(0, 8).map(id => (
                <div key={id}>{id}</div>
              ))}
              {confirmDeleteIds.length > 8 && (
                <div className="muted">+{confirmDeleteIds.length - 8}</div>
              )}
            </div>
            {deleteError && (
              <p className="error-text" role="alert">
                {deleteError}
              </p>
            )}
            <div className="form-actions">
              <button
                type="button"
                className="danger"
                disabled={deleting}
                onClick={executeDelete}
              >
                <Trash2 size={14} />
                {deleting ? m.explorer.deleting : m.common.delete}
              </button>
              <button
                type="button"
                className="quiet"
                disabled={deleting}
                onClick={() => setConfirmDeleteIds(null)}
              >
                {m.common.cancel}
              </button>
            </div>
          </div>
        </Modal>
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
  filters: TrajectoryFilters
  change: (values: Partial<TrajectoryFilters>) => void
}) {
  const { m } = useI18n()
  return (
    <div className="filter-band">
      {(['partial', 'annotated'] as const).map(key => (
        <Field
          key={key}
          label={key === 'partial' ? m.explorer.advCompletion : m.explorer.advAnnotations}
        >
          <select
            value={String(f[key] ?? '')}
            onChange={e =>
              change({ [key]: e.target.value === '' ? undefined : e.target.value === 'true' })
            }
          >
            <option value="">{m.common.all}</option>
            <option value="false">
              {key === 'partial' ? m.explorer.advComplete : m.explorer.advUnannotated}
            </option>
            <option value="true">
              {key === 'partial' ? m.explorer.advPartial : m.explorer.advAnnotated}
            </option>
          </select>
        </Field>
      ))}
      {(
        [
          ['model', m.explorer.advModel, facets.models],
          ['rubric_dim', m.explorer.advRubricDim, facets.rubric_dimensions],
          ['tool_error_sig', m.explorer.advErrorSig, facets.error_signatures],
          ['tag', m.explorer.advTag, facets.annotation_tags],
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
          ['min_score', m.explorer.advMinScore],
          ['max_score', m.explorer.advMaxScore],
          ['min_duration_ms', m.explorer.advMinDuration],
          ['min_cache_hit_rate', m.explorer.advMinCacheHit],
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
