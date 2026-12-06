import type { Annotation, Json, Span, Turn, Waterfall } from '../api/types'
import { singleLine } from './shared'

export const hasError = (s: Span) =>
  s.is_error === true ||
  s.error_signature !== null ||
  s.status === 'error' ||
  s.status === 'timeout'

export interface Jump {
  uris: string[]
  sequence: number
}

export type Swimlane = 'input' | 'model' | 'tool'
export type FilterGroup = 'system' | 'turn' | 'call' | 'subcall'
export type TrajectoryItemKind = 'system_prompt' | 'user_message' | 'span'
export type BadgeTone =
  | 'system'
  | 'user'
  | 'assistant_think'
  | 'assistant_reply'
  | 'tool'
  | 'subtool'
  | 'retrieval'
  | 'subagent'
  | 'guardrail'
  | 'error'

export interface TrajectoryItem {
  id: string
  kind: TrajectoryItemKind
  spanUri: string | null
  span: Span | null
  isSyntheticUser: boolean
  userMessageIndex: number | null
  fullUserText: string | null
  hasSystemPrompt: boolean
  systemPromptRef: string | null
  stepIndex: number
  userTurnNumber: number
  startsUserTurn: boolean
  lane: Swimlane
  group: FilterGroup
  badgeTone: BadgeTone
  depth: number
  isSubcall: boolean
  isError: boolean
  relStartMs: number
  durationMs: number | null
  ttftMs: number | null
  title: string | null
  primaryText: string | null
  secondaryText: string | null
  hasReasoningWithReply: boolean
  toolCallNames: string[]
  searchHaystack: string
}

export interface TrajectoryModel {
  items: TrajectoryItem[]
  userTurnCount: number
  stepCount: number
  callCount: number
  subcallCount: number
  errorCount: number
  hasTiming: boolean
  hasSystemPrompt: boolean
  spanMetaByUri: Map<string, { userTurnNumber: number; stepIndex: number }>
}

function analyzeHierarchy(turns: Turn[]) {
  const depths = new Map<string, number>()
  const subcalls = new Set<string>()
  const prior = new Map<string, Span>()

  for (const turn of turns) {
    const local = new Map(turn.spans.map(s => [s.span_id, s]))
    for (const s of turn.spans) {
      let parent = s.parent_span_id
      let depth = 0
      let nestedUnderToolOrSubagent = s.span_type === 'subagent'
      const seen = new Set([s.uri])
      while (parent && depth < 6) {
        const ancestor = local.get(parent) ?? prior.get(parent)
        if (!ancestor || seen.has(ancestor.uri)) break
        seen.add(ancestor.uri)
        if (ancestor.span_type === 'tool_call' || ancestor.span_type === 'subagent') {
          nestedUnderToolOrSubagent = true
        }
        depth++
        parent = ancestor.parent_span_id
      }
      depths.set(s.uri, depth)
      if (nestedUnderToolOrSubagent) subcalls.add(s.uri)
      prior.set(s.span_id, s)
    }
  }
  return { depths, subcalls }
}

function extractRawFallbackInput(payload: Json): string | null {
  if (payload === null || payload === undefined) return null
  if (typeof payload === 'string') return payload.trim() || null
  if (typeof payload === 'object' && !Array.isArray(payload)) {
    for (const key of ['prompt', 'task', 'input', 'query', 'question', 'message']) {
      const value = payload[key]
      if (typeof value === 'string' && value.trim()) return value.trim()
    }
    const um = payload['user_messages']
    if (Array.isArray(um) && typeof um[0] === 'string' && um[0].trim()) {
      return um[0].trim()
    }
  }
  try {
    return JSON.stringify(payload) || null
  } catch {
    return null
  }
}

