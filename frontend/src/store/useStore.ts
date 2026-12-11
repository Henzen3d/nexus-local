import type { UiError } from '../lib/nexusUi'
import { create } from 'zustand'
import type { ChatRequest, WebSearchMode } from '../types'
import type { Artifact, Conversation, ConversationDetail, Message, Model, CacheStats, CacheSettings, FusionStatusEntry, Attachment, LibraryItem, WebSearchSource, AutoRouteDecisionInfo, UiEnvelope, ProgressBlock, IntelligentUiConfig, ProcessStep, ProactiveInsight, ProactiveAckAction, ProactiveChannelHint, ProactiveExpandMode, ProactiveSettings, ToastItem, CompanionMessage, MemoryUsedItem, ProjectSourceItem, DeepResearchSettings, DeepResearchJob } from '../types'
import { resolveWebSearchMode } from '../lib/webSearchMode'
import { resolveUsePersonalMemory } from '../lib/personalMemory'
import { api } from '../api/client'
import i18n, { detectInitialLocale } from '../i18n'
import {
  clearAllUserDrafts,
  loadPendingTurn,
  reconcilePendingTurnWithServer,
  savePendingTurn,
  type PendingTurnSnapshot,
} from '../lib/draftPersistence'
import {
  effectivePreferredModel,
  resolveInitialModelSelection,
  hasEligibleRoute,
  type CatalogStatus,
} from '../lib/modelSelection'
import { MAX_BLOCKS, mergeUiEnvelopes } from '../lib/nexusUi'
import { bubbleContent, mergePending, newIds, pruneExpired, toastPreview } from '../lib/proactivePending'
import { StreamDraftBuffer } from '../lib/streamDraftBuffer'
import {
  isDeepResearchContextCurrent,
  isTerminalDeepResearchStatus,
  jobBelongsToConversation,
  messageFromJob,
  savePersistedJob,
  type DeepResearchContext,
} from '../lib/deepResearch'
import {
  sanitizeErrorText,
  sanitizeMessage,
  sanitizeProcessStep,
  sanitizeProcessSteps,
  sanitizeStepDetail,
  setSanitizationTranslator,
} from '../lib/sanitization'

setSanitizationTranslator((key, opts) => i18n.t(key, opts))

// ── Persistência de provedor/modelo (por usuário quando possível) ───────────

function _scopedKey(suffix: string): string {
  if (typeof window === 'undefined') return `nexuslocal_${suffix}`
  try {
    const u = localStorage.getItem('nexuslocal_user')
    const user = u ? JSON.parse(u) : null
    if (user?.id) return `nexuslocal_${user.id}_${suffix}`
  } catch {
    /* ignore */
  }
  return `nexuslocal_${suffix}`
}

function isAutoOptIn(): boolean {
  if (typeof window === 'undefined') return false
  try {
    return localStorage.getItem(_scopedKey('auto_opt_in')) === '1'
  } catch {
    return false
  }
}

let _pendingTurnPollTimer: ReturnType<typeof setTimeout> | null = null
let _pendingTurnPollReqId: string | null = null
let _pendingTurnPollAttempt = 0

const PENDING_TURN_BACKOFF_MS = [800, 1200, 2000, 3000, 5000]
const MAX_PENDING_TURN_POLL_ATTEMPTS = 25

function stopPendingTurnPolling() {
  if (_pendingTurnPollTimer !== null) {
    clearTimeout(_pendingTurnPollTimer)
    _pendingTurnPollTimer = null
  }
  _pendingTurnPollReqId = null
  _pendingTurnPollAttempt = 0
}

function setAutoOptIn(on: boolean) {
  if (typeof window === 'undefined') return
  try {
    const key = _scopedKey('auto_opt_in')
    if (on) localStorage.setItem(key, '1')
    else localStorage.removeItem(key)
  } catch {
    /* ignore */
  }
}

function readPersistedModelSelection(): {
  modelId: string | null
  providerId: string | null
} {
  if (typeof window === 'undefined') return { modelId: null, providerId: null }
  try {
    const modelId = localStorage.getItem(_scopedKey('selected_model_id'))
    const providerId = localStorage.getItem(_scopedKey('selected_provider_id'))
    // fallback legado (global)
    const rawModelId = modelId || localStorage.getItem('nexuslocal_selected_model_id')
    const rawProviderId = providerId || localStorage.getItem('nexuslocal_selected_provider_id')
    const preferred = effectivePreferredModel(rawModelId, isAutoOptIn())
    return {
      modelId: preferred,
      providerId: preferred === 'auto' ? 'auto' : preferred ? rawProviderId : null,
    }
  } catch {
    return { modelId: null, providerId: null }
  }
}

