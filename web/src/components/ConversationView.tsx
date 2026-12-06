import { useEffect, useMemo, useState } from 'react'
import Markdown from 'react-markdown'
import { AlertCircle, ChevronDown, ChevronRight, ExternalLink, Wrench } from 'lucide-react'
import { api } from '../api/client'
import type { Span, Waterfall } from '../api/types'
import { fmtDuration, isVirgoSession, singleLine } from './shared'
import { badgeLabelForItem, badgeToneClass } from './SwimlaneMinimap'
import type { TrajectoryItem, TrajectoryModel } from './trajectoryModel'
import { useI18n } from '../i18n'

interface ConvTurn {
  turnNumber: number
  userText: string | null
  userItem: TrajectoryItem | null
  steps: TrajectoryItem[]
  replies: { span: Span; fallbackText: string; hasMore: boolean; isFinal: boolean }[]
  errors: TrajectoryItem[]
  totalDurationMs: number
  llmCount: number
  toolCount: number
}

function buildConversationTurns(model: TrajectoryModel, data: Waterfall): ConvTurn[] {
  const turns: ConvTurn[] = []
  let current: ConvTurn | null = null

  const ensureTurn = (num: number): ConvTurn => {
    if (!current || current.turnNumber !== num) {
      current = {
        turnNumber: num,
        userText: null,
        userItem: null,
        steps: [],
        replies: [],
        errors: [],
        totalDurationMs: 0,
        llmCount: 0,
        toolCount: 0,
      }
      turns.push(current)
    }
    return current
  }

  for (const item of model.items) {
    if (item.kind === 'system_prompt') continue
    const turn = ensureTurn(item.userTurnNumber || 1)
    if (item.kind === 'user_message' || item.span?.span_type === 'user_sim') {
      const text = item.fullUserText ?? item.span?.preview?.text ?? item.primaryText
      if (!turn.userText) {
        turn.userText = text
        turn.userItem = item
      } else if (text) {
        turn.userText += '\n\n' + text
      }
      continue
    }

    if (item.durationMs !== null) turn.totalDurationMs += item.durationMs

    const span = item.span
    if (!span) continue

    if (item.isError) {
      turn.errors.push(item)
    }

    if (span.span_type === 'llm_call') {
      turn.llmCount += 1
      const p = span.preview
      const hasVisibleText = Boolean(p?.text && p.text.trim())
      const isFinalReply = hasVisibleText && (p?.tool_calls?.length ?? 0) === 0
      if (isFinalReply && p?.text) {
        turn.replies.push({
          span,
          fallbackText: p.text,
          hasMore: p.has_more_text,
          isFinal: true,
        })
        if (p.reasoning) turn.steps.push(item)
      } else {
        turn.steps.push(item)
        if (hasVisibleText && p?.text) {
          turn.replies.push({
            span,
            fallbackText: p.text,
            hasMore: p.has_more_text,
            isFinal: false,
          })
        }
      }
    } else {
      if (span.span_type === 'tool_call') turn.toolCount += 1
      turn.steps.push(item)
    }
  }

  // If trajectory has string final_output and the last turn has a truncated final reply, use it immediately.
  if (
    typeof data.trajectory.final_output === 'string' &&
    data.trajectory.final_output.trim() &&
    turns.length
  ) {
    const lastTurn = turns[turns.length - 1]
    const lastReply = lastTurn.replies[lastTurn.replies.length - 1]
    if (lastReply && lastReply.isFinal && lastReply.hasMore) {
      const prefix = lastReply.fallbackText.slice(0, 40)
      if (data.trajectory.final_output.trim().startsWith(prefix)) {
        lastReply.fallbackText = data.trajectory.final_output.trim()
        lastReply.hasMore = false
      }
    }
  }

  return turns
}