function extractPayloadUserMessages(payload: Json): string[] {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return []
  const list = payload['user_messages']
  if (Array.isArray(list)) {
    return list.filter((x): x is string => typeof x === 'string' && Boolean(x.trim()))
  }
  const prompt = payload['prompt']
  if (typeof prompt === 'string' && prompt.trim()) return [prompt]
  return []
}

function matchFullUserText(previewText: string, candidates: string[], index: number): string {
  const direct = candidates[index]
  if (direct && singleLine(direct).startsWith(singleLine(previewText).slice(0, 40))) {
    return direct
  }
  const previewPrefix = singleLine(previewText).slice(0, 40)
  const found = candidates.find(c => singleLine(c).startsWith(previewPrefix))
  return found ?? previewText
}

function laneForSpan(s: Span): Swimlane {
  if (s.span_type === 'user_sim') return 'input'
  if (s.span_type === 'llm_call') return 'model'
  return 'tool'
}

function summarizeSpan(s: Span, isSubcall: boolean) {
  const p = s.preview
  const err = hasError(s)
  const toolCalls = p?.tool_calls ?? []

  if (s.span_type === 'llm_call') {
    if (err) {
      const errText = singleLine(p?.error) || s.error_signature || s.status
      return {
        badgeTone: 'error' as BadgeTone,
        title: s.model,
        primaryText: errText,
        secondaryText: null,
        hasReasoningWithReply: false,
        toolCallNames: toolCalls,
      }
    }
    const text = singleLine(p?.text)
    const reasoning = singleLine(p?.reasoning)
    const toolCallsPreview = singleLine(p?.tool_calls_preview)
    const isFinalReply = Boolean(text) && toolCalls.length === 0
    return {
      badgeTone: (isFinalReply ? 'assistant_reply' : 'assistant_think') as BadgeTone,
      title: s.model,
      primaryText: text || reasoning || toolCallsPreview || null,
      secondaryText: null,
      hasReasoningWithReply: isFinalReply && Boolean(reasoning),
      toolCallNames: toolCalls,
    }
  }

  if (s.span_type === 'tool_call') {
    const inp = singleLine(p?.input) || null
    const outRaw = singleLine(p?.output)
    const errRaw = singleLine(p?.error)
    let secondary: string | null = outRaw || null
    if (err) {
      if (errRaw && outRaw && !outRaw.includes(errRaw)) {
        secondary = `${errRaw} · ${outRaw}`
      } else {
        secondary = errRaw || outRaw || s.error_signature || s.status
      }
    }
    return {
      badgeTone: (err ? 'error' : isSubcall ? 'subtool' : 'tool') as BadgeTone,
      title: s.tool_name,
      primaryText: inp,
      secondaryText: secondary,
      hasReasoningWithReply: false,
      toolCallNames: [],
    }
  }

  if (s.span_type === 'user_sim') {
    return {
      badgeTone: 'user' as BadgeTone,
      title: null,
      primaryText: singleLine(p?.text) || null,
      secondaryText: singleLine(p?.output) || null,
      hasReasoningWithReply: false,
      toolCallNames: [],
    }
  }

  if (s.span_type === 'retrieval') {
    return {
      badgeTone: (err ? 'error' : 'retrieval') as BadgeTone,
      title: null,
      primaryText: singleLine(p?.input) || null,
      secondaryText: singleLine(err ? p?.error || p?.output : p?.output) || null,
      hasReasoningWithReply: false,
      toolCallNames: [],
    }
  }

  if (s.span_type === 'subagent') {
    return {
      badgeTone: (err ? 'error' : 'subagent') as BadgeTone,
      title: null,
      primaryText: singleLine(p?.input) || null,
      secondaryText: singleLine(err ? p?.error || p?.output : p?.output) || null,
      hasReasoningWithReply: false,
      toolCallNames: [],
    }
  }

  return {
    badgeTone: (err ? 'error' : 'guardrail') as BadgeTone,
    title: null,
    primaryText: singleLine(p?.input) || null,
    secondaryText: singleLine(p?.output) || null,
    hasReasoningWithReply: false,
    toolCallNames: [],
  }
}

