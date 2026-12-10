import assert from 'node:assert/strict'
import test from 'node:test'
import {
  applyWebSearchMode,
  isWebSearchMode,
  legacyWebSearchFlag,
  nextWebSearchMode,
  normalizeRetryRequest,
  resolveWebSearchMode,
  WEB_SEARCH_MODES,
} from './webSearchMode.ts'
import type { ChatRequest } from '../types.ts'

function makeReq(overrides: Partial<ChatRequest> = {}): ChatRequest {
  return {
    request_id: 'req-wsm-1',
    conversation_id: 'conv-1',
    message: 'Qual foi o resultado da eleição?',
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

test('payload dos três modos: web_search_mode tipado e legado coerente', () => {
  assert.deepEqual([...WEB_SEARCH_MODES], ['auto', 'on', 'off'])

  const auto = applyWebSearchMode(makeReq(), 'auto')
  assert.equal(auto.web_search_mode, 'auto')
  assert.equal(auto.web_search, false)

  const on = applyWebSearchMode(makeReq(), 'on')
  assert.equal(on.web_search_mode, 'on')
  assert.equal(on.web_search, true)

  const off = applyWebSearchMode(makeReq({ web_search: true }), 'off')
  assert.equal(off.web_search_mode, 'off')
  assert.equal(off.web_search, false)

  // O pedido original não é mutado.
  const base = makeReq()
  applyWebSearchMode(base, 'on')
  assert.equal(base.web_search, false)
  assert.equal(base.web_search_mode, undefined)
})

test('resolveWebSearchMode espelha a precedência do backend e o legado', () => {
  assert.equal(resolveWebSearchMode({}), 'auto')
  assert.equal(resolveWebSearchMode({ web_search: true }), 'on')
  assert.equal(resolveWebSearchMode({ web_search: false }), 'auto')
  assert.equal(resolveWebSearchMode({ web_search_mode: 'off', web_search: true }), 'off')
  assert.equal(resolveWebSearchMode({ web_search_mode: 'on', web_search: false }), 'on')
  assert.equal(resolveWebSearchMode({ web_search_mode: 'auto', web_search: true }), 'auto')
  assert.equal(resolveWebSearchMode({ web_search_mode: 'bogus', web_search: true }), 'on')
  assert.equal(resolveWebSearchMode({ web_search_mode: null }), 'auto')
  assert.equal(resolveWebSearchMode(null), 'auto')
  assert.equal(resolveWebSearchMode(undefined), 'auto')
})

test('retry de pedido enviado com off mantém off mesmo se o seletor mudou', () => {
  // Pedido original enviado com off (persistido em pendingTurn/lastUserMessage).
  const original = applyWebSearchMode(makeReq(), 'off')
  // Usuário muda o seletor para "on" antes de tentar de novo.
  const currentSelectorMode = 'on' as const
  assert.notEqual(currentSelectorMode, original.web_search_mode)

  const retry = normalizeRetryRequest(original)
  assert.equal(retry.web_search_mode, 'off')
  assert.equal(retry.web_search, false)
  assert.equal(retry.request_id, original.request_id)
  assert.equal(retry.message, original.message)

  // Mesmo payload conflitante guardado: o modo gravado no pedido vence.
  const conflicting = normalizeRetryRequest(makeReq({ web_search_mode: 'off', web_search: true }))
  assert.equal(conflicting.web_search_mode, 'off')
  assert.equal(conflicting.web_search, false)
})

test('retry legado sem web_search_mode deriva do web_search enviado', () => {
  assert.equal(normalizeRetryRequest(makeReq({ web_search: true })).web_search_mode, 'on')
  assert.equal(normalizeRetryRequest(makeReq({ web_search: false })).web_search_mode, 'auto')
  const bare = makeReq()
  delete bare.web_search_mode
  assert.equal(normalizeRetryRequest(bare).web_search_mode, 'auto')
})

test('validação tipada e ciclo do botão compacto', () => {
  assert.equal(isWebSearchMode('auto'), true)
  assert.equal(isWebSearchMode('on'), true)
  assert.equal(isWebSearchMode('off'), true)
  assert.equal(isWebSearchMode('ON'), false)
  assert.equal(isWebSearchMode(''), false)
  assert.equal(isWebSearchMode(null), false)
  assert.equal(isWebSearchMode(1), false)

  assert.equal(legacyWebSearchFlag('on'), true)
  assert.equal(legacyWebSearchFlag('auto'), false)
  assert.equal(legacyWebSearchFlag('off'), false)

  assert.equal(nextWebSearchMode('auto'), 'on')
  assert.equal(nextWebSearchMode('on'), 'off')
  assert.equal(nextWebSearchMode('off'), 'auto')
})
