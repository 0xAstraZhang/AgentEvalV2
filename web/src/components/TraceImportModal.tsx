import { useRef, useState, type DragEvent, type FormEvent } from 'react'
import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  FileUp,
  FolderOpen,
  FolderUp,
  LoaderCircle,
  RotateCcw,
  Trash2,
  Upload,
} from 'lucide-react'
import { api } from '../api/client'
import type { IngestFormat, IngestResponse, IngestUploadFile } from '../api/types'
import { useI18n } from '../i18n'
import { errorText, Field, Modal, num } from './shared'

type ImportMode = 'upload' | 'path'

interface EntryLike {
  isFile: boolean
  isDirectory: boolean
  name: string
  file?: (success: (file: File) => void, error?: (err: unknown) => void) => void
  createReader?: () => {
    readEntries: (
      success: (entries: EntryLike[]) => void,
      error?: (err: unknown) => void,
    ) => void
  }
}

const TRACE_ID_RE = /^[A-Za-z0-9._-]+$/
const FILE_PREVIEW_LIMIT = 8

function fmtBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function normalizeRelativePath(raw: string): string {
  return raw.replace(/\\/g, '/').replace(/^\/+/, '')
}

function isSupportedTracePath(relPath: string): boolean {
  const parts = normalizeRelativePath(relPath).split('/').filter(Boolean)
  if (!parts.length) return false
  const name = parts[parts.length - 1]
  if (name.endsWith('.jsonl')) return true
  if (name === '.workspace.json') return true
  if (name.endsWith('.body') && parts.slice(0, -1).includes('responses')) return true
  return false
}

function readAllDirectoryEntries(entry: EntryLike): Promise<EntryLike[]> {
  return new Promise((resolve, reject) => {
    const reader = entry.createReader?.()
    if (!reader) {
      resolve([])
      return
    }
    const collected: EntryLike[] = []
    const nextBatch = () => {
      reader.readEntries(
        batch => {
          if (!batch.length) {
            resolve(collected)
            return
          }
          collected.push(...batch)
          nextBatch()
        },
        err => reject(err),
      )
    }
    nextBatch()
  })
}

async function collectEntryFiles(
  entry: EntryLike,
  prefix = '',
): Promise<IngestUploadFile[]> {
  if (entry.isFile && entry.file) {
    const file = await new Promise<File>((resolve, reject) => {
      entry.file!(resolve, reject)
    })
    const rel = normalizeRelativePath(prefix ? `${prefix}/${entry.name}` : entry.name)
    return [{ file, relativePath: rel }]
  }
  if (entry.isDirectory) {
    const dirPrefix = prefix ? `${prefix}/${entry.name}` : entry.name
    const children = await readAllDirectoryEntries(entry)
    const nested: IngestUploadFile[] = []
    for (const child of children) {
      nested.push(...(await collectEntryFiles(child, dirPrefix)))
    }
    return nested
  }
  return []
}

function filterTraceFiles(candidates: IngestUploadFile[]): {
  accepted: IngestUploadFile[]
  skipped: number
} {
  const seen = new Set<string>()
  const accepted: IngestUploadFile[] = []
  let skipped = 0
  for (const item of candidates) {
    const relativePath = normalizeRelativePath(item.relativePath || item.file.name)
    if (!isSupportedTracePath(relativePath)) {
      skipped += 1
      continue
    }
    if (seen.has(relativePath)) continue
    seen.add(relativePath)
    accepted.push({ file: item.file, relativePath })
  }
  accepted.sort((a, b) => a.relativePath.localeCompare(b.relativePath))
  return { accepted, skipped }
}

