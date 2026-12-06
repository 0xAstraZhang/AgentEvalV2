import { useState } from 'react'
import { Download, FileCode2 } from 'lucide-react'
import { api } from '../api/client'
import type { BadcaseInput, ExportFormat } from '../api/types'
import { CopyButton, Field, Modal, Notice, useLoad } from './shared'

export default function BadcaseExportModal({
  run,
  trials,
  close,
}: {
  run: string
  trials: string[]
  close: () => void
}) {
  const [format, setFormat] = useState<ExportFormat>('yaml')
  const [cutoffs, setCutoffs] = useState(new Map<string, number>())
  const [body, setBody] = useState<BadcaseInput | null>(null)
  const preview = useLoad(body ? JSON.stringify(body) : null, signal =>
    api.exportBadcases(body!, signal),
  )
  const data = preview.data

  function download() {
    if (!data) return
    const href = URL.createObjectURL(new Blob([data.content], { type: 'text/plain;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = href
    link.download = data.filename
    link.click()
    setTimeout(() => URL.revokeObjectURL(href), 1000)
  }

  return (
    <Modal title="Export badcases" onClose={close}>
      <form
        className="modal-form"
        onSubmit={e => {
          e.preventDefault()
          setBody({
            run_id: run,
            trial_ids: trials,
            format,
            max_turn_by_trial: Object.fromEntries(cutoffs),
          })
        }}
      >
        <Field label="Export format">
          <select
            value={format}
            onChange={e => {
              setFormat(e.target.value as ExportFormat)
              setBody(null)
            }}
          >
            {(['yaml', 'json', 'jsonl'] as const).map(f => (
              <option key={f} value={f}>
                {f.toUpperCase()}
              </option>
            ))}
          </select>
        </Field>

        <div className="field-section">
          <h3>Snapshot turn cutoff</h3>
          <div className="form-row">
            {trials.map(t => (
              <Field key={t} label={t}>
                <input
                  type="number"
                  min="0"
                  step="1"
                  placeholder="Automatic"
                  value={cutoffs.get(t) ?? ''}
                  onChange={e => {
                    const next = new Map(cutoffs)
                    if (e.target.value === '') next.delete(t)
                    else next.set(t, e.target.valueAsNumber)
                    setCutoffs(next)
                    setBody(null)
                  }}
                />
              </Field>
            ))}
          </div>
        </div>

        <div className="form-actions">
          <button className="primary" type="submit">
            <FileCode2 size={15} />
            Preview export
          </button>
        </div>
      </form>

      {body &&
        (data ? (
          <div className="field-section">
            <div className="field-section-head">
              <h3>
                {data.count} {data.count === 1 ? 'case' : 'cases'} ({data.filename})
              </h3>
              <div className="form-actions">
                <CopyButton value={data.content} />
                <button type="button" className="compact primary" onClick={download}>
                  <Download size={14} />
                  Download file
                </button>
              </div>
            </div>
            <pre className="code-block">{data.content.slice(0, 16000)}</pre>
            {data.content.length > 16000 && (
              <p className="muted">
                Preview limited to 16,000 characters. Copy and download include the full export.
              </p>
            )}
          </div>
        ) : (
          <Notice {...preview} loading="Generating badcase export..." />
        ))}
    </Modal>
  )
}
