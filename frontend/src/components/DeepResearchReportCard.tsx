import { useMemo } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Telescope, AlertCircle, CircleOff, CheckCircle2, AlertTriangle } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import type { DeepResearchReportPayload } from '../types'
import { markdownComponents } from './markdownComponents'
import { createCitationLinkComponent } from '../lib/citationLink'
import { SourceShelf } from './SourceShelf'
import { gapKind, hasPublishedReport } from '../lib/deepResearch'

/**
 * Cartão do relatório durável da pesquisa aprofundada (04B).
 *
 * Renderizado uma única vez por job na conversa (dedup na lib/store):
 * - completed/partial: relatório em Markdown com citações `[n]` vinculadas
 *   às fontes canônicas (mesmo componente de link do chat comum);
 *   `partial` exibe as lacunas;
 * - failed/cancelled: estado claro, sem relatório.
 */
export function DeepResearchReportCard({ payload }: { payload: DeepResearchReportPayload }) {
  const { t } = useTranslation()

  const components = useMemo(
    () =>
      payload.sources.length > 0
        ? { ...markdownComponents, a: createCitationLinkComponent(payload.sources) }
        : markdownComponents,
    [payload.sources],
  )

  const statusLabel =
    payload.status === 'completed'
      ? t('deepResearch.statusCompleted', { defaultValue: 'Concluída' })
      : payload.status === 'partial'
        ? t('deepResearch.statusPartial', { defaultValue: 'Parcial' })
        : payload.status === 'failed'
          ? t('deepResearch.statusFailed', { defaultValue: 'Falhou' })
          : payload.status === 'cancelled'
            ? t('deepResearch.statusCancelled', { defaultValue: 'Cancelada' })
            : payload.status

  const metrics = payload.metrics
  const elapsed =
    metrics?.elapsed_ms != null
      ? `${Math.floor(metrics.elapsed_ms / 1000)}s`
      : null

  return (
    <div className="dr-report-card" role="article" aria-label={t('deepResearch.reportTitle', { defaultValue: 'Relatório de pesquisa aprofundada' })}>
      <div className="dr-report-header">
        <span className="dr-report-icon" aria-hidden="true">
          <Telescope size={16} strokeWidth={1.8} />
        </span>
        <div className="dr-report-header-text">
          <span className="dr-report-objective">{payload.objective || t('deepResearch.reportTitle', { defaultValue: 'Relatório de pesquisa aprofundada' })}</span>
          <span className={`dr-status-badge is-${payload.status}`}>
            {payload.status === 'completed' && <CheckCircle2 size={11} aria-hidden="true" />}
            {payload.status === 'partial' && <AlertTriangle size={11} aria-hidden="true" />}
            {payload.status === 'failed' && <AlertCircle size={11} aria-hidden="true" />}
            {payload.status === 'cancelled' && <CircleOff size={11} aria-hidden="true" />}
            {statusLabel}
          </span>
        </div>
      </div>

      {hasPublishedReport(payload.status) && payload.report ? (
        <div className="dr-report-body assistant-response">
          <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
            {payload.report}
          </ReactMarkdown>
        </div>
      ) : payload.status === 'failed' ? (
        <div className="dr-report-state is-failed" role="status">
          <AlertCircle size={15} className="text-warning flex-shrink-0" aria-hidden="true" />
          <span>
            {t('deepResearch.failedBody', {
              defaultValue: 'A pesquisa não pôde ser concluída e nenhum relatório foi gerado.',
            })}
          </span>
        </div>
      ) : payload.status === 'cancelled' ? (
        <div className="dr-report-state is-cancelled" role="status">
          <CircleOff size={15} className="flex-shrink-0" aria-hidden="true" />
          <span>
            {t('deepResearch.cancelledBody', {
              defaultValue: 'Esta pesquisa foi cancelada antes da conclusão.',
            })}
          </span>
        </div>
      ) : null}

      {payload.status === 'partial' && payload.gaps.length > 0 && (
        <div className="dr-gaps">
          <div className="dr-gaps-title">{t('deepResearch.gapsTitle', { defaultValue: 'Lacunas' })}</div>
          <ul className="dr-gaps-list">
            {payload.gaps.map((gap, idx) => {
              const kind = gapKind(gap)
              const label =
                kind === 'uncovered'
                  ? t('deepResearch.gapUncovered', { defaultValue: 'Pergunta sem cobertura' })
                  : kind === 'conflicting'
                    ? t('deepResearch.gapConflicting', { defaultValue: 'Fontes em conflito' })
                    : t('deepResearch.gapOther', { defaultValue: 'Lacuna' })
              return (
                <li key={`${gap.code}-${idx}`} className="dr-gap-item">
                  <span className="dr-gap-kind">{label}</span>
                  {gap.question && <span className="dr-gap-question">{gap.question}</span>}
                </li>
              )
            })}
          </ul>
        </div>
      )}

      {payload.sources.length > 0 && <SourceShelf sources={payload.sources} />}

      {metrics && (
        <div className="dr-report-metrics">
          {t('deepResearch.metricsLine', {
            rounds: metrics.rounds_used,
            queries: metrics.queries_used,
            urls: metrics.urls_used,
            defaultValue: '{{rounds}} rodadas · {{queries}} consultas · {{urls}} páginas',
          })}
          {elapsed && <span> · {elapsed}</span>}
        </div>
      )}
    </div>
  )
}
