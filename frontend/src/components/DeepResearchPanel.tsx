import { useCallback, useEffect, useRef, useState } from 'react'
import { Telescope, X, Plus, Trash2, Play, Square, Loader2, AlertCircle, RefreshCw, Info } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { useStore } from '../store/useStore'
import { api, ApiError } from '../api/client'
import type { DeepResearchJob } from '../types'
import {
  budgetLine,
  buildExecutionSteps,
  deepResearchErrorCode,
  isActiveDeepResearchStatus,
  isCancellableDeepResearchStatus,
  isDeepResearchContextCurrent,
  isTerminalDeepResearchStatus,
  jobBelongsToConversation,
  makeIdempotencyKey,
  messageFromJob,
  normalizePlanDraft,
  parseAllowedDomainsInput,
  removePersistedJob,
  savePersistedJob,
  validatePlanDraft,
  type DeepResearchContext,
  type DeepResearchErrorCode,
} from '../lib/deepResearch'
import { ExecutionSequence } from './ExecutionSequence'
import { ModalDialog } from './ui/ModalDialog'
import { DeepResearchReportCard } from './DeepResearchReportCard'

interface DeepResearchPanelProps {
  open: boolean
  onClose: () => void
  conversationId: string | null
  projectId: string | null
  /** Retomada por ID (persistência local) ao reabrir após recarregar. */
  resumeJobId?: string | null
}

const POLL_MS = 3000

function errorCodeOf(err: unknown): DeepResearchErrorCode {
  if (err instanceof ApiError) return deepResearchErrorCode(err.status, err.detail)
  return 'network'
}

/**
 * Painel da pesquisa aprofundada (04B): plano editável (rascunho no servidor),
 * início explícito com chave de idempotência estável por revisão, progresso
 * com polling limitado enquanto aberto e cancelamento. Ao terminalizar,
 * insere o relatório durável na conversa (uma vez por job) via store.
 */
