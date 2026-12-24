import type { ChatRequest } from '../types'

export interface PersonalMemoryCarrier {
  use_memory?: unknown
  memory_enabled?: unknown
}

/**
 * Escolha explícita de memória pessoal de um pedido/registro.
 *
 * `use_memory` (payload do cliente) e `memory_enabled` (registro do servidor)
 * são aceitos como booleanos — ou 0/1 vindos do SQLite. Qualquer outro valor
 * (inclusive `null` de registros legados) significa "sem escolha gravada".
 */
export function explicitUsePersonalMemory(
  carrier: PersonalMemoryCarrier | null | undefined,
): boolean | null {
  if (!carrier) return null
  if (typeof carrier.use_memory === 'boolean') return carrier.use_memory
  if (typeof carrier.memory_enabled === 'boolean') return carrier.memory_enabled
  if (carrier.memory_enabled === 1) return true
  if (carrier.memory_enabled === 0) return false
  return null
}

/**
 * Resolve a escolha efetiva com a precedência de retomada:
 * servidor/pedido explícito vence; na ausência dele, o snapshot original;
 * sem nenhum dos dois, o padrão legado ligado.
 */
export function resolveUsePersonalMemory(
  primary: PersonalMemoryCarrier | null | undefined,
  fallback?: PersonalMemoryCarrier | null,
): boolean {
  return explicitUsePersonalMemory(primary) ?? explicitUsePersonalMemory(fallback) ?? true
}

/** Devolve uma cópia do pedido com `use_memory` congelado na escolha informada. */
export function applyUsePersonalMemory<T extends ChatRequest>(request: T, enabled: boolean): T {
  return { ...request, use_memory: enabled }
}

/**
 * Retry: normaliza o pedido guardado (pendingTurn/lastUserMessage) a partir da
 * escolha do pedido original — nunca do seletor atual. Pedidos legados sem a
 * escolha explícita seguem o padrão ligado.
 */
export function normalizeRetryMemoryRequest<T extends ChatRequest>(request: T): T {
  return applyUsePersonalMemory(request, resolveUsePersonalMemory(request))
}