export default function ConversationView({
  data,
  model,
  sourceFormat,
  activeItemId,
  activeSpanUri,
  onSelectItem,
  onInspectSpan,
}: {
  data: Waterfall
  model: TrajectoryModel
  sourceFormat: string | null
  activeItemId: string | null
  activeSpanUri: string | null
  onSelectItem: (item: TrajectoryItem) => void
  onInspectSpan: (uri: string) => void
}) {
  const { m } = useI18n()
  const t = m.trajectory
  const systemItem = useMemo(
    () => model.items.find(i => i.kind === 'system_prompt') ?? null,
    [model.items],
  )
  const turns = useMemo(() => buildConversationTurns(model, data), [model, data])
  const [expandedTurns, setExpandedTurns] = useState<Set<number>>(new Set())
  const [fullTexts, setFullTexts] = useState<Record<string, string>>({})

  const truncatedUris = useMemo(
    () =>
      turns
        .flatMap(turn => turn.replies)
        .filter(r => r.hasMore)
        .map(r => r.span.uri),
    [turns],
  )

  useEffect(() => {
    if (!truncatedUris.length) return
    const controller = new AbortController()
    for (const uri of truncatedUris) {
      if (fullTexts[uri] !== undefined) continue
      api
        .detail(uri, 0, 32000, controller.signal)
        .then(detail => {
          const content = detail.response_message.content
          if (typeof content === 'string' && content.trim() && !controller.signal.aborted) {
            setFullTexts(old => ({ ...old, [uri]: content }))
          }
        })
        .catch(() => {
          /* Keep preview fallback if detail fetch fails or aborts. */
        })
    }
    return () => controller.abort()
  }, [truncatedUris])

  if (!turns.length) {
    return <div className="empty-state">{m.waterfall.empty}</div>
  }

  return (
    <div className="conv-view">
      {systemItem && (
        <button
          type="button"
          className={
            'conv-system-card ' +
            (activeItemId === systemItem.id ? 'active ' : '') +
            (!systemItem.hasSystemPrompt ? 'is-unobserved' : '')
          }
          onClick={() => onSelectItem(systemItem)}
        >
          <div className="conv-msg-head">
            <span className="traj-badge tone-system">{t.badges.system}</span>
            <span className="count-text">{t.systemPromptEntry}</span>
            <span className="conv-inspect-hint">
              <ExternalLink size={12} />
              {t.inspectStep}
            </span>
          </div>
          <div className={'conv-system-preview ' + (!systemItem.hasSystemPrompt ? 'muted' : '')}>
            {systemItem.hasSystemPrompt
              ? systemItem.primaryText ?? t.systemPromptEntry
              : isVirgoSession(sourceFormat)
                ? t.systemPromptVirgoUnobserved
                : t.systemPromptUnobserved}
          </div>
        </button>
      )}

      {turns.map(turn => {
        const isOpen = expandedTurns.has(turn.turnNumber)
        return (
          <section className="conv-turn" key={turn.turnNumber}>
            {turn.userText ? (
              <div
                className={
                  'conv-msg conv-user ' +
                  (turn.userItem && activeItemId === turn.userItem.id ? 'active' : '')
                }
              >
                <div className="conv-msg-head">
                  <span className="traj-badge tone-user">{t.badges.user}</span>
                  <span className="count-text">{t.turnDivider(turn.turnNumber)}</span>
                  {turn.userItem && (
                    <button
                      type="button"
                      className="quiet compact conv-inspect-btn"
                      onClick={() => onSelectItem(turn.userItem!)}
                    >
                      <ExternalLink size={12} />
                      {t.inspectStep}
                    </button>
                  )}
                </div>
                <div className="conv-user-text">{turn.userText}</div>
              </div>
            ) : (
              <div className="conv-turn-label-only">
                <span className="count-text">{t.turnDivider(turn.turnNumber)}</span>
              </div>
            )}

            <div className="conv-msg conv-assistant">
              {turn.steps.length > 0 && (
                <div className="conv-process">
                  <button
                    type="button"
                    className="conv-process-toggle"
                    aria-expanded={isOpen}
                    onClick={() =>
                      setExpandedTurns(old => {
                        const next = new Set(old)
                        if (next.has(turn.turnNumber)) next.delete(turn.turnNumber)
                        else next.add(turn.turnNumber)
                        return next
                      })
                    }
                  >
                    {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                    <Wrench size={13} className="muted" />
                    <span>
                      {t.convProcessSummary(turn.llmCount, turn.toolCount, turn.steps.length)}
                    </span>
                    {turn.totalDurationMs > 0 && (
                      <span className="count-text tabular">
                        · {fmtDuration(turn.totalDurationMs)}
                      </span>
                    )}
                    {turn.errors.length > 0 && (
                      <span className="conv-err-pill">
                        <AlertCircle size={12} />
                        {t.errorsOnly(turn.errors.length)}
                      </span>
                    )}
                  </button>

                  {isOpen && (
                    <div className="conv-steps-list">
                      {turn.steps.map(step => (
                        <button
                          key={step.id}
                          type="button"
                          className={
                            'conv-step-row ' +
                            (step.spanUri === activeSpanUri ? 'active ' : '') +
                            (step.isError ? 'is-error' : '')
                          }
                          onClick={() => step.spanUri && onInspectSpan(step.spanUri)}
                        >
                          <span className={'traj-badge mini ' + badgeToneClass(step.badgeTone)}>
                            {badgeLabelForItem(step, t)}
                          </span>
                          <span className="conv-step-text">
                            {step.span?.span_type !== 'llm_call' && step.title && (
                              <strong className="mono">{step.title} </strong>
                            )}
                            {step.span?.span_type === 'llm_call'
                              ? singleLine(step.span.preview?.reasoning) ||
                                step.primaryText ||
                                (step.toolCallNames.length
                                  ? step.toolCallNames.map(name => `${name}()`).join('; ')
                                  : '-')
                              : [step.primaryText, step.secondaryText].filter(Boolean).join(' → ') ||
                                '-'}
                          </span>
                          {step.durationMs !== null && (
                            <span className="traj-dur tabular">
                              {fmtDuration(step.durationMs)}
                            </span>
                          )}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {turn.replies.map(reply => {
                const body = fullTexts[reply.span.uri] ?? reply.fallbackText
                return (
                  <div
                    key={reply.span.uri}
                    className={
                      'conv-reply-block ' +
                      (reply.span.uri === activeSpanUri ? 'active' : '')
                    }
                  >
                    <div className="conv-msg-head">
                      <span
                        className={
                          'traj-badge ' +
                          (reply.isFinal ? 'tone-assistant_reply' : 'tone-assistant_think')
                        }
                      >
                        {t.badges.assistant}
                      </span>
                      {reply.span.duration_ms !== null && (
                        <span className="count-text tabular">
                          {fmtDuration(reply.span.duration_ms)}
                        </span>
                      )}
                      <button
                        type="button"
                        className="quiet compact conv-inspect-btn"
                        onClick={() => onInspectSpan(reply.span.uri)}
                      >
                        <ExternalLink size={12} />
                        {t.inspectStep}
                      </button>
                    </div>
                    <div className="markdown conv-markdown">
                      <Markdown
                        skipHtml
                        components={{
                          img: ({ alt }) => (
                            <span>{alt || m.inspector.markdownImageFallback}</span>
                          ),
                          a: ({ children }) => <span className="markdown-link">{children}</span>,
                        }}
                      >
                        {body}
                      </Markdown>
                    </div>
                  </div>
                )
              })}

              {!turn.replies.length && turn.errors.length > 0 && (
                <div className="conv-error-box">
                  <div className="conv-msg-head">
                    <span className="traj-badge tone-error">{t.badges.error}</span>
                    {turn.errors[turn.errors.length - 1].spanUri && (
                      <button
                        type="button"
                        className="quiet compact conv-inspect-btn"
                        onClick={() =>
                          onInspectSpan(turn.errors[turn.errors.length - 1].spanUri!)
                        }
                      >
                        <ExternalLink size={12} />
                        {t.inspectStep}
                      </button>
                    )}
                  </div>
                  <p className="err-text">
                    {turn.errors[turn.errors.length - 1].primaryText ||
                      turn.errors[turn.errors.length - 1].secondaryText ||
                      m.common.error}
                  </p>
                </div>
              )}
            </div>
          </section>
        )
      })}
    </div>
  )
}
