import type {
  DeepResearchBudgetUsed,
  DeepResearchGap,
  DeepResearchJob,
  DeepResearchReportPayload,
  DeepResearchStatus,
  Message,
  ProcessStep,
  WebSearchSource,
} from '../types.ts'
import type { StorageLike } from './draftPersistence.ts'

/**
 * Lógica pura da pesquisa aprofundada (04B): estados, mensagens da conversa,
 * etapas de progresso, persistência local da retomada por ID e mapeamento de
 * erros do contrato REST. Sem React — testável em node (strip-types).
 */

export const DEEP_RESEARCH_TERMINAL_STATUSES: readonly DeepResearchStatus[] = [
  'completed',
  'partial',
  'failed',
  'cancelled',
]

export function isTerminalDeepResearchStatus(status: string | null | undefined): boolean {
  return status != null && (DEEP_RESEARCH_TERMINAL_STATUSES as readonly string[]).includes(status)
}

export function isActiveDeepResearchStatus(status: string | null | undefined): boolean {
  return status === 'queued' || status === 'running'
}

export function isCancellableDeepResearchStatus(status: string | null | undefined): boolean {
  return status === 'draft' || status === 'queued' || status === 'running'
}

export function hasPublishedReport(status: string | null | undefined): boolean {
  return status === 'completed' || status === 'partial'
}

/** Chave de idempotência estável para um início (job + revisão). */
export function makeIdempotencyKey(jobId: string, revision: number): string {
  const rand =
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  return `dr-${jobId}-${revision}-${rand}`
}

/** Espelha `_clean_text` do backend: colapsa espaços e limita o tamanho. */
export function cleanPlanText(value: unknown, maxLength: number): string {
  return String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, maxLength)
}

/** Domínios do campo livre (vírgula/quebra de linha) → lista limpa e única. */
export function parseAllowedDomainsInput(raw: string, max = 20): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const part of String(raw ?? '').split(/[,\n;]+/)) {
    const domain = part.trim().toLowerCase()
    if (!domain || seen.has(domain)) continue
    seen.add(domain)
    result.push(domain)
    if (result.length >= max) break
  }
  return result
}

export type DeepResearchPlanValidationError =
  | 'objectiveRequired'
  | 'scopeRequired'
  | 'questionsRequired'
  | 'tooManyQuestions'

export interface DeepResearchPlanDraft {
  objective: string
  questions: string[]
  scope: string
}

/**
 * Validação de cliente do plano (espelho amigável do backend): retorna o
 * código do primeiro problema ou `null`. Limites: objetivo/escopo 1–1000,
 * perguntas 1–8 não vazias (≤500 após limpeza, únicas case-insensitive).
 */
export function validatePlanDraft(draft: DeepResearchPlanDraft): DeepResearchPlanValidationError | null {
  const objective = cleanPlanText(draft.objective, 1001)
  if (!objective || objective.length > 1000) return 'objectiveRequired'
  const scope = cleanPlanText(draft.scope, 1001)
  if (!scope || scope.length > 1000) return 'scopeRequired'
  if (draft.questions.length > 8) return 'tooManyQuestions'
  if (draft.questions.length === 0) return 'questionsRequired'
  const cleaned = draft.questions.map((q) => cleanPlanText(q, 501))
  if (cleaned.some((q) => !q || q.length > 500)) return 'questionsRequired'
  return null
}

/** Normaliza o rascunho como o backend faria (limpeza + unicidade case-insensitive). */
export function normalizePlanDraft(draft: DeepResearchPlanDraft): {
  objective: string
  questions: string[]
  scope: string
} {
  const seen = new Set<string>()
  const questions: string[] = []
  for (const raw of draft.questions) {
    const question = cleanPlanText(raw, 500)
    if (!question) continue
    const key = question.toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    questions.push(question)
  }
  return {
    objective: cleanPlanText(draft.objective, 1000),
    questions,
    scope: cleanPlanText(draft.scope, 1000),
  }
}

// ── Erros do contrato REST ───────────────────────────────────────────────────

