import { useEffect, useRef, useState } from 'react'
import { Crosshair, FileText, MessageSquare, Pencil, Plus, Trash2 } from 'lucide-react'
import { api } from '../api/client'
import type { Annotation, PackQuery } from '../api/types'
import { CopyButton, errorText, Field, Modal, Notice, useLoad } from './shared'

export interface NoteDraft {
  uri: string | null;
  field?: string;
  snippet?: string;
  existing?: Annotation
}
const presets = ['prompt_conflict', 'tool_schema_ambiguous', 'hallucination', 'retrieval_miss', 'infra_error']
const shellArg = (s: string) => /^[a-zA-Z0-9_@%+=:,./-]+$/.test(s) ? s : "'" + s.replaceAll("'", "'\"'\"'") + "'"

export default function AnnotationPanel({ run, trial, active, notes, draft, edit, saved, removed, jump }: {
  run: string;
  trial: string;
  active: string | null;
  notes: Annotation[];
  draft: NoteDraft | null
  edit: (draft: NoteDraft | null) => void;
  saved: (note: Annotation) => void;
  removed: (id: string) => void;
  jump: (uris: string[]) => void
}) {
  const [scope, setScope] = useState('trial')
  const [pack, setPack] = useState<PackQuery | null>(null)
  const [deleting, setDeleting] = useState(''), [busy, setBusy] = useState(false), [error, setError] = useState('')
  const shown = scope === 'trial' ? notes : notes.filter(n => n.span_uri === active)
  const preview = useLoad(pack ? JSON.stringify([pack, run]) : null, signal => api.pack({ ...pack!, run_id: run }, signal))
  function editor(d: NoteDraft) {
    return <NoteEditor
      key={JSON.stringify([d.existing?.annotation_id, d.uri, d.field, d.snippet])}
      run={run}
      trial={trial}
      draft={d}
      cancel={() => edit(null)}
      save={n => {
        saved(n);
        edit(null)
      }}
    />
  }
  return <section className="panel" id="annotations">
    <div className="section-head">
      <h2><MessageSquare />Annotations <span className="count">{notes.length}</span></h2>
      <button className="compact" onClick={() => edit({ uri: null })}><Plus size={13} />Trial note</button>
    </div>
    <div className="pad">
      <div className="segmented">
        {['trial', 'span'].map(s => <button aria-pressed={s === scope} key={s} onClick={() => setScope(s)}>
          {s === 'trial' ? 'Whole trial' : 'Selected span'}
        </button>)}
      </div>
      {draft && !draft.existing && editor(draft)}
      {!shown.length && <p className="muted">No annotations for this {scope}.</p>}
      {shown.map(n => <article className="note" key={n.annotation_id}>
        <div className="section-head">
          <span className="badge">{n.status}</span>
          <small>{n.author} {n.updated_at}</small>
          <div className="flow">
            <button
              className="compact"
              aria-label={'Edit annotation ' + n.annotation_id}
              onClick={() => edit({ existing: n, uri: n.span_uri, field: n.field_path ?? '', snippet: n.snippet ?? '' })}
            >
              <Pencil size={12} />Edit</button>
            <button
              className="compact"
              aria-label={'Delete annotation ' + n.annotation_id}
              onClick={() => {
                setDeleting(n.annotation_id);
                setError('')
              }}
            >
              <Trash2 size={12} />
            </button>
          </div>
        </div>
        {draft?.existing?.annotation_id === n.annotation_id ? editor(draft) : <>
          {n.span_uri && <button className="quiet anchor" onClick={() => jump([n.span_uri!])}>
            <Crosshair size={12} />
            {n.span_uri}
          </button>}
          {n.field_path && <code>{n.field_path}</code>}
          {n.snippet && <blockquote>{n.snippet}</blockquote>}
          {n.note && <p>{n.note}</p>}
          <div className="flow">{n.tags.map(t => <span key={t} className="badge violet">{t}</span>)}</div>
          <div className="flow note-actions">
            <CopyButton value={n.cli_command} label="Copy attribution command" />
            <button className="compact" onClick={() => setPack({ annotation_id: n.annotation_id })}>
              <FileText size={12} />Preview attribution pack</button>
          </div>
          {!!n.tags.length && <details>
            <summary>Tag-level attribution</summary>
            {n.tags.map(t => <div key={t} className="flow tag-command">
              <code>{t}</code>
              <CopyButton
                value={'agenteval attribution-pack --tag ' + shellArg(t) + ' --run ' + shellArg(run)}
                label="Copy tag command"
              />
              <button className="compact" onClick={() => setPack({ tag: t })}>Preview tag pack</button>
            </div>)}
          </details>}
        </>}
        {deleting === n.annotation_id && <div className="warning">
          <span>Delete this annotation?</span>
          <button
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setError('')
              try {
                await api.deleteNote(n.annotation_id);
                removed(n.annotation_id);
                setDeleting('');
                if (draft?.existing?.annotation_id === n.annotation_id) edit(null)
              }
              catch (e) { setError(errorText(e)) } finally { setBusy(false) }
            }}
          >Delete</button>
          <button disabled={busy} onClick={() => setDeleting('')}>Keep</button>
          {error && <span role="alert">{error}</span>}
        </div>}
      </article>)}
    </div>
    {pack && <Modal title="Attribution pack" onClose={() => setPack(null)}>
      {preview.data ? <>
        <code>{preview.data.cli_command}</code>
        <div className="section-head">
          <span>
            {preview.data.items.length} anchors · {preview.data.max_chars.toLocaleString()} character budget</span>
          <CopyButton value={preview.data.text} label="Copy pack" />
        </div>
        <pre className="code-box">{preview.data.text}</pre>
      </> : <Notice {...preview} />}
    </Modal>}
  </section>
}
function NoteEditor({ run, trial, draft, cancel, save }: {
  run: string;
  trial: string;
  draft: NoteDraft;
  cancel: () => void;
  save: (n: Annotation) => void
}) {
  const source = draft.existing
  const [tags, setTags] = useState(source?.tags ?? []), [custom, setCustom] = useState('')
  const [note, setNote] = useState(source?.note ?? ''), [field, setField] = useState(draft.field ?? ''), [snippet, setSnippet] = useState(draft.snippet ?? '')
  const [status, setStatus] = useState(source?.status ?? 'open')
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  const form = useRef<HTMLFormElement>(null)
  useEffect(() => {
    form.current?.scrollIntoView({ block: 'center' });
    form.current?.querySelector('textarea')?.focus({ preventScroll: true })
  }, [draft])
  const inputTags = custom.split(',').map(t => t.trim()).filter(Boolean)
  return <form
    ref={form}
    className="editor"
    onSubmit={async e => {
      e.preventDefault();
      if (busy) return
      setBusy(true);
      setError('')
      const body = {
        tags: [...new Set([...tags, ...inputTags])],
        note: note || null,
        field_path: field || null,
        snippet: snippet || null,
        status
      }
      try {
        save(source ? await api.editNote(source.annotation_id, body) : await api.addNote({ ...body, run_id: run, trial_id: trial, span_uri: draft.uri }))
      }
      catch (e) { setError(errorText(e)) } finally { setBusy(false) }
    }}
  >
    <h3>{source ? 'Edit annotation' : 'New annotation'}</h3>
    <code>{draft.uri ?? 'eval://' + run + '/' + trial}</code>
    <div className="flow">
      {[...new Set([...presets, ...tags])].map(t => <button
        type="button"
        className="compact"
        key={t}
        aria-pressed={tags.includes(t)}
        onClick={() => setTags(old => old.includes(t) ? old.filter(x => x !== t) : [...old, t])}
      >
        {t}
      </button>)}
    </div>
    <Field label="Custom tags">
      <input value={custom} onChange={e => setCustom(e.target.value)} placeholder="Comma-separated tags" />
    </Field>
    <Field label="Note"><textarea rows={3} value={note} onChange={e => setNote(e.target.value)} /></Field>
    <Field label="Field path (optional)">
      <input value={field} onChange={e => setField(e.target.value)} />
    </Field>
    <Field label="Snippet (optional)">
      <textarea value={snippet} onChange={e => setSnippet(e.target.value)} />
    </Field>
    {source && <Field label="Status"><input required value={status} onChange={e => setStatus(e.target.value)} /></Field>}
    {error && <p role="alert" className="error">{error}</p>}
    <div className="flow">
      <button
        className="primary"
        disabled={busy || (!tags.length && !inputTags.length && !note.trim() && !snippet.trim())}
      >Save annotation</button>
      <button type="button" onClick={cancel} disabled={busy}>Cancel</button>
    </div>
  </form>
}
