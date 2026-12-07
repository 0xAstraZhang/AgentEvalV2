import type {
  Annotation,
  AttributionPack,
  BadcaseExport,
  BadcaseInput,
  BlobPage,
  Calibration,
  CalibrationInput,
  EditAnnotation,
  Grade,
  GroupsResponse,
  IngestPathInput,
  IngestResponse,
  IngestUploadInput,
  NewAnnotation,
  PackQuery,
  SpanDetail,
  TrajectoriesResponse,
  TrajectoryFilters,
  Waterfall,
} from './types'

const id = encodeURIComponent
const trajPath = (trajectoryId: string) => '/api/trajectories/' + id(trajectoryId)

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
      ? detail
          .map(issue => [issue.loc?.join('.'), issue.msg].filter(Boolean).join(': '))
          .join('; ')
      : detail
    throw new Error(
      typeof message === 'string' ? message : 'HTTP ' + response.status + ' ' + response.statusText,
    )
  }
  return response.json() as Promise<T>
}

const write = <T,>(method: string, path: string, body?: object) =>
  request<T>(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })

export const api = {
  health: (signal?: AbortSignal) =>
    request<{ status: 'ok'; store_dir: string }>('/api/health', { signal }),
  trajectories: (filters: TrajectoryFilters = {}, signal?: AbortSignal) =>
    request<TrajectoriesResponse>(url('/api/trajectories', filters), { signal }),
  groups: (include_subagents = false, signal?: AbortSignal) =>
    request<GroupsResponse>(url('/api/groups', { include_subagents }), { signal }),
  assignGroup: (trajectoryIds: string[], groupName: string | null, includeChildren = true) =>
    write<{ updated: string[]; count: number; group_name: string | null }>(
      'POST',
      '/api/trajectories/group',
      {
        trajectory_ids: trajectoryIds,
        group_name: groupName,
        include_children: includeChildren,
      },
    ),
  renameGroup: (oldName: string, newName: string) =>
    write<{ old_name: string; new_name: string; updated: number }>('POST', '/api/groups/rename', {
      old_name: oldName,
      new_name: newName,
    }),
  deleteGroup: (groupName: string) =>
    write<{ group_name: string; deleted: string[]; count: number }>('POST', '/api/groups/delete', {
      group_name: groupName,
    }),
  deleteTrajectory: (trajectoryId: string) =>
    write<{ deleted: string }>('DELETE', trajPath(trajectoryId)),
  batchDeleteTrajectories: (trajectoryIds: string[]) =>
    write<{ deleted: string[]; count: number }>('POST', '/api/trajectories/batch-delete', {
      trajectory_ids: trajectoryIds,
    }),
  waterfall: (trajectoryId: string, signal?: AbortSignal) =>
    request<Waterfall>(trajPath(trajectoryId) + '/waterfall', { signal }),
  detail: (uri: string, offset = 0, limit = 16000, signal?: AbortSignal) =>
    request<SpanDetail>(url('/api/spans/detail', { uri, offset, limit }), { signal }),
  blob: (ref: string, offset = 0, limit = 16000, signal?: AbortSignal) =>
    request<BlobPage>(url('/api/spans/blob', { ref, offset, limit }), { signal }),
  grades: (trajectoryId: string, signal?: AbortSignal) =>
    request<{ grades: Grade[] }>(trajPath(trajectoryId) + '/grades', { signal }),
  calibrate: (grade: string, body: CalibrationInput) =>
    write<Calibration>('POST', '/api/grades/' + id(grade) + '/calibrate', body),
  calibrations: (trajectory_id?: string, signal?: AbortSignal) =>
    request<{ calibrations: Calibration[] }>(url('/api/calibrations', { trajectory_id }), {
      signal,
    }),
  calibrationDownload: (trajectory_id?: string) =>
    url('/api/calibrations', { trajectory_id, format: 'jsonl' }),
  annotations: (
    filters: { trajectory_id?: string; span_uri?: string; tag?: string },
    signal?: AbortSignal,
  ) => request<{ annotations: Annotation[] }>(url('/api/annotations', filters), { signal }),
  addNote: (body: NewAnnotation) => write<Annotation>('POST', '/api/annotations', body),
  editNote: (note: string, body: EditAnnotation) =>
    write<Annotation>('PATCH', '/api/annotations/' + id(note), body),
  deleteNote: (note: string) => write<{ deleted: string }>('DELETE', '/api/annotations/' + id(note)),
  pack: (params: PackQuery & { trajectory_id?: string; max_chars?: number }, signal?: AbortSignal) =>
    request<AttributionPack>(url('/api/attribution-pack', params), { signal }),
  exportBadcases: (body: BadcaseInput, signal?: AbortSignal) =>
    request<BadcaseExport>('/api/badcases/export', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    }),
  ingestPath: (body: IngestPathInput) => write<IngestResponse>('POST', '/api/ingest/path', body),
  ingestUpload: (input: IngestUploadInput) => {
    const form = new FormData()
    for (const item of input.files) {
      form.append('files', item.file, item.file.name)
      form.append('relative_paths', item.relativePath)
    }
    if (input.format) form.append('format', input.format)
    if (input.group_name) form.append('group_name', input.group_name)
    if (input.use_default_redaction !== undefined) {
      form.append('use_default_redaction', String(input.use_default_redaction))
    }
    for (const pattern of input.redact_patterns ?? []) {
      if (pattern) form.append('redact_patterns', pattern)
    }
    return request<IngestResponse>('/api/ingest/upload', { method: 'POST', body: form })
  },
}
