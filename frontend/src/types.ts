import type { UiError } from './lib/nexusUi'

/** Modo de busca na web escolhido para o turno (contrato do backend). */
export type WebSearchMode = 'auto' | 'on' | 'off'

export interface ChatRequest {
  request_id: string
  conversation_id: string | null
  message: string
  model_id: string
  provider_id: string
  attachment_ids?: string[]
  ui_correction_message_id?: string
  reasoning_effort?: string
  voice_mode?: boolean
  fusion: boolean
  web_search: boolean
  /** Precedência sobre `web_search` no backend; retries preservam o valor do pedido original. */
  web_search_mode?: WebSearchMode
  use_memory: boolean
  project_id?: string
  project_context_debug: boolean
  client_timezone_offset: number
}
export interface Attachment {
  id: string
  filename: string
  mime_type: string
  file_type: 'document' | 'image'
  size_bytes: number
  thumbnail_url?: string | null
  file_url?: string
  extracted_text?: string | null
}

export interface LibraryItem {
  id: string
  message_id?: string | null
  conversation_id?: string | null
  conversation_title?: string | null
  filename: string
  mime_type: string
  file_type: 'document' | 'image'
  size_bytes: number
  storage_path: string
  thumbnail_path?: string | null
  thumbnail_url?: string | null
  file_url: string
  created_at: string
  is_generated: boolean
  prompt?: string | null
  model_id?: string | null
}

export interface VisionRelayConfig {
  relay_provider_id: string | null
  relay_model_id: string | null
  relay_system_prompt: string
  enabled: boolean
  cache_descriptions: boolean
}

export interface WebSearchSource {
  index?: number
  title: string
  url: string
  snippet?: string
  was_read?: boolean
}

export type ProcessStepType = 'think' | 'search' | 'navigate' | 'tool'

export interface ProcessStep {
  id: string
  type: ProcessStepType
  title: string
  detail?: string
  subSteps?: string[]
  status: 'running' | 'completed' | 'failed'
}

export interface MemoryUsedItem {
  id: string
  category?: string
  fact: string
  fact_key?: string | null
  scope?: 'global' | 'project' | 'unknown'
  project_id?: string | null
  source_conv_id?: string | null
  version?: number
  /** Histórico: fato excluído/inativo depois do turno (sem ações). */
  revision_removed?: boolean
  /** Histórico: conversa de origem excluída ou inacessível. */
  source_available?: boolean
}

export interface ProjectSourceItem {
  id: string
  kind: 'chat' | 'file'
  title: string
  snippet?: string
  conversation_id?: string | null
  conversation_title?: string | null
  message_id?: string | null
  author_role?: 'user' | 'assistant' | string | null
  created_at?: string | null
  file_id?: string | null
  filename?: string | null
  version_id?: string | null
  version_number?: number | null
  locator?: string | null
  mode?: 'full' | 'rag' | 'listing' | 'fallback' | string | null
  revision_removed?: boolean
}

export interface PendingTurnInfo {
  request_id: string
  conversation_id?: string | null
  project_id?: string | null
  user_message_id?: string | null
  assistant_message_id?: string | null
  user_message?: string | null
  status: 'accepted' | 'streaming' | 'stopped' | 'incomplete' | 'failed' | 'completed' | string
  partial_content?: string | null
  model_id?: string | null
  provider_id?: string | null
  error_message?: string | null
  updated_at?: string | null
  /** Modo gravado no primeiro aceite do pedido (null em registros legados). */
  web_search_mode?: WebSearchMode | string | null
  /** Escolha de memória pessoal do primeiro aceite (null em registros legados). */
  use_memory?: boolean | null
  memory_enabled?: boolean | null
}

export interface TurnStatusResponse {
  found: boolean
  request_id: string
  status: 'unknown' | 'accepted' | 'streaming' | 'stopped' | 'incomplete' | 'failed' | 'completed' | string
  conversation_id?: string | null
  project_id?: string | null
  user_message_id?: string | null
  assistant_message_id?: string | null
  partial_content?: string
  model_id?: string | null
  provider_id?: string | null
  error_message?: string | null
  updated_at?: string | null
  /** Modo gravado no primeiro aceite do pedido (null em registros legados). */
  web_search_mode?: WebSearchMode | string | null
  /** Escolha de memória pessoal do primeiro aceite (false preservado; null = legado). */
  use_memory?: boolean | null
  memory_enabled?: boolean | number | null
}

export interface Message {
  id: string
  role: 'user' | 'assistant' | 'system' | 'fusion_status' | 'error'
  content: string
  model_id?: string
  created_at?: string
  fusion_statuses?: FusionStatusEntry[]
  fusion_judge_model_id?: string | null
  fusion_judge_provider_id?: string | null
  fusion_is_partial?: boolean
  fusion_grounding?: { status: 'checking' | 'searching' | 'done'; queries?: string[]; found?: boolean } | null
  fusion_refined_prompt?: string | null
  fusion_phase?: string | null
  turn_id?: string | null
  request_id?: string | null
  artifact_id?: string
  artifact_title?: string
  artifact_type?: string
  artifacts?: { id: string; type: string; title: string }[]
  provider?: string
  model_display_name?: string
  attachments?: Attachment[]
  relay_used?: boolean
  relay_model?: string | null
  relay_status?: string | null
  memory_used?: MemoryUsedItem[] | null
  memory_none_relevant?: boolean
  project_sources?: ProjectSourceItem[] | null
  turn_status?: string | null
  web_search_used?: boolean
  web_search_query?: string
  web_search_sources?: WebSearchSource[]
  process_steps?: ProcessStep[]
  process_duration_ms?: number
  was_fallback?: boolean
  requested_model?: string | null
  served_by?: string | null
  failover_tier?: string | null
  spliced?: boolean
  outcome?: string
  attempt_count?: number
  auto_route?: AutoRouteDecisionInfo | null
  ui_errors?: UiError[]
  ui_dropped?: number
  ui_blocks?: UiEnvelope | null
  /** Assistente proativo (F2): bolha gerada sem pedido do usuário */
  kind?: 'normal' | 'proactive' | 'deep_research'
  proactive_insight_id?: string | null
  insight?: ProactiveInsight | null
  /** Pesquisa aprofundada (04B): cartão do relatório durável do job */
  deep_research_job_id?: string | null
  deep_research?: DeepResearchReportPayload | null
}