export type DeepResearchErrorCode =
  | 'disabled'
  | 'notFound'
  | 'revisionMismatch'
  | 'planFrozen'
  | 'alreadyStarted'
  | 'activeExists'
  | 'idempotencyReuse'
  | 'invalidPlan'
  | 'unauthorized'
  | 'network'
  | 'unknown'

/** Mapeia (HTTP, detail do backend) → código estável para i18n na UI. */
export function deepResearchErrorCode(status: number, detail: string | undefined | null): DeepResearchErrorCode {
  const code = String(detail ?? '').trim()
  if (status === 401) return 'unauthorized'
  if (code === 'deep_research_disabled') return 'disabled'
  if (code === 'deep_research_not_found' || status === 404) return 'notFound'
  if (code === 'revision_mismatch') return 'revisionMismatch'
  if (code === 'plan_frozen') return 'planFrozen'
  if (code === 'already_started') return 'alreadyStarted'
  if (code === 'active_research_exists') return 'activeExists'
  if (code === 'idempotency_key_reuse') return 'idempotencyReuse'
  if (code === 'invalid_deep_research_plan' || status === 422) return 'invalidPlan'
  if (status === 0 || status >= 500) return 'network'
  return 'unknown'
}

// ── Lacunas ──────────────────────────────────────────────────────────────

export type DeepResearchGapKind = 'uncovered' | 'conflicting' | 'other'

export function gapKind(gap: Pick<DeepResearchGap, 'code'> | null | undefined): DeepResearchGapKind {
  if (gap?.code === 'conflicting_sources') return 'conflicting'
  if (gap?.code === 'uncovered_question') return 'uncovered'
  return 'other'
}

// ── Orçamento ────────────────────────────────────────────────────────────

export interface DeepResearchBudgetLine {
  roundsUsed: number
  roundsLimit: number
  queriesUsed: number
  queriesLimit: number
  urlsUsed: number
  urlsLimit: number
  modelCallsUsed: number
  modelCallsLimit: number
  tokensUsed: number
  tokensLimit: number
  totalSeconds: number
}

function limitOf(job: DeepResearchJob, key: string, fallback: number): number {
  const limits = job.budget?.limits ?? job.config?.limits ?? {}
  const value = limits[key]
  const n = typeof value === 'number' ? value : Number(value)
  return Number.isFinite(n) && n > 0 ? n : fallback
}

/** Defaults do piloto (mesmos do backend) quando o job não traz limites. */
export const DEEP_RESEARCH_DEFAULT_LIMITS: Readonly<Record<string, number>> = {
  max_rounds: 3,
  max_queries: 8,
  max_urls: 12,
  max_model_calls: 2,
  max_tokens: 8000,
  total_seconds: 120,
}

export function budgetLine(job: DeepResearchJob): DeepResearchBudgetLine {
  const used: DeepResearchBudgetUsed = job.budget?.used ?? {
    rounds: 0,
    queries: 0,
    urls: 0,
    model_calls: 0,
    tokens: 0,
  }
  return {
    roundsUsed: used.rounds,
    roundsLimit: limitOf(job, 'max_rounds', DEEP_RESEARCH_DEFAULT_LIMITS.max_rounds),
    queriesUsed: used.queries,
    queriesLimit: limitOf(job, 'max_queries', DEEP_RESEARCH_DEFAULT_LIMITS.max_queries),
    urlsUsed: used.urls,
    urlsLimit: limitOf(job, 'max_urls', DEEP_RESEARCH_DEFAULT_LIMITS.max_urls),
    modelCallsUsed: used.model_calls,
    modelCallsLimit: limitOf(job, 'max_model_calls', DEEP_RESEARCH_DEFAULT_LIMITS.max_model_calls),
    tokensUsed: used.tokens,
    tokensLimit: limitOf(job, 'max_tokens', DEEP_RESEARCH_DEFAULT_LIMITS.max_tokens),
    totalSeconds: limitOf(job, 'total_seconds', DEEP_RESEARCH_DEFAULT_LIMITS.total_seconds),
  }
}

