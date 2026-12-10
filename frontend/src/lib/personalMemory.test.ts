import assert from 'node:assert/strict'
import test from 'node:test'
import {
  applyUsePersonalMemory,
  explicitUsePersonalMemory,
  normalizeRetryMemoryRequest,
  resolveUsePersonalMemory,
} from './personalMemory.ts'
import type { ChatRequest } from '../types.ts'

function makeReq(overrides: Partial<ChatRequest> = {}): ChatRequest {
  return {
    request_id: 'req-mem-1',
    conversation_id: 'conv-1',
    message: 'Qual framework devo usar?',
    model_id: 'auto',
    provider_id: 'auto',
    fusion: false,
    web_search: false,
    use_memory: true,
    project_context_debug: false,
    client_timezone_offset: 180,
    ...overrides,
  }
}

test('envio ligado/desligado congela use_memory no pedido sem mutar o original', () => {
  const base = makeReq()
  const on = applyUsePersonalMemory(base, true)
  const off = applyUsePersonalMemory(base, false)
  assert.equal(on.use_memory, true)
  assert.equal(off.use_memory, false)
  assert.equal(base.use_memory, true)
  assert.equal(off.request_id, base.request_id)
})

test('retry após mudar o seletor preserva a escolha do pedido original', () => {
  const original = applyUsePersonalMemory(makeReq(), false)
  // A pessoa liga o seletor para os próximos pedidos antes de tentar de novo.
  const currentSelectorChoice = true
  assert.notEqual(currentSelectorChoice, original.use_memory)

  const retry = normalizeRetryMemoryRequest(original)
  assert.equal(retry.use_memory, false)
  assert.equal(retry.request_id, original.request_id)
  assert.equal(retry.message, original.message)
})

test('servidor explícito vence snapshot local divergente na reconstrução', () => {
  // Snapshot local ligado, servidor gravou desligado: vale o servidor.
  assert.equal(resolveUsePersonalMemory({ use_memory: false }, { use_memory: true }), false)
  assert.equal(resolveUsePersonalMemory({ memory_enabled: false }, { use_memory: true }), false)
  assert.equal(resolveUsePersonalMemory({ memory_enabled: 0 }, { use_memory: true }), false)
  // E o inverso também: servidor ligado vence snapshot desligado.
  assert.equal(resolveUsePersonalMemory({ use_memory: true }, { use_memory: false }), true)
  assert.equal(resolveUsePersonalMemory({ memory_enabled: 1 }, { use_memory: false }), true)
})

test('sem valor no servidor, vale o snapshot; sem snapshot, padrão legado ligado', () => {
  assert.equal(resolveUsePersonalMemory({ use_memory: null }, { use_memory: false }), false)
  assert.equal(resolveUsePersonalMemory({ memory_enabled: null }, { use_memory: false }), false)
  assert.equal(resolveUsePersonalMemory(null, { use_memory: true }), true)
  assert.equal(resolveUsePersonalMemory(null, null), true)
  assert.equal(resolveUsePersonalMemory(undefined, undefined), true)
})

test('registro legado sem escolha explícita normaliza para ligado no retry', () => {
  const legacy = makeReq()
  delete (legacy as Partial<ChatRequest>).use_memory
  assert.equal(explicitUsePersonalMemory(legacy), null)
  assert.equal(normalizeRetryMemoryRequest(legacy).use_memory, true)

  // Snapshot legado persistido também não tem escolha: servidor null + snapshot
  // sem o campo cai no padrão ligado.
  assert.equal(resolveUsePersonalMemory({ use_memory: null }, legacy), true)
})