// ─── Pesquisa aprofundada (04B) ──────────────────────────────────────────────

export type DeepResearchStatus =
  | 'draft'
  | 'queued'
  | 'running'
  | 'completed'
  | 'partial'
  | 'failed'
  | 'cancelled'

/** Efetivo do servidor (`GET /api/deep-research/settings`). */
export interface DeepResearchSettings {
  enabled: boolean
  limits: Record<string, number>
}

export interface DeepResearchPlan {
  objective: string
  questions: string[]
  scope: string
  allowed_domains: string[]
  revision: number
}

export interface DeepResearchBudgetUsed {
  rounds: number
  queries: number
  urls: number
  model_calls: number
  tokens: number
}

export interface DeepResearchBudget {
  limits: Record<string, number>
  used: DeepResearchBudgetUsed
}

export interface DeepResearchGap {
  code: string
  question?: string
  source_indexes?: number[]
}

export interface DeepResearchCoverageItem {
  question: string
  supporting_source_indexes?: number[]
}

export interface DeepResearchRound {
  round?: number
  queries?: string[]
  [key: string]: unknown
}

export interface DeepResearchProgress {
  sources?: WebSearchSource[]
  gaps?: DeepResearchGap[]
  coverage?: DeepResearchCoverageItem[]
  rounds?: DeepResearchRound[]
  queries_executed?: string[]
  read_urls?: string[]
}

export interface DeepResearchMetrics {
  rounds_used: number
  queries_used: number
  urls_used: number
  model_calls_used: number
  tokens_used: number
  elapsed_ms: number
}

export interface DeepResearchResult {
  report: string | null
  sources: WebSearchSource[]
  gaps: DeepResearchGap[]
  coverage: DeepResearchCoverageItem[]
  rounds: DeepResearchRound[]
  metrics: DeepResearchMetrics
  generated_at?: string | null
}

export interface DeepResearchJob {
  id: string
  user_id: string
  conversation_id: string | null
  project_id: string | null
  plan: DeepResearchPlan
  frozen_plan: DeepResearchPlan | null
  config: {
    version?: number
    limits: Record<string, number>
    network?: Record<string, unknown>
  }
  status: DeepResearchStatus
  status_reason: string | null
  error_code: string | null
  budget: DeepResearchBudget
  attempts: number
  progress: DeepResearchProgress
  result: DeepResearchResult | null
  started_at: string | null
  deadline_at: string | null
  created_at: string | null
  updated_at: string | null
  completed_at: string | null
  cancelled_at: string | null
}

export interface DeepResearchCreateInput {
  objective: string
  questions: string[]
  scope: string
  allowed_domains?: string[]
  conversation_id?: string | null
  project_id?: string | null
}

export interface DeepResearchUpdateInput {
  objective?: string
  questions?: string[]
  scope?: string
  allowed_domains?: string[]
  conversation_id?: string | null
  project_id?: string | null
  revision?: number
}

/** Snapshot embutido na bolha da conversa (kind='deep_research'). */
export interface DeepResearchReportPayload {
  status: DeepResearchStatus
  /** Projeto gravado no job (capturado na inserção) — reconciliation na troca de projeto. */
  project_id?: string | null
  objective?: string
  report: string | null
  sources: WebSearchSource[]
  gaps: DeepResearchGap[]
  coverage: DeepResearchCoverageItem[]
  metrics?: DeepResearchMetrics | null
  error_code?: string | null
  generated_at?: string | null
}

// ─── Assistente proativo (F2) ────────────────────────────────────────────────

export type ProactiveCategory = 'event' | 'news' | 'product' | 'place' | 'other'
export type ProactiveStatus =
  | 'detected' | 'researching' | 'ready' | 'delivered' | 'seen'
  | 'dismissed' | 'blocked' | 'expired' | 'failed'

export interface ProactiveSource {
  title: string
  url: string
  domain: string
}

/** Shape do contrato §3.2 (`proactive_insight.insight`) e do `insight` anexado no GET da conversa */
export interface ProactiveInsight {
  id: string
  conversation_id: string
  message_id: string | null
  topic: string
  category: ProactiveCategory
  text: string
  reason_line?: string
  sources: ProactiveSource[]
  follow_ups: string[]
  status?: ProactiveStatus | null
  language?: string | null
  expires_at?: string | null
  created_at?: string | null
  /** F3: canal efetivo da entrega (inline | toast | pending_inline | new_chat …) */
  channel?: ProactiveChannel | null
  ready_at?: string | null
  /** F3.3: conversa criada por "Me conta aqui" (quando existir) */
  spawned_conversation_id?: string | null
  /** F3: conversa de origem (presente nos pendentes e nas bolhas de chat novo) */
  origin?: ProactiveOrigin | null
  /** F4.3.2: hash do tópico — "Desfazer" do bloqueio (`DELETE /blocklist/{hash}`) */
  topic_hash?: string | null
  /** Artefato gerado em background com os dados da pesquisa */
  artifact_id?: string | null
  artifact_title?: string | null
  artifact_content?: string | null
}

export interface CompanionMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  created_at?: string
  artifact?: { id: string; title: string; content: string; version: number } | null
}

export interface ProactiveOrigin {
  conversation_id: string
  title: string
}

export type ProactiveChannel =
  | 'inline' | 'toast' | 'pending_card' | 'pending_inline' | 'new_chat' | 'push'