// ── Etapas de progresso (reuso de ExecutionSequence) ─────────────────────

export interface DeepResearchStepLabels {
  searching: string
  reading: string
  queued: string
  researching: string
  synthesizing: string
}

/** Constrói os passos exibíveis a partir do progresso durável do job. */
export function buildExecutionSteps(job: DeepResearchJob, labels: DeepResearchStepLabels): ProcessStep[] {
  const steps: ProcessStep[] = []
  const queries = Array.isArray(job.progress?.queries_executed) ? job.progress.queries_executed : []
  queries.forEach((query, idx) => {
    steps.push({
      id: `dr-query-${idx}`,
      type: 'search',
      title: labels.searching,
      detail: String(query ?? ''),
      status: 'completed',
    })
  })
  const readUrls = Array.isArray(job.progress?.read_urls) ? job.progress.read_urls : []
  readUrls.forEach((url, idx) => {
    steps.push({
      id: `dr-read-${idx}`,
      type: 'navigate',
      title: String(url ?? ''),
      detail: String(url ?? ''),
      status: 'completed',
    })
  })
  if (isActiveDeepResearchStatus(job.status)) {
    steps.push({
      id: 'dr-current',
      type: job.status === 'queued' ? 'search' : 'tool',
      title: job.status === 'queued' ? labels.queued : labels.researching,
      status: 'running',
    })
  }
  return steps
}

// ── Mensagem da conversa ──────────────────────────────────────────────────

function asSources(raw: unknown): WebSearchSource[] {
  if (!Array.isArray(raw)) return []
  return raw.filter(
    (s): s is WebSearchSource =>
      !!s && typeof s === 'object' && typeof (s as WebSearchSource).url === 'string',
  )
}

function asGaps(raw: unknown): DeepResearchGap[] {
  if (!Array.isArray(raw)) return []
  return raw.filter((g): g is DeepResearchGap => !!g && typeof g === 'object')
}

/** Snapshot durável exibido na conversa (sem duplicar por job). */
export function reportPayloadFromJob(job: DeepResearchJob): DeepResearchReportPayload {
  const result = job.result
  const progress = job.progress ?? {}
  const sources = asSources(result?.sources ?? progress.sources)
  return {
    status: job.status,
    project_id: job.project_id ?? null,
    objective: job.plan?.objective || job.frozen_plan?.objective || '',
    report: result?.report ?? null,
    sources,
    gaps: asGaps(result?.gaps ?? progress.gaps),
    coverage: Array.isArray(result?.coverage ?? progress.coverage)
      ? ((result?.coverage ?? progress.coverage) as DeepResearchReportPayload['coverage'])
      : [],
    metrics: result?.metrics ?? null,
    error_code: job.error_code,
    generated_at: result?.generated_at ?? job.completed_at ?? job.updated_at,
  }
}

/** Mensagem sintética da conversa para um job terminal (deduplicada por id). */
export function messageFromJob(job: DeepResearchJob): Message {
  const payload = reportPayloadFromJob(job)
  return {
    id: `deep-research-${job.id}`,
    role: 'assistant',
    kind: 'deep_research',
    content: payload.report || payload.objective || '',
    created_at: job.completed_at || job.cancelled_at || job.updated_at || undefined,
    deep_research_job_id: job.id,
    deep_research: payload,
    web_search_sources: payload.sources,
  }
}

/** Verdadeiro se a lista já exibe este job (evita duplicar a cada consulta). */
export function messagesIncludeJob(messages: readonly Message[], jobId: string): boolean {
  return messages.some(
    (m) => m.deep_research_job_id === jobId || m.id === `deep-research-${jobId}`,
  )
}

/**
 * Contexto (conta + conversa + projeto) capturado ao iniciar uma consulta
 * assíncrona. Respostas que chegam depois de trocar de conta, conversa ou
 * projeto da conversa são descartadas — nunca aplicadas ao histórico errado.
 * `projectId` omitido (undefined) = projeto desconhecido na captura; o guard
 * de projeto só atua quando um valor (string ou null) foi capturado.
 */