export function DeepResearchPanel({ open, onClose, conversationId, projectId, resumeJobId }: DeepResearchPanelProps) {
  const { t } = useTranslation()
  const userId = useStore((s) => s.user?.id ?? null)
  const insertDeepResearchMessage = useStore((s) => s.insertDeepResearchMessage)
  const deepResearchSettings = useStore((s) => s.deepResearchSettings)

  const [job, setJob] = useState<DeepResearchJob | null>(null)
  const [objective, setObjective] = useState('')
  const [questions, setQuestions] = useState<string[]>([''])
  const [scope, setScope] = useState('')
  const [domainsText, setDomainsText] = useState('')
  const [busy, setBusy] = useState<'save' | 'start' | 'cancel' | null>(null)
  const [error, setError] = useState<DeepResearchErrorCode | null>(null)
  const [fieldError, setFieldError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  // Chave estável por (job, revisão): gerada uma vez; reutilizada em duplo
  // clique/retry do mesmo início; renovada apenas quando a revisão muda.
  const idempotencyRef = useRef<{ jobId: string; revision: number; key: string } | null>(null)
  const insertedRef = useRef<Set<string>>(new Set())

  // Contexto (conta + conversa) ao qual o painel está vinculado. Toda resposta
  // assíncrona é revalidada contra o estado atual antes de ser aplicada —
  // troca de conta/conversa no meio da requisição descarta o resultado.
  const openCtxRef = useRef<DeepResearchContext | null>(null)
  const flagEnabled = deepResearchSettings?.enabled === true

  const captureCtx = useCallback((): DeepResearchContext => {
    const st = useStore.getState()
    return { userId: st.user?.id ?? null, conversationId: st.activeConversationId }
  }, [])

  const isCtxCurrent = useCallback(
    (expected: DeepResearchContext): boolean =>
      isDeepResearchContextCurrent(expected, captureCtx()),
    [captureCtx],
  )

  const limits = deepResearchSettings?.limits ?? {}
  const budget = job ? budgetLine(job) : null
  const isDraftEditor = !job || job.status === 'draft'
  const isTerminal = job ? isTerminalDeepResearchStatus(job.status) : false
  const canCancel = job ? isCancellableDeepResearchStatus(job.status) : false

  const resetLocal = useCallback(() => {
    setJob(null)
    setObjective('')
    setQuestions([''])
    setScope('')
    setDomainsText('')
    setError(null)
    setFieldError(null)
  }, [])

  /** Insere o cartão terminal na conversa vinculada (dedup no store). */
  const maybeInsertCard = useCallback(
    (current: DeepResearchJob) => {
      if (!isTerminalDeepResearchStatus(current.status)) return
      if (insertedRef.current.has(current.id)) return
      insertedRef.current.add(current.id)
      // Revalida o escopo E a conversa em exibição agora: resposta atrasada de
      // outra conta/conversa nunca entra no histórico aberto. O projeto atual
      // da conversa também é conferido no momento da inserção — mover/
      // desvincular a conversa impede a reinserção por referência antiga.
      const st = useStore.getState()
      const knownConv =
        st.activeConversation?.id === conversationId
          ? st.activeConversation
          : st.conversations.find((c) => c.id === conversationId)
      const conversationProjectId = knownConv ? (knownConv.project_id ?? null) : undefined
      if (
        conversationId &&
        st.activeConversationId === conversationId &&
        jobBelongsToConversation(current, conversationId, conversationProjectId)
      ) {
        insertDeepResearchMessage(messageFromJob(current))
      }
    },
    [conversationId, insertDeepResearchMessage],
  )

  const applyJob = useCallback(
    (next: DeepResearchJob) => {
      setJob(next)
      if (next.status === 'draft') {
        setObjective(next.plan.objective || '')
        setQuestions(next.plan.questions.length ? [...next.plan.questions] : [''])
        setScope(next.plan.scope || '')
        setDomainsText((next.plan.allowed_domains || []).join(', '))
      }
      maybeInsertCard(next)
    },
    [maybeInsertCard],
  )

  // Troca de conta/conversa com o painel aberto: descarta o job anterior para
  // nunca exibir/inserir dados do contexto anterior.
  useEffect(() => {
    if (!open) return
    const ctx: DeepResearchContext = { userId, conversationId }
    const prev = openCtxRef.current
    openCtxRef.current = ctx
    if (prev && !isDeepResearchContextCurrent(prev, ctx)) {
      resetLocal()
      setLoading(false)
      idempotencyRef.current = null
      insertedRef.current.clear()
    }
  }, [open, userId, conversationId, resetLocal])

  // Abertura: retoma por ID quando solicitado; senão, editor de rascunho novo.
  useEffect(() => {
    if (!open) return
    let cancelled = false
    const myCtx = captureCtx()
    resetLocalIfFresh()
    if (!resumeJobId) return
    setLoading(true)
    api
      .getDeepResearchPlan(resumeJobId)
      .then((fetched) => {
        if (cancelled || !isCtxCurrent(myCtx)) return
        applyJob(fetched)
      })
      .catch((err) => {
        if (cancelled || !isCtxCurrent(myCtx)) return
        const code = errorCodeOf(err)
        setError(code)
        if (code === 'notFound' && userId) removePersistedJob(userId, resumeJobId)
      })
      .finally(() => {
        if (!cancelled && isCtxCurrent(myCtx)) setLoading(false)
      })
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, resumeJobId])

  function resetLocalIfFresh() {
    if (!resumeJobId) resetLocal()
  }

  // Polling limitado: somente com o painel aberto e job ativo. Cada resposta
  // é revalidada (mesmo job + mesmo contexto) antes de ser aplicada.
  useEffect(() => {
    if (!open || !job || !isActiveDeepResearchStatus(job.status)) return
    const id = job.id
    const myCtx = captureCtx()
    const timer = window.setInterval(() => {
      api
        .getDeepResearchPlan(id)
        .then((fetched) => {
          if (fetched.id !== id || !isCtxCurrent(myCtx)) return
          applyJob(fetched)
        })
        .catch(() => {
          /* rede transitória: mantém o último estado conhecido */
        })
    }, POLL_MS)
    return () => window.clearInterval(timer)
  }, [open, job?.id, job?.status, applyJob, captureCtx, isCtxCurrent])

  const persistRef = useCallback(
    (current: DeepResearchJob) => {
      if (!userId) return
      savePersistedJob(userId, {
        id: current.id,
        conversation_id: current.conversation_id ?? conversationId,
        project_id: current.project_id ?? projectId,
      })
    },
    [userId, conversationId, projectId],
  )

  const collectDraft = () => {
    const normalized = normalizePlanDraft({ objective, questions, scope })
    return { ...normalized, allowed_domains: parseAllowedDomainsInput(domainsText) }
  }

  const handleSave = async () => {
    if (!flagEnabled) return
    const myCtx = captureCtx()
    const validation = validatePlanDraft({ objective, questions, scope })
    if (validation) {
      setFieldError(validation)
      return
    }
    setFieldError(null)
    setError(null)
    setBusy('save')
    try {
      const draft = collectDraft()
      let saved: DeepResearchJob
      if (!job) {
        saved = await api.createDeepResearchPlan({
          ...draft,
          conversation_id: conversationId,
          // Com conversa vinculada, o servidor deriva o projeto atual dela.
          project_id: conversationId ? undefined : (projectId ?? undefined),
        })
      } else {
        saved = await api.updateDeepResearchPlan(job.id, {
          ...draft,
          conversation_id: conversationId ?? undefined,
          // Idem: projeto explícito só sem conversa (servidor deriva e rejeita conflito).
          project_id: conversationId ? undefined : (projectId ?? undefined),
          revision: job.plan.revision,
        })
      }
      if (!isCtxCurrent(myCtx)) return
      applyJob(saved)
      persistRef(saved)
    } catch (err) {
      if (!isCtxCurrent(myCtx)) return
      setError(errorCodeOf(err))
      // Revisão mudou no servidor: recarrega o rascunho vigente.
      if (job && errorCodeOf(err) === 'revisionMismatch') {
        try {
          const fresh = await api.getDeepResearchPlan(job.id)
          if (isCtxCurrent(myCtx)) applyJob(fresh)
        } catch {
          /* mantém formulário local */
        }
      }
    } finally {
      setBusy(null)
    }
  }

  const handleStart = async () => {
    if (!job || !flagEnabled) return
    const myCtx = captureCtx()
    setError(null)
    setBusy('start')
    try {
      const revision = job.plan.revision
      let entry = idempotencyRef.current
      if (!entry || entry.jobId !== job.id || entry.revision !== revision) {
        entry = { jobId: job.id, revision, key: makeIdempotencyKey(job.id, revision) }
        idempotencyRef.current = entry
      }
      const started = await api.startDeepResearchPlan(job.id, {
        revision,
        idempotency_key: entry.key,
      })
      if (!isCtxCurrent(myCtx)) return
      applyJob(started)
      persistRef(started)
    } catch (err) {
      if (!isCtxCurrent(myCtx)) return
      const code = errorCodeOf(err)
      setError(code)
      // Já iniciado (duplo clique/replay): ressincroniza pelo GET.
      if (code === 'alreadyStarted' || code === 'activeExists') {
        try {
          const fresh = await api.getDeepResearchPlan(job.id)
          if (isCtxCurrent(myCtx)) applyJob(fresh)
        } catch {
          /* mantém estado */
        }
      }
    } finally {
      setBusy(null)
    }
  }

  const handleCancel = async () => {
    if (!job) return
    const myCtx = captureCtx()
    setError(null)
    setBusy('cancel')
    try {
      const cancelled = await api.cancelDeepResearchPlan(job.id)
      if (!isCtxCurrent(myCtx)) return
      applyJob(cancelled)
      persistRef(cancelled)
    } catch (err) {
      if (!isCtxCurrent(myCtx)) return
      setError(errorCodeOf(err))
    } finally {
      setBusy(null)
    }
  }

  /** Começa outra pesquisa na mesma conversa após a anterior terminar. */
  const startFreshDraft = () => {
    resetLocal()
    idempotencyRef.current = null
  }

  const errorText = (code: DeepResearchErrorCode): string =>
    t(`deepResearch.err.${code}`, { defaultValue: code })

  const fieldErrorText = (code: string): string =>
    t(`deepResearch.field.${code}`, { defaultValue: code })

  const steps = job
    ? buildExecutionSteps(job, {
        searching: t('deepResearch.stepSearching', { defaultValue: 'Buscando' }),
        reading: t('deepResearch.stepReading', { defaultValue: 'Lendo página' }),
        queued: t('deepResearch.stepQueued', { defaultValue: 'Na fila' }),
        researching: t('deepResearch.stepResearching', { defaultValue: 'Pesquisando' }),
        synthesizing: t('deepResearch.stepSynthesizing', { defaultValue: 'Sintetizando' }),
      })
    : []

  if (!open) return null

  return (
    <ModalDialog
      open={open}
      onClose={onClose}
      ariaLabel={t('deepResearch.panelTitle', { defaultValue: 'Pesquisa aprofundada' })}
      className="dr-panel-dialog"
    >
      <div className="dr-panel">
        <div className="dr-panel-header">
          <span className="dr-panel-icon" aria-hidden="true">
            <Telescope size={18} strokeWidth={1.8} />
          </span>
          <div className="dr-panel-header-text">
            <h2 className="dr-panel-title">
              {t('deepResearch.panelTitle', { defaultValue: 'Pesquisa aprofundada' })}
            </h2>
            <p className="dr-panel-subtitle">
              {t('deepResearch.panelSubtitle', {
                defaultValue: 'Defina o plano, revise e inicie a pesquisa. O relatório fica na conversa.',
              })}
            </p>
          </div>
          <button type="button" className="dr-panel-close" onClick={onClose} aria-label={t('common.close')}>
            <X size={18} />
          </button>
        </div>

        <div className="dr-panel-body">
          {loading && (
            <div className="dr-loading" role="status">
              <Loader2 size={16} className="spin" aria-hidden="true" />
              <span>{t('common.loading')}</span>
            </div>
          )}

          {error && (
            <div className="dr-error" role="alert">
              <AlertCircle size={14} aria-hidden="true" />
              <span>{errorText(error)}</span>
              {error === 'notFound' && (
                <button type="button" className="dr-error-action" onClick={onClose}>
                  {t('common.close')}
                </button>
              )}
            </div>
          )}

          {!flagEnabled && !loading && (
            <p className="dr-editor-note" role="note">
              <Info size={14} aria-hidden="true" />
              {t('deepResearch.disabledNote', {
                defaultValue:
                  'A pesquisa aprofundada está desligada. Você pode consultar e cancelar pesquisas existentes; novas pesquisas estão bloqueadas.',
              })}
            </p>
          )}

          {isDraftEditor && !loading && (flagEnabled || job) && (
            <form
              className="dr-editor"
              onSubmit={(e) => {
                e.preventDefault()
                void handleSave()
              }}
            >
              <fieldset disabled={!flagEnabled} className="dr-fieldset">
              <label className="dr-field">
                <span className="dr-field-label">
                  {t('deepResearch.objective', { defaultValue: 'Objetivo' })}
                </span>
                <textarea
                  className="dr-input"
                  value={objective}
                  onChange={(e) => setObjective(e.target.value)}
                  rows={2}
                  maxLength={1000}
                  placeholder={t('deepResearch.objectivePlaceholder', {
                    defaultValue: 'O que você quer descobrir?',
                  })}
                />
              </label>

              <div className="dr-field">
                <span className="dr-field-label">
                  {t('deepResearch.questions', { defaultValue: 'Perguntas' })}
                  <span className="dr-field-hint">
                    {t('deepResearch.questionsHint', { defaultValue: '1 a 8 perguntas' })}
                  </span>
                </span>
                <div className="dr-questions">
                  {questions.map((q, idx) => (
                    <div className="dr-question-row" key={idx}>
                      <input
                        className="dr-input"
                        value={q}
                        onChange={(e) =>
                          setQuestions((prev) => prev.map((item, i) => (i === idx ? e.target.value : item)))
                        }
                        maxLength={500}
                        placeholder={t('deepResearch.questionPlaceholder', {
                          defaultValue: 'Pergunta {{n}}',
                          n: idx + 1,
                        })}
                        aria-label={t('deepResearch.questionPlaceholder', {
                          defaultValue: 'Pergunta {{n}}',
                          n: idx + 1,
                        })}
                      />
                      <button
                        type="button"
                        className="dr-icon-btn"
                        disabled={questions.length <= 1}
                        onClick={() => setQuestions((prev) => prev.filter((_, i) => i !== idx))}
                        aria-label={t('common.remove')}
                      >
                        <Trash2 size={14} />
                      </button>
                    </div>
                  ))}
                </div>
                {questions.length < 8 && (
                  <button
                    type="button"
                    className="dr-add-question"
                    onClick={() => setQuestions((prev) => [...prev, ''])}
                  >
                    <Plus size={14} aria-hidden="true" />
                    {t('deepResearch.addQuestion', { defaultValue: 'Adicionar pergunta' })}
                  </button>
                )}
              </div>

              <label className="dr-field">
                <span className="dr-field-label">
                  {t('deepResearch.scope', { defaultValue: 'Escopo' })}
                </span>
                <textarea
                  className="dr-input"
                  value={scope}
                  onChange={(e) => setScope(e.target.value)}
                  rows={2}
                  maxLength={1000}
                  placeholder={t('deepResearch.scopePlaceholder', {
                    defaultValue: 'Limites da pesquisa (fontes, período, região…)',
                  })}
                />
              </label>

              <label className="dr-field">
                <span className="dr-field-label">
                  {t('deepResearch.allowedDomains', { defaultValue: 'Domínios permitidos (opcional)' })}
                </span>
                <input
                  className="dr-input"
                  value={domainsText}
                  onChange={(e) => setDomainsText(e.target.value)}
                  placeholder="example.com, exemplo.org.br"
                />
                <span className="dr-field-hint">
                  {t('deepResearch.allowedDomainsHint', {
                    defaultValue: 'Separe por vírgula. Vazio = web pública.',
                  })}
                </span>
              </label>

              {fieldError && (
                <div className="dr-error" role="alert">
                  <AlertCircle size={14} aria-hidden="true" />
                  <span>{fieldErrorText(fieldError)}</span>
                </div>
              )}

              {(limits.max_rounds != null || budget) && (
                <div className="dr-limits">
                  {t('deepResearch.limitsLine', {
                    rounds: limits.max_rounds ?? budget?.roundsLimit,
                    queries: limits.max_queries ?? budget?.queriesLimit,
                    urls: limits.max_urls ?? budget?.urlsLimit,
                    seconds: limits.total_seconds ?? budget?.totalSeconds,
                    defaultValue:
                      'Limites: {{rounds}} rodadas · {{queries}} consultas · {{urls}} páginas · {{seconds}}s',
                  })}
                </div>
              )}

              <div className="dr-editor-actions">
                <button type="button" className="dr-btn dr-btn-secondary" onClick={onClose}>
                  {t('common.cancel')}
                </button>
                <button type="submit" className="dr-btn dr-btn-secondary" disabled={busy !== null}>
                  {busy === 'save' ? <Loader2 size={14} className="spin" aria-hidden="true" /> : null}
                  {t('deepResearch.saveDraft', { defaultValue: 'Salvar plano' })}
                </button>
                <button
                  type="button"
                  className="dr-btn dr-btn-primary"
                  disabled={!job || busy !== null}
                  onClick={() => void handleStart()}
                >
                  {busy === 'start' ? <Loader2 size={14} className="spin" aria-hidden="true" /> : <Play size={14} aria-hidden="true" />}
                  {t('deepResearch.start', { defaultValue: 'Iniciar pesquisa' })}
                </button>
              </div>
              {!job && (
                <p className="dr-editor-note">
                  {t('deepResearch.saveFirstNote', {
                    defaultValue: 'Salve o plano para habilitar o início.',
                  })}
                </p>
              )}
              </fieldset>
            </form>
          )}

          {job && !isDraftEditor && (
            <div className="dr-progress">
              <div className="dr-progress-status">
                <span className={`dr-status-badge is-${job.status}`}>
                  {t(`deepResearch.status_${job.status}`, { defaultValue: job.status })}
                </span>
                <span className="dr-progress-objective">{job.plan?.objective || job.frozen_plan?.objective || ''}</span>
              </div>

              {budget && (
                <div className="dr-budget" aria-label={t('deepResearch.budget', { defaultValue: 'Orçamento' })}>
                  <span>{t('deepResearch.budgetRounds', { defaultValue: 'Rodadas' })}: {budget.roundsUsed}/{budget.roundsLimit}</span>
                  <span>{t('deepResearch.budgetQueries', { defaultValue: 'Consultas' })}: {budget.queriesUsed}/{budget.queriesLimit}</span>
                  <span>{t('deepResearch.budgetUrls', { defaultValue: 'Páginas' })}: {budget.urlsUsed}/{budget.urlsLimit}</span>
                  <span>{t('deepResearch.budgetCalls', { defaultValue: 'Chamadas do modelo' })}: {budget.modelCallsUsed}/{budget.modelCallsLimit}</span>
                  <span>{t('deepResearch.budgetTokens', { defaultValue: 'Tokens' })}: {budget.tokensUsed}/{budget.tokensLimit}</span>
                </div>
              )}

              {steps.length > 0 && (
                <ExecutionSequence steps={steps} isWorking={isActiveDeepResearchStatus(job.status)} />
              )}

              {isTerminal && job.result && (
                <DeepResearchReportCard
                  payload={{
                    status: job.status,
                    objective: job.plan?.objective || job.frozen_plan?.objective || '',
                    report: job.result.report,
                    sources: job.result.sources ?? [],
                    gaps: job.result.gaps ?? [],
                    coverage: job.result.coverage ?? [],
                    metrics: job.result.metrics ?? null,
                    error_code: job.error_code,
                    generated_at: job.result.generated_at ?? null,
                  }}
                />
              )}

              <div className="dr-progress-actions">
                {canCancel && (
                  <button
                    type="button"
                    className="dr-btn dr-btn-danger"
                    disabled={busy !== null}
                    onClick={() => void handleCancel()}
                  >
                    {busy === 'cancel' ? <Loader2 size={14} className="spin" aria-hidden="true" /> : <Square size={14} aria-hidden="true" />}
                    {t('deepResearch.cancelResearch', { defaultValue: 'Cancelar pesquisa' })}
                  </button>
                )}
                {isActiveDeepResearchStatus(job.status) && (
                  <button type="button" className="dr-btn dr-btn-secondary" onClick={onClose}>
                    {t('deepResearch.keepRunning', { defaultValue: 'Continuar em segundo plano' })}
                  </button>
                )}
                {isTerminal && flagEnabled && (
                  <button type="button" className="dr-btn dr-btn-primary" onClick={startFreshDraft}>
                    <Plus size={14} aria-hidden="true" />
                    {t('deepResearch.newResearch', { defaultValue: 'Nova pesquisa' })}
                  </button>
                )}
                {isTerminal && (
                  <button type="button" className="dr-btn dr-btn-secondary" onClick={onClose}>
                    {t('common.close')}
                  </button>
                )}
                {!isTerminal && !canCancel && (
                  <button type="button" className="dr-btn dr-btn-secondary" onClick={onClose}>
                    {t('common.close')}
                  </button>
                )}
              </div>

              {isActiveDeepResearchStatus(job.status) && (
                <p className="dr-progress-note">
                  <RefreshCw size={12} aria-hidden="true" />
                  {t('deepResearch.pollingNote', {
                    defaultValue: 'Atualizando enquanto o painel está aberto. Você pode fechar e retomar depois.',
                  })}
                </p>
              )}
            </div>
          )}
        </div>
      </div>
    </ModalDialog>
  )
}