export type ProactiveChannelHint = 'inline' | 'toast' | 'pending'
export type ProactiveExpandMode = 'same' | 'new_chat'

export interface ProactiveExpandResult {
  ok: boolean
  mode: ProactiveExpandMode
  conversation_id: string
  /** mode=same: texto sugerido para o composer (follow_ups[0]) */
  prefill?: string
  topic?: string
  /** mode=new_chat */
  message_id?: string
  title?: string
  created?: boolean
}
export type ProactiveSensitivity = 'low' | 'medium' | 'high'

export interface ProactiveQuietHours {
  start: string
  end: string
}

export interface ProactiveBlockedTopic {
  topic_hash: string
  topic_label: string
  created_at?: string | null
}

export interface ProactiveUserStats {
  insights_30d: number
  delivered_30d: number
  know_more_30d: number
  blocked_30d: number
}

export type ProactivePersonaStyle = 'lumi' | 'core'

export type MascotId =
  | 'nex'
  | 'lumi'
  | 'zed'
  | 'neko'
  | 'pip'
  | 'koda'
  | 'mimi'
  | 'blu'
  | 'orion'
  | 'rex'
  | 'tico'
  | 'pingo'
  | 'stella'
  | 'taro'
  | 'bibi'
  | 'flux'
  | 'nuvem'
  | 'pixel'
  | 'shelly'
  | 'kai'
  | 'lali'
  | 'jin'
  | 'fogo'
  | 'sumi'
  | 'jax'
  | 'boo'
  | 'vox'
  | 'balu'
  | 'zen'
  | 'kiro'
  | 'liko'
  | 'byte'

export interface ProactiveSettings {
  enabled: boolean
  sensitivity: ProactiveSensitivity
  categories: ProactiveCategory[]
  quiet_hours?: ProactiveQuietHours | null
  push_enabled?: boolean
  persona_style?: ProactivePersonaStyle
  selected_pet?: MascotId | string
  pet_widget_enabled?: boolean
  onboarding_seen_at?: string | null
  updated_at?: string | null
  allowed_categories?: ProactiveCategory[]
  allowed_sensitivities?: ProactiveSensitivity[]
  /** F4.1.1 */
  blocked_topics?: ProactiveBlockedTopic[]
  stats?: ProactiveUserStats
  conversation_count?: number
  /** F4.2.1 — onboarding nunca visto, desligado e ≥ 3 conversas (fonte: servidor) */
  onboarding_eligible?: boolean
  /** F4.1.5 — eco do PUT {enabled:false} */
  disabled?: { cancelled: number; expired: number }
}

export type ProactiveAckAction = 'seen' | 'dismissed' | 'blocked' | 'know_more'

export interface ProactiveBot {
  id: string
  user_id: string
  name: string
  title?: string | null
  description?: string | null
  system_instructions?: string | null
  color_hex: string
  avatar_shape: string
  mascot_id: MascotId | string
  computer_mode: 'shared' | 'isolated' | 'sandbox'
  ambient_enabled: boolean
  ambient_rules?: { topics?: string[] } | null
  created_at?: string
  updated_at?: string
}

export interface ProactiveRoutine {
  id: string
  bot_id: string
  user_id: string
  name: string
  prompt: string
  timing_type: 'interval' | 'daily' | 'cron'
  timing_value: string
  last_run_at?: string | null
  next_run_at?: string | null
  is_active: boolean
  created_at?: string
}

export interface ProactiveMemory {
  id: string
  topic_category: string
  topic_key: string
  signal_count: number
  accumulated_context: Record<string, any>
  insight_ready_id?: string | null
  status: 'accumulating' | 'ready_to_prompt' | 'delivered' | 'archived'
  last_signal_at?: string
  created_at?: string
}

/** F4.4.1 — configuração global (admin), persistida em `meta` */
export interface ProactiveAdminConfig {
  enabled_global: boolean
  detector_provider_id: string | null
  detector_model_id: string | null
  synth_provider_id: string | null
  synth_model_id: string | null
  allow_chat_model_fallback: boolean
  max_per_hour_conv: number
  max_per_day_user: number
  topic_cooldown_hours: number
  max_pending: number
  concurrency: number
  total_timeout_s: number
  research_timeout_s: number
  synth_timeout_s: number
  expiry_news_hours: number
  expiry_default_days: number
  /** F5.4.3 — libera o modal de onboarding para quem ainda não ativou (meta `proactive_onboarding_enabled`) */
  onboarding_enabled: boolean
  limits?: Record<string, [number, number]>
  kill_switch?: { cancelled: number; expired: number }
}

export type ProactiveAdminConfigUpdate = Partial<Omit<ProactiveAdminConfig, 'limits' | 'kill_switch'>>

/** F4.4.2 — linha anonimizada (nunca o texto da mensagem) */
export interface ProactiveLogRow {
  id: string
  created_at: string
  username: string
  category: ProactiveCategory | string
  topic: string
  confidence: number | null
  status: ProactiveStatus
  channel: ProactiveChannel | null
  latency_detect_ms: number | null
  latency_research_ms: number | null
  latency_synth_ms: number | null
  detector_model: string | null
  synth_model: string | null
  error_code: string | null
}

export interface ProactiveLogsResponse {
  rows: ProactiveLogRow[]
  total: number
  limit: number
  offset: number
  status?: string | null
}

export interface ProactiveStatsWindow {
  total: number
  by_status: Record<ProactiveStatus, number>
  delivered: number
  know_more: number
  blocked: number
  dismissed: number
  users: number
  know_more_rate: number | null
  blocked_rate: number | null
  failure_rate: number | null
}

/** F5.2.4 — um dia (UTC) da série do dashboard; dias sem dados vêm zerados */
export interface ProactiveDailyPoint extends Record<ProactiveStatus, number> {
  day: string
  total: number
  know_more: number
  tokens_in: number
  tokens_out: number
}