export interface DeepResearchContext {
  userId: string | null
  conversationId: string | null
  projectId?: string | null
}

export function isDeepResearchContextCurrent(
  expected: DeepResearchContext,
  current: DeepResearchContext,
): boolean {
  if (expected.userId !== current.userId || expected.conversationId !== current.conversationId) {
    return false
  }
  if (expected.projectId !== undefined && expected.projectId !== (current.projectId ?? undefined)) {
    return false
  }
  return true
}

/**
 * Revalidação de escopo ao vincular/reabrir: o job só pertence à conversa se o
 * vínculo do servidor coincide. Job sem conversa nunca é injetado em outra.
 *
 * Quando o projeto atual da conversa é conhecido (string ou null), exige
 * também que o projeto gravado no job coincida com ele — mover/desvincular a
 * conversa tira o relatório do histórico, mesmo que uma referência antiga do
 * navegador ou uma resposta atrasada tente reinseri-lo. Omitido (undefined)
 * mantém a checagem só de conversa.
 */
export function jobBelongsToConversation(
  job: Pick<DeepResearchJob, 'conversation_id'> & { project_id?: string | null },
  conversationId: string | null | undefined,
  conversationProjectId?: string | null,
): boolean {
  if (!conversationId) return false
  if (job.conversation_id !== conversationId) return false
  if (conversationProjectId !== undefined) {
    return (job.project_id ?? null) === (conversationProjectId ?? null)
  }
  return true
}

// ── Persistência local (retomada por ID após recarregar) ──────────────────

export interface PersistedDeepResearchRef {
  id: string
  conversation_id: string | null
  project_id: string | null
  updated_at: number
}

const DEEP_RESEARCH_STORAGE_PREFIX = 'nexuslocal_deep_research_jobs_'
export const DEEP_RESEARCH_MAX_PERSISTED = 10

function storageKey(userId: string): string {
  return `${DEEP_RESEARCH_STORAGE_PREFIX}${userId}`
}

function defaultStorage(): StorageLike | null {
  if (typeof window === 'undefined') return null
  try {
    return window.localStorage
  } catch {
    return null
  }
}

export function loadPersistedJobs(
  userId: string | null | undefined,
  storage: StorageLike | null = defaultStorage(),
): PersistedDeepResearchRef[] {
  if (!userId || !storage) return []
  try {
    const raw = storage.getItem(storageKey(userId))
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter(
      (r): r is PersistedDeepResearchRef =>
        !!r && typeof r === 'object' && typeof (r as PersistedDeepResearchRef).id === 'string',
    )
  } catch {
    return []
  }
}

export function savePersistedJob(
  userId: string | null | undefined,
  ref: Omit<PersistedDeepResearchRef, 'updated_at'> & { updated_at?: number },
  storage: StorageLike | null = defaultStorage(),
): PersistedDeepResearchRef[] {
  if (!userId || !storage) return []
  const entry: PersistedDeepResearchRef = {
    id: ref.id,
    conversation_id: ref.conversation_id ?? null,
    project_id: ref.project_id ?? null,
    updated_at: ref.updated_at ?? Date.now(),
  }
  const others = loadPersistedJobs(userId, storage).filter((r) => r.id !== entry.id)
  const next = [entry, ...others].slice(0, DEEP_RESEARCH_MAX_PERSISTED)
  try {
    storage.setItem(storageKey(userId), JSON.stringify(next))
  } catch {
    /* armazenamento cheio/bloqueado: retomada apenas degrada */
  }
  return next
}

export function removePersistedJob(
  userId: string | null | undefined,
  jobId: string,
  storage: StorageLike | null = defaultStorage(),
): PersistedDeepResearchRef[] {
  if (!userId || !storage) return []
  const next = loadPersistedJobs(userId, storage).filter((r) => r.id !== jobId)
  try {
    if (next.length) storage.setItem(storageKey(userId), JSON.stringify(next))
    else storage.removeItem(storageKey(userId))
  } catch {
    /* ignora */
  }
  return next
}
