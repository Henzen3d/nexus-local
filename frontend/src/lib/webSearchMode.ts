import type { ChatRequest, WebSearchMode } from '../types'

export const WEB_SEARCH_MODES: readonly WebSearchMode[] = ['auto', 'on', 'off']

export function isWebSearchMode(value: unknown): value is WebSearchMode {
  return value === 'auto' || value === 'on' || value === 'off'
}

/** Flag legada derivada do modo: só `on` pede busca explicitamente. */
export function legacyWebSearchFlag(mode: WebSearchMode): boolean {
  return mode === 'on'
}

interface WebSearchModeCarrier {
  web_search_mode?: unknown
  web_search?: unknown
}

/**
 * Modo efetivo de um pedido, espelhando a precedência do backend:
 * `web_search_mode` válido vence; na ausência dele, o legado
 * `web_search=true` vira `on` e `false`/ausente vira `auto`.
 */
export function resolveWebSearchMode(carrier: WebSearchModeCarrier | null | undefined): WebSearchMode {
  if (carrier && isWebSearchMode(carrier.web_search_mode)) return carrier.web_search_mode
  return carrier?.web_search === true ? 'on' : 'auto'
}

/** Devolve uma cópia do pedido com `web_search_mode` e o legado coerentes com `mode`. */
export function applyWebSearchMode<T extends WebSearchModeCarrier>(request: T, mode: WebSearchMode): T & {
  web_search_mode: WebSearchMode
  web_search: boolean
} {
  return { ...request, web_search_mode: mode, web_search: legacyWebSearchFlag(mode) }
}

/**
 * Retry: normaliza o pedido guardado (pendingTurn/lastUserMessage) a partir
 * do modo do pedido original — nunca do seletor atual. Pedidos legados sem
 * `web_search_mode` derivam o modo do `web_search` que foi enviado.
 */
export function normalizeRetryRequest<T extends ChatRequest>(request: T): T & {
  web_search_mode: WebSearchMode
  web_search: boolean
} {
  return applyWebSearchMode(request, resolveWebSearchMode(request))
}

/** Próximo modo no ciclo do botão compacto (auto → on → off → auto). */
export function nextWebSearchMode(mode: WebSearchMode): WebSearchMode {
  if (mode === 'auto') return 'on'
  if (mode === 'on') return 'off'
  return 'auto'
}