export function buildTrajectoryModel(data: Waterfall, notes: Annotation[]): TrajectoryModel {
  const { depths, subcalls } = analyzeHierarchy(data.turns)
  const spans = data.turns.flatMap(t => t.spans)
  const payloadUsers = extractPayloadUserMessages(data.trajectory.input_payload)

  const noteTextByUri = new Map<string, string>()
  for (const n of notes) {
    if (!n.span_uri) continue
    const extra = [n.note, ...n.tags, n.snippet].filter(Boolean).join(' ')
    if (extra) {
      noteTextByUri.set(n.span_uri, `${noteTextByUri.get(n.span_uri) ?? ''} ${extra}`)
    }
  }

  const hasExtractedUsers = spans.some(
    s => (s.preview?.input_messages?.length ?? 0) > 0 || s.span_type === 'user_sim',
  )

  const items: TrajectoryItem[] = []
  const spanMetaByUri = new Map<string, { userTurnNumber: number; stepIndex: number }>()
  let userTurnNumber = 0
  let spanStepIndex = 0
  let syntheticUserCounter = 0
  let callCount = 0
  let subcallCount = 0
  let errorCount = 0
  let hasTiming = false

  // Always include an initial system prompt entry before Turn 1.
  const firstLlmWithPrompt = spans.find(s => s.span_type === 'llm_call' && s.system_prompt_ref)
  const firstLlm = spans.find(s => s.span_type === 'llm_call')
  const sysInfo = data.initial_system_prompt
  const sysRef = sysInfo?.ref ?? firstLlmWithPrompt?.system_prompt_ref ?? null
  const sysUri = sysInfo?.span_uri ?? firstLlmWithPrompt?.uri ?? firstLlm?.uri ?? null
  const sysPreview = singleLine(sysInfo?.preview) || null
  const hasSystemPrompt = Boolean(sysRef)

  if (spans.length > 0 || sysRef) {
    items.push({
      id: 'system:initial',
      kind: 'system_prompt',
      spanUri: sysUri,
      span: null,
      isSyntheticUser: false,
      userMessageIndex: null,
      fullUserText: null,
      hasSystemPrompt,
      systemPromptRef: sysRef,
      stepIndex: 0,
      userTurnNumber: 0,
      startsUserTurn: false,
      lane: 'input',
      group: 'system',
      badgeTone: 'system',
      depth: 0,
      isSubcall: false,
      isError: false,
      relStartMs: 0,
      durationMs: null,
      ttftMs: null,
      title: null,
      primaryText: sysPreview,
      secondaryText: null,
      hasReasoningWithReply: false,
      toolCallNames: [],
      searchHaystack: ['system prompt', '系统提示词', sysPreview].filter(Boolean).join(' ').toLowerCase(),
    })
  }

  if (!hasExtractedUsers) {
    const rawFallback = extractRawFallbackInput(data.trajectory.input_payload)
    const fallback = singleLine(rawFallback)
    if (fallback) {
      userTurnNumber = 1
      const userIdx = syntheticUserCounter++
      items.push({
        id: 'user:initial',
        kind: 'user_message',
        spanUri: spans[0]?.uri ?? null,
        span: null,
        isSyntheticUser: true,
        userMessageIndex: userIdx,
        fullUserText: rawFallback,
        hasSystemPrompt: false,
        systemPromptRef: null,
        stepIndex: 0,
        userTurnNumber,
        startsUserTurn: true,
        lane: 'input',
        group: 'turn',
        badgeTone: 'user',
        depth: 0,
        isSubcall: false,
        isError: false,
        relStartMs: 0,
        durationMs: null,
        ttftMs: null,
        title: null,
        primaryText: fallback,
        secondaryText: null,
        hasReasoningWithReply: false,
        toolCallNames: [],
        searchHaystack: (rawFallback ?? fallback).toLowerCase(),
      })
    }
  }

  for (const s of spans) {
    const incomingUsers = s.preview?.input_messages ?? []
    for (let i = 0; i < incomingUsers.length; i++) {
      const rawIncoming = incomingUsers[i]
      const msg = singleLine(rawIncoming)
      if (!msg) continue
      userTurnNumber += 1
      const userIdx = syntheticUserCounter++
      const fullText = matchFullUserText(rawIncoming, payloadUsers, userIdx)
      items.push({
        id: `user:${s.uri}:${i}`,
        kind: 'user_message',
        spanUri: s.uri,
        span: null,
        isSyntheticUser: true,
        userMessageIndex: userIdx,
        fullUserText: fullText,
        hasSystemPrompt: false,
        systemPromptRef: null,
        stepIndex: 0,
        userTurnNumber,
        startsUserTurn: true,
        lane: 'input',
        group: 'turn',
        badgeTone: 'user',
        depth: 0,
        isSubcall: false,
        isError: false,
        relStartMs: s.rel_start_ms,
        durationMs: null,
        ttftMs: null,
        title: null,
        primaryText: msg,
        secondaryText: null,
        hasReasoningWithReply: false,
        toolCallNames: [],
        searchHaystack: fullText.toLowerCase(),
      })
    }

    const isUserSim = s.span_type === 'user_sim'
    let startsUserTurn = false
    if (isUserSim) {
      userTurnNumber += 1
      startsUserTurn = true
    } else if (userTurnNumber === 0) {
      userTurnNumber = 1
      startsUserTurn = true
    }

    const isSubcall = !isUserSim && subcalls.has(s.uri)
    const depth = depths.get(s.uri) ?? 0
    const err = hasError(s)
    const group: FilterGroup = isUserSim ? 'turn' : isSubcall ? 'subcall' : 'call'
    const summary = summarizeSpan(s, isSubcall)

    if (group === 'call') callCount += 1
    else if (group === 'subcall') subcallCount += 1
    if (err) errorCount += 1
    if (s.duration_ms !== null && s.duration_ms > 0) hasTiming = true

    spanStepIndex += 1
    spanMetaByUri.set(s.uri, { userTurnNumber, stepIndex: spanStepIndex })

    const haystack = [
      s.span_type,
      s.tool_name,
      s.model,
      s.span_id,
      s.error_signature,
      summary.title,
      summary.primaryText,
      summary.secondaryText,
      s.preview?.reasoning,
      s.preview?.text,
      s.preview?.tool_calls_preview,
      s.preview?.error,
      ...summary.toolCallNames,
      noteTextByUri.get(s.uri),
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()

    items.push({
      id: s.uri,
      kind: 'span',
      spanUri: s.uri,
      span: s,
      isSyntheticUser: false,
      userMessageIndex: null,
      fullUserText: null,
      hasSystemPrompt: Boolean(s.system_prompt_ref),
      systemPromptRef: s.system_prompt_ref,
      stepIndex: spanStepIndex,
      userTurnNumber,
      startsUserTurn,
      lane: laneForSpan(s),
      group,
      badgeTone: summary.badgeTone,
      depth,
      isSubcall,
      isError: err,
      relStartMs: s.rel_start_ms,
      durationMs: s.duration_ms,
      ttftMs: s.ttft_ms,
      title: summary.title,
      primaryText: summary.primaryText,
      secondaryText: summary.secondaryText,
      hasReasoningWithReply: summary.hasReasoningWithReply,
      toolCallNames: summary.toolCallNames,
      searchHaystack: haystack,
    })
  }

  return {
    items,
    userTurnCount: userTurnNumber,
    stepCount: spans.length,
    callCount,
    subcallCount,
    errorCount,
    hasTiming: hasTiming && data.timeline.total_duration_ms > 0,
    hasSystemPrompt,
    spanMetaByUri,
  }
}
