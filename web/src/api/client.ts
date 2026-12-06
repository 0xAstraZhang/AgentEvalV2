import type {
  Annotation, AttributionPack, BadcaseExport, BadcaseInput, BlobPage, Calibration, CalibrationInput,
  EditAnnotation, Grade, IngestPathInput, IngestResponse, IngestUploadInput, NewAnnotation, PackQuery,
  RunDiff, RunItem, SpanDetail, SummaryResponse, TaskDiff, TaskRow, TrialFilters, TrialsResponse, Waterfall,
} from './types'

const id = encodeURIComponent
const runPath = (run: string) => '/api/runs/' + id(run)
const trialPath = (run: string, trial: string) => runPath(run) + '/trials/' + id(trial)

function url(path: string, params: object = {}) {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value != null) query.set(key, String(value))
  }
  return query.size ? path + '?' + query.toString() : path
}
async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(path, options)
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    const detail = body?.detail
    const message = Array.isArray(detail)
      ? detail.map(issue => [issue.loc?.join('.'), issue.msg].filter(Boolean).join(': ')).join('; ')
      : detail
    throw new Error(typeof message === 'string' ? message : 'HTTP ' + response.status + ' ' + response.statusText)
  }
  return response.json() as Promise<T>
}
const write = <T,>(method: string, path: string, body?: object) => request<T>(path, {
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
})
export const api = {
  health: (signal?: AbortSignal) => request<{ status: 'ok'; store_dir: string }>('/api/health', { signal }),
  runs: (signal?: AbortSignal) => request<{ runs: RunItem[] }>('/api/runs', { signal }),
  summary: (run: string, signal?: AbortSignal) => request<SummaryResponse>(runPath(run) + '/summary', { signal }),
  trials: (run: string, filters: TrialFilters, signal?: AbortSignal) =>
    request<TrialsResponse>(url(runPath(run) + '/trials', filters), { signal }),
  diff: (base: string, cand: string, signal?: AbortSignal, options?: { resamples?: number; seed?: number }) =>
    request<{ diff: RunDiff; task_rows: TaskRow[] }>(url('/api/diff', { base, cand, ...options }), { signal }),
  task: (base: string, cand: string, task: string, signal?: AbortSignal) =>
    request<TaskDiff>(`/api/diff/${id(base)}/${id(cand)}/task/${id(task)}`, { signal }),
  waterfall: (run: string, trial: string, signal?: AbortSignal) =>
    request<Waterfall>(trialPath(run, trial) + '/waterfall', { signal }),
  detail: (uri: string, offset = 0, limit = 16000, signal?: AbortSignal) =>
    request<SpanDetail>(url('/api/spans/detail', { uri, offset, limit }), { signal }),
  blob: (ref: string, offset = 0, limit = 16000, signal?: AbortSignal) =>
    request<BlobPage>(url('/api/spans/blob', { ref, offset, limit }), { signal }),
  grades: (run: string, trial: string, signal?: AbortSignal) =>
    request<{ grades: Grade[] }>(trialPath(run, trial) + '/grades', { signal }),
  calibrate: (grade: string, body: CalibrationInput) =>
    write<Calibration>('POST', '/api/grades/' + id(grade) + '/calibrate', body),
  calibrations: (run_id?: string, signal?: AbortSignal) =>
    request<{ calibrations: Calibration[] }>(url('/api/calibrations', { run_id }), { signal }),
  calibrationDownload: (run_id?: string) => url('/api/calibrations', { run_id, format: 'jsonl' }),
  annotations: (filters: { run_id?: string; trial_id?: string; span_uri?: string; tag?: string }, signal?: AbortSignal) =>
    request<{ annotations: Annotation[] }>(url('/api/annotations', filters), { signal }),
  addNote: (body: NewAnnotation) => write<Annotation>('POST', '/api/annotations', body),
  editNote: (note: string, body: EditAnnotation) => write<Annotation>('PATCH', '/api/annotations/' + id(note), body),
  deleteNote: (note: string) => write<{ deleted: string }>('DELETE', '/api/annotations/' + id(note)),
  pack: (params: PackQuery & { run_id?: string; max_chars?: number }, signal?: AbortSignal) =>
    request<AttributionPack>(url('/api/attribution-pack', params), { signal }),
  exportBadcases: (body: BadcaseInput, signal?: AbortSignal) => request<BadcaseExport>('/api/badcases/export', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
  }),
  ingestPath: (body: IngestPathInput) => write<IngestResponse>('POST', '/api/ingest/path', body),
  ingestUpload: (input: IngestUploadInput) => {
    const form = new FormData()
    for (const item of input.files) {
      form.append('files', item.file, item.file.name)
      form.append('relative_paths', item.relativePath)
    }
    if (input.format) form.append('format', input.format)
    if (input.run_id && input.run_id.trim()) form.append('run_id', input.run_id.trim())
    if (input.use_default_redaction !== undefined) {
      form.append('use_default_redaction', String(input.use_default_redaction))
    }
    for (const pattern of input.redact_patterns ?? []) {
      if (pattern) form.append('redact_patterns', pattern)
    }
    return request<IngestResponse>('/api/ingest/upload', { method: 'POST', body: form })
  },
}