/** F5.2.4 — tokens estimados (chars/4) por janela */
export interface ProactiveTokenTotals {
  tokens_in: number
  tokens_out: number
  insights: number
}

/** F5.2.5 — alarme `failed/total > threshold` nas últimas 24 h (com amostra mínima) */
export interface ProactiveFailureAlert {
  active: boolean
  failed: number
  total: number
  ratio: number | null
  threshold: number
  min_samples: number
}

/** F4.4.3 (+ F5.2.4/F5.2.5: `tokens`, `daily`, `alert`) */
export interface ProactiveAdminStats {
  windows: { '24h': ProactiveStatsWindow; '7d': ProactiveStatsWindow }
  tokens?: { '24h': ProactiveTokenTotals; '7d': ProactiveTokenTotals }
  daily?: ProactiveDailyPoint[]
  days?: number
  alert?: ProactiveFailureAlert
  latency: {
    samples: number
    detect_p50_ms: number | null
    detect_p95_ms: number | null
    research_p50_ms: number | null
    research_p95_ms: number | null
    synth_p50_ms: number | null
    synth_p95_ms: number | null
    total_p95_ms: number | null
  }
  users_enabled: number
  pending_now: number
  blocklist_size: number
  runtime: {
    tasks_in_flight: number
    presence: {
      users_online?: number
      users_active?: number
      sockets?: number
      transitions_last_hour?: number
      transitions_by_kind?: Record<string, number>
    }
  }
}

export type PresenceState = 'active' | 'idle' | 'hidden'

/** Toast com ação opcional e fila (F2.7.7) — `showToast(message, type)` continua funcionando */
export interface ToastItem {
  id: string
  message: string
  type: 'success' | 'error' | 'info' | 'proactive'
  title?: string
  action?: { label: string; onClick: () => void }
  durationMs?: number
}

export type UiBlockType =
  | 'progress'
  | 'card'
  | 'chart'
  | 'table'
  | 'controls'
  | 'options'
  | 'sandbox'
  | 'metric'
  | 'callout'
  | 'follow_up'
  | 'clarification'

export interface ProgressStep {
  id: string
  label: string
  state: 'pending' | 'active' | 'done' | 'error'
}

export interface ProgressBlock {
  id: string
  type: 'progress'
  label: string
  value?: number | string
  max?: number
  steps?: ProgressStep[]
}

export interface CardFact {
  label: string
  value: string
}

export interface CardBlock {
  id: string
  type: 'card'
  title: string
  body?: string
  image?: { url: string; alt: string }
  facts?: CardFact[]
}

export interface ChartSeries {
  key: string
  label: string
}

export interface ChartBlock {
  id: string
  type: 'chart'
  title: string
  kind: 'bar' | 'line' | 'compare' | 'pie'
  x_key: string
  series: ChartSeries[]
  rows: Record<string, string | number>[]
  unit?: string
  x_label?: string
  y_label?: string
  stacked?: boolean
}

export interface TableColumn {
  key: string
  label: string
  kind?: 'text' | 'number' | 'date'
  unit?: string
}

export interface TableSort {
  key: string
  dir: 'asc' | 'desc'
}

export interface TableBlock {
  id: string
  type: 'table'
  title?: string
  columns: TableColumn[]
  rows: Record<string, string | number | null>[]
  sort?: TableSort
}

export interface ControlField {
  id: string
  kind: 'text' | 'select' | 'number' | 'range'
  label: string
  placeholder?: string
  min?: number
  max?: number
  step?: number
  default?: number
  options?: { value: string; label: string }[]
}

export interface ControlAction {
  name: 'send_message' | 'set_model'
  template?: string
  field?: string
}

export interface ControlComputed {
  id?: string
  template: string
  formula: string
}

export interface ControlsBlock {
  id: string
  type: 'controls'
  title: string
  submit_label: string
  fields: ControlField[]
  computed?: ControlComputed | ControlComputed[]
  action: ControlAction
}

export interface SceneParam {
  id: string
  label: string
  kind: 'range' | 'number' | 'select'
  min?: number
  max?: number
  step?: number
  default: number | string
  options?: { value: string; label: string }[]
}

export interface SceneReadout {
  key: string
  label: string
  unit?: string
}

export interface SandboxBlock {
  id: string
  type: 'sandbox'
  kind?: 'scene'
  mode?: '3d' | '2d'
  title: string
  initial_height?: number
  html?: string
  css?: string
  js?: string
  code?: string
  params?: SceneParam[]
  readout?: SceneReadout[]
  standalone_download?: boolean
}

/** Indicador de `metric` (plano 12 §2.1): valor com delta e tendência, estilo KPI. */
export interface MetricItem {
  label: string
  value: number | string
  /** Só acompanha `value` numérico. */
  unit?: string
  delta?: string
  trend?: 'up' | 'down' | 'flat'
  /** Qual direção é boa (padrão `up`): define a cor do delta. */
  good?: 'up' | 'down'
  hint?: string
}

export interface MetricBlock {
  id: string
  type: 'metric'
  title?: string
  items: MetricItem[]
}

/** Aviso curto com destaque (plano 12 §2.2). */
export interface CalloutBlock {
  id: string
  type: 'callout'
  kind: 'info' | 'success' | 'warning' | 'danger'
  title?: string
  body: string
}

/** Sugestões de próxima pergunta (plano 12 §2.3); sempre o último bloco do envelope. */
export interface FollowUpBlock {
  id: string
  type: 'follow_up'
  items: string[]
}

export interface OptionItem {
  value: string
  label: string
  description?: string
}

export interface OptionsBlock {
  id: string
  type: 'options'
  question: string
  mode?: 'single' | 'multiple'
  options: OptionItem[]
  allow_other?: boolean
  action: {
    name: 'send_message'
    template: string
  }
}

export interface ClarificationOption {
  id: string
  label: string
}

