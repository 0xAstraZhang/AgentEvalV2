import { useEffect, useRef, useState } from 'react'
import { Crosshair, FileText, Pencil, Plus, Trash2 } from 'lucide-react'
import { api } from '../api/client'
import type { Annotation, PackQuery } from '../api/types'
import { CopyButton, errorText, Field, Modal, Notice, num, useLoad } from './shared'
import { useI18n } from '../i18n'

export interface NoteDraft {
  uri: string | null
  field?: string
  snippet?: string
  existing?: Annotation
}

const presets = [
  'prompt_conflict',
  'tool_schema_ambiguous',
  'hallucination',
  'retrieval_miss',
  'infra_error',
]

const shellArg = (s: string) =>
  /^[a-zA-Z0-9_@%+=:,./-]+$/.test(s) ? s : "'" + s.replaceAll("'", "'\"'\"'") + "'"

export default function AnnotationPanel({
  trajectoryId,
  active,
  notes,
  edit,
  removed,
  jump,
}: {
  trajectoryId: string
  active: string | null
  notes: Annotation[]
  edit: (draft: NoteDraft | null) => void
  removed: (id: string) => void
  jump: (uris: string[]) => void
}) {
  const { m } = useI18n()
  const [scope, setScope] = useState<'trial' | 'span'>('trial')
  const [pack, setPack] = useState<PackQuery | null>(null)
  const [deleting, setDeleting] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const shown = scope === 'trial' ? notes : notes.filter(n => n.span_uri === active)
  const preview = useLoad(pack ? JSON.stringify([pack, trajectoryId]) : null, signal =>
    api.pack({ ...pack!, trajectory_id: trajectoryId }, signal),
  )

  return (
    <section className="sheet" id="annotations" style={{ scrollMarginTop: 72 }}>
      <div className="sheet-header">
        <h2>
          {m.annotations.title}
          <span className="count-text">{notes.length}</span>
        </h2>
        <button type="button" className="compact" onClick={() => edit({ uri: null })}>
          <Plus size={14} />
          {m.annotations.addTrialNote}
        </button>
      </div>

      <div className="sheet-body" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <div>
          <div className="segmented" role="group" aria-label={m.annotations.scopeAria}>
            {(
              [
                ['trial', m.annotations.wholeTrial],
                ['span', m.annotations.selectedSpan],
              ] as const
            ).map(([s, label]) => (
              <button
                key={s}
                type="button"
                aria-pressed={s === scope}
                onClick={() => setScope(s)}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        {!shown.length && (
          <p className="muted">
            {scope === 'trial' ? m.annotations.emptyTrial : m.annotations.emptySpan}
          </p>
        )}

        <div>
          {shown.map(n => (
            <article className="note-entry" key={n.annotation_id}>
              <div className="note-top">
                <div className="note-meta">
                  <span className="note-status">{m.annotations.statusLabel(n.status)}</span>
                  {n.author && <span>{n.author}</span>}
                  {n.updated_at && <span>{n.updated_at}</span>}
                </div>
                <div className="form-actions">
                  <button
                    type="button"
                    className="compact quiet"
                    aria-label={m.annotations.editAria(n.annotation_id)}
                    onClick={() =>
                      edit({
                        existing: n,
                        uri: n.span_uri,
                        field: n.field_path ?? '',
                        snippet: n.snippet ?? '',
                      })
                    }
                  >
                    <Pencil size={13} />
                    {m.common.edit}
                  </button>
                  <button
                    type="button"
                    className="compact quiet"
                    aria-label={m.annotations.deleteAria(n.annotation_id)}
                    onClick={() => {
                      setDeleting(n.annotation_id)
                      setError('')
                    }}
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
              </div>

              {n.span_uri && (
                <button
                  type="button"
                  className="quiet note-anchor"
                  onClick={() => jump([n.span_uri!])}
                >
                  <Crosshair size={13} />
                  {n.span_uri}
                </button>
              )}

              {n.field_path && <code className="muted">{n.field_path}</code>}

              {n.snippet && <blockquote className="note-snippet">{n.snippet}</blockquote>}

              {n.note && <p className="prose">{n.note}</p>}

              {n.tags.length > 0 && (
                <div className="tag-list">
                  {n.tags.map(t => (
                    <span key={t}>#{t}</span>
                  ))}
                </div>
              )}

              <div className="note-actions">
                <CopyButton value={n.cli_command} label={m.annotations.copyAttributionCmd} />
                <button
                  type="button"
                  className="compact"
                  onClick={() => setPack({ annotation_id: n.annotation_id })}
                >
                  <FileText size={13} />
                  {m.annotations.previewPack}
                </button>
              </div>

              {n.tags.length > 0 && (
                <details className="message-details">
                  <summary>{m.annotations.tagLevelAttribution}</summary>
                  {n.tags.map(t => (
                    <div key={t} className="tag-cmd-row">
                      <code className="mono">#{t}</code>
                      <CopyButton
                        value={
                          'agenteval attribution-pack --tag ' +
                          shellArg(t) +
                          ' --trajectory ' +
                          shellArg(trajectoryId)
                        }
                        label={m.annotations.copyTagCmd}
                      />
                      <button
                        type="button"
                        className="compact"
                        onClick={() => setPack({ tag: t })}
                      >
                        {m.annotations.previewTagPack}
                      </button>
                    </div>
                  ))}
                </details>
              )}

              {deleting === n.annotation_id && (
                <div className="callout" role="alert">
                  <span>{m.annotations.confirmDelete}</span>
                  <div className="form-actions">
                    <button
                      type="button"
                      className="compact danger"
                      disabled={busy}
                      onClick={async () => {
                        setBusy(true)
                        setError('')
                        try {
                          await api.deleteNote(n.annotation_id)
                          removed(n.annotation_id)
                          setDeleting('')
                        } catch (e) {
                          setError(errorText(e))
                        } finally {
                          setBusy(false)
                        }
                      }}
                    >
                      {m.common.delete}
                    </button>
                    <button
                      type="button"
                      className="compact"
                      disabled={busy}
                      onClick={() => setDeleting('')}
                    >
                      {m.annotations.keep}
                    </button>
                  </div>
                  {error && <span className="error-text">{error}</span>}
                </div>
              )}
            </article>
          ))}
        </div>
      </div>

      {pack && (
        <Modal title={m.annotations.packTitle} onClose={() => setPack(null)}>
          {preview.data ? (
            <>
              <div className="command-box" style={{ justifyContent: 'space-between' }}>
                <code>{preview.data.cli_command}</code>
                <CopyButton value={preview.data.cli_command} label={m.annotations.copyCommand} />
              </div>
              <div className="field-section-head">
                <span className="count-text">
                  {m.annotations.packBudget(preview.data.items.length, num(preview.data.max_chars))}
                </span>
                <CopyButton value={preview.data.text} label={m.annotations.copyPack} />
              </div>
              <pre className="code-block">{preview.data.text}</pre>
            </>
          ) : (
            <Notice {...preview} loading={m.annotations.buildingPack} />
          )}
        </Modal>
      )}
    </section>
  )
}

export function NoteEditorModal({
  trajectoryId,
  draft,
  close,
  save,
}: {
  trajectoryId: string
  draft: NoteDraft
  close: () => void
  save: (n: Annotation) => void
}) {
  const { m } = useI18n()
  const source = draft.existing
  const [tags, setTags] = useState(source?.tags ?? [])
  const [custom, setCustom] = useState('')
  const [note, setNote] = useState(source?.note ?? '')
  const [field, setField] = useState(draft.field ?? '')
  const [snippet, setSnippet] = useState(draft.snippet ?? '')
  const [status, setStatus] = useState(source?.status ?? 'open')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  useEffect(() => {
    textareaRef.current?.focus()
  }, [])

  const inputTags = custom
    .split(/[,，、]/)
    .map(t => t.trim())
    .filter(Boolean)

  return (
    <Modal title={source ? m.annotations.editModalTitle : m.annotations.newModalTitle} onClose={close}>
      <form
        className="modal-form"
        onSubmit={async e => {
          e.preventDefault()
          if (busy) return
          setBusy(true)
          setError('')
          const body = {
            tags: [...new Set([...tags, ...inputTags])],
            note: note || null,
            field_path: field || null,
            snippet: snippet || null,
            status,
          }
          try {
            save(
              source
                ? await api.editNote(source.annotation_id, body)
                : await api.addNote({
                    ...body,
                    trajectory_id: trajectoryId,
                    span_uri: draft.uri,
                  }),
            )
          } catch (e) {
            setError(errorText(e))
          } finally {
            setBusy(false)
          }
        }}
      >
        <div className="muted">
          {m.annotations.target} <code className="mono">{draft.uri ?? `eval://${trajectoryId}`}</code>
        </div>

        <div className="field">
          <span>{m.annotations.presetTags}</span>
          <div className="preset-tags">
            {[...new Set([...presets, ...tags])].map(t => (
              <button
                type="button"
                className="compact toggle-btn"
                key={t}
                aria-pressed={tags.includes(t)}
                onClick={() =>
                  setTags(old => (old.includes(t) ? old.filter(x => x !== t) : [...old, t]))
                }
              >
                {m.annotations.presetTagLabel(t)}
              </button>
            ))}
          </div>
        </div>

        <Field label={m.annotations.customTags}>
          <input
            value={custom}
            onChange={e => setCustom(e.target.value)}
            placeholder={m.annotations.customTagsPlaceholder}
          />
        </Field>

        <Field label={m.annotations.note}>
          <textarea
            ref={textareaRef}
            rows={3}
            value={note}
            onChange={e => setNote(e.target.value)}
            placeholder={m.annotations.notePlaceholder}
          />
        </Field>

        <Field label={m.annotations.fieldPath}>
          <input value={field} onChange={e => setField(e.target.value)} />
        </Field>

        <Field label={m.annotations.snippet}>
          <textarea rows={2} value={snippet} onChange={e => setSnippet(e.target.value)} />
        </Field>

        {source && (
          <Field label={m.annotations.status}>
            <input required value={status} onChange={e => setStatus(e.target.value)} />
          </Field>
        )}

        {error && (
          <p role="alert" className="error-text">
            {error}
          </p>
        )}

        <div className="form-actions">
          <button
            type="submit"
            className="primary"
            disabled={busy || (!tags.length && !inputTags.length && !note.trim() && !snippet.trim())}
          >
            {m.annotations.saveAnnotation}
          </button>
          <button type="button" className="quiet" onClick={close} disabled={busy}>
            {m.common.cancel}
          </button>
        </div>
      </form>
    </Modal>
  )
}