function readLastModelByProvider(): Record<string, string> {
  if (typeof window === 'undefined') return {}
  try {
    const raw =
      localStorage.getItem(_scopedKey('last_model_by_provider')) ||
      localStorage.getItem('nexuslocal_last_model_by_provider')
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

function readReasoningEffortByModel(): Record<string, string> {
  if (typeof window === 'undefined') return {}
  try {
    const raw = localStorage.getItem(_scopedKey('reasoning_effort_by_model'))
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

function persistReasoningEffortForModel(modelId: string, level: string) {
  if (typeof window === 'undefined') return
  try {
    const map = readReasoningEffortByModel()
    map[modelId] = level
    localStorage.setItem(_scopedKey('reasoning_effort_by_model'), JSON.stringify(map))
  } catch {
    /* ignore */
  }
}

function readReasoningEffortAuto(): string {
  if (typeof window === 'undefined') return 'medium'
  try {
    return localStorage.getItem(_scopedKey('reasoning_effort_auto')) || 'medium'
  } catch {
    return 'medium'
  }
}

function persistReasoningEffortAuto(level: string) {
  if (typeof window === 'undefined') return
  try {
    localStorage.setItem(_scopedKey('reasoning_effort_auto'), level)
  } catch {
    /* ignore */
  }
}

function persistModelSelection(modelId: string, providerId: string) {
  if (typeof window === 'undefined') return
  try {
    localStorage.setItem(_scopedKey('selected_model_id'), modelId)
    localStorage.setItem(_scopedKey('selected_provider_id'), providerId)
    // legado global (compat)
    localStorage.setItem('nexuslocal_selected_model_id', modelId)
    localStorage.setItem('nexuslocal_selected_provider_id', providerId)
    setAutoOptIn(modelId === 'auto')

    if (providerId && providerId !== 'auto') {
      const map = readLastModelByProvider()
      map[providerId] = modelId
      const mapJson = JSON.stringify(map)
      localStorage.setItem(_scopedKey('last_model_by_provider'), mapJson)
      localStorage.setItem('nexuslocal_last_model_by_provider', mapJson)
    }
  } catch {
    /* ignore quota / private mode */
  }
}

export type AdminTab =
  | 'general'
  | 'providers'
  | 'router'
  | 'rankings'
  | 'cache'
  | 'tools'
  | 'users'
  | 'dashboard'
  | 'memory'
  | 'proactive'
  | 'logs'

let _modelsInflightPromise: Promise<void> | null = null

/** Resolve model+provider válidos a partir da lista carregada e preferências salvas. */
function resolveModelSelection(
  models: Model[],
  preferredModelId: string | null | undefined,
  preferredProviderId: string | null | undefined
): { modelId: string | null; providerId: string | null } {
  if (!models.length) return { modelId: null, providerId: null }

  const lastByProvider = readLastModelByProvider()
  const preferred = effectivePreferredModel(preferredModelId, isAutoOptIn())

  if (preferred === 'auto') {
    return { modelId: 'auto', providerId: 'auto' }
  }

  // 1) modelo persistido/atual ainda existe
  if (preferred) {
    const found = models.find((m) => m.id === preferred)
    if (found) return { modelId: found.id, providerId: found.provider_id }
  }

  // 2) provedor persistido: último modelo daquele provedor, senão o primeiro da lista
  if (preferredProviderId && preferredProviderId !== 'auto') {
    const lastId = lastByProvider[preferredProviderId]
    if (lastId) {
      const last = models.find((m) => m.id === lastId && m.provider_id === preferredProviderId)
      if (last) return { modelId: last.id, providerId: last.provider_id }
    }
    const firstOfProv = models.find((m) => m.provider_id === preferredProviderId)
    if (firstOfProv) return { modelId: firstOfProv.id, providerId: firstOfProv.provider_id }
  }

  // 3) fallback: primeiro modelo da API (já ordenado por ranking)
  return { modelId: models[0].id, providerId: models[0].provider_id }
}

interface AppState {
  // Sidebar
  conversations: Conversation[]
  activeConversationId: string | null
  activeConversation: ConversationDetail | null
  highlightMessageId: string | null
  setHighlightMessageId: (id: string | null) => void
  sidebarOpen: boolean

  // Auth
  token: string | null
  user: { id: string; username: string; email?: string | null; phone?: string | null; role: string } | null
  setAuth: (token: string, user: { id: string; username: string; email?: string | null; phone?: string | null; role: string }) => void
  logout: () => void

  // Current chat
  messages: Message[]
  streamingContent: string
  isStreaming: boolean
  isGenerating: boolean
  activeStreamTurnId: string | null
  activeStreamConversationId: string | null
  uiLevel: 'simple' | 'intermediate' | 'advanced'
  simpleSpeed: 'fast' | 'think'
  setSimpleSpeed: (speed: 'fast' | 'think') => void
  processSteps: ProcessStep[]
  processStartedAt: number | null
  lastCacheHit: { type: string; similarity: number } | null

  // Intelligent UI (blocos nexus-ui/1 na bolha)
  /** null = ainda não carregado. Enquanto null, nada é renderizado (ausente = desligado). */
  intelligentUiConfig: IntelligentUiConfig | null
  loadIntelligentUiConfig: () => Promise<void>
  setIntelligentUiConfig: (cfg: IntelligentUiConfig | null) => void
  /** Blocos do host (`ui_progress`) recebidos durante o stream; viram parte da mensagem no finalizeStream. */
  streamingUiBlocks: UiEnvelope | null

  // Model selection
  models: Model[]
  selectedModelId: string | null
  selectedProviderId: string | null
  reasoningEffortByModel: Record<string, string>
  reasoningEffortAuto: string
  setReasoningEffortForModel: (modelId: string, level: string) => void
  setReasoningEffortAuto: (level: string) => void
  getActiveReasoningEffort: () => string | null

  // View
  view: 'chat' | 'admin' | 'conversations' | 'artifacts' | 'projects' | 'library' | 'proactive' | 'agents'
  previousView: 'chat' | 'conversations' | 'artifacts' | 'projects' | 'library' | 'proactive' | 'agents'
  theme: 'light' | 'dark' | 'system'
  chatFont: 'sans' | 'serif' | 'mono'
  locale: string
  modelSortMode: 'ranking' | 'alphabetical'
  hapticFeedback: boolean
  displayName: string
  fullName: string
  occupation: string
  customInstructions: string

  // Library state
  libraryItems: LibraryItem[]
  libraryLoading: boolean
  libraryFilter: 'all' | 'generated' | 'image' | 'document'
  librarySearch: string
  setLibraryFilter: (filter: 'all' | 'generated' | 'image' | 'document') => void
  setLibrarySearch: (search: string) => void
  loadLibrary: (filter?: 'all' | 'generated' | 'image' | 'document', search?: string) => Promise<void>
  deleteLibraryItem: (id: string) => Promise<void>

  // Cache state
  cacheStats: CacheStats | null
  cacheSettings: CacheSettings | null

  // Fusion
  fusionMode: boolean
  fusionActive: boolean
  activeFusionMessageId: string | null
  activeFusionTurnKey: string | null

  // Web Search — preferência única tipada (padrão: automática)
  webSearchMode: WebSearchMode
  setWebSearchMode: (mode: WebSearchMode) => void

  // Memória pessoal por turno — padrão legado ligado; pedidos novos congelam
  // a escolha atual e retries preservam a do pedido original. Não altera a
  // configuração global do painel de memória.
  usePersonalMemory: boolean
  setUsePersonalMemory: (enabled: boolean) => void

  // Artifacts
  activeArtifact: Artifact | null
  artifactPanelOpen: boolean
  artifactHistory: Artifact[]        // todas as versões do artifact ativo (ordenadas por version ASC)
  activeConversationArtifacts: Artifact[] // Todos os artifacts pertencentes à conversa ativa (agrupados/versão mais recente)
  allArtifacts: Artifact[]
  /** ID do último artifact cujo fetch foi disparado — usado para descartar fetches obsoletos */
  _pendingArtifactId: string | null

  // Actions
  loadConversations: (search?: string, filter?: string, page?: number, limit?: number, projectId?: string) => Promise<void>
  loadConversation: (id: string, highlightMessageId?: string | null) => Promise<void>
  startNewConversation: () => void
  loadActiveConversationArtifacts: () => Promise<void>
  favoriteConversation: (id: string) => Promise<void>
  loadAllArtifacts: (search?: string) => Promise<void>
  appendToken: (token: string, turnId?: string | null) => void
  flushStreamDraft: () => void
  clearStreamDraft: () => void
  discardStreamDraft: () => void
  beginStreamTurn: (turnId: string, conversationId: string | null) => void
  beginProcess: (thinkingTitle?: string) => void
  startProcessStep: (step: ProcessStep) => void
  updateProcessStep: (id: string, update: Partial<Pick<ProcessStep, 'detail' | 'subSteps' | 'status'>>) => void
  uiCorrectionRequested: Record<string, boolean>
  finalizeStream: (messageId: string, artifactMeta?: { id: string; type: string; title: string }, artifacts?: { id: string; type: string; title: string }[], relayUsed?: boolean, relayModel?: string | null, webSearchUsed?: boolean, webSearchQuery?: string, webSearchSources?: WebSearchSource[], wasFallback?: boolean, uiBlocks?: UiEnvelope | null, processDurationMs?: number, serverSteps?: ProcessStep[], uiErrors?: UiError[], uiDropped?: number, finalModelId?: string | null, finalModelName?: string | null, finalProviderId?: string | null, requestedModel?: string | null, servedBy?: string | null, failoverTier?: string | null, spliced?: boolean, outcome?: string, attemptCount?: number, memoryUsed?: MemoryUsedItem[], memoryNoneRelevant?: boolean, relayStatus?: string | null, projectSources?: ProjectSourceItem[]) => void
  handleUiProgress: (block: ProgressBlock) => void
  lastAutoRouteDecision: AutoRouteDecisionInfo | null
  setAutoRouteDecision: (decision: AutoRouteDecisionInfo | null) => void
  setStreaming: (v: boolean) => void
  setIsGenerating: (v: boolean) => void
  setUiLevel: (level: 'simple' | 'intermediate' | 'advanced') => void
  addUserMessage: (content: string, attachments?: Attachment[]) => void
  setConversationCreated: (id: string, title: string) => void
  setLastCacheHit: (hit: { type: string; similarity: number } | null) => void
  loadModels: () => Promise<void>
  selectModel: (modelId: string, providerId: string) => void
  /** Troca de provedor: restaura o último modelo usado nele (ou o 1º por ranking). */
  selectProvider: (providerId: string) => void
  setSidebarOpen: (v: boolean) => void
  setView: (v: 'chat' | 'admin' | 'conversations' | 'artifacts' | 'projects' | 'library' | 'proactive' | 'agents') => void
  settingsInitialTab: AdminTab | null
  openSettings: (tab?: AdminTab) => void
  closeSettings: () => void
  modelsStatus: CatalogStatus
  modelsError: string | null
  setConversationProjectTag: (id: string, projectTag: string | null) => Promise<void>
  /** Assign conversation to a first-class Project workspace (project_id FK) */
  setConversationProjectId: (id: string, projectId: string | null) => Promise<void>
  /** When set, ProjectsPanel opens assign modal for this conversation id */
  projectAssignConversationId: string | null
  setProjectAssignConversationId: (id: string | null) => void
  /** Active Projects workspace — new chats / WS turns inherit this project_id */
  activeProjectId: string | null
  setActiveProjectId: (id: string | null) => void
  /** Cached project names for breadcrumb (id → name) */
  projectNameById: Record<string, string>
  setProjectName: (id: string, name: string) => void
  setTheme: (theme: 'light' | 'dark' | 'system') => void
  syncThemeFromStorage: (theme: 'light' | 'dark' | 'system') => void
  setChatFont: (font: 'sans' | 'serif' | 'mono') => void
  setLocale: (locale: string) => void
  setModelSortMode: (mode: 'ranking' | 'alphabetical') => void
  setHapticFeedback: (v: boolean) => void
  setProfile: (profile: { displayName?: string; fullName?: string; occupation?: string; customInstructions?: string }) => void
  /** Hydrate profile from backend (page reload with existing token). */
  hydrateProfileFromServer: () => Promise<void>
  renameConversation: (id: string, title: string) => Promise<void>
  deleteConversation: (id: string) => Promise<void>
  loadCacheStats: () => Promise<void>
  loadCacheSettings: () => Promise<void>
  updateCacheSettings: (data: Partial<CacheSettings>) => Promise<void>
  setFusionMode: (v: boolean) => void
  setFusionActive: (v: boolean) => void
  setFusionStatuses: (statuses: FusionStatusEntry[], turnKey?: string | null) => void
  updateFusionStatus: (
    modelOrPayload: string | (Partial<FusionStatusEntry> & { model_id: string; status: FusionStatusEntry['status']; turn_id?: string | null }),
    status?: FusionStatusEntry['status'],
    response?: string,
    confidence?: FusionStatusEntry['confidence'],
    confidenceReason?: string | null,
    originalModelId?: string | null,
    turnKey?: string | null
  ) => void
  setFusionJudgeModelId: (id: string | null, providerId?: string | null, turnKey?: string | null) => void
  setFusionPartial: (isPartial: boolean, turnKey?: string | null) => void
  updateFusionGrounding: (status: 'checking' | 'searching' | 'done', queries?: string[], found?: boolean, turnKey?: string | null) => void
  setFusionRefinedPrompt: (prompt: string, turnKey?: string | null) => void
  setActiveArtifact: (a: Artifact | null) => void
  setArtifactPanelOpen: (open: boolean) => void
  /**
   * Carrega todas as versões (histórico) de um artifact pelo group_id.
   * Chamado automaticamente por handleArtifactEvent e ao clicar numa versão.
   */
  loadArtifactHistory: (groupId: string) => Promise<void>
  /**
   * Navega entre versões do artifact ativo sem fazer novo fetch (usa o histórico já carregado).
   */
  navigateVersion: (direction: 'prev' | 'next') => void
  /**
   * Chamado quando o WS emite evento `type: "artifact"`.
   * Faz o fetch completo e abre o painel, com proteção contra race conditions:
   * - Descarta se o usuário já trocou de conversa durante o fetch.
   * - Descarta se uma resposta mais recente já iniciou um novo fetch.
   */
  handleArtifactEvent: (event: { id: string; artifact_type: string; title: string; conv_id: string; msg_id: string }) => Promise<void>
  // Toasts empilhados (máx. 3 visíveis) — ver App.tsx <Toast />
  toasts: ToastItem[]
  showToast: (message: string, type?: ToastItem['type'], options?: { title?: string; action?: ToastItem['action']; durationMs?: number; id?: string }) => void
  hideToast: (id?: string) => void
  isOnline: boolean
  setIsOnline: (online: boolean) => void
  lastUserMessage: ChatRequest | null
  setLastUserMessage: (request: ChatRequest | null) => void
  pendingTurn: PendingTurnSnapshot | null
  setPendingTurn: (snapshot: PendingTurnSnapshot | null) => void
  clearPendingTurnState: () => void
  schedulePendingTurnPoll: (requestId: string) => void
  reconcilePendingTurn: () => Promise<void>

  // ── Pesquisa aprofundada (04B) ───────────────────────────────────────────
  /** Config efetiva do servidor; `null` = ainda não carregado (menu oculto). */
  deepResearchSettings: DeepResearchSettings | null
  loadDeepResearchSettings: () => Promise<void>
  setDeepResearchSettings: (cfg: DeepResearchSettings | null) => void
  /** Insere o cartão do relatório (terminal) sem duplicar por job id. */
  insertDeepResearchMessage: (message: Message) => void
  /**
   * Reabre relatórios duráveis da conversa: busca os jobs persistidos locais
   * vinculados a ela e insere os terminais ainda ausentes (uma vez por job).
   */
  ensureDeepResearchCards: (conversationId: string | null) => Promise<void>

  // ── Assistente proativo (F2) ─────────────────────────────────────────────
  /** Status transitório ("pesquisando…") da conversa em pesquisa. */
  proactiveStatus: { conversation_id: string; stage: string } | null
  /** Conversas com insight proativo não visto (badge ✦ na sidebar). */
  conversationsWithInsight: Record<string, true>
  /** Insights inline aguardando momento calmo (sem streaming/digitação). */
  pendingInlineInsights: ProactiveInsight[]
  /** F3: fila de insights prontos ainda não entregues (≤ 3, nunca vencidos) — cartão/toast/badge. */
  pendingInsights: ProactiveInsight[]
  /** Texto a ser pré-preenchido no composer (ex.: "Quero saber mais"). */
  composerPrefill: string | null
  setComposerPrefill: (text: string | null) => void
  noteTyping: () => void
  handleProactiveStatus: (evt: { conversation_id: string; stage: string }) => void
  handleProactiveInsight: (evt: { insight: ProactiveInsight; channel_hint?: ProactiveChannelHint }) => void
  /** `proactive_pending` (WS) ou `GET /pending` (boot): funde, marca badges e avisa uma vez. */
  handleProactivePending: (evt: { insights: ProactiveInsight[] }, opts?: { quiet?: boolean }) => void
  loadPendingInsights: () => Promise<void>
  prunePendingInsights: () => void
  /** "Abrir conversa" no cartão: vai à origem; a presença faz o backend entregar a bolha. */
  openPendingInsight: (insightId: string) => Promise<void>
  /** "Dispensar" no cartão: ack `dismissed` + some da fila (não apaga no servidor). */
  dismissPendingInsight: (insightId: string) => Promise<void>
  /** "Me conta aqui": `new_chat` cria a conversa iniciada pela IA; `same` só pré-preenche. */
  expandProactiveInsight: (insightId: string, mode: ProactiveExpandMode) => Promise<void>
  flushPendingInlineInsights: () => void
  ackProactiveInsight: (insightId: string, action: ProactiveAckAction, opts?: { silent?: boolean }) => Promise<void>
  pauseProactive: () => Promise<void>
  /** F4.3.3 — preferências do usuário (fonte: servidor), hidratadas no boot. */
  proactiveSettings: ProactiveSettings | null
  loadProactiveSettings: () => Promise<ProactiveSettings | null>
  updateProactiveSettings: (
    patch: Parameters<typeof api.updateProactiveSettings>[0],
    opts?: { silent?: boolean },
  ) => Promise<ProactiveSettings | null>
  unblockProactiveTopic: (topicHash: string) => Promise<boolean>
  markProactiveOnboardingSeen: () => Promise<void>
  addErrorMessage: (content: string) => void
  handleImagePending: (event: { conversation_id: string; message_id: string; task_id: string; prompt: string }) => void
  handleImageReady: (event: { conversation_id: string; message_id: string; task_id: string; attachment: Attachment }) => void
  handleImageFailed: (event: { conversation_id: string; message_id: string; task_id: string; error: string }) => void
  // Companion Modal ("conversa curta entre amigos" + artefato)
  proactiveCompanionOpen: boolean
  proactiveCompanionInsight: ProactiveInsight | null
  proactiveCompanionMessages: CompanionMessage[]
  isCompanionSending: boolean
  openProactiveCompanion: (insight: ProactiveInsight, initialPrompt?: string) => void
  closeProactiveCompanion: () => void
  sendProactiveCompanionMessage: (text: string) => Promise<void>
}

// ── Assistente proativo: estado efêmero fora do store ──────────────────────
const PROACTIVE_TYPING_GUARD_MS = 3000
const PROACTIVE_STATUS_TTL_MS = 60_000
let _proactiveLastTypingAt = 0
let _proactiveFlushTimer: ReturnType<typeof setTimeout> | null = null
let _proactiveStatusTimer: ReturnType<typeof setTimeout> | null = null
const _proactiveAcked = new Set<string>()
/** Pendentes já anunciados (toast/cartão) — nunca avisar duas vezes o mesmo insight. */
const _proactiveAnnounced = new Set<string>()
let _proactiveExpanding: string | null = null

function proactiveMessageFromInsight(insight: ProactiveInsight): Message {
  // Prefixo §3.4 no idioma do insight (ao vivo × "enquanto você estava fora") — espelha o backend
  return {
    id: insight.message_id || `proactive-${insight.id}`,
    role: 'assistant',
    kind: 'proactive',
    content: bubbleContent(insight),
    created_at: insight.created_at || new Date().toISOString(),
    proactive_insight_id: insight.id,
    insight: { ...insight, status: insight.status || 'delivered' },
    web_search_sources: (insight.sources || []).map((src) => ({ title: src.title, url: src.url })),
  }
}

function _proactiveAppendMessage(insight: ProactiveInsight) {
  const state = useStore.getState()
  const exists = state.messages.some(
    (m) => m.proactive_insight_id === insight.id || (insight.message_id && m.id === insight.message_id)
  )
  if (exists) return
  useStore.setState((s) => ({ messages: [...s.messages, proactiveMessageFromInsight(insight)] }))
}

function _proactiveNotifyElsewhere(insight: ProactiveInsight) {
  const store = useStore.getState()
  useStore.setState((s) => ({
    conversationsWithInsight: { ...s.conversationsWithInsight, [insight.conversation_id]: true },
  }))
  const message = toastPreview(insight.text || '')
  store.showToast(message, 'proactive', {
    id: `proactive-${insight.id}`,
    title: i18n.t('proactive.toastTitle', { topic: insight.topic }),
    durationMs: 8000,
    action: {
      label: i18n.t('proactive.toastView'),
      onClick: () => {
        const st = useStore.getState()
        st.hideToast(`proactive-${insight.id}`)
        if (st.view !== 'chat') st.setView('chat')
        void st.loadConversation(insight.conversation_id)
      },
    },
  })
}

/** Substitui o bloco de mesmo id ou acrescenta até o teto de blocos (spec §5, `ui_progress`). */
function upsertUiBlock(env: UiEnvelope | null, block: ProgressBlock): UiEnvelope {
  const blocks = [...(env?.blocks ?? [])]
  const idx = blocks.findIndex((b) => b.id === block.id)
  if (idx >= 0) blocks[idx] = block
  else if (blocks.length < MAX_BLOCKS) blocks.push(block)
  return { v: 1, blocks }
}


export const useStore = create<AppState>((set, get) => {
  let loadConversationSeq = 0

  const streamBuffer = new StreamDraftBuffer({
    onCommit: (content, turnId) => {
      set((s) => {
        if (turnId && s.activeStreamTurnId && s.activeStreamTurnId !== turnId) {
          return {}
        }
        return { streamingContent: s.streamingContent + content }
      })
    },
  })

  const flushPendingStreamTokens = () => {
    streamBuffer.flushSync()
  }

  const discardPendingStreamTokens = () => {
    streamBuffer.discard()
  }

  const resetStreamDraftState = () => {
    streamBuffer.resetTurn()
    return {
      streamingContent: '',
      streamingUiBlocks: null,
      isStreaming: false,
      isGenerating: false,
      fusionActive: false,
      activeFusionMessageId: null as string | null,
      activeFusionTurnKey: null as string | null,
      processSteps: [] as ProcessStep[],
      processStartedAt: null as number | null,
      lastAutoRouteDecision: null as AutoRouteDecisionInfo | null,
      activeStreamTurnId: null as string | null,
      activeStreamConversationId: null as string | null,
    }
  }

  return ({
  token: typeof window !== 'undefined' ? localStorage.getItem('nexuslocal_token') : null,
  user: typeof window !== 'undefined' ? (() => {
    try {
      const u = localStorage.getItem('nexuslocal_user')
      return u ? JSON.parse(u) : null
    } catch {
      return null
    }
  })() : null,
  setAuth: (token, user) => {
    localStorage.setItem('nexuslocal_token', token)
    localStorage.setItem('nexuslocal_user', JSON.stringify(user))

    // Remove legacy GLOBAL profile keys (pre-multi-user). They used to leak
    // occupation/company from user A into a new account B on register/login.
    localStorage.removeItem('nexuslocal_display_name')
    localStorage.removeItem('nexuslocal_full_name')
    localStorage.removeItem('nexuslocal_occupation')
    localStorage.removeItem('nexuslocal_custom_instructions')

    const userId = user?.id || ''
    const username = user?.username || ''
    const formattedUsername = username
      ? username.charAt(0).toUpperCase() + username.slice(1)
      : ''

    // ONLY per-user keys — never fall back to global localStorage.
    const cachedDisplay = localStorage.getItem(`nexuslocal_${userId}_display_name`) || ''
    const cachedFull = localStorage.getItem(`nexuslocal_${userId}_full_name`) || ''
    const cachedOcc = localStorage.getItem(`nexuslocal_${userId}_occupation`) || ''
    const cachedInstr = localStorage.getItem(`nexuslocal_${userId}_custom_instructions`) || ''

    // UI fallback: username only (not occupation / custom instructions)
    const displayName = cachedDisplay || formattedUsername
    const fullName = cachedFull || ''
    const occupation = cachedOcc
    const customInstructions = cachedInstr

    set({ token, user, displayName, fullName, occupation, customInstructions })

    // Hydrate from backend. Migrate localStorage → server only for THIS userId keys.
    api.getUserProfile()
      .then(async (p) => {
        const serverHasData = !!(
          (p.display_name && p.display_name.trim()) ||
          (p.full_name && p.full_name.trim()) ||
          (p.occupation && p.occupation.trim()) ||
          (p.custom_instructions && p.custom_instructions.trim())
        )
        if (serverHasData) {
          const dn = p.display_name || displayName
          const fn = p.full_name || fullName
          const occ = p.occupation || occupation
          const ci = p.custom_instructions || customInstructions
          localStorage.setItem(`nexuslocal_${userId}_display_name`, dn)
          localStorage.setItem(`nexuslocal_${userId}_full_name`, fn)
          localStorage.setItem(`nexuslocal_${userId}_occupation`, occ)
          localStorage.setItem(`nexuslocal_${userId}_custom_instructions`, ci)
          set({ displayName: dn, fullName: fn, occupation: occ, customInstructions: ci })
        } else if (cachedDisplay || cachedFull || cachedOcc || cachedInstr) {
          // Only push keys that already belonged to this userId (re-login same browser)
          await api.saveUserProfile({
            display_name: cachedDisplay || formattedUsername,
            full_name: cachedFull,
            occupation: cachedOcc,
            custom_instructions: cachedInstr,
          })
        }
      })
      .catch((err) => console.warn('[profile] hydrate failed', err))
  },
  logout: () => {
    loadConversationSeq += 1
    stopPendingTurnPolling()
    clearAllUserDrafts(get().user?.id)
    const cleanDraft = resetStreamDraftState()
    localStorage.removeItem('nexuslocal_token')
    localStorage.removeItem('nexuslocal_user')
    // Legacy global keys (must not survive for the next account)
    localStorage.removeItem('nexuslocal_display_name')
    localStorage.removeItem('nexuslocal_full_name')
    localStorage.removeItem('nexuslocal_occupation')
    localStorage.removeItem('nexuslocal_custom_instructions')
    set({
      ...cleanDraft,
      token: null,
      user: null,
      conversations: [],
      activeConversationId: null,
      activeConversation: null,
      highlightMessageId: null,
      messages: [],
      pendingTurn: null,
      lastUserMessage: null,
      uiCorrectionRequested: {},
      activeArtifact: null,
      artifactPanelOpen: false,
      displayName: '',
      fullName: '',
      occupation: '',
      customInstructions: '',
      reasoningEffortByModel: {},
      reasoningEffortAuto: 'medium',
      models: [],
      modelsStatus: 'idle',
      modelsError: null,
      selectedModelId: null,
      selectedProviderId: null,
      settingsInitialTab: null,
    })
  },

  conversations: [],
  activeConversationId: null,
  activeConversation: null,
  highlightMessageId: null,
  setHighlightMessageId: (id) => set({ highlightMessageId: id }),
  sidebarOpen: typeof window !== 'undefined' ? window.innerWidth > 768 : true,
  messages: [],
  streamingContent: '',
  activeStreamTurnId: null,
  activeStreamConversationId: null,
  isStreaming: false,
  isGenerating: false,
  uiLevel: (typeof window !== 'undefined' ? (localStorage.getItem('nexuslocal_ui_level') as 'simple' | 'intermediate' | 'advanced') : null) || 'simple',
  simpleSpeed: (typeof window !== 'undefined' ? (localStorage.getItem('nexuslocal_simple_speed') as 'fast' | 'think') : null) || 'fast',
  processSteps: [],
  processStartedAt: null,
  lastCacheHit: null,
  toasts: [],
  isOnline: typeof window !== 'undefined' ? navigator.onLine : true,
  lastUserMessage: null,
  pendingTurn: typeof window !== 'undefined' ? (() => {
    try {
      const u = localStorage.getItem('nexuslocal_user')
      const parsed = u ? JSON.parse(u) : null
      return parsed?.id ? loadPendingTurn(parsed.id) : null
    } catch {
      return null
    }
  })() : null,
  proactiveStatus: null,
  conversationsWithInsight: {},
  pendingInlineInsights: [],
  pendingInsights: [],
  proactiveSettings: null,
  composerPrefill: null,
  intelligentUiConfig: null,
  deepResearchSettings: null,
  streamingUiBlocks: null,
  models: [],
  modelsStatus: 'idle',
  modelsError: null,
  selectedModelId: typeof window !== 'undefined' ? readPersistedModelSelection().modelId : null,
  selectedProviderId: typeof window !== 'undefined' ? readPersistedModelSelection().providerId : null,
  reasoningEffortByModel: typeof window !== 'undefined' ? readReasoningEffortByModel() : {},
  reasoningEffortAuto: typeof window !== 'undefined' ? readReasoningEffortAuto() : 'medium',
  view: 'chat',
  previousView: 'chat',
  settingsInitialTab: null,
  theme: (typeof window !== 'undefined' ? localStorage.getItem('nexuslocal_theme') as 'light' | 'dark' | 'system' : null) || 'system',
  chatFont: (typeof window !== 'undefined' ? localStorage.getItem('nexuslocal_chat_font') as 'sans' | 'serif' | 'mono' : null) || 'sans',
  locale: typeof window !== 'undefined' ? detectInitialLocale() : 'en-US',
  modelSortMode: (typeof window !== 'undefined' ? localStorage.getItem('nexuslocal_model_sort_mode') as 'ranking' | 'alphabetical' : null) || 'ranking',
  hapticFeedback: typeof window !== 'undefined' ? localStorage.getItem('nexuslocal_haptic_feedback') === 'true' : false,
  displayName: (typeof window !== 'undefined' ? (() => {
    try {
      const u = localStorage.getItem('nexuslocal_user')
      const user = u ? JSON.parse(u) : null
      if (user) {
        return localStorage.getItem(`nexuslocal_${user.id}_display_name`) ||
               (user.username ? user.username.charAt(0).toUpperCase() + user.username.slice(1) : '')
      }
    } catch {}
    return ''
  })() : null) || '',
  fullName: (typeof window !== 'undefined' ? (() => {
    try {
      const u = localStorage.getItem('nexuslocal_user')
      const user = u ? JSON.parse(u) : null
      if (user) {
        return localStorage.getItem(`nexuslocal_${user.id}_full_name`) || ''
      }
    } catch {}
    return ''
  })() : null) || '',
  occupation: (typeof window !== 'undefined' ? (() => {
    try {
      const u = localStorage.getItem('nexuslocal_user')
      const user = u ? JSON.parse(u) : null
      if (user) {
        return localStorage.getItem(`nexuslocal_${user.id}_occupation`) || ''
      }
    } catch {}
    return ''
  })() : null) || '',
  customInstructions: (typeof window !== 'undefined' ? (() => {
    try {
      const u = localStorage.getItem('nexuslocal_user')
      const user = u ? JSON.parse(u) : null
      if (user) {
        return localStorage.getItem(`nexuslocal_${user.id}_custom_instructions`) || ''
      }
    } catch {}
    return ''
  })() : null) || '',
  cacheStats: null,
  cacheSettings: null,
  fusionMode: false,
  fusionActive: false,
  activeFusionMessageId: null,
  activeFusionTurnKey: null,
  webSearchMode: 'auto',
  usePersonalMemory: true,
  activeArtifact: null,
  artifactPanelOpen: false,
  artifactHistory: [],
  activeConversationArtifacts: [],
  allArtifacts: [],
  _pendingArtifactId: null,
  proactiveCompanionOpen: false,
  proactiveCompanionInsight: null,
  proactiveCompanionMessages: [],
  isCompanionSending: false,
  libraryItems: [],
  libraryLoading: false,
  libraryFilter: 'all',
  librarySearch: '',
  projectAssignConversationId: null,
  activeProjectId: null,
  projectNameById: {},

  loadConversations: async (search?: string, filter?: string, page?: number, limit?: number, projectId?: string) => {
    const conversations = await api.getConversations(search, filter, page, limit, projectId)
    set((s) => {
      const nextNames = { ...s.projectNameById }
      let changed = false
      for (const c of conversations) {
        if (c.project_id && c.project_name && nextNames[c.project_id] !== c.project_name) {
          nextNames[c.project_id] = c.project_name
          changed = true
        }
      }
      return changed ? { conversations, projectNameById: nextNames } : { conversations }
    })
  },

  loadConversation: async (id: string, highlightMessageId?: string | null) => {
    const seq = ++loadConversationSeq
    const conv = await api.getConversation(id)
    // Ignora respostas fora de ordem se outra conversa foi solicitada depois
    if (seq !== loadConversationSeq) return
    const cleanDraft = resetStreamDraftState()
    const uid = get().user?.id
    const serverPending = conv.pending_turn
    set((s) => {
      // Abrir a conversa limpa o badge ✦ de insight não visto
      const { [id]: _seen, ...restBadges } = s.conversationsWithInsight
      void _seen
      const nextProjectNames =
        conv.project_id && conv.project_name
          ? { ...s.projectNameById, [conv.project_id]: conv.project_name }
          : s.projectNameById
      let nextPending = s.pendingTurn
      if (serverPending && serverPending.status !== 'completed' && serverPending.request_id) {
        const sameReq = s.pendingTurn?.request.request_id === serverPending.request_id
        const partialFromServer = serverPending.partial_content || ''
        const existingPartial = sameReq ? (s.pendingTurn?.partialContent || '') : ''
        const bestPartial = partialFromServer.length >= existingPartial.length ? partialFromServer : existingPartial
        // Pedido reconstruído do servidor: reaproveita o modo gravado no aceite
        // (retries não podem trocar a escolha do pedido original).
        const reconstructedMode = resolveWebSearchMode(serverPending)
        // Memória pessoal: escolha explícita do servidor vence a cópia local;
        // sem valor gravado, vale o snapshot do mesmo pedido (ou o padrão ligado).
        const reconstructedUseMemory = resolveUsePersonalMemory(
          serverPending,
          sameReq ? s.pendingTurn?.request : null,
        )
        nextPending = {
          request: sameReq && s.pendingTurn ? { ...s.pendingTurn.request, use_memory: reconstructedUseMemory } : {
            request_id: serverPending.request_id,
            conversation_id: id,
            message: serverPending.user_message || '',
            model_id: serverPending.model_id || s.selectedModelId || 'auto',
            provider_id: serverPending.provider_id || s.selectedProviderId || 'auto',
            fusion: false,
            web_search: reconstructedMode === 'on',
            web_search_mode: reconstructedMode,
            use_memory: reconstructedUseMemory,
            project_id: serverPending.project_id || conv.project_id || undefined,
            project_context_debug: false,
            client_timezone_offset: new Date().getTimezoneOffset(),
          },
          userDisplayText: serverPending.user_message || s.pendingTurn?.userDisplayText,
          conversationId: id,
          projectId: serverPending.project_id || conv.project_id || null,
          userMessageId: serverPending.user_message_id ?? null,
          status: (serverPending.status === 'stopped' || serverPending.status === 'failed' || serverPending.status === 'incomplete' || serverPending.status === 'streaming')
            ? serverPending.status
            : 'streaming',
          partialContent: bestPartial,
          errorMessage: serverPending.error_message ?? null,
          updatedAt: Date.now(),
        }
        if (uid) savePendingTurn(uid, nextPending)
      } else if (s.pendingTurn?.conversationId === id && serverPending === null && s.pendingTurn.status !== 'sending') {
        nextPending = null
        if (uid) savePendingTurn(uid, null)
      }
      return {
        ...cleanDraft,
        activeConversationId: id,
        activeConversation: conv,
        highlightMessageId: highlightMessageId ?? null,
        projectNameById: nextProjectNames,
        messages: (conv.messages || []).map(sanitizeMessage),
        pendingTurn: nextPending,
        activeArtifact: null,
        artifactPanelOpen: false,
        artifactHistory: [],
        activeConversationArtifacts: [],
        _pendingArtifactId: null,
        view: 'chat',
        // Keep RAG context when opening a chat that belongs to a project
        activeProjectId: conv.project_id || null,
        conversationsWithInsight: restBadges,
        proactiveStatus: s.proactiveStatus && s.proactiveStatus.conversation_id === id ? s.proactiveStatus : null,
        composerPrefill: null,
      }
    })
    // Puxa a lista de artifacts da conversa em segundo plano
    get().loadActiveConversationArtifacts()
    const activePending = get().pendingTurn
    if (
      activePending &&
      activePending.conversationId === id &&
      (activePending.status === 'streaming' || activePending.status === 'sending') &&
      activePending.request?.request_id
    ) {
      get().schedulePendingTurnPoll(activePending.request.request_id)
    } else if (!activePending || activePending.conversationId !== id) {
      stopPendingTurnPolling()
    }
  },

  startNewConversation: () => {
    loadConversationSeq += 1
    stopPendingTurnPolling()
    const cleanDraft = resetStreamDraftState()
    set({
      ...cleanDraft,
      activeConversationId: null,
      activeConversation: null,
      highlightMessageId: null,
      messages: [],
      activeArtifact: null,
      artifactPanelOpen: false,
      artifactHistory: [],
      activeConversationArtifacts: [],
      _pendingArtifactId: null,
      view: 'chat',
      // Leaving explicit project context unless user opens a project chat again
      activeProjectId: null,
      proactiveStatus: null,
      composerPrefill: null,
    })
  },

  addUserMessage: (content: string, attachments?: Attachment[]) => {
    const { selectedModelId, models } = get()
    const activeModel = models.find((m) => m.id === selectedModelId)
    const msg: Message = {
      id: `tmp-${Date.now()}`,
      role: 'user',
      content,
      created_at: new Date().toISOString(),
      model_id: selectedModelId ?? undefined,
      model_display_name: activeModel?.display_name,
      provider: activeModel?.provider_name,
      attachments,
    }
    set((s) => ({ messages: [...s.messages, msg] }))
  },

  addErrorMessage: (content: string) => {
    const { selectedModelId } = get()
    const msg: Message = {
      id: `err-${Date.now()}`,
      role: 'error',
      content: sanitizeErrorText(content),
      model_id: selectedModelId ?? undefined,
    }
    set((s) => ({
      messages: [...s.messages, msg],
      isStreaming: false,
    }))
  },

  showToast: (message, type = 'info', options) => {
    const id = options?.id || `toast-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
    const durationMs = options?.durationMs ?? (type === 'proactive' ? 8000 : 5000)
    const item: ToastItem = { id, message, type, title: options?.title, action: options?.action }
    set((s) => {
      const next = [...s.toasts.filter((t) => t.id !== id), item]
      // Mantém no máximo 3 toasts visíveis (descarta os mais antigos)
      return { toasts: next.slice(-3) }
    })
    setTimeout(() => get().hideToast(id), durationMs)
  },

  hideToast: (id) => set((s) => ({ toasts: id ? s.toasts.filter((t) => t.id !== id) : [] })),

  setIsOnline: (online) => set({ isOnline: online }),
  setLastUserMessage: (msg) => set({ lastUserMessage: msg }),
  setPendingTurn: (snapshot) => {
    savePendingTurn(get().user?.id, snapshot)
    set({ pendingTurn: snapshot })
  },
  clearPendingTurnState: () => {
    stopPendingTurnPolling()
    savePendingTurn(get().user?.id, null)
    set({ pendingTurn: null })
  },
  // ── Pesquisa aprofundada (04B) ───────────────────────────────────────────
  setDeepResearchSettings: (cfg) => set({ deepResearchSettings: cfg }),
  loadDeepResearchSettings: async () => {
    try {
      const cfg = await api.getDeepResearchSettings()
      set({ deepResearchSettings: cfg })
    } catch {
      /* network errors leave state unchanged; menu stays hidden */
    }
  },
  insertDeepResearchMessage: (message) => {
    const state = get()
    const exists = state.messages.some(
      (m) => m.deep_research_job_id === message.deep_research_job_id || m.id === message.id,
    )
    if (exists) return
    set((s) => ({ messages: [...s.messages, message] }))
  },
  ensureDeepResearchCards: async (conversationId) => {
    const uid = get().user?.id
    if (!uid || !conversationId) return
    // Contexto capturado antes da consulta: se conta/conversa/projeto mudar
    // enquanto aguarda, a resposta atrasada é descartada (nunca entra no
    // histórico errado).
    const convProjectOf = (convId: string | null | undefined): string | null | undefined => {
      if (!convId) return undefined
      const s = get()
      const conv =
        s.activeConversation?.id === convId
          ? s.activeConversation
          : s.conversations.find((c) => c.id === convId)
      return conv ? (conv.project_id ?? null) : undefined
    }
    const expected: DeepResearchContext = {
      userId: uid,
      conversationId,
      projectId: convProjectOf(conversationId),
    }
    let jobs: DeepResearchJob[]
    try {
      // Fonte durável é o servidor: reabre mesmo com localStorage vazio.
      jobs = await api.listDeepResearchConversationPlans(conversationId)
    } catch {
      /* 404 (outra conta/conversa) ou rede: nada a inserir, sem ruído */
      return
    }
    const st = get()
    if (
      !isDeepResearchContextCurrent(expected, {
        userId: st.user?.id ?? null,
        conversationId: st.activeConversationId,
        projectId: convProjectOf(st.activeConversationId),
      })
    ) {
      return
    }
    // Projeto atual da conversa (estado já pós-resposta): se a conversa foi
    // movida/desvinculada durante a consulta, o cartão não é reinserido.
    const conversationProjectId = convProjectOf(conversationId)
    // Servidor devolve mais recentes primeiro; a conversa lê em ordem cronológica.
    const ordered = [...jobs].reverse()
    for (const job of ordered) {
      // Semeia a referência local (retomada/menu neste navegador);
      // a listagem do servidor continua sendo a fonte do histórico.
      savePersistedJob(uid, {
        id: job.id,
        conversation_id: job.conversation_id,
        project_id: job.project_id,
      })
    }
    const desired = ordered.filter(
      (job) =>
        isTerminalDeepResearchStatus(job.status) &&
        jobBelongsToConversation(job, conversationId, conversationProjectId),
    )
    const desiredIds = new Set(desired.map((job) => job.id))
    // Reconciliação: a listagem autorizada é a fonte da verdade para os cartões
    // de pesquisa. Resposta bem-sucedida (inclusive vazia []) remove cartões
    // obsoletos/duplicados; mensagens normais são preservadas. Falha de rede/404
    // cai no catch acima e não toca na tela.
    const drJobIdOf = (m: Message): string | null =>
      m.deep_research_job_id ??
      (m.id.startsWith('deep-research-') ? m.id.slice('deep-research-'.length) : null)
    const currentMessages = get().messages
    const keptIds = new Set<string>()
    const reconciled = currentMessages.filter((m) => {
      if (m.kind !== 'deep_research' && !m.deep_research_job_id) return true
      const jobId = drJobIdOf(m)
      if (!jobId || !desiredIds.has(jobId) || keptIds.has(jobId)) return false
      keptIds.add(jobId)
      return true
    })
    if (reconciled.length !== currentMessages.length) {
      set({ messages: reconciled })
    }
    for (const job of desired) {
      if (!keptIds.has(job.id)) {
        get().insertDeepResearchMessage(messageFromJob(job))
      }
    }
  },

  schedulePendingTurnPoll: (requestId: string) => {
    if (typeof window === 'undefined' || !requestId) return
    if (_pendingTurnPollReqId !== requestId) {
      stopPendingTurnPolling()
      _pendingTurnPollReqId = requestId
      _pendingTurnPollAttempt = 0
    }
    if (_pendingTurnPollTimer !== null) return
    if (_pendingTurnPollAttempt >= MAX_PENDING_TURN_POLL_ATTEMPTS) {
      stopPendingTurnPolling()
      return
    }
    const delay =
      PENDING_TURN_BACKOFF_MS[Math.min(_pendingTurnPollAttempt, PENDING_TURN_BACKOFF_MS.length - 1)]
    _pendingTurnPollAttempt += 1
    _pendingTurnPollTimer = setTimeout(() => {
      _pendingTurnPollTimer = null
      const st = get()
      const cur = st.pendingTurn
      if (
        !st.user?.id ||
        !cur ||
        cur.request?.request_id !== requestId ||
        st.isStreaming ||
        st.isGenerating
      ) {
        stopPendingTurnPolling()
        return
      }
      if (
        cur.conversationId &&
        st.activeConversationId &&
        st.activeConversationId !== cur.conversationId
      ) {
        stopPendingTurnPolling()
        return
      }
      void st.reconcilePendingTurn()
    }, delay)
  },
  reconcilePendingTurn: async () => {
    const uid = get().user?.id
    if (!uid) return
    const initialPending = get().pendingTurn
    const snap = initialPending || loadPendingTurn(uid)
    if (!snap || !snap.request?.request_id) return
    if (get().isStreaming || get().isGenerating) return
    try {
      const serverStatus = await api.getTurnStatus(snap.request.request_id)
      if (get().user?.id !== uid || get().pendingTurn !== initialPending) return
      const outcome = reconcilePendingTurnWithServer(snap, serverStatus)
      if (outcome.action === 'completed_reload') {
        stopPendingTurnPolling()
        savePendingTurn(uid, null)
        set({ pendingTurn: null, lastUserMessage: null })
        if (outcome.conversationId) {
          const activeId = get().activeConversationId
          if (!activeId || activeId === outcome.conversationId) {
            await get().loadConversation(outcome.conversationId)
          }
          void get().loadConversations()
        }
        return
      }
      if (snap.status === 'failed' && (outcome.status === 'streaming' || !serverStatus?.found)) {
        // Mesmo preservando o snapshot falho para retry, a escolha explícita do
        // servidor corrige a cópia local divergente do pedido original.
        if (serverStatus?.found) {
          const correctedSnap: PendingTurnSnapshot = {
            ...snap,
            request: { ...snap.request, use_memory: outcome.useMemory },
            updatedAt: Date.now(),
          }
          savePendingTurn(uid, correctedSnap)
          set({ pendingTurn: correctedSnap, lastUserMessage: correctedSnap.request })
        }
        return
      }
      const nextSnap: PendingTurnSnapshot = {
        ...snap,
        conversationId: outcome.conversationId,
        userMessageId: serverStatus.user_message_id ?? snap.userMessageId ?? null,
        status: outcome.status,
        partialContent: outcome.partialContent,
        errorMessage: outcome.errorMessage ?? null,
        request: {
          ...snap.request,
          conversation_id: outcome.conversationId,
          use_memory: outcome.useMemory,
        },
        updatedAt: Date.now(),
      }
      savePendingTurn(uid, nextSnap)
      set({
        pendingTurn: nextSnap,
        lastUserMessage: nextSnap.request,
      })
      if (outcome.conversationId && !get().activeConversationId) {
        await get().loadConversation(outcome.conversationId)
      }
      if (outcome.status === 'streaming') {
        get().schedulePendingTurnPoll(snap.request.request_id)
      } else {
        stopPendingTurnPolling()
      }
    } catch {
      /* backend indisponível no boot — preserva snapshot local e mantém retry se estava streaming */
      if (snap.status === 'streaming' && get().user?.id === uid && get().pendingTurn === initialPending) {
        get().schedulePendingTurnPoll(snap.request.request_id)
      }
    }
  },

  // ── Assistente proativo (F2) ─────────────────────────────────────────────
  setComposerPrefill: (text) => set({ composerPrefill: text }),
  noteTyping: () => {
    _proactiveLastTypingAt = Date.now()
  },
  handleProactiveStatus: ({ conversation_id, stage }) => {
    set({ proactiveStatus: { conversation_id, stage } })
    // Falha silenciosa no backend não pode deixar o indicador preso
    if (_proactiveStatusTimer) clearTimeout(_proactiveStatusTimer)
    _proactiveStatusTimer = setTimeout(() => {
      _proactiveStatusTimer = null
      const cur = get().proactiveStatus
      if (cur && cur.conversation_id === conversation_id) set({ proactiveStatus: null })
    }, PROACTIVE_STATUS_TTL_MS)
  },
  handleProactiveInsight: ({ insight, channel_hint }) => {
    if (!insight || !insight.id) return
    const { activeConversationId, view, proactiveStatus } = get()
    if (proactiveStatus && proactiveStatus.conversation_id === insight.conversation_id) {
      set({ proactiveStatus: null })
    }
    // Entregue (inline/pending_inline) ⇒ deixa de ser pendente em todas as abas
    if (get().pendingInsights.some((p) => p.id === insight.id)) {
      set((s) => ({ pendingInsights: s.pendingInsights.filter((p) => p.id !== insight.id) }))
      get().hideToast(`proactive-pending-${insight.id}`)
    }
    const isOpenHere = view === 'chat' && !!activeConversationId && activeConversationId === insight.conversation_id
    if (isOpenHere && channel_hint !== 'pending') {
      // Inline — mas só em momento calmo (sem streaming / digitação recente)
      set((s) => ({
        pendingInlineInsights: s.pendingInlineInsights.some((p) => p.id === insight.id)
          ? s.pendingInlineInsights
          : [...s.pendingInlineInsights, insight],
      }))
      get().flushPendingInlineInsights()
      return
    }
    _proactiveNotifyElsewhere(insight)
  },
  handleProactivePending: ({ insights }, opts) => {
    const now = Date.now()
    const before = get().pendingInsights
    const after = mergePending(before, Array.isArray(insights) ? insights : [], now)
    const fresh = newIds(before, after).filter((id) => !_proactiveAnnounced.has(id))
    for (const id of fresh) _proactiveAnnounced.add(id)
    const badges: Record<string, true> = {}
    for (const i of after) badges[i.conversation_id] = true
    set((s) => ({
      pendingInsights: after,
      conversationsWithInsight: { ...s.conversationsWithInsight, ...badges },
    }))
    if (fresh.length === 0 || opts?.quiet) return

    const { view, activeConversationId } = get()
    const atHome = view === 'chat' && !activeConversationId
    if (atHome) return // o cartão de boas-vindas já mostra

    const items = after.filter((i) => fresh.includes(i.id))
    if (items.length === 1) {
      const only = items[0]
      get().showToast(toastPreview(only.text || ''), 'proactive', {
        id: `proactive-pending-${only.id}`,
        title: i18n.t('proactive.toastTitle', { topic: only.topic }),
        durationMs: 8000,
        action: {
          label: i18n.t('proactive.toastView'),
          onClick: () => {
            const st = useStore.getState()
            st.hideToast(`proactive-pending-${only.id}`)
            void st.openPendingInsight(only.id)
          },
        },
      })
      return
    }
    // Vários de uma vez ⇒ um único toast agrupado que leva à tela inicial (cartão)
    const toastId = `proactive-pending-group-${items.map((i) => i.id).join('.')}`
    get().showToast(items.map((i) => i.topic).join(' · '), 'proactive', {
      id: toastId,
      title: i18n.t('proactive.toastGrouped', { count: items.length }),
      durationMs: 10000,
      action: {
        label: i18n.t('proactive.toastView'),
        onClick: () => {
          const st = useStore.getState()
          st.hideToast(toastId)
          st.startNewConversation()
        },
      },
    })
  },
  loadPendingInsights: async () => {
    try {
      const res = await api.getProactivePending()
      get().handleProactivePending({ insights: res.insights || [] })
    } catch (e) {
      console.warn('[proactive] pendentes indisponíveis:', e)
    }
  },
  prunePendingInsights: () => {
    const cur = get().pendingInsights
    const next = pruneExpired(cur, Date.now())
    if (next !== cur) set({ pendingInsights: next })
  },
  openPendingInsight: async (insightId) => {
    const item = get().pendingInsights.find((p) => p.id === insightId)
    if (!item) return
    const st = get()
    if (st.view !== 'chat') st.setView('chat')
    // Na origem, a presença dispara a entrega inline (prefixo "enquanto você estava fora")
    await st.loadConversation(item.conversation_id)
  },
  dismissPendingInsight: async (insightId) => {
    const item = get().pendingInsights.find((p) => p.id === insightId)
    set((s) => ({ pendingInsights: s.pendingInsights.filter((p) => p.id !== insightId) }))
    if (item) {
      set((s) => {
        const stillPending = s.pendingInsights.some((p) => p.conversation_id === item.conversation_id)
        if (stillPending) return {}
        const { [item.conversation_id]: _gone, ...rest } = s.conversationsWithInsight
        void _gone
        return { conversationsWithInsight: rest }
      })
    }
    await get().ackProactiveInsight(insightId, 'dismissed', { silent: true })
  },
  expandProactiveInsight: async (insightId, mode) => {
    if (_proactiveExpanding === insightId) return
    _proactiveExpanding = insightId
    try {
      const result = await api.expandProactiveInsight(insightId, mode)
      set((s) => ({ pendingInsights: s.pendingInsights.filter((p) => p.id !== insightId) }))
      get().hideToast(`proactive-pending-${insightId}`)
      const st = get()
      if (st.view !== 'chat') st.setView('chat')
      if (mode === 'same') {
        await st.loadConversation(result.conversation_id)
        if (result.prefill) get().setComposerPrefill(result.prefill)
        return
      }
      await st.loadConversation(result.conversation_id)
      // A conversa nova precisa aparecer na sidebar (com o marcador ✦ de origem)
      void get().loadConversations()
    } catch (e) {
      console.warn('[proactive] expand falhou:', e)
      get().showToast(i18n.t('proactive.expandError'), 'error')
    } finally {
      _proactiveExpanding = null
    }
  },
  flushPendingInlineInsights: () => {
    const { pendingInlineInsights, isStreaming, fusionActive, activeConversationId, view } = get()
    if (pendingInlineInsights.length === 0) return
    const sinceTyping = Date.now() - _proactiveLastTypingAt
    const busy = isStreaming || fusionActive
    if (busy || sinceTyping < PROACTIVE_TYPING_GUARD_MS) {
      if (_proactiveFlushTimer) clearTimeout(_proactiveFlushTimer)
      const delay = busy ? 1000 : Math.max(250, PROACTIVE_TYPING_GUARD_MS - sinceTyping + 50)
      _proactiveFlushTimer = setTimeout(() => {
        _proactiveFlushTimer = null
        get().flushPendingInlineInsights()
      }, delay)
      return
    }
    set({ pendingInlineInsights: [] })
    for (const insight of pendingInlineInsights) {
      const stillHere = view === 'chat' && activeConversationId === insight.conversation_id
      if (stillHere) {
        _proactiveAppendMessage(insight)
      } else {
        // Usuário trocou de conversa enquanto esperávamos → toast + badge
        _proactiveNotifyElsewhere(insight)
      }
    }
  },
  ackProactiveInsight: async (insightId, action, opts) => {
    const key = `${insightId}:${action}`
    if (_proactiveAcked.has(key)) return
    _proactiveAcked.add(key)
    let result: Awaited<ReturnType<typeof api.ackProactiveInsight>> | null = null
    try {
      result = await api.ackProactiveInsight(insightId, action)
    } catch (e) {
      _proactiveAcked.delete(key)
      if (!opts?.silent) console.warn('[proactive] ack falhou:', e)
      if (action !== 'seen' && action !== 'know_more') get().showToast(i18n.t('proactive.ackError'), 'error')
      return
    }
    if (action !== 'know_more') {
      set((s) => ({
        messages: s.messages.map((m) =>
          m.proactive_insight_id === insightId || m.insight?.id === insightId
            ? { ...m, insight: m.insight ? { ...m.insight, status: action } : m.insight }
            : m
        ),
      }))
    }
    if (action === 'blocked' && !opts?.silent) {
      // F4.3.2 — efeito imediato + "Desfazer" (DELETE /blocklist/{hash} reabre a bolha)
      const topicHash = result?.topic_hash || null
      const toastId = `proactive-blocked-${insightId}`
      get().showToast(i18n.t('proactive.blockedToast'), 'info', {
        id: toastId,
        durationMs: 8000,
        action: topicHash
          ? {
              label: i18n.t('proactive.undo'),
              onClick: () => {
                get().hideToast(toastId)
                _proactiveAcked.delete(key)
                void get().unblockProactiveTopic(topicHash)
              },
            }
          : undefined,
      })
      void get().loadProactiveSettings()
    }
  },
  pauseProactive: async () => {
    try {
      const settings = await api.updateProactiveSettings({ enabled: false })
      set({ proactiveSettings: settings, pendingInsights: [] })
      const toastId = 'proactive-paused'
      get().showToast(i18n.t('proactive.pausedToast'), 'info', {
        id: toastId,
        durationMs: 8000,
        action: {
          label: i18n.t('proactive.reactivate'),
          onClick: () => {
            get().hideToast(toastId)
            void get().updateProactiveSettings({ enabled: true })
          },
        },
      })
    } catch (e) {
      console.warn('[proactive] pausar falhou:', e)
      get().showToast(i18n.t('proactive.ackError'), 'error')
    }
  },
  loadProactiveSettings: async () => {
    try {
      const settings = await api.getProactiveSettings()
      set({ proactiveSettings: settings })
      return settings
    } catch (e) {
      console.warn('[proactive] settings indisponíveis:', e)
      return null
    }
  },
  updateProactiveSettings: async (patch, opts) => {
    try {
      const settings = await api.updateProactiveSettings(patch)
      set((s) => ({
        proactiveSettings: settings,
        // desligar limpa a fila local; o servidor já expirou as pendências
        pendingInsights: settings.enabled ? s.pendingInsights : [],
      }))
      if (!opts?.silent && patch.enabled === true) {
        get().showToast(i18n.t('proactive.enabledToast'), 'success', { durationMs: 6000 })
      }
      return settings
    } catch (e) {
      console.warn('[proactive] salvar preferências falhou:', e)
      if (!opts?.silent) get().showToast(i18n.t('proactive.ackError'), 'error')
      return null
    }
  },
  unblockProactiveTopic: async (topicHash) => {
    try {
      const res = await api.unblockProactiveTopic(topicHash)
      const restored = new Set(res.restored_insight_ids || [])
      set((s) => ({
        proactiveSettings: s.proactiveSettings
          ? {
              ...s.proactiveSettings,
              blocked_topics: (s.proactiveSettings.blocked_topics || []).filter((b) => b.topic_hash !== topicHash),
            }
          : s.proactiveSettings,
        messages: restored.size
          ? s.messages.map((m) =>
              m.insight && restored.has(m.insight.id) ? { ...m, insight: { ...m.insight, status: 'seen' } } : m
            )
          : s.messages,
      }))
      for (const id of restored) _proactiveAcked.delete(`${id}:blocked`)
      get().showToast(i18n.t('proactive.unblockedToast'), 'success', { durationMs: 4000 })
      return true
    } catch (e) {
      console.warn('[proactive] desbloquear falhou:', e)
      get().showToast(i18n.t('proactive.ackError'), 'error')
      return false
    }
  },
  markProactiveOnboardingSeen: async () => {
    try {
      const res = await api.markProactiveOnboardingSeen()
      set((s) => ({
        proactiveSettings: s.proactiveSettings
          ? { ...s.proactiveSettings, onboarding_seen_at: res.onboarding_seen_at, onboarding_eligible: false }
          : s.proactiveSettings,
      }))
    } catch (e) {
      console.warn('[proactive] onboarding-seen falhou:', e)
    }
  },

  openProactiveCompanion: (insight, initialPrompt) => {
    if (insight.id) {
      void get().ackProactiveInsight(insight.id, 'know_more', { silent: true })
    }
    const initialGreeting = insight.text || ''
    const initialMessages: CompanionMessage[] = []
    if (initialGreeting) {
      initialMessages.push({
        id: `greeting-${insight.id}`,
        role: 'assistant',
        content: initialGreeting,
        created_at: new Date().toISOString(),
        artifact: insight.artifact_id
          ? {
              id: insight.artifact_id,
              title: insight.artifact_title || insight.topic,
              content: insight.artifact_content || '',
              version: 1,
            }
          : null,
      })
    }
    set({
      proactiveCompanionOpen: true,
      proactiveCompanionInsight: insight,
      proactiveCompanionMessages: initialMessages,
      isCompanionSending: false,
    })
    if (initialPrompt && initialPrompt.trim()) {
      void get().sendProactiveCompanionMessage(initialPrompt.trim())
    }
  },

  closeProactiveCompanion: () => {
    set({ proactiveCompanionOpen: false })
  },

  sendProactiveCompanionMessage: async (text: string) => {
    const { proactiveCompanionInsight, proactiveCompanionMessages, isCompanionSending } = get()
    if (!proactiveCompanionInsight || isCompanionSending || !text.trim()) return

    const userMsg: CompanionMessage = {
      id: `user-${Date.now()}`,
      role: 'user',
      content: text.trim(),
      created_at: new Date().toISOString(),
    }

    const updatedMessages = [...proactiveCompanionMessages, userMsg]
    set({
      proactiveCompanionMessages: updatedMessages,
      isCompanionSending: true,
    })

    try {
      const history = updatedMessages
        .slice(0, -1)
        .map((m) => ({ role: m.role, content: m.content }))

      const res = await api.chatProactiveCompanion(
        proactiveCompanionInsight.id,
        userMsg.content,
        history,
      )

      const assistantMsg: CompanionMessage = {
        id: `lumi-${Date.now()}`,
        role: 'assistant',
        content: res.reply,
        created_at: new Date().toISOString(),
        artifact: res.artifact || undefined,
      }

      set((s) => ({
        proactiveCompanionMessages: [...s.proactiveCompanionMessages, assistantMsg],
        proactiveCompanionInsight:
          res.artifact && s.proactiveCompanionInsight
            ? {
                ...s.proactiveCompanionInsight,
                artifact_id: res.artifact.id,
                artifact_title: res.artifact.title,
                artifact_content: res.artifact.content,
              }
            : s.proactiveCompanionInsight,
      }))

      if (res.artifact) {
        void get().loadActiveConversationArtifacts()
      }
    } catch (e) {
      console.error('[proactive] companion chat falhou:', e)
      const errorMsg: CompanionMessage = {
        id: `err-${Date.now()}`,
        role: 'assistant',
        content: 'Tive uma pequena instabilidade para processar sua pergunta agora, mas você ainda pode visualizar todas as pesquisas no artefato!',
        created_at: new Date().toISOString(),
      }
      set((s) => ({
        proactiveCompanionMessages: [...s.proactiveCompanionMessages, errorMsg],
      }))
    } finally {
      set({ isCompanionSending: false })
    }
  },

  handleImagePending: (event) => {
    const anyEvt = event as any
    const convId = event.conversation_id || anyEvt.conv_id
    const msgId = event.message_id || anyEvt.msg_id
    const { activeConversationId, messages } = get()
    if (convId && convId !== activeConversationId) return

    const existing = messages.find((m) => m.id === msgId)
    if (existing) return

    const msg: Message = {
      id: msgId,
      role: 'assistant',
      content: `🎨 Gerando imagem: "${event.prompt}"...`,
      created_at: new Date().toISOString(),
      provider: 'cloudflare',
      model_display_name: 'Flux 1 Schnell',
    }
    set((s) => ({
      messages: [...s.messages, msg],
    }))
  },

  handleImageReady: (event) => {
    const anyEvt = event as any
    const convId = event.conversation_id || anyEvt.conv_id
    const msgId = event.message_id || anyEvt.msg_id

    // Redireciona caso chegue evento com status de falha
    if (anyEvt.status === 'failed') {
      get().handleImageFailed({
        conversation_id: convId,
        message_id: msgId,
        task_id: event.task_id,
        error: anyEvt.error || 'Falha na geração da imagem',
      })
      return
    }

    const { activeConversationId, messages } = get()
    if (convId && convId !== activeConversationId) {
      get().showToast('Imagem gerada com sucesso!', 'success')
      return
    }

    const rawAtt = event.attachment || anyEvt.attachment
    const att: Attachment = rawAtt || {
      id: anyEvt.attachment_id || `att_${Date.now()}`,
      filename: 'image.jpg',
      mime_type: 'image/jpeg',
      file_type: 'image',
      size_bytes: 0,
      file_url: anyEvt.file_url || anyEvt.url || '',
    }

    const updated = messages.map((m) => {
      if (m.id === msgId) {
        const atts = m.attachments || []
        const hasAtt = atts.some((a) => a.id === att.id)
        const newAtts = hasAtt ? atts : [...atts, att]
        const cleanContent = m.content.startsWith('🎨 Gerando imagem:') ? '' : m.content
        return {
          ...m,
          content: cleanContent,
          attachments: newAtts,
        }
      }
      return m
    })

    const exists = messages.some((m) => m.id === msgId)
    if (!exists) {
      const newMsg: Message = {
        id: msgId,
        role: 'assistant',
        content: '',
        created_at: new Date().toISOString(),
        provider: 'cloudflare',
        model_display_name: 'Flux 1 Schnell',
        attachments: [att],
      }
      set((s) => ({ messages: [...s.messages, newMsg] }))
    } else {
      set({ messages: updated })
    }

    get().showToast('Imagem gerada com sucesso!', 'success')
    if (get().view === 'library') {
      get().loadLibrary()
    }
  },

  handleImageFailed: (event) => {
    const anyEvt = event as any
    const convId = event.conversation_id || anyEvt.conv_id
    const msgId = event.message_id || anyEvt.msg_id
    const errorText = event.error || anyEvt.error || 'Erro na geração de imagem'
    const { activeConversationId, messages } = get()

    if (!convId || convId === activeConversationId) {
      const updated = messages.map((m) => {
        if (m.id === msgId) {
          return {
            ...m,
            content: `⚠️ Falha ao gerar imagem: ${errorText}`,
          }
        }
        return m
      })
      set({ messages: updated })
    }
    get().showToast(`Falha na geração da imagem: ${errorText}`, 'error')
  },

  setConversationCreated: (id: string, title: string) => {
    set((s) => {
      const project_id = s.activeProjectId || null
      return {
        activeConversationId: id,
        activeConversation: {
          id,
          title,
          message_count: 0,
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
          project_id,
          messages: s.messages,
        },
        conversations: [
          {
            id,
            title,
            message_count: 0,
            created_at: new Date().toISOString(),
            updated_at: new Date().toISOString(),
            project_id,
          },
          ...s.conversations.filter((conversation) => conversation.id !== id),
        ],
      }
    })
  },

  beginStreamTurn: (turnId: string, conversationId: string | null) => {
    stopPendingTurnPolling()
    streamBuffer.bindTurn(turnId)
    set({
      streamingContent: '',
      streamingUiBlocks: null,
      isStreaming: false,
      isGenerating: true,
      fusionActive: false,
      activeFusionMessageId: null,
      activeFusionTurnKey: null,
      processSteps: [],
      processStartedAt: null,
      lastAutoRouteDecision: null,
      activeStreamTurnId: turnId,
      activeStreamConversationId: conversationId,
    })
  },

  appendToken: (token: string, turnId?: string | null) => {
    if (!token) return
    streamBuffer.append(token, turnId)
  },

  flushStreamDraft: () => {
    flushPendingStreamTokens()
  },

  clearStreamDraft: () => {
    discardPendingStreamTokens()
    set({ streamingContent: '', streamingUiBlocks: null })
  },

  discardStreamDraft: () => {
    set(resetStreamDraftState())
  },

  beginProcess: (thinkingTitle = 'Thinking') => {
    set((s) => {
      const thinkStep = { id: 'thinking', type: 'think' as const, title: thinkingTitle, status: 'running' as const }
      const already = s.processSteps.some((step) => step.id === 'thinking')
      const processSteps = already
        ? s.processSteps.map((step) => step.id === 'thinking' ? { ...step, ...thinkStep } : step)
        : [...s.processSteps, thinkStep]
      return {
        isStreaming: true,
        processSteps,
        processStartedAt: s.processStartedAt ?? Date.now(),
      }
    })
  },

  startProcessStep: (step: ProcessStep) => {
    const sanitized = sanitizeProcessStep(step)
    set((s) => {
      let current = s.processSteps
      // Se este é um passo de pesquisa específico por consulta (não sintético) e já existe o passo sintético 'web-search',
      // descarta o sintético para unificar na etapa real por consulta (T3.3)
      if (sanitized.type === 'search' && sanitized.id !== 'web-search') {
        current = current.filter((item) => item.id !== 'web-search')
      }
      const steps = current.some((item) => item.id === sanitized.id)
        ? current.map((item) => item.id === sanitized.id ? { ...item, ...sanitized } : item)
        : [...current, sanitized]
      return {
        isStreaming: true,
        isGenerating: false,
        processStartedAt: s.processStartedAt ?? Date.now(),
        processSteps: steps,
      }
    })
  },

  updateProcessStep: (id, update) => {
    const sanitizedUpdate = {
      ...update,
      detail: update.detail !== undefined ? (update.detail ? sanitizeStepDetail(update.detail) : '') : undefined,
    }
    set((s) => ({
      processSteps: s.processSteps.map((step) => step.id === id ? { ...step, ...sanitizedUpdate } : step),
    }))
  },

  uiCorrectionRequested: {},
  finalizeStream: (
    messageId: string,
    artifactMeta?: { id: string; type: string; title: string },
    artifacts?: { id: string; type: string; title: string }[],
    relayUsed?: boolean,
    relayModel?: string | null,
    webSearchUsed?: boolean,
    webSearchQuery?: string,
    webSearchSources?: WebSearchSource[],
    wasFallback?: boolean,
    uiBlocks?: UiEnvelope | null,
    processDurationMs?: number,
    serverSteps?: ProcessStep[],
    uiErrors?: UiError[],
    uiDropped?: number,
    finalModelId?: string | null,
    finalModelName?: string | null,
    finalProviderId?: string | null,
    requestedModel?: string | null,
    servedBy?: string | null,
    failoverTier?: string | null,
    spliced?: boolean,
    outcome?: string,
    attemptCount?: number,
    memoryUsed?: MemoryUsedItem[],
    memoryNoneRelevant?: boolean,
    relayStatus?: string | null,
    projectSources?: ProjectSourceItem[]
  ) => {
    flushPendingStreamTokens()
    const { streamingContent, selectedModelId, models, lastAutoRouteDecision, processSteps, processStartedAt, streamingUiBlocks } = get()
    const resolvedModelId = lastAutoRouteDecision?.chosen_model_id || selectedModelId
    const activeModel = models.find((m) => m.id === resolvedModelId)
    const clientSteps = processSteps
    const clientHasSearch = clientSteps.some((step) => step.type === 'search' || step.type === 'navigate')
    const rawSteps = clientHasSearch || !serverSteps?.length
      ? (serverSteps?.length ? [...serverSteps, ...clientSteps] : clientSteps)
      : [...serverSteps, ...clientSteps.filter((step) => step.type === 'think')]

    // Se existirem passos de busca específicos por consulta, descarta o passo sintético 'web-search' (T3.3)
    const hasSpecificSearch = rawSteps.some((s) => s.type === 'search' && s.id !== 'web-search')
    const filteredRawSteps = hasSpecificSearch
      ? rawSteps.filter((s) => s.id !== 'web-search')
      : rawSteps

    // Deduplica os passos pelo id de forma estrita para evitar duplicações na UI
    const seenStepIds = new Set<string>()
    const baseSteps: ProcessStep[] = []
    for (const step of filteredRawSteps) {
      if (!seenStepIds.has(step.id)) {
        seenStepIds.add(step.id)
        baseSteps.push(step)
      }
    }

    // Preserva estados de falha, timeout e ausência de resultados (T3.3)
    // Passos que permaneceram em 'running' ao final do turno (ex: busca/leitura abortada por timeout)
    // NUNCA são convertidos em 'completed' ✓
    const completedSteps = baseSteps.map((step) => {
      const sanitized = sanitizeProcessStep(step)
      if (sanitized.status === 'failed') return sanitized
      if (sanitized.status === 'running') {
        if (sanitized.id === 'thinking' || sanitized.type === 'think') {
          return { ...sanitized, status: 'completed' as const }
        }
        return { ...sanitized, status: 'failed' as const }
      }
      return sanitized
    })
    if (webSearchSources?.length) {
      const existingUrls = new Set(
        completedSteps.filter((s) => s.type === 'navigate' && s.detail).map((s) => s.detail)
      )
      webSearchSources.forEach((source, index) => {
        if (!existingUrls.has(source.url)) {
          completedSteps.push({
            id: `source-${index}-${messageId}`,
            type: 'navigate' as const,
            title: source.title || source.url,
            detail: source.url,
            status: 'completed' as const,
          })
        }
      })
    }

    // Determina o modelo que efetivamente atendeu a resposta (T3.2)
    const effectiveServedModelId = finalModelId || servedBy || resolvedModelId || undefined
    const matchedModel = effectiveServedModelId ? models.find((m) => m.id === effectiveServedModelId) : undefined
    const effectiveModelName =
      finalModelName ||
      matchedModel?.display_name ||
      lastAutoRouteDecision?.chosen_model_name ||
      activeModel?.display_name ||
      effectiveServedModelId
    const effectiveProvider =
      finalProviderId ||
      matchedModel?.provider_name ||
      lastAutoRouteDecision?.provider_id ||
      activeModel?.provider_name ||
      (effectiveServedModelId && effectiveServedModelId.includes('/') ? effectiveServedModelId.split('/')[0] : undefined)

    const msg: Message = {
      id: messageId,
      role: 'assistant',
      content: streamingContent,
      // O badge deve apontar o modelo que RESpondeu. Após failover o backend
      // envia finalModel* (pós-failover); sem eles usa o modelo resolvido/solicitado.
      model_id: effectiveServedModelId,
      created_at: new Date().toISOString(),
      model_display_name: effectiveModelName,
      provider: effectiveProvider,
      relay_used: relayUsed,
      relay_model: relayModel,
      relay_status: relayStatus ?? undefined,
      memory_used: memoryUsed ?? undefined,
      memory_none_relevant: memoryNoneRelevant ?? undefined,
      project_sources: projectSources ?? undefined,
      turn_status: 'completed',
      web_search_used: webSearchUsed,
      web_search_query: webSearchQuery,
      web_search_sources: webSearchSources,
      process_steps: completedSteps,
      process_duration_ms: processDurationMs ?? (processStartedAt ? Date.now() - processStartedAt : undefined),
      was_fallback: wasFallback,
      requested_model: requestedModel ?? undefined,
      served_by: effectiveServedModelId,
      failover_tier: failoverTier ?? undefined,
      spliced: spliced ?? false,
      outcome: outcome ?? 'success',
      attempt_count: attemptCount ?? 1,
      auto_route: lastAutoRouteDecision,
      ui_errors: uiErrors,
      ui_dropped: uiDropped,
      // Blocos do host (ui_progress) primeiro, depois os do modelo; teto de 6, id único
      ui_blocks: mergeUiEnvelopes(streamingUiBlocks, uiBlocks),
      // Popula os metadados do artifact no objeto de mensagem para que o badge seja exibido
      ...(artifactMeta
        ? { artifact_id: artifactMeta.id, artifact_type: artifactMeta.type, artifact_title: artifactMeta.title }
        : {}),
      artifacts: artifacts || (artifactMeta ? [artifactMeta] : []),
    }
    streamBuffer.resetTurn()
    stopPendingTurnPolling()
    savePendingTurn(get().user?.id, null)
    set((s) => ({
      messages: s.messages.some((message) => message.id === messageId) ? s.messages : [...s.messages, msg],
      streamingContent: '',
      streamingUiBlocks: null,
      isStreaming: false,
      isGenerating: false,
      fusionActive: false,
      activeFusionMessageId: null,
      activeFusionTurnKey: null,
      processSteps: [],
      processStartedAt: null,
      lastAutoRouteDecision: null,
      activeStreamTurnId: null,
      activeStreamConversationId: null,
      pendingTurn: null,
    }))
  },

  handleUiProgress: (block: ProgressBlock) => {
    set((s) => {
      // Durante o stream a mensagem do assistente ainda não existe em `messages`
      // (a última é a do usuário): o bloco do host fica num buffer próprio e é
      // mesclado no finalizeStream. Fora do stream, atualiza a última mensagem
      // do assistente — nunca uma bolha do usuário.
      if (s.isStreaming) {
        return { streamingUiBlocks: upsertUiBlock(s.streamingUiBlocks, block) }
      }
      const msgs = [...s.messages]
      for (let i = msgs.length - 1; i >= 0; i--) {
        if (msgs[i].role !== 'assistant') continue
        msgs[i] = { ...msgs[i], ui_blocks: upsertUiBlock(msgs[i].ui_blocks ?? null, block) }
        return { messages: msgs }
      }
      return {}
    })
  },

  lastAutoRouteDecision: null,
  setAutoRouteDecision: (decision: AutoRouteDecisionInfo | null) => set({ lastAutoRouteDecision: decision }),

  setStreaming: (v: boolean) => set((s) => ({
    isStreaming: v,
    ...(v ? {} : { processSteps: s.processSteps.map((step) => step.status === 'running' ? { ...step, status: 'failed' as const } : step), processStartedAt: null }),
  })),
  setIsGenerating: (v: boolean) => set({ isGenerating: v }),
  setUiLevel: (level) => {
    localStorage.setItem('nexuslocal_ui_level', level)
    set({ uiLevel: level })
    if (level === 'simple') {
      const s = get()
      if (hasEligibleRoute(s.models) || s.modelsStatus === 'idle' || s.modelsStatus === 'loading') {
        get().selectModel('auto', 'auto')
      }
      const sp = s.simpleSpeed || 'fast'
      get().setReasoningEffortAuto(sp === 'fast' ? 'low' : 'high')
      if (s.modelsStatus === 'idle') {
        void get().loadModels()
      }
    }
  },
  setSimpleSpeed: (speed) => {
    localStorage.setItem('nexuslocal_simple_speed', speed)
    set({ simpleSpeed: speed })
    const s = get()
    if (hasEligibleRoute(s.models) || s.modelsStatus === 'idle' || s.modelsStatus === 'loading') {
      get().selectModel('auto', 'auto')
    }
    get().setReasoningEffortAuto(speed === 'fast' ? 'low' : 'high')
  },

  setLastCacheHit: (hit) => set({ lastCacheHit: hit }),

  loadIntelligentUiConfig: async () => {
    try {
      const cfg = await api.getIntelligentUiConfig()
      set({ intelligentUiConfig: cfg })
    } catch {
      // Backend antigo ou erro de rede: trata como desligado (ausente = falso).
      set({ intelligentUiConfig: { enabled: false, image_hosts: [], allow_private_http: false, source: 'default' } })
    }
  },
  setIntelligentUiConfig: (cfg) => set({ intelligentUiConfig: cfg }),

  loadModels: async () => {
    if (_modelsInflightPromise) {
      return _modelsInflightPromise
    }
    const run = async () => {
      set({ modelsStatus: 'loading', modelsError: null })
      try {
        const models = await api.getModels()
        const s = get()
        const catalogStatus: CatalogStatus = models.length > 0 ? 'ready' : 'empty'
        const resolved = resolveInitialModelSelection({
          models,
          catalogStatus,
          uiLevel: s.uiLevel,
          preferredModelId: s.selectedModelId,
          preferredProviderId: s.selectedProviderId,
          lastByProvider: readLastModelByProvider(),
          autoOptIn: isAutoOptIn(),
        })
        set({
          models,
          modelsStatus: catalogStatus,
          modelsError: null,
          selectedModelId: resolved.modelId,
          selectedProviderId: resolved.providerId,
        })
        if (resolved.modelId && resolved.providerId) {
          persistModelSelection(resolved.modelId, resolved.providerId)
        }
      } catch (err: unknown) {
        const detail =
          (err && typeof err === 'object' && 'detail' in err && typeof (err as any).detail === 'string' && (err as any).detail) ||
          (err instanceof Error ? err.message : null) ||
          'catalog_error'
        const hasLoadedModels = get().models.length > 0
        set({
          modelsStatus: 'error',
          modelsError: detail,
          ...(hasLoadedModels ? {} : { selectedModelId: null, selectedProviderId: null }),
        })
      } finally {
        _modelsInflightPromise = null
      }
    }
    _modelsInflightPromise = run()
    return _modelsInflightPromise
  },

  selectModel: (modelId: string, providerId: string) => {
    set({ selectedModelId: modelId, selectedProviderId: providerId })
    persistModelSelection(modelId, providerId)
  },

  setReasoningEffortForModel: (modelId: string, level: string) => {
    persistReasoningEffortForModel(modelId, level)
    set((s) => ({
      reasoningEffortByModel: {
        ...s.reasoningEffortByModel,
        [modelId]: level,
      },
    }))
  },

  setReasoningEffortAuto: (level: string) => {
    persistReasoningEffortAuto(level)
    set({ reasoningEffortAuto: level })
  },

  getActiveReasoningEffort: () => {
    const { selectedModelId, models, reasoningEffortByModel, reasoningEffortAuto } = get()
    if (selectedModelId === 'auto') {
      return reasoningEffortAuto || 'medium'
    }
    if (!selectedModelId) return null
    const model = models.find((m) => m.id === selectedModelId)
    if (!model) return null
    const ctrl = model.reasoning_control
    if (!ctrl || ctrl === 'none' || ctrl === 'always_on') {
      return null
    }
    const saved = reasoningEffortByModel[model.id]
    if (saved && model.reasoning_levels && model.reasoning_levels.includes(saved)) {
      return saved
    }
    if (model.reasoning_default) {
      return model.reasoning_default
    }
    if (model.reasoning_levels && model.reasoning_levels.length > 0) {
      return model.reasoning_levels[0]
    }
    return null
  },

  selectProvider: (providerId: string) => {
    const { models } = get()
    const resolved = resolveModelSelection(models, null, providerId)
    if (resolved.modelId && resolved.providerId) {
      set({
        selectedModelId: resolved.modelId,
        selectedProviderId: resolved.providerId,
      })
      persistModelSelection(resolved.modelId, resolved.providerId)
    }
  },

  setSidebarOpen: (v: boolean) => {
    // Ao fechar, solta o focus preso dentro da sidebar: no mobile o <aside>
    // recebe inert + aria-hidden no commit seguinte, e focus em descendente
    // dispara o aviso do Chrome "Blocked aria-hidden ... descendant retained focus".
    if (!v) {
      const active = document.activeElement
      if (active instanceof HTMLElement && active.closest('.sidebar')) active.blur()
    }
    set({ sidebarOpen: v })
  },
  setView: (v: 'chat' | 'admin' | 'conversations' | 'artifacts' | 'projects' | 'library' | 'proactive' | 'agents') => {
    const current = get().view
    if (current !== 'admin' && v === 'admin') {
      set({ previousView: current, view: v })
    } else {
      set({ view: v })
    }
  },
  openSettings: (tab) => {
    const current = get().view
    set({
      previousView: current !== 'admin' ? current : get().previousView,
      view: 'admin',
      settingsInitialTab: tab || 'general',
    })
  },
  closeSettings: () => {
    const prev = get().previousView || 'chat'
    set({ view: prev, settingsInitialTab: null })
  },
  setLibraryFilter: (filter) => {
    set({ libraryFilter: filter })
    get().loadLibrary(filter, get().librarySearch)
  },
  setLibrarySearch: (search) => {
    set({ librarySearch: search })
    get().loadLibrary(get().libraryFilter, search)
  },
  loadLibrary: async (filter, search) => {
    const f = filter !== undefined ? filter : get().libraryFilter
    const s = search !== undefined ? search : get().librarySearch
    set({ libraryLoading: true })
    try {
      const res = await api.getLibraryItems(f, s)
      set({ libraryItems: res.items || [], libraryLoading: false })
    } catch (err) {
      console.error('Failed to load library:', err)
      set({ libraryLoading: false })
    }
  },
  deleteLibraryItem: async (id: string) => {
    try {
      await api.deleteLibraryItem(id)
      set((s) => ({
        libraryItems: s.libraryItems.filter((item) => item.id !== id),
      }))
      get().showToast('Item excluído da biblioteca', 'info')
    } catch (err) {
      console.error('Failed to delete library item:', err)
      get().showToast('Erro ao excluir item', 'error')
    }
  },
  setProjectAssignConversationId: (id) => set({ projectAssignConversationId: id }),
  setActiveProjectId: (id) => {
    // Avoid notify/re-render loops when the same project is set again
    if (get().activeProjectId === id) return
    set({ activeProjectId: id })
  },

  setConversationProjectTag: async (id, projectTag) => {
    const cleaned = projectTag?.trim().toLowerCase().replace(/\s+/g, '-') || null
    await api.updateConversation(id, { project_tag: cleaned })
    set((s) => ({
      conversations: s.conversations.map((c) =>
        c.id === id ? { ...c, project_tag: cleaned } : c
      ),
      activeConversation:
        s.activeConversation?.id === id
          ? { ...s.activeConversation, project_tag: cleaned }
          : s.activeConversation,
    }))
  },

  setConversationProjectId: async (id, projectId) => {
    const pid = projectId?.trim() || null
    await api.updateConversation(id, { project_id: pid })
    const isActiveConversation =
      get().activeConversationId === id || get().activeConversation?.id === id
    set((s) => ({
      conversations: s.conversations.map((c) =>
        c.id === id ? { ...c, project_id: pid } : c
      ),
      activeConversation:
        s.activeConversation?.id === id
          ? { ...s.activeConversation, project_id: pid }
          : s.activeConversation,
      // Keep RAG context if assigning the open chat
      activeProjectId:
        s.activeConversationId === id || s.activeConversation?.id === id
          ? pid
          : s.activeProjectId,
      // Conversa aberta: cartões de pesquisa gravados em outro projeto saem da
      // tela já (mensagens normais/streaming preservados). O relatório continua
      // acessível avulso pelo painel (ref local + GET por ID do dono).
      ...(isActiveConversation
        ? {
            messages: s.messages.filter(
              (m) => !(m.kind === 'deep_research' && (m.deep_research?.project_id ?? null) !== pid),
            ),
          }
        : {}),
    }))
    // Atualiza a lista pelo servidor (reconciliação completa dos cartões).
    if (isActiveConversation) {
      void get().ensureDeepResearchCards(id)
    }
  },

  setProjectName: (id, name) =>
    set((s) => ({
      projectNameById: { ...s.projectNameById, [id]: name },
    })),
  setTheme: (theme) => {
    localStorage.setItem('nexuslocal_theme', theme)
    set({ theme })
  },
  syncThemeFromStorage: (theme) => {
    set({ theme })
  },
  setChatFont: (chatFont) => {
    localStorage.setItem('nexuslocal_chat_font', chatFont)
    set({ chatFont })
  },
  setLocale: (locale) => {
    // Persistence is handled by `i18n.changeLocale` (single write path).
    set({ locale })
  },
  setModelSortMode: (modelSortMode) => {
    localStorage.setItem('nexuslocal_model_sort_mode', modelSortMode)
    set({ modelSortMode })
  },
  setHapticFeedback: (v) => {
    localStorage.setItem('nexuslocal_haptic_feedback', String(v))
    set({ hapticFeedback: v })
    if (v && typeof navigator !== 'undefined' && navigator.vibrate) {
      try {
        navigator.vibrate(15)
      } catch (e) {
        console.warn('Vibration not supported or blocked:', e)
      }
    }
  },
  setProfile: (profile) => {
    const { user } = get()
    const userId = user?.id || ''
    if (profile.displayName !== undefined) localStorage.setItem(`nexuslocal_${userId}_display_name`, profile.displayName)
    if (profile.fullName !== undefined) localStorage.setItem(`nexuslocal_${userId}_full_name`, profile.fullName)
    if (profile.occupation !== undefined) localStorage.setItem(`nexuslocal_${userId}_occupation`, profile.occupation)
    if (profile.customInstructions !== undefined) localStorage.setItem(`nexuslocal_${userId}_custom_instructions`, profile.customInstructions)
    set((s) => ({
      displayName: profile.displayName !== undefined ? profile.displayName : s.displayName,
      fullName: profile.fullName !== undefined ? profile.fullName : s.fullName,
      occupation: profile.occupation !== undefined ? profile.occupation : s.occupation,
      customInstructions: profile.customInstructions !== undefined ? profile.customInstructions : s.customInstructions,
    }))
    // Phase A+: persist to backend (fire-and-forget; local state already updated)
    const payload: Record<string, string> = {}
    if (profile.displayName !== undefined) payload.display_name = profile.displayName
    if (profile.fullName !== undefined) payload.full_name = profile.fullName
    if (profile.occupation !== undefined) payload.occupation = profile.occupation
    if (profile.customInstructions !== undefined) payload.custom_instructions = profile.customInstructions
    if (Object.keys(payload).length > 0) {
      api.saveUserProfile(payload).catch((err) => console.warn('[profile] save failed', err))
    }
  },

  hydrateProfileFromServer: async () => {
    const { token, user } = get()
    if (!token || !user?.id) return
    const userId = user.id

    // Sincroniza role atualizado do servidor (ex: promoção a admin)
    try {
      const me = await api.getMyAccount()
      if (me && me.role) {
        const currentUser = get().user
        if (currentUser && currentUser.role !== me.role) {
          const updatedUser = { ...currentUser, role: me.role }
          localStorage.setItem('nexuslocal_user', JSON.stringify(updatedUser))
          set({ user: updatedUser })
        }
      }
    } catch {
      /* ignore */
    }

    // F4.3.3 — preferências do assistente proativo vêm do servidor (fonte da verdade,
    // vale em qualquer dispositivo); o useProactive só limpa no logout.
    void get().loadProactiveSettings()
    // Only migrate data already scoped to this userId (never global leftovers)
    const cachedDisplay = localStorage.getItem(`nexuslocal_${userId}_display_name`) || ''
    const cachedFull = localStorage.getItem(`nexuslocal_${userId}_full_name`) || ''
    const cachedOcc = localStorage.getItem(`nexuslocal_${userId}_occupation`) || ''
    const cachedInstr = localStorage.getItem(`nexuslocal_${userId}_custom_instructions`) || ''
    try {
      const p = await api.getUserProfile()
      const serverHasData = !!(
        (p.display_name && p.display_name.trim()) ||
        (p.full_name && p.full_name.trim()) ||
        (p.occupation && p.occupation.trim()) ||
        (p.custom_instructions && p.custom_instructions.trim())
      )
      if (serverHasData) {
        const dn = p.display_name || cachedDisplay
        const fn = p.full_name || cachedFull
        const occ = p.occupation || cachedOcc
        const ci = p.custom_instructions || cachedInstr
        localStorage.setItem(`nexuslocal_${userId}_display_name`, dn)
        localStorage.setItem(`nexuslocal_${userId}_full_name`, fn)
        localStorage.setItem(`nexuslocal_${userId}_occupation`, occ)
        localStorage.setItem(`nexuslocal_${userId}_custom_instructions`, ci)
        set({ displayName: dn, fullName: fn, occupation: occ, customInstructions: ci })
      } else if (cachedDisplay || cachedFull || cachedOcc || cachedInstr) {
        await api.saveUserProfile({
          display_name: cachedDisplay,
          full_name: cachedFull,
          occupation: cachedOcc,
          custom_instructions: cachedInstr,
        })
        set({
          displayName: cachedDisplay,
          fullName: cachedFull,
          occupation: cachedOcc,
          customInstructions: cachedInstr,
        })
      }
    } catch (err) {
      console.warn('[profile] hydrate failed', err)
    }
  },

  renameConversation: async (id: string, title: string) => {
    await api.renameConversation(id, title)
    set((s) => ({
      conversations: s.conversations.map((c) =>
        c.id === id ? { ...c, title } : c
      ),
    }))
  },

  deleteConversation: async (id: string) => {
    await api.deleteConversation(id)
    const isDeletingActive = get().activeConversationId === id
    const cleanDraft = isDeletingActive ? resetStreamDraftState() : null
    set((s) => ({
      conversations: s.conversations.filter((c) => c.id !== id),
      ...(s.activeConversationId === id && cleanDraft
        ? { ...cleanDraft, activeConversationId: null, activeConversation: null, messages: [] }
        : {}),
    }))
  },

  loadCacheStats: async () => {
    const stats = await api.getCacheStats()
    set({ cacheStats: stats })
  },

  loadCacheSettings: async () => {
    const settings = await api.getCacheSettings()
    set({ cacheSettings: settings })
  },

  updateCacheSettings: async (data: Partial<CacheSettings>) => {
    await api.updateCacheSettings(data)
    const settings = await api.getCacheSettings()
    const stats = await api.getCacheStats()
    set({ cacheSettings: settings, cacheStats: stats })
  },

  setFusionMode: (v: boolean) => set({ fusionMode: v }),
  setFusionActive: (v: boolean) => set({ fusionActive: v }),
  setWebSearchMode: (mode: WebSearchMode) => set({ webSearchMode: mode }),
  setUsePersonalMemory: (enabled: boolean) => set({ usePersonalMemory: enabled }),
  setFusionStatuses: (statuses: FusionStatusEntry[], turnKey?: string | null) => {
    set((s) => {
      const effectiveKey = turnKey || s.activeStreamTurnId || null
      const cardId = effectiveKey ? `fusion-${effectiveKey}` : `fusion-${Date.now()}`
      const existingIdx = effectiveKey
        ? s.messages.findIndex((m) => m.role === 'fusion_status' && (m.turn_id === effectiveKey || m.id === cardId))
        : -1
      const normalized = statuses.map((entry, idx) => ({
        ...entry,
        position: entry.position ?? idx,
      }))
      if (existingIdx !== -1) {
        const updatedMessages = [...s.messages]
        updatedMessages[existingIdx] = {
          ...updatedMessages[existingIdx],
          fusion_statuses: normalized,
          fusion_judge_model_id: null,
          fusion_judge_provider_id: null,
          fusion_is_partial: false,
          fusion_grounding: null,
          fusion_refined_prompt: null,
        }
        return {
          messages: updatedMessages,
          activeFusionMessageId: updatedMessages[existingIdx].id,
          activeFusionTurnKey: effectiveKey,
        }
      }
      const msg: Message = {
        id: cardId,
        role: 'fusion_status',
        content: '',
        turn_id: effectiveKey,
        fusion_statuses: normalized,
        fusion_judge_model_id: null,
        fusion_judge_provider_id: null,
        fusion_is_partial: false,
      }
      return {
        messages: [...s.messages, msg],
        activeFusionMessageId: msg.id,
        activeFusionTurnKey: effectiveKey,
      }
    })
  },
  updateFusionStatus: (
    modelOrPayload: string | (Partial<FusionStatusEntry> & { model_id: string; status: FusionStatusEntry['status']; turn_id?: string | null }),
    statusArg?: FusionStatusEntry['status'],
    responseArg?: string,
    confidenceArg?: FusionStatusEntry['confidence'],
    confidenceReasonArg?: string | null,
    originalModelIdArg?: string | null,
    turnKeyArg?: string | null
  ) => {
    const payload = typeof modelOrPayload === 'string'
      ? {
          model_id: modelOrPayload,
          status: statusArg!,
          response: responseArg,
          confidence: confidenceArg,
          confidence_reason: confidenceReasonArg,
          original_model_id: originalModelIdArg,
          turn_id: turnKeyArg,
        }
      : modelOrPayload
    set((s) => {
      const effectiveKey = payload.turn_id ?? s.activeFusionTurnKey ?? s.activeStreamTurnId
      const idx = effectiveKey
        ? s.messages.findIndex((m) => m.role === 'fusion_status' && (m.turn_id === effectiveKey || m.id === `fusion-${effectiveKey}`))
        : (s.activeFusionMessageId
            ? s.messages.findIndex((m) => m.role === 'fusion_status' && m.id === s.activeFusionMessageId)
            : -1)
      if (idx === -1) return {}
      const updatedMessages = [...s.messages]
      const msg = updatedMessages[idx]
      const currentStatuses = msg.fusion_statuses || []
      const matchIndex = currentStatuses.findIndex((fs, posIdx) => {
        if (typeof payload.position === 'number') {
          return (fs.position ?? posIdx) === payload.position
        }
        return (
          fs.model_id === payload.model_id ||
          (payload.original_model_id && (fs.model_id === payload.original_model_id || fs.original_model_id === payload.original_model_id))
        )
      })
      const mergeEntry = (base: FusionStatusEntry): FusionStatusEntry => ({
        ...base,
        model_id: payload.model_id,
        status: payload.status,
        ...(payload.position !== undefined ? { position: payload.position } : {}),
        ...(payload.resolved_model_id !== undefined ? { resolved_model_id: payload.resolved_model_id } : {}),
        ...(payload.provider_id !== undefined ? { provider_id: payload.provider_id } : {}),
        ...(payload.attempt !== undefined ? { attempt: payload.attempt } : {}),
        ...(payload.response !== undefined ? { response: payload.response } : {}),
        ...(payload.confidence !== undefined ? { confidence: payload.confidence } : {}),
        ...(payload.confidence_reason !== undefined ? { confidence_reason: payload.confidence_reason } : {}),
        ...(payload.was_fallback !== undefined ? { was_fallback: payload.was_fallback } : {}),
        ...(payload.original_model_id !== undefined ? { original_model_id: payload.original_model_id } : {}),
        ...(payload.duration_ms !== undefined ? { duration_ms: payload.duration_ms } : {}),
        ...(payload.error_reason !== undefined ? { error_reason: payload.error_reason } : {}),
      })
      const nextStatuses = matchIndex !== -1
        ? currentStatuses.map((fs, i) => (i === matchIndex ? mergeEntry(fs) : fs))
        : [...currentStatuses, mergeEntry({ model_id: payload.model_id, provider_id: payload.provider_id || '', status: payload.status })]
      updatedMessages[idx] = {
        ...msg,
        fusion_statuses: nextStatuses,
      }
      return { messages: updatedMessages }
    })
  },
  setFusionJudgeModelId: (id: string | null, providerId?: string | null, turnKey?: string | null) => {
    set((s) => {
      const effectiveKey = turnKey ?? s.activeFusionTurnKey ?? s.activeStreamTurnId
      const idx = effectiveKey
        ? s.messages.findIndex((m) => m.role === 'fusion_status' && (m.turn_id === effectiveKey || m.id === `fusion-${effectiveKey}`))
        : (s.activeFusionMessageId
            ? s.messages.findIndex((m) => m.role === 'fusion_status' && m.id === s.activeFusionMessageId)
            : -1)
      if (idx === -1) return {}
      const updatedMessages = [...s.messages]
      updatedMessages[idx] = {
        ...updatedMessages[idx],
        fusion_judge_model_id: id,
        ...(providerId !== undefined ? { fusion_judge_provider_id: providerId } : {}),
      }
      return { messages: updatedMessages }
    })
  },
  setFusionPartial: (isPartial: boolean, turnKey?: string | null) => {
    set((s) => {
      const effectiveKey = turnKey ?? s.activeFusionTurnKey ?? s.activeStreamTurnId
      const idx = effectiveKey
        ? s.messages.findIndex((m) => m.role === 'fusion_status' && (m.turn_id === effectiveKey || m.id === `fusion-${effectiveKey}`))
        : (s.activeFusionMessageId
            ? s.messages.findIndex((m) => m.role === 'fusion_status' && m.id === s.activeFusionMessageId)
            : -1)
      if (idx === -1) return {}
      const updatedMessages = [...s.messages]
      updatedMessages[idx] = {
        ...updatedMessages[idx],
        fusion_is_partial: isPartial,
      }
      return { messages: updatedMessages }
    })
  },
  updateFusionGrounding: (status: 'checking' | 'searching' | 'done', queries?: string[], found?: boolean, turnKey?: string | null) => {
    set((s) => {
      const effectiveKey = turnKey ?? s.activeFusionTurnKey ?? s.activeStreamTurnId
      const idx = effectiveKey
        ? s.messages.findIndex((m) => m.role === 'fusion_status' && (m.turn_id === effectiveKey || m.id === `fusion-${effectiveKey}`))
        : (s.activeFusionMessageId
            ? s.messages.findIndex((m) => m.role === 'fusion_status' && m.id === s.activeFusionMessageId)
            : -1)
      if (idx === -1) return {}
      const updatedMessages = [...s.messages]
      updatedMessages[idx] = {
        ...updatedMessages[idx],
        fusion_grounding: { status, queries, found },
      }
      return { messages: updatedMessages }
    })
  },
  setFusionRefinedPrompt: (prompt: string, turnKey?: string | null) => {
    set((s) => {
      const effectiveKey = turnKey ?? s.activeFusionTurnKey ?? s.activeStreamTurnId
      const idx = effectiveKey
        ? s.messages.findIndex((m) => m.role === 'fusion_status' && (m.turn_id === effectiveKey || m.id === `fusion-${effectiveKey}`))
        : (s.activeFusionMessageId
            ? s.messages.findIndex((m) => m.role === 'fusion_status' && m.id === s.activeFusionMessageId)
            : -1)
      if (idx === -1) return {}
      const updatedMessages = [...s.messages]
      updatedMessages[idx] = {
        ...updatedMessages[idx],
        fusion_refined_prompt: prompt,
      }
      return { messages: updatedMessages }
    })
  },

  setActiveArtifact: (a: Artifact | null) => set({ activeArtifact: a }),
  setArtifactPanelOpen: (open: boolean) => set({
    artifactPanelOpen: open,
    sidebarOpen: !open,
  }),

  loadArtifactHistory: async (groupId: string) => {
    try {
      const history = await api.getArtifactHistory(groupId)
      set({ artifactHistory: history })
    } catch (e) {
      console.error('[artifact] falha ao carregar histórico:', e)
    }
  },

  loadActiveConversationArtifacts: async () => {
    const { activeConversationId } = get()
    if (!activeConversationId) {
      set({ activeConversationArtifacts: [] })
      return
    }
    try {
      const artifacts = await api.getArtifacts(activeConversationId)
      // Agrupa pelo artifact_group_id para listar apenas a versão mais recente
      const latestMap: Record<string, Artifact> = {}
      for (const art of artifacts) {
        const existing = latestMap[art.artifact_group_id]
        if (!existing || art.version > existing.version) {
          latestMap[art.artifact_group_id] = art
        }
      }
      // Ordena por data de criação decrescente
      const sorted = Object.values(latestMap).sort(
        (a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
      )
      set({ activeConversationArtifacts: sorted })
    } catch (e) {
      console.error('[artifacts] erro ao carregar artifacts da conversa:', e)
    }
  },

  navigateVersion: (direction: 'prev' | 'next') => {
    const { activeArtifact, artifactHistory } = get()
    if (!activeArtifact || artifactHistory.length === 0) return

    const currentIdx = artifactHistory.findIndex((a) => a.id === activeArtifact.id)
    if (currentIdx === -1) return

    const targetIdx = direction === 'prev' ? currentIdx - 1 : currentIdx + 1
    if (targetIdx < 0 || targetIdx >= artifactHistory.length) return

    set({ activeArtifact: artifactHistory[targetIdx] })
  },

  handleArtifactEvent: async (event) => {
    const { activeConversationId } = get()

    // Ignora eventos de outra conversa (pode acontecer se o WS ficar conectado
    // enquanto o usuário navega entre conversas)
    if (event.conv_id !== activeConversationId) return

    // Registra este como o fetch pendente atual.
    // Se uma segunda resposta gerar um artifact antes deste fetch terminar,
    // _pendingArtifactId será atualizado e este fetch será descartado ao resolver.
    set({ _pendingArtifactId: event.id })

    try {
      const artifact = await api.getArtifact(event.id)

      // Double-check após await: descarta se o usuário trocou de conversa
      // ou se um artifact mais recente já foi requisitado
      const state = get()
      if (state.activeConversationId !== event.conv_id) return
      if (state._pendingArtifactId !== event.id) return

      // Carrega o histórico completo de versões
      let history: Artifact[] = [artifact]
      if (artifact.artifact_group_id) {
        try {
          history = await api.getArtifactHistory(artifact.artifact_group_id)
        } catch {
          // Se falhar, segue com array de um elemento (artifact atual)
        }
      }

      // Re-verifica após o segundo await
      const state2 = get()
      if (state2.activeConversationId !== event.conv_id) return
      if (state2._pendingArtifactId !== event.id) return

      set({ activeArtifact: artifact, artifactPanelOpen: true, sidebarOpen: false, artifactHistory: history })
      // Recarrega a lista de artifacts da conversa atualizada
      get().loadActiveConversationArtifacts()
    } catch (e) {
      console.error('[artifact] falha ao buscar artifact:', e)
    }
  },

  favoriteConversation: async (id: string) => {
    const previousConversations = get().conversations
    const updated = previousConversations.map((c) => {
      if (c.id === id) {
        const isFav = !c.is_favorite
        return {
          ...c,
          is_favorite: isFav,
          favorited_at: isFav ? new Date().toISOString() : null,
        }
      }
      return c
    })
    set({ conversations: updated })

    try {
      const res = await api.favoriteConversation(id)
      set((s) => ({
        conversations: s.conversations.map((c) =>
          c.id === id ? { ...c, is_favorite: res.is_favorite, favorited_at: res.is_favorite ? new Date().toISOString() : null } : c
        ),
      }))
    } catch (e) {
      console.error('[conversation] falha ao favoritar:', e)
      set({ conversations: previousConversations })
    }
  },

  loadAllArtifacts: async (search?: string) => {
    try {
      const artifacts = await api.getAllArtifacts(search)
      set({ allArtifacts: artifacts })
    } catch (e) {
      console.error('[artifacts] falha ao carregar galeria de artefatos:', e)
    }
  },
  })
})