export interface ClarificationQuestion {
  id: string
  label: string
  options: ClarificationOption[]
  allow_other?: boolean
}

/** Quadro de perguntas de continuidade (plano perguntas-adicionais §2/§3). */
export interface ClarificationBlock {
  id: string
  type: 'clarification'
  questions: ClarificationQuestion[]
  submit_label?: string
}

export type UiBlock =
  | ProgressBlock
  | CardBlock
  | ChartBlock
  | TableBlock
  | ControlsBlock
  | OptionsBlock
  | SandboxBlock
  | MetricBlock
  | CalloutBlock
  | FollowUpBlock
  | ClarificationBlock

export interface UiEnvelope {
  v: 1
  blocks: UiBlock[]
}

/** Configuração efetiva do Intelligent UI (GET /api/intelligent-ui/config). */
export interface IntelligentUiConfig {
  enabled: boolean
  /** Hosts remotos confiáveis para imagem de cartão (já normalizados pelo servidor). */
  image_hosts: string[]
  allow_private_http: boolean
  /** De onde veio o valor efetivo: painel ('db'), .env ('env') ou padrão. */
  source?: 'db' | 'env' | 'default'
  updated_at?: string | null
}

/** Contadores do processo (GET /api/intelligent-ui/stats, admin). Zeram no restart. */
export interface IntelligentUiStats {
  since: string
  turns: number
  offered: number
  produced: number
  produced_when_offered: number
  produced_without_offer: number
  valid: number
  blocks_in: number
  blocks_out: number
  blocks_dropped: number
  discarded: Record<'no_fence' | 'invalid_json' | 'rejected_envelope' | 'empty_after_validation', number>
  block_types: Record<string, number>
  corrections?: Record<string, { correction_offered: number; correction_requested: number; correction_valid: number; valid_rate: number | null }>
  rates: {
    produced_given_offered: number | null
    valid_given_produced: number | null
    blocks_kept: number | null
  }
}

export interface AutoRouteAlternative {
  model_id: string
  model_name: string
  provider_id: string
  fit_score: number
  tags?: string[]
}

export interface AutoRouteDecisionInfo {
  chosen_model_id: string
  chosen_model_name: string
  provider_id: string
  intent: string
  reason_pt: string
  confidence: number
  policy: string
  temperature: number
  decision_latency_ms: number
  matched_signals?: string[]
  /** 1 = leve, 2 = média, 3 = pesada (calibração 2026) */
  complexity?: number
  fit_score?: number
  /** Esforço de raciocínio adaptativo aplicado (null = modelo sem dial) */
  reasoning_effort?: string | null
  model_tags?: string[]
  alternatives?: AutoRouteAlternative[]
  intent_tier?: 'trivial' | 'specific_lookup' | 'deep_technical'
  strict_constraints?: string[]
}

export interface AutoRouterPreviewCandidate {
  model_id: string
  model_name: string
  provider_id: string
  fit_score: number
  quality_score: number
  has_ranking: boolean
  is_free: boolean
  quota_status?: string
  tags: string[]
  breakdown?: Record<string, number>
}

export interface AutoRouterPreviewResult {
  intent: {
    intent: string
    complexity: number
    complexity_score: number
    confidence: number
    reason_label_pt: string
    matched_signals: string[]
    recommended_temperature: number
    inherited_from_history: boolean
    min_context_length_required: number
    processing_time_ms: number
  }
  policy: string
  decision: AutoRouteDecisionInfo
  ranking: AutoRouterPreviewCandidate[]
  candidates_considered: number
  catalog_size: number
}

/** Linha de GET /api/ranking (Configurações → Rankings de Modelos). */
export interface RankingEntry {
  model_id: string
  quality_score: number
  popularity_rank: number | null
  internal_usage_count: number
  nexuslocal_score: number
  quality_contribution: number
  popularity_contribution: number
  usage_contribution: number
  popularity_normalized: number
  usage_normalized: number
  /** 'curated' (model_rankings.json) | 'heuristic' (família/geração, mesma base do roteador) */
  source: string
  display_name?: string | null
  provider_id?: string | null
  provider_name?: string | null
  is_free?: boolean | null
  is_local?: boolean | null
  available?: boolean | null
  unavailable_reason?: 'provider_disabled' | 'model_disabled' | 'missing_key' | 'unconfirmed_free' | string | null
  size_label?: 'nano' | 'small' | 'medium' | 'large' | 'frontier' | string | null
  tags?: string[]
}

export interface RankingSyncResult {
  status: string
  models?: number
  curated?: number
  heuristic?: number
  matched_popularity?: number
  openrouter_models?: number
  popularity_refreshed?: boolean
  updated_scores?: number
  message?: string
}


export interface Conversation {
  id: string
  title: string
  model_id?: string
  provider_id?: string
  created_at: string
  updated_at: string
  message_count: number
  is_favorite?: boolean
  favorited_at?: string | null
  /** Phase C2: optional project slug for memory summaries */
  project_tag?: string | null
  /** Projects module FK (nullable = chat avulso) */
  project_id?: string | null
  project_name?: string | null
  /** F3.3: conversa iniciada pelo assistente proativo ("Me conta aqui") */
  origin_insight_id?: string | null
  /** Resultado de busca no conteúdo das mensagens */
  matched_message_id?: string | null
  matched_snippet?: string | null
}

export interface Project {
  id: string
  name: string
  description?: string
  instructions?: string
  model_default?: string | null
  is_favorite?: boolean
  archived?: boolean
  retrieval_top_k?: number
  retrieval_threshold?: number
  created_at: string
  updated_at: string
  file_count?: number
  chat_count?: number
  memory_preview?: string | null
  memory?: {
    summary_text: string
    last_synthesized_at?: string | null
    scope_badge?: string
  }
  capacity?: ProjectCapacity
}

