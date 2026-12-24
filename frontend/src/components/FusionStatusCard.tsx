import React, { useState } from 'react'
import { Dna, ChevronDown, ChevronUp, Loader2, CheckCircle2, XCircle, Brain, ChevronRight, Globe, Sparkles, AlertTriangle } from 'lucide-react'
import ReactMarkdown from 'react-markdown'
import { markdownComponents } from './markdownComponents'
import remarkGfm from 'remark-gfm'
import { useTranslation } from 'react-i18next'
import { useShallow } from 'zustand/react/shallow'
import { useStore } from '../store/useStore'
import type { FusionStatusEntry } from '../types'


interface Props {
  fusionStatuses: FusionStatusEntry[]
  fusionJudgeModelId: string | null
  fusionGrounding?: { status: 'checking' | 'searching' | 'done'; queries?: string[]; found?: boolean } | null
  fusionRefinedPrompt?: string | null
  fusionJudgeProviderId?: string | null
  fusionIsPartial?: boolean
  isActive?: boolean
}

function formatDurationMs(ms?: number): string | null {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0) return null
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`
}

export function FusionStatusCard({
  fusionStatuses,
  fusionJudgeModelId,
  fusionGrounding,
  fusionRefinedPrompt,
  fusionJudgeProviderId,
  fusionIsPartial,
  isActive,
}: Props) {
  const { t } = useTranslation()
  const [expanded, setExpanded] = useState(true)
  const [expandedModels, setExpandedModels] = useState<Record<string, boolean>>({})

  const toggleModel = (entryKey: string) => {
    setExpandedModels((prev) => ({
      ...prev,
      [entryKey]: !prev[entryKey],
    }))
  }

  const isActiveFromStore = useStore((s) => {
    if (!s.isStreaming && !s.fusionActive) return false
    const fusionMsgs = s.messages.filter((m) => m.role === 'fusion_status')
    if (fusionMsgs.length === 0) return true
    if (!s.activeFusionMessageId) return false
    const owner = fusionMsgs.find((m) => m.fusion_statuses === fusionStatuses)
    return owner ? owner.id === s.activeFusionMessageId : false
  })

  const storeMeta = useStore(useShallow((s) => {
    const owner = s.messages.find((m) => m.role === 'fusion_status' && m.fusion_statuses === fusionStatuses)
    return {
      judgeProviderId: owner?.fusion_judge_provider_id ?? null,
      isPartial: owner?.fusion_is_partial ?? false,
    }
  }))

  const isActiveCard = isActive !== undefined ? isActive : isActiveFromStore
  const isComplete = !isActiveCard
  const effectiveJudgeProviderId = fusionJudgeProviderId ?? storeMeta.judgeProviderId
  const effectiveIsPartial = fusionIsPartial ?? storeMeta.isPartial

  if (fusionStatuses.length === 0) return null

  const allDone = fusionStatuses.every((s) => s.status === 'done' || s.status === 'error')
  const collapsed = !expanded && (allDone || isComplete)


  const statusIcon = (status: string) => {
    switch (status) {
      case 'running':
        return isActiveCard
          ? <Loader2 size={14} className="fusion-icon-spin" />
          : <span className="fusion-icon-pending">⏳</span>
      case 'done':
        return <CheckCircle2 size={14} className="fusion-icon-done" />
      case 'error':
        return <XCircle size={14} className="fusion-icon-error" />
      default:
        return <span className="fusion-icon-pending">⏳</span>
    }
  }

  const formatErrorReason = (reason?: string | null): string => {
    if (!reason) return t('common.error')
    const norm = reason.toLowerCase()
    if (norm.includes('timeout')) return t('fusion.errorTimeout')
    if (norm.includes('rate_limit') || norm.includes('429')) return t('fusion.errorRateLimit')
    if (norm.includes('empty')) return t('fusion.errorEmpty')
    if (norm.includes('auth') || norm.includes('unauthorized')) return t('fusion.errorAuth')
    if (norm.includes('unavailable') || norm.includes('no_available')) return t('fusion.errorUnavailable')
    if (norm.includes('cancel')) return t('fusion.errorCancelled')
    return t('common.error')
  }

  const confidenceBadge = (s: FusionStatusEntry) => {
    if (!s.confidence) return null
    const labels: Record<string, string> = {
      alta: t('fusion.confidenceHigh'),
      media: t('fusion.confidenceMed'),
      baixa: t('fusion.confidenceLow'),
    }
    const levelLabel = labels[s.confidence]
    return (
      <span
        className={`fusion-confidence-badge ${s.confidence}`}
        title={s.confidence_reason
          ? t('fusion.confidenceTitleReason', { level: levelLabel, reason: s.confidence_reason })
          : t('fusion.confidenceTitle', { level: levelLabel })}
      >
        {levelLabel}
      </span>
    )
  }

  return (
    <div className={`fusion-status-card ${collapsed ? 'collapsed' : ''} ${isActiveCard && allDone && fusionJudgeModelId ? 'judge-active' : ''}`}>
      <button className="fusion-status-header" onClick={() => setExpanded(!expanded)}>
        <div className="fusion-status-title">
          <Dna size={16} />
          <span>{t('fusion.parallelModels', { count: fusionStatuses.length })}</span>
        </div>
        {collapsed ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
      </button>

      {!collapsed && (
        <div className="fusion-status-body">
          {fusionStatuses.map((s, idx) => {
            const hasResponse = s.status === 'done' && !!s.response
            const displayModel = (s.was_fallback && s.resolved_model_id)
              ? s.resolved_model_id
              : (s.resolved_model_id || s.model_id)
            const entryKey = s.position !== undefined ? `pos-${s.position}` : `${idx}-${displayModel}`
            const isExpanded = !!expandedModels[entryKey]
            const durationText = formatDurationMs(s.duration_ms)

            return (
              <div key={entryKey} className="fusion-status-item">
                <div
                  className={`fusion-status-row ${s.status} ${hasResponse ? 'clickable' : ''}`}
                  onClick={() => hasResponse && toggleModel(entryKey)}
                >
                  {statusIcon(s.status)}
                  <span className="fusion-status-model" title={s.was_fallback && s.original_model_id ? t('fusion.fallbackFrom', { model: s.original_model_id }) : undefined}>
                    {displayModel}
                  </span>
                  {s.provider_id && (
                    <span className="fusion-status-provider">[{s.provider_id}]</span>
                  )}
                  {s.was_fallback && (
                    <span
                      className="fusion-status-provider"
                      title={s.original_model_id ? t('fusion.fallbackFrom', { model: s.original_model_id }) : undefined}
                    >
                      {t('fusion.fallbackTag')}
                    </span>
                  )}
                  {typeof s.attempt === 'number' && s.attempt > 1 && (
                    <span className="fusion-status-provider">
                      {t('fusion.attemptCount', { count: s.attempt })}
                    </span>
                  )}
                  {durationText && (
                    <span className="fusion-status-provider">{durationText}</span>
                  )}
                  {confidenceBadge(s)}
                  <span className="fusion-status-label" title={s.status === 'error' && s.error_reason ? s.error_reason : undefined}>
                    {s.status === 'running' && t('fusion.generating')}
                    {s.status === 'done' && (
                      <span className="fusion-status-done-wrapper">
                        {t('chat.done')}
                        {hasResponse && (
                          isExpanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />
                        )}
                      </span>
                    )}
                    {s.status === 'error' && formatErrorReason(s.error_reason)}
                    {s.status === 'pending' && t('fusion.waiting')}
                  </span>
                </div>

                {isExpanded && s.response && (
                  <div className="fusion-model-response">
                    <ReactMarkdown
                      remarkPlugins={[remarkGfm]}
                      components={markdownComponents}
                    >
                      {s.response}
                    </ReactMarkdown>
                  </div>
                )}
              </div>
            )
          })}

          {fusionGrounding && (
            <div className="fusion-status-row">
              {isActiveCard && (fusionGrounding.status === 'checking' || fusionGrounding.status === 'searching') ? (
                <Loader2 size={14} className="fusion-icon-spin" />
              ) : (
                <Globe size={14} className="fusion-icon-grounding" />
              )}
              <span className="fusion-status-model">{t('fusion.factualGrounding')}</span>
              <span className="fusion-status-provider">{t('fusion.webSearchTag')}</span>
              <span className="fusion-status-label">
                {fusionGrounding.status === 'checking' && t('fusion.analyzingClaims')}
                {fusionGrounding.status === 'searching' && t('fusion.searchingSources')}
                {fusionGrounding.status === 'done' && (
                  fusionGrounding.found ? t('fusion.searchDone') : t('fusion.noCriticalClaims')
                )}
              </span>
            </div>
          )}

          {fusionJudgeModelId && (
            <div className={`fusion-status-row judge ${effectiveIsPartial ? 'error' : isComplete ? 'done' : allDone ? 'running' : 'pending'}`}>
              {effectiveIsPartial ? (
                <AlertTriangle size={14} className="fusion-icon-error" />
              ) : (
                <Brain size={14} className="fusion-icon-judge" />
              )}
              <span className="fusion-status-model">{fusionJudgeModelId}</span>
              {effectiveJudgeProviderId && (
                <span className="fusion-status-provider">[{effectiveJudgeProviderId}]</span>
              )}
              <span className="fusion-status-provider">{t('fusion.judgeTag')}</span>
              <span className="fusion-status-label">
                {effectiveIsPartial
                  ? t('fusion.judgePartialTimeout')
                  : isComplete
                    ? t('chat.done', { defaultValue: 'Concluído' })
                    : allDone
                      ? t('fusion.consolidating', { defaultValue: 'Consolidando…' })
                      : t('fusion.waiting', { defaultValue: 'Aguardando' })}
              </span>
            </div>
          )}


          {fusionRefinedPrompt && (
            <div className="fusion-status-row fusion-refined-prompt-row">
              <Sparkles size={14} className="fusion-icon-refined" />
              <span className="fusion-status-label" style={{ fontStyle: 'italic', color: 'var(--text-secondary)' }}>
                {t('fusion.refinedAs', { prompt: fusionRefinedPrompt })}
              </span>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