export default function TraceImportModal({
  onClose,
  onImported,
  onOpenRun,
  onOpenTrial,
}: {
  onClose: () => void
  onImported: (result: IngestResponse) => void
  onOpenRun: (runId: string) => void
  onOpenTrial: (runId: string, trialId: string) => void
}) {
  const { m } = useI18n()
  const [mode, setMode] = useState<ImportMode>('upload')
  const [files, setFiles] = useState<IngestUploadFile[]>([])
  const [skippedLocal, setSkippedLocal] = useState(0)
  const [dragging, setDragging] = useState(false)
  const [localPath, setLocalPath] = useState('')
  const [format, setFormat] = useState<IngestFormat>('auto')
  const [runId, setRunId] = useState('')
  const [useDefaultRedaction, setUseDefaultRedaction] = useState(true)
  const [customPatternsText, setCustomPatternsText] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<IngestResponse | null>(null)

  const fileInputRef = useRef<HTMLInputElement>(null)
  const folderInputRef = useRef<HTMLInputElement>(null)

  const trimmedRunId = runId.trim()
  const runIdInvalid = Boolean(trimmedRunId) && !TRACE_ID_RE.test(trimmedRunId)
  const totalBytes = files.reduce((sum, item) => sum + item.file.size, 0)
  const hasJsonl = files.some(item => item.relativePath.endsWith('.jsonl'))
  const canSubmit =
    !submitting &&
    !runIdInvalid &&
    (mode === 'upload' ? hasJsonl : Boolean(localPath.trim()))

  function applySelection(candidates: IngestUploadFile[]) {
    const { accepted, skipped } = filterTraceFiles(candidates)
    setResult(null)
    if (!accepted.some(item => item.relativePath.endsWith('.jsonl'))) {
      setFiles([])
      setSkippedLocal(skipped)
      setError(m.importModal.noJsonlSelected)
      return
    }
    setFiles(accepted)
    setSkippedLocal(skipped)
    setError(null)
  }

  function onFileListChange(fileList: FileList | null) {
    if (!fileList || !fileList.length) return
    const candidates: IngestUploadFile[] = Array.from(fileList).map(file => ({
      file,
      relativePath: normalizeRelativePath(file.webkitRelativePath || file.name),
    }))
    applySelection(candidates)
  }

  async function onDrop(e: DragEvent<HTMLDivElement>) {
    e.preventDefault()
    setDragging(false)
    if (submitting) return
    const items = Array.from(e.dataTransfer.items ?? [])
    const entries = items
      .map(item =>
        typeof item.webkitGetAsEntry === 'function'
          ? (item.webkitGetAsEntry() as EntryLike | null)
          : null,
      )
      .filter((entry): entry is EntryLike => entry !== null)
    try {
      if (entries.length > 0) {
        const collected: IngestUploadFile[] = []
        for (const entry of entries) {
          collected.push(...(await collectEntryFiles(entry)))
        }
        applySelection(collected)
        return
      }
      const dropped = Array.from(e.dataTransfer.files ?? []).map(file => ({
        file,
        relativePath: normalizeRelativePath(file.webkitRelativePath || file.name),
      }))
      if (dropped.length) applySelection(dropped)
    } catch (err) {
      setError(errorText(err))
    }
  }

  function resetForAnother() {
    setFiles([])
    setSkippedLocal(0)
    setLocalPath('')
    setError(null)
    setResult(null)
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault()
    if (!canSubmit) return
    const redactPatterns = customPatternsText
      .split(/\r?\n/)
      .map(line => line.trim())
      .filter(Boolean)

    setSubmitting(true)
    setError(null)
    try {
      const response =
        mode === 'upload'
          ? await api.ingestUpload({
              files,
              format,
              run_id: trimmedRunId || null,
              redact_patterns: redactPatterns,
              use_default_redaction: useDefaultRedaction,
            })
          : await api.ingestPath({
              path: localPath.trim(),
              format,
              run_id: trimmedRunId || null,
              redact_patterns: redactPatterns,
              use_default_redaction: useDefaultRedaction,
            })
      setResult(response)
      onImported(response)
    } catch (err) {
      setError(errorText(err))
    } finally {
      setSubmitting(false)
    }
  }

  const primaryRun = result?.run_ids[0] ?? null
  const singleTrial =
    result && result.imported_trials.length === 1 ? result.imported_trials[0] : null
  const resultTone = !result
    ? 'ok'
    : result.records === 0 && result.diagnostics > 0
      ? 'error'
      : result.diagnostics > 0 || result.partial_trials > 0
        ? 'warn'
        : 'ok'

  return (
    <Modal title={m.importModal.title} onClose={() => !submitting && onClose()}>
      {result ? (
        <div className="import-result-stack">
          <div className={`import-banner tone-${resultTone}`} role="status">
            <div className="import-banner-head">
              {resultTone === 'ok' ? (
                <CheckCircle2 size={18} />
              ) : resultTone === 'warn' ? (
                <AlertTriangle size={18} />
              ) : (
                <AlertCircle size={18} />
              )}
              <strong>
                {resultTone === 'ok'
                  ? m.importModal.resultTitleOk
                  : resultTone === 'warn'
                    ? m.importModal.resultTitleWarn
                    : m.importModal.resultTitleEmpty}
              </strong>
              <span className="import-format-pill">
                {m.importModal.detectedFormat(result.detected_format)}
              </span>
            </div>
            {result.skipped_files + skippedLocal > 0 && (
              <p className="import-banner-note">
                {m.importModal.skippedFilesNote(result.skipped_files || skippedLocal)}
              </p>
            )}
          </div>

          <dl className="import-stats-grid">
            <div>
              <dt>{m.importModal.statFiles}</dt>
              <dd className="tabular">{num(result.files, 0)}</dd>
            </div>
            <div>
              <dt>{m.importModal.statRecords}</dt>
              <dd className="tabular">{num(result.records, 0)}</dd>
            </div>
            <div>
              <dt>{m.importModal.statTrials}</dt>
              <dd className="tabular">{num(result.trials, 0)}</dd>
            </div>
            <div>
              <dt>{m.importModal.statSpans}</dt>
              <dd className="tabular">{num(result.spans, 0)}</dd>
            </div>
            <div>
              <dt>{m.importModal.statPartial}</dt>
              <dd className={'tabular ' + (result.partial_trials > 0 ? 'warn-text' : '')}>
                {num(result.partial_trials, 0)}
              </dd>
            </div>
            <div>
              <dt>{m.importModal.statDiagnostics}</dt>
              <dd className={'tabular ' + (result.diagnostics > 0 ? 'error-text' : '')}>
                {num(result.diagnostics, 0)}
              </dd>
            </div>
          </dl>

          {result.run_ids.length > 0 && (
            <div className="field-section">
              <h3>{m.importModal.importedRuns}</h3>
              <div className="import-run-chips">
                {result.run_ids.map(id => (
                  <button
                    key={id}
                    type="button"
                    className="compact mono"
                    onClick={() => onOpenRun(id)}
                  >
                    <span>{id}</span>
                    <ArrowRight size={13} />
                  </button>
                ))}
              </div>
            </div>
          )}

          {result.diagnostic_samples.length > 0 && (
            <div className="field-section">
              <h3>
                {m.importModal.diagnosticsTitle(
                  result.diagnostic_samples.length,
                  result.diagnostics,
                )}
              </h3>
              <ul className="import-diag-list">
                {result.diagnostic_samples.map((diag, idx) => (
                  <li key={`${diag.source_path}:${diag.line_number}:${idx}`}>
                    <div className="import-diag-meta">
                      <span className="mono">{diag.source_path}</span>
                      <span className="muted">· {m.importModal.lineLabel(diag.line_number)}</span>
                      <span className="import-diag-code">{diag.code}</span>
                    </div>
                    <p>{diag.message}</p>
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="form-actions import-result-actions">
            {primaryRun && (
              <button
                type="button"
                className="primary"
                onClick={() => onOpenRun(primaryRun)}
              >
                <span>{m.importModal.openRun(primaryRun)}</span>
                <ArrowRight size={14} />
              </button>
            )}
            {singleTrial && (
              <button
                type="button"
                onClick={() => onOpenTrial(singleTrial.run_id, singleTrial.trial_id)}
              >
                <span>{m.importModal.openTrial(singleTrial.trial_id)}</span>
              </button>
            )}
            <button type="button" onClick={resetForAnother}>
              <RotateCcw size={14} />
              {m.importModal.importMore}
            </button>
            <button type="button" className="quiet" onClick={onClose}>
              {m.importModal.done}
            </button>
          </div>
        </div>
      ) : (
        <form className="modal-form" onSubmit={handleSubmit}>
          <div className="segmented" role="group" aria-label={m.importModal.modeAria}>
            <button
              type="button"
              aria-pressed={mode === 'upload'}
              disabled={submitting}
              onClick={() => {
                setMode('upload')
                setError(null)
              }}
            >
              <Upload size={14} />
              {m.importModal.modeUpload}
            </button>
            <button
              type="button"
              aria-pressed={mode === 'path'}
              disabled={submitting}
              onClick={() => {
                setMode('path')
                setError(null)
              }}
            >
              <FolderOpen size={14} />
              {m.importModal.modePath}
            </button>
          </div>

          {mode === 'upload' ? (
            <div className="import-upload-block">
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept=".jsonl,.body,.json,application/jsonl,application/x-ndjson"
                hidden
                onChange={e => {
                  onFileListChange(e.target.files)
                  e.target.value = ''
                }}
              />
              <input
                ref={folderInputRef}
                type="file"
                multiple
                hidden
                {...({ webkitdirectory: '', directory: '' } as Record<string, string>)}
                onChange={e => {
                  onFileListChange(e.target.files)
                  e.target.value = ''
                }}
              />

              <div
                className={'import-dropzone ' + (dragging ? 'dragging' : '')}
                onDragOver={e => {
                  e.preventDefault()
                  if (!submitting) setDragging(true)
                }}
                onDragLeave={e => {
                  if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                    setDragging(false)
                  }
                }}
                onDrop={onDrop}
              >
                <Upload size={22} className="import-dropzone-icon" />
                <div className="import-dropzone-title">{m.importModal.dropTitle}</div>
                <p className="import-dropzone-hint">{m.importModal.dropHint}</p>
                <div className="form-actions">
                  <button
                    type="button"
                    className="compact"
                    disabled={submitting}
                    onClick={() => fileInputRef.current?.click()}
                  >
                    <FileUp size={14} />
                    {m.importModal.selectFiles}
                  </button>
                  <button
                    type="button"
                    className="compact"
                    disabled={submitting}
                    onClick={() => folderInputRef.current?.click()}
                  >
                    <FolderUp size={14} />
                    {m.importModal.selectFolder}
                  </button>
                </div>
              </div>

              {files.length > 0 && (
                <div className="import-file-list">
                  <div className="import-file-list-head">
                    <span className="tabular">
                      {m.importModal.selectedSummary(
                        files.length,
                        fmtBytes(totalBytes),
                        skippedLocal,
                      )}
                    </span>
                    <button
                      type="button"
                      className="quiet compact"
                      disabled={submitting}
                      onClick={() => {
                        setFiles([])
                        setSkippedLocal(0)
                      }}
                    >
                      <Trash2 size={13} />
                      {m.common.clear}
                    </button>
                  </div>
                  <ul>
                    {files.slice(0, FILE_PREVIEW_LIMIT).map(item => (
                      <li key={item.relativePath}>
                        <span className="mono">{item.relativePath}</span>
                        <span className="muted tabular">{fmtBytes(item.file.size)}</span>
                      </li>
                    ))}
                  </ul>
                  {files.length > FILE_PREVIEW_LIMIT && (
                    <div className="import-file-more muted">
                      {m.importModal.moreFiles(files.length - FILE_PREVIEW_LIMIT)}
                    </div>
                  )}
                </div>
              )}
            </div>
          ) : (
            <div className="import-path-block">
              <Field label={m.importModal.localPathLabel}>
                <input
                  type="text"
                  className="mono"
                  placeholder={m.importModal.localPathPlaceholder}
                  value={localPath}
                  disabled={submitting}
                  onChange={e => {
                    setLocalPath(e.target.value)
                    setError(null)
                  }}
                />
              </Field>
              <p className="import-field-hint">{m.importModal.localPathHint}</p>
            </div>
          )}

          <div className="form-row">
            <Field label={m.importModal.formatLabel}>
              <select
                value={format}
                disabled={submitting}
                onChange={e => setFormat(e.target.value as IngestFormat)}
              >
                <option value="auto">{m.importModal.formatAuto}</option>
                <option value="utp">{m.importModal.formatUtp}</option>
                <option value="virgo">{m.importModal.formatVirgo}</option>
              </select>
            </Field>

            <Field label={m.importModal.runIdLabel}>
              <input
                type="text"
                className="mono"
                placeholder={m.importModal.runIdPlaceholder}
                value={runId}
                disabled={submitting}
                aria-invalid={runIdInvalid}
                onChange={e => setRunId(e.target.value)}
              />
            </Field>
          </div>
          {runIdInvalid && <p className="error-text import-field-error">{m.importModal.invalidRunId}</p>}

          <details className="import-advanced">
            <summary>{m.importModal.advancedToggle}</summary>
            <div className="import-advanced-body">
              <label className="import-checkbox">
                <input
                  type="checkbox"
                  checked={useDefaultRedaction}
                  disabled={submitting}
                  onChange={e => setUseDefaultRedaction(e.target.checked)}
                />
                <span>{m.importModal.defaultRedaction}</span>
              </label>
              <Field label={m.importModal.customPatternsLabel}>
                <textarea
                  rows={2}
                  className="mono"
                  placeholder={m.importModal.customPatternsPlaceholder}
                  value={customPatternsText}
                  disabled={submitting}
                  onChange={e => setCustomPatternsText(e.target.value)}
                />
              </Field>
            </div>
          </details>

          {error && (
            <div className="notice error import-error" role="alert">
              <AlertCircle size={16} />
              <span>{error}</span>
            </div>
          )}

          <div className="form-actions">
            <button type="submit" className="primary" disabled={!canSubmit}>
              {submitting ? (
                <>
                  <LoaderCircle size={15} className="spin" />
                  {m.importModal.importing}
                </>
              ) : (
                <>
                  <Upload size={15} />
                  {m.importModal.submit}
                </>
              )}
            </button>
            <button type="button" disabled={submitting} onClick={onClose}>
              {m.common.cancel}
            </button>
          </div>
        </form>
      )}
    </Modal>
  )
}