export interface ProjectCapacity {
  project_id: string
  total_tokens: number
  capacity_limit: number
  usage_percent: number
  mode: 'full' | 'rag'
  is_amber: boolean
  is_rag_active: boolean
  breakdown: {
    instructions_tokens: number
    memory_tokens: number
    files_tokens: number
    file_count: number
  }
  files_manifest?: Array<{
    id: string
    filename: string
    size_bytes: number
    size_formatted?: string
    token_count: number
    index_status: string
    file_hash?: string | null
  }>
}

export interface ProjectFileCoverage {
  status?: 'complete' | 'partial' | 'none' | 'error' | string
  total_pages?: number
  read_pages?: number[]
  omitted_pages?: number[]
  ocr_pages?: number[]
  total_rows?: number
  indexed_rows?: number
  preview_rows?: number
  omitted_rows?: string | null
  table_count?: number
  paragraph_count?: number
  summary?: string | null
}

export interface ProjectFileVersion {
  id: string
  version_number: number
  file_hash?: string | null
  size_bytes?: number
  extractor_version?: string | null
  status: string
  error_message?: string | null
  created_at?: string | null
  activated_at?: string | null
}

export interface ProjectFile {
  id: string
  filename: string
  mime_type?: string
  size_bytes?: number
  file_size?: number
  file_hash?: string | null
  token_count?: number
  token_estimate?: number
  index_status: 'pending' | 'indexing' | 'ready' | 'error' | string
  index_error?: string | null
  indexed_at?: string | null
  created_at?: string
  extracted_text?: string | null
  original_available?: boolean
  extraction_status?: 'complete' | 'partial' | 'none' | 'error' | string
  extraction_coverage?: ProjectFileCoverage | null
  search_capability?: 'semantic_and_lexical' | 'lexical_only' | 'unavailable' | string
  version_number?: number
  active_version_id?: string | null
  extractor_version?: string | null
  content_url?: string
  download_url?: string
  versions?: ProjectFileVersion[]
}

export interface ProjectDiagnostics {
  project_id: string
  conversations_count: number
  eligible_turns_count: number
  indexed_turns_count: number
  coverage_percent: number
  files_count: number
  files_ready_count: number
  files_partial_count: number
  files_error_count: number
  pending_jobs_count: number
  status: 'healthy' | 'lagging_index' | 'budget_trim' | 'low_relevance' | 'empty' | string
  last_retrieval?: {
    search_mode?: string
    candidates_found?: number
    selected_count?: number
    sent_count?: number
    file_candidates_found?: number
    file_sent_count?: number
    trim_reasons?: string[]
    latency_ms?: number
    created_at?: string
  } | null
}

export interface ProjectChat {
  id: string
  title: string
  model_id?: string
  provider_id?: string
  created_at: string
  updated_at: string
  message_count: number
}

export interface MemorySummary {
  id: string
  user_id: string
  scope: 'global' | 'project' | 'conversation'
  scope_ref: string
  summary_md: string
  updated_at: string
}

export interface ConversationDetail extends Conversation {
  messages: Message[]
  pending_turn?: PendingTurnInfo | null
}

export interface Artifact {
  id: string
  conv_id: string
  msg_id?: string
  type: 'html' | 'markdown' | 'svg' | 'code' | 'jsx'
  title: string
  content: string
  version: number
  artifact_group_id: string
  created_at: string
  visibility?: 'Publicado' | 'Privado'
  view_count?: number
  thumbnail?: string | null
}

export interface Model {
  id: string
  display_name: string
  context_length: number
  provider_id: string
  provider_name: string
  supports_vision?: boolean
  reasoning_control?: string
  reasoning_levels?: string[] | null
  reasoning_default?: string | null
  reasoning_control_source?: string
  // Ranking fields (from model_rankings + model_quota_status)
  nexuslocal_score?: number | null
  popularity_rank?: number | null
  quality_score?: number | null
  quota_status?: 'available' | 'degraded' | 'exhausted'
  internal_usage_count?: number
  known_rpm?: number | null
  known_rpd?: number | null
  current_minute_count?: number | null
  current_day_count?: number | null
}

export interface ProviderModel {
  id: string
  display_name: string
  enabled: boolean
  context_length: number
  context_source?: string
  confirmed_free?: boolean
  supports_vision?: boolean
  reasoning_control?: string
  reasoning_levels?: string[] | null
  reasoning_default?: string | null
  reasoning_control_source?: string
}


export interface SyncReport {
  provider_id: string
  remote_total: number
  chat_eligible_count: number
  imported_or_updated: number
  inserted: number
  skipped_unchanged: number
  active_enabled_count: number
  excluded?: {
    non_chat_endpoint?: number
    inactive?: number
    paid_or_not_free?: number
    no_longer_free?: number
    removed_from_remote?: number
    overridden_skipped?: number
  }
}

export interface Provider {
  id: string
  name: string
  base_url: string
  /** Provedor utilizável (chave pessoal, global, compartilhada ou ollama) */
  has_key: boolean
  /** Chave própria do usuário em user_api_keys */
  has_personal_key?: boolean
  is_shared?: boolean
  /** Admin: compartilha a chave deste provedor com outros usuários */
  share_admin_key?: boolean
  /** Eco do toggle global (meta) */
  share_admin_keys_global?: boolean
  enabled: boolean
  is_free: boolean
  /** Provedor privado cadastrado pelo próprio usuário (não compartilhado) */
  is_custom?: boolean
  models: ProviderModel[]
  masked_key?: string
  account_id?: string | null
  last_sync_at?: string | null
  last_sync_report?: SyncReport | null
}

export interface WebSearchConfig {
  enabled: boolean
  search_provider: 'duckduckgo' | 'brave'
  api_key: string
  api_key_set?: boolean
  max_results: number
  heuristic_enabled: boolean
  heuristic_sensitivity: 'low' | 'medium' | 'high'
  injection_template?: string
}

export interface FreeRegistryConfig {
  last_updated: string | null
  threshold: number
  hide_unconfirmed: boolean
}

export interface WebSearchLog {
  id: string
  conversation_id: string
  message_id: string
  query: string
  trigger_type: 'manual' | 'heuristic'
  results_count: number
  created_at: string
}

export interface StreamEndSuccessMessage {
  type: 'stream_end'
  outcome: 'success'
  message_id: string
  conversation_id: string
  turn_id?: string | null
  finish_reason?: string
  from_cache?: boolean
  cache_type?: string | null
  cache_similarity?: number | null
  artifact_id?: string | null
  artifact_type?: string | null
  artifact_title?: string | null
  artifacts?: { id: string; type: string; title: string }[]
  relay_used?: boolean
  relay_model?: string | null
  relay_status?: string | null
  memory_used?: MemoryUsedItem[]
  memory_none_relevant?: boolean
  project_sources?: ProjectSourceItem[]
  turn_status?: string | null
  web_search_used?: boolean
  web_search_query?: string
  web_search_sources?: WebSearchSource[]
  process_steps?: ProcessStep[]
  was_fallback?: boolean
  final_model_id?: string | null
  final_model_name?: string | null
  final_provider_id?: string | null
  requested_model?: string | null
  served_by?: string | null
  failover_tier?: string | null
  spliced?: boolean
  attempt_count?: number
  ui_errors?: UiError[]
  ui_dropped?: number
  ui_blocks?: UiEnvelope | null
  process_duration_ms?: number
  source_count?: number
  phase_latencies?: Record<string, number>
}

export interface StreamEndFailureMessage {
  type: 'stream_end'
  outcome: 'error' | 'empty' | 'timeout' | 'cancelled'
  reason?: string
  finish_reason?: string
  conversation_id?: string | null
  turn_id?: string | null
  message?: string
  request_id?: string | null
  turn_status?: string | null
  partial_content?: string | null
}

export type WSMessage =
  | { type: 'ready' }
  | { type: 'ping' }
  | { type: 'pong' }
  | { type: 'request_ack'; request_id?: string | null; conversation_id: string; user_message_id: string; turn_id?: string | null; project_id?: string | null; status?: string }
  | { type: 'conversation_created'; conversation_id: string; title: string; project_id?: string | null; turn_id?: string | null }
  | { type: 'tool_executing'; family: string; action?: string; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'tool_executed'; family: string; provider?: string; cached?: boolean; fallback?: boolean; source_count?: number; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'tool_failed'; family: string; error: string; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'stream_start'; conversation_id: string; turn_id?: string | null; from_cache?: boolean; cache_type?: string | null; cache_similarity?: number | null }
  | { type: 'stream_clear'; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'token'; content: string; turn_id?: string | null; conversation_id?: string | null }
  | StreamEndSuccessMessage
  | StreamEndFailureMessage
  | { type: 'ui_progress'; block: ProgressBlock }
  | { type: 'error'; message: string; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'failover_notice'; original_model: string; fallback_model: string; reason: string }
  | { type: 'project_context_notice'; message: string; tokens_est: number; safe_input_tokens: number }
  | { type: 'project_context_debug'; project_id: string; debug: unknown; file_chunks: ProjectContextFileChunk[]; chat_chunks: ProjectContextChatChunk[]; tokens_est: number; trimmed: unknown; safe_input_tokens: number; system_tokens_est: number }
  | { type: 'fusion_start'; models: string[]; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'fusion_phase'; phase: 'refining' | 'proposers' | 'grounding' | 'judge' | string; turn_id?: string | null; conversation_id?: string | null }
  | {
      type: 'fusion_status'
      model_id: string
      position?: number
      resolved_model_id?: string
      provider_id?: string
      attempt?: number
      status: FusionModelStatus
      response?: string
      confidence?: FusionConfidence | null
      confidence_reason?: string | null
      was_fallback?: boolean
      original_model_id?: string | null
      duration_ms?: number
      error_reason?: string | null
      turn_id?: string | null
      conversation_id?: string | null
    }
  | { type: 'fusion_judge_start'; model_id: string; provider_id?: string; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'fusion_grounding'; status: 'checking' | 'searching' | 'done'; queries?: string[]; found?: boolean; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'fusion_refined_prompt'; prompt: string; turn_id?: string | null; conversation_id?: string | null }
  | { type: 'artifact'; id: string; artifact_type: 'html' | 'markdown' | 'svg' | 'code' | 'jsx'; title: string; conv_id: string; msg_id: string }
  | { type: 'search_start'; query: string }
  | { type: 'process_step_start'; id: string; step_type: ProcessStepType; title: string; detail?: string }
  | { type: 'process_step_update'; id: string; detail?: string; sub_steps?: string[] }
  | { type: 'process_step_end'; id: string; status: 'completed' | 'failed'; sub_steps?: string[] }
  | ({ type: 'auto_route_decision' } & AutoRouteDecisionInfo)
  | {
      type: 'triage_decision'
      intent_tier: 'trivial' | 'specific_lookup' | 'deep_technical'
      reasoning_effort: 'low' | 'medium' | 'high'
      needs_web_search: boolean
      search_queries?: string[]
      strict_constraints?: string[]
      mode_status_pt: string
      triage_source?: string
      latency_ms?: number
    }
  | { type: 'image_pending'; conversation_id: string; message_id: string; task_id: string; prompt: string }
  | { type: 'image_ready'; conversation_id: string; message_id: string; task_id: string; attachment: Attachment }
  | { type: 'image_failed'; conversation_id: string; message_id: string; task_id: string; error: string }
  | { type: 'effort_dropped'; reason: 'failover' | 'unsupported_model' | 'provider_rejected' | 'invalid_level' }
  | { type: 'history_trimmed'; removed: number | string; kept: number; reason: 'budget' | 'trim_failed' }
  | { type: 'proactive_status'; conversation_id: string; stage: 'researching' | 'synthesizing' | string }
  | { type: 'proactive_insight'; insight: ProactiveInsight; channel_hint: ProactiveChannelHint }
  | { type: 'proactive_pending'; insights: ProactiveInsight[] }

export interface ProjectContextFileChunk {
  filename: string | null
  score: number
  preview: string
}

export interface ProjectContextChatChunk {
  conversation_id: string | null
  score: number
  preview: string
}


export interface CacheStats {
  exact: { entries: number; hits: number; tokens_saved: number }
  semantic: { entries: number; hits: number; tokens_saved: number; embedder_ready: boolean; embedder_error: string | null; embedder_state?: 'ready' | 'loading' | 'retrying' | 'missing' | 'idle' }
  total_hits: number
  total_tokens_saved: number
}

export interface CacheSettings {
  enabled: boolean
  exact_enabled: boolean
  semantic_enabled: boolean
  exact_ttl_hours: number
  semantic_ttl_hours: number
  similarity_threshold: number
}

export interface CacheEntry {
  id: string
  key: string
  model_id: string
  hits: number
  token_est: number
  created_at: string
  last_hit: string | null
}

export interface EnhancerConfig {
  enhancer_provider_id: string | null
  enhancer_model_id: string | null
  enhancer_enabled: boolean
  enhancer_system_prompt: string
}

export interface FusionModel {
  id: number
  provider_id: string
  model_id: string
  position: number
}

export interface FusionConfig {
  judge_provider_id: string
  judge_model_id: string
  judge_system_prompt: string
  enabled: boolean
  grounding_enabled: boolean
  models: FusionModel[]
}

export type FusionModelStatus = 'pending' | 'running' | 'done' | 'error'

export type FusionConfidence = 'alta' | 'media' | 'baixa'

export interface FusionStatusEntry {
  model_id: string
  provider_id?: string
  status: FusionModelStatus
  response?: string
  confidence?: FusionConfidence | null
  confidence_reason?: string | null
  position?: number
  resolved_model_id?: string
  attempt?: number
  was_fallback?: boolean
  original_model_id?: string | null
  duration_ms?: number
  error_reason?: string | null
}

// ─── Fase 7: Arquitetura de Adapters ──────────────────────────────────────────

export interface ToolCall {
  id: string;
  name: string;
  arguments: Record<string, any>;
}

export interface NormalizedMetadata {
  tokens_generated?: number;
  input_tokens?: number;
  tokens_per_second?: number;
  total_time_ms?: number;
  reasoning_time_ms?: number;
  model_id?: string;
  provider?: string;
}

export interface NormalizedResponse {
  reasoning: string | null;
  answer: string;
  isThinking?: boolean;
  toolCalls?: ToolCall[];
  metadata?: NormalizedMetadata;
}

// ─── Image Generation ──────────────────────────────────────────────────────────

export interface ImageGenConfig {
  enabled: boolean
  auto_detect: boolean
  provider_id: string
  model_id: string
  steps: number
  width: number
  height: number
  daily_cap_per_user: number
}

export interface ImageModel {
  id: string
  provider_id: string
  model_id: string
  display_name: string
  default_steps: number
  max_steps: number
  is_active: boolean
}

export interface ImageTask {
  id: string
  conversation_id: string
  user_id: string
  prompt: string
  provider_id: string
  model_id: string
  status: 'pending' | 'processing' | 'completed' | 'failed'
  error_message?: string | null
  attachment_id?: string | null
  created_at: string
  completed_at?: string | null
}

// ─── Free APIs & Tools System ────────────────────────────────────────────────

export interface CodeExecRequest {
  language: string
  code: string
  stdin?: string
}

export interface CodeExecData {
  language: string
  version?: string
  stdout: string
  stderr: string
  exit_code: number
  compile_output?: string
  execution_time_ms?: number
  source?: string
}

export interface ToolResultResponse<T = any> {
  success: boolean
  data: T | null
  error?: string | null
  provider?: string
  cached?: boolean
  latency_ms?: number
}

export interface DiagramRequest {
  type: string
  source_code: string
  width?: number
  height?: number
}

export interface DiagramData {
  diagram_type?: string
  chart_type?: string
  svg?: string
  image_url?: string
  source?: string
}

export interface ToolProviderStatus {
  id: string
  display_name: string
  base_url: string
  requires_key: boolean
  env_key_name?: string
  fallback_order: number
  enabled: boolean
  status: 'available' | 'exhausted' | 'disabled'
  consecutive_errors: number
  exhausted_at?: string | null
  estimated_reset_at?: string | null
  last_error?: string | null
  total_calls_24h: number
  cache_hit_rate: number
  avg_latency_ms: number
}

export interface ToolFamilyStatus {
  id: string
  display_name: string
  description?: string
  enabled: boolean
  ttl_seconds: number
  providers: ToolProviderStatus[]
}

export interface ToolsStatusResponse {
  families: ToolFamilyStatus[]
  global_stats: {
    total_calls_24h: number
    cache_hit_rate: number
    active_providers: number
    exhausted_providers: number
  }
}

export interface ToolUsageReport {
  period: string
  by_family: Array<{
    family: string
    calls: number
    hits: number
    latency_ms: number
  }>
  by_provider: Array<{
    provider: string
    family: string
    calls: number
    status: string
  }>
}

export interface PublicApiItem {
  id: string
  api_name: string
  description?: string
  auth?: string
  https: boolean
  cors?: string
  category?: string
  url: string
  relevance: 'high' | 'medium' | 'low' | 'none' | string
  integrated: boolean
  discovered_at: string
}

export interface PublicApisResponse {
  total: number
  limit: number
  offset: number
  apis: PublicApiItem[]
}

export interface ToolConfig {
  global_enabled: boolean
  auto_detection: boolean
  rate_limit_per_user: number
  ttls: Record<string, number>
}

