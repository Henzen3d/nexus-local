import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { mkdtemp, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { build } from 'esbuild'
import { decodeChatFrame, isStreamEndFailure, isStreamEndSuccess } from './chatProtocol.ts'
import { StreamDraftBuffer } from './streamDraftBuffer.ts'

test('useChat handlers intermediários nunca encerram o turno (isGeneratingRef permanece true)', () => {
  const source = readFileSync(
    new URL('../hooks/useChat.ts', import.meta.url),
    'utf8'
  )

  const intermediateCases = [
    'request_ack',
    'stream_start',
    'stream_clear',
    'token',
    'ui_progress',
    'search_start',
    'tool_executing',
    'tool_executed',
    'tool_failed',
    'process_step_start',
    'process_step_update',
    'process_step_end',
    'auto_route_decision',
    'failover_notice',
    'fusion_start',
    'fusion_phase',
    'fusion_status',
    'fusion_judge_start',
    'fusion_grounding',
    'fusion_refined_prompt',
  ]

  for (const caseName of intermediateCases) {
    const regex = new RegExp(`case '${caseName}':[\\s\\S]*?break`)
    const match = source.match(regex)
    assert.ok(match, `case '${caseName}' deve existir no switch de mensagens`)
    assert.equal(
      match[0].includes('isGeneratingRef.current = false'),
      false,
      `case '${caseName}' é intermediário e NUNCA pode setar isGeneratingRef.current = false`
    )
  }
})

test('Os 4 encerramentos permitidos centralizam descarte do rascunho e finalizam o turno', () => {
  const source = readFileSync(
    new URL('../hooks/useChat.ts', import.meta.url),
    'utf8'
  )

  // 1. stream_end
  const streamEndMatch = source.match(/case 'stream_end':[\s\S]*?break/)
  assert.ok(streamEndMatch)
  assert.ok(streamEndMatch[0].includes('isGeneratingRef.current = false'))
  assert.ok(streamEndMatch[0].includes('isStreamEndSuccess(msg)'))
  assert.ok(streamEndMatch[0].includes('s.discardStreamDraft()'))

  // 2. error
  const errorMatch = source.match(/case 'error':[\s\S]*?break/)
  assert.ok(errorMatch)
  assert.ok(errorMatch[0].includes('isGeneratingRef.current = false'))
  assert.ok(errorMatch[0].includes('s.discardStreamDraft()'), 'error fatal deve usar ação centralizada discardStreamDraft')

  // 3. onclose (cobre queda antes ou depois de stream_start)
  const oncloseMatch = source.match(/ws\.onclose = \([\s\S]*?clearHeartbeat\(\)[\s\S]*?isGeneratingRef\.current = false[\s\S]*?st\.discardStreamDraft\(\)/)
  assert.ok(oncloseMatch, 'onclose do WebSocket deve descartar rascunho e destravar isGeneratingRef')

  // 4. stopStream
  const stopStreamMatch = source.match(/const stopStream = useCallback\(\(\) => {[\s\S]*?isGeneratingRef\.current = false[\s\S]*?flushStreamDraft\(\)/)
  assert.ok(stopStreamMatch, 'stopStream explícito deve dar flush síncrono e encerrar isGeneratingRef')
})

test('decodeChatFrame aceita frames request_ack e tool_* verificáveis', () => {
  const ack = decodeChatFrame(JSON.stringify({
    type: 'request_ack',
    request_id: 'req-1',
    conversation_id: 'conv-1',
    user_message_id: 'msg-1',
    status: 'streaming',
  }))
  assert.ok(ack && ack.type === 'request_ack')

  const execing = decodeChatFrame(JSON.stringify({ type: 'tool_executing', family: 'weather', action: 'current' }))
  assert.ok(execing && execing.type === 'tool_executing')

  const execed = decodeChatFrame(JSON.stringify({ type: 'tool_executed', family: 'weather', provider: 'open-meteo', cached: true, fallback: false }))
  assert.ok(execed && execed.type === 'tool_executed' && execed.cached === true)

  const failed = decodeChatFrame(JSON.stringify({ type: 'tool_failed', family: 'weather', error: 'timeout' }))
  assert.ok(failed && failed.type === 'tool_failed' && failed.family === 'weather')
})

test('clearStreamDraft zera streamingContent e streamingUiBlocks sem criar mensagem prematura', () => {
  const storeSource = readFileSync(
    new URL('../store/useStore.ts', import.meta.url),
    'utf8'
  )

  const clearMatch = storeSource.match(/clearStreamDraft:\s*\(\)\s*=>\s*\{[\s\S]*?\}/)
  assert.ok(clearMatch, 'clearStreamDraft deve ser declarado na store')
  assert.ok(clearMatch[0].includes("streamingContent: ''"), 'deve zerar streamingContent')
  assert.ok(clearMatch[0].includes('streamingUiBlocks: null'), 'deve zerar streamingUiBlocks')
  assert.equal(clearMatch[0].includes('finalizeStream'), false, 'não pode finalizar a mensagem prematuramente no clear')

  const chatSource = readFileSync(
    new URL('../hooks/useChat.ts', import.meta.url),
    'utf8'
  )
  const streamClearCase = chatSource.match(/case 'stream_clear':[\s\S]*?break/)
  assert.ok(streamClearCase, "case 'stream_clear' deve existir")
  assert.ok(streamClearCase[0].includes('s.clearStreamDraft()'), 'deve chamar clearStreamDraft ao receber stream_clear')
  assert.equal(streamClearCase[0].includes('isGeneratingRef.current = false'), false, 'stream_clear não pode encerrar o turno')
})

test('Smart Scroll Anchor e botão flutuante em ChatWindow', () => {
  const chatSource = readFileSync(
    new URL('../components/ChatWindow.tsx', import.meta.url),
    'utf8'
  )

  // ChatWindow não assina streamingContent diretamente
  assert.equal(chatSource.includes('streamingContent'), false)

  // Botão flutuante existe e usa a chave i18n correta
  assert.ok(chatSource.includes('scroll-to-bottom-btn'))
  assert.ok(chatSource.includes('scrollToBottom'))
  assert.ok(chatSource.includes("t('chat.scrollToBottom'"))
  assert.ok(chatSource.includes('ChevronDown'))
  assert.ok(chatSource.includes('handleScroll'))
  assert.ok(chatSource.includes('onScroll={handleScroll}'))
})

test('T2.4: decodeChatFrame valida todas as fixtures canônicas compartilhadas com Python', () => {
  const fixtureRaw = readFileSync(
    new URL('../../../backend/tests/fixtures/chat_ws_contract.json', import.meta.url),
    'utf8'
  )
  const fixture = JSON.parse(fixtureRaw) as {
    valid_frames: Array<{ name: string; payload: Record<string, unknown>; expect_kind: string }>
    invalid_raw_frames: string[]
    incomplete_success_frame: Record<string, unknown>
  }

  for (const entry of fixture.valid_frames) {
    const decoded = decodeChatFrame(JSON.stringify(entry.payload))
    assert.ok(decoded, `fixture válida deveria decodificar: ${entry.name}`)
    if (entry.expect_kind === 'stream_end_success') {
      assert.equal(isStreamEndSuccess(decoded), true, `esperado stream_end_success em ${entry.name}`)
      assert.equal(isStreamEndFailure(decoded), false)
    } else if (entry.expect_kind === 'stream_end_failure') {
      assert.equal(isStreamEndFailure(decoded), true, `esperado stream_end_failure em ${entry.name}`)
      assert.equal(isStreamEndSuccess(decoded), false)
    } else if (entry.expect_kind === 'proactive') {
      assert.ok(decoded.type.startsWith('proactive_'))
    } else {
      assert.equal(decoded.type, entry.expect_kind)
    }
  }

  for (const badRaw of fixture.invalid_raw_frames) {
    assert.equal(decodeChatFrame(badRaw), null, `frame inválido deveria retornar null: ${badRaw}`)
  }

  // Frame stream_end de sucesso SEM message_id nunca pode criar bolha de sucesso
  const incompleteDecoded = decodeChatFrame(JSON.stringify(fixture.incomplete_success_frame))
  assert.ok(incompleteDecoded)
  assert.equal(isStreamEndSuccess(incompleteDecoded), false)
  assert.equal(isStreamEndFailure(incompleteDecoded), true)
})

test('T2.3: StreamDraftBuffer isola turnos, impede commit de frame antigo após reset/clear e suporta aba oculta', () => {
  const commits: Array<{ text: string; turnId: string | null }> = []
  let nextFrameId = 1
  const scheduledFrames = new Map<number, () => void>()
  let hidden = false

  const buf = new StreamDraftBuffer({
    onCommit: (text, turnId) => commits.push({ text, turnId }),
    flushThresholdChars: 20,
    maxBufferChars: 40,
    hiddenFlushMs: 10,
    scheduler: {
      requestFrame: (cb) => {
        const id = nextFrameId++
        scheduledFrames.set(id, cb)
        return id
      },
      cancelFrame: (id) => {
        scheduledFrames.delete(id)
      },
      isHidden: () => hidden,
    },
  })

  // 1. Token antes do frame + flush síncrono no final/Parar não perde cauda
  buf.bindTurn('turn-A')
  buf.append('Olá ', 'turn-A')
  buf.append('mundo', 'turn-A')
  assert.equal(commits.length, 0)
  buf.flushSync()
  assert.deepEqual(commits, [{ text: 'Olá mundo', turnId: 'turn-A' }])

  // 2. Token de turno antigo é ignorado quando turno novo já está ativo
  commits.length = 0
  buf.bindTurn('turn-B')
  const acceptedStale = buf.append('token-velho', 'turn-A')
  assert.equal(acceptedStale, false)
  buf.append('token-novo', 'turn-B')
  buf.flushSync()
  assert.deepEqual(commits, [{ text: 'token-novo', turnId: 'turn-B' }])

  // 3. Reset/clear/logout cancela frame pendente e impede commit mesmo se callback RAF disparar atrasado
  commits.length = 0
  buf.bindTurn('turn-C')
  buf.append('parcial', 'turn-C')
  const capturedCallbacks = [...scheduledFrames.values()]
  buf.discard()
  for (const cb of capturedCallbacks) cb()
  assert.equal(commits.length, 0, 'callback de frame antigo nunca pode commitar após discard')

  // 4. Aba oculta + limite de memória descarrega automaticamente sem perder dados
  commits.length = 0
  hidden = true
  buf.bindTurn('turn-D')
  buf.append('1234567890123456789012345', 'turn-D') // >= flushThresholdChars (20) -> flush imediato
  assert.deepEqual(commits, [{ text: '1234567890123456789012345', turnId: 'turn-D' }])
})

test('buffer mantém todo o conteúdo no limite e flush por timer quando RAF não dispara', () => {
  const chunks: string[] = []
  let timer: (() => void) | undefined
  const buf = new StreamDraftBuffer({
    onCommit: (chunk) => chunks.push(chunk),
    flushThresholdChars: 4,
    maxBufferChars: 4,
    scheduler: {
      requestFrame: () => 1,
      cancelFrame: () => {},
      setTimer: (callback) => {
        timer = callback
        return 1 as unknown as ReturnType<typeof setTimeout>
      },
      clearTimer: () => { timer = undefined },
      isHidden: () => false,
    },
  })
  buf.bindTurn('turn')
  buf.append('ab', 'turn')
  buf.append('cdefghijk', 'turn')
  assert.ok(buf.bufferedLength <= 4)
  timer?.()
  assert.equal(chunks.join(''), 'abcdefghijk')
  assert.ok(chunks.every((chunk) => chunk.length <= 4))
})

test('terminal não propaga metadados opcionais malformados e reconhece cancelamento legado', () => {
  const event = decodeChatFrame(JSON.stringify({
    type: 'stream_end', outcome: 'success', conversation_id: 'c', message_id: 'm',
    process_steps: { length: 1 }, web_search_sources: ['inválido'], phase_latencies: 'inválido',
  }))
  assert.ok(event && isStreamEndSuccess(event))
  assert.equal(event.process_steps, undefined)
  assert.deepEqual(event.web_search_sources, [])
  assert.equal(event.phase_latencies, undefined)
  const cancelled = decodeChatFrame('{"type":"stream_end","finish_reason":"cancelled","message_id":"m","conversation_id":"c"}')
  assert.ok(cancelled && isStreamEndFailure(cancelled))
  assert.equal(cancelled.outcome, 'cancelled')
})

test('useChat mantém isolamento na troca de chat, terminal legado, imagem e perda de conexão', async () => {
  const dir = await mkdtemp(join(process.cwd(), 'node_modules', '.chat-socket-probe-'))
  try {
    const outfile = join(dir, 'probe.mjs')
    await build({
      entryPoints: ['scripts/tests/chatSocketProbe.tsx'],
      outfile,
      bundle: true,
      packages: 'external',
      platform: 'node',
      format: 'esm',
      jsx: 'automatic',
      logOverride: { 'duplicate-object-key': 'silent' },
      define: {
        'import.meta.env.VITE_API_URL': 'undefined',
        'import.meta.env.VITE_WS_URL': 'undefined',
        'import.meta.env.DEV': 'false',
      },
    })
    const { runChatSocketProbe } = await import(pathToFileURL(outfile).href)
    await runChatSocketProbe()
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})

test('F-07: decodeChatFrame aceita fusion_status completo e legado sem provider_id', () => {
  const full = decodeChatFrame(JSON.stringify({
    type: 'fusion_status',
    model_id: 'p1/m1_alt',
    position: 0,
    resolved_model_id: 'p1/m1_alt',
    provider_id: 'p1',
    attempt: 2,
    status: 'done',
    was_fallback: true,
    original_model_id: 'p1/m1',
    duration_ms: 420,
    turn_id: 'turn-1',
  }))
  assert.ok(full && full.type === 'fusion_status')
  assert.equal(full.position, 0)
  assert.equal(full.was_fallback, true)
  assert.equal(full.resolved_model_id, 'p1/m1_alt')
  assert.equal(full.attempt, 2)

  const legacyErr = decodeChatFrame(JSON.stringify({
    type: 'fusion_status',
    model_id: 'p2/m2',
    status: 'error',
    error_reason: 'timeout',
  }))
  assert.ok(legacyErr && legacyErr.type === 'fusion_status')
  assert.equal(legacyErr.status, 'error')
  assert.equal(legacyErr.error_reason, 'timeout')
})

test('F-07: store indexa Fusion por turn_id, torna replay idempotente e isola turnos antigos', async () => {
  const dir = await mkdtemp(join(process.cwd(), 'node_modules', '.fusion-store-probe-'))
  const prevDoc = (globalThis as Record<string, unknown>).document
  const prevWindow = (globalThis as Record<string, unknown>).window
  const prevStorage = (globalThis as Record<string, unknown>).localStorage
  try {
    ;(globalThis as Record<string, unknown>).document = {
      documentElement: {
        lang: 'pt-BR',
        setAttribute: () => {},
        style: { setProperty: () => {} },
        classList: { add: () => {}, remove: () => {}, toggle: () => {} },
      },
      hidden: false,
      visibilityState: 'visible',
    }
    if (!prevWindow) {
      ;(globalThis as Record<string, unknown>).window = {
        location: { origin: 'http://localhost' },
        matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
      }
    }
    if (!prevStorage) {
      const bag = new Map<string, string>()
      ;(globalThis as Record<string, unknown>).localStorage = {
        getItem: (k: string) => bag.get(k) ?? null,
        setItem: (k: string, v: string) => { bag.set(k, v) },
        removeItem: (k: string) => { bag.delete(k) },
      }
    }
    const outfile = join(dir, 'store.mjs')
    await build({
      entryPoints: ['src/store/useStore.ts'],
      outfile,
      bundle: true,
      packages: 'external',
      platform: 'node',
      format: 'esm',
      logOverride: { 'duplicate-object-key': 'silent' },
      define: {
        'import.meta.env.VITE_API_URL': 'undefined',
        'import.meta.env.VITE_WS_URL': 'undefined',
        'import.meta.env.DEV': 'false',
      },
    })
    const storeMod = await import(pathToFileURL(outfile).href)
    const useStore = storeMod.useStore
    useStore.setState({
      messages: [
        {
          id: 'fusion-persisted-old',
          role: 'fusion_status',
          content: '',
          turn_id: 'persisted-old',
          fusion_statuses: [{ model_id: 'old/m', provider_id: 'old', status: 'done', position: 0 }],
          fusion_judge_model_id: 'old/judge',
        },
      ],
      activeStreamTurnId: 'turn-1',
      activeFusionMessageId: null,
      activeFusionTurnKey: null,
    })

    // 1. Inicia turno-1
    useStore.getState().setFusionStatuses([
      { model_id: 'p1/m1', provider_id: '', status: 'pending', position: 0 },
      { model_id: 'p2/m2', provider_id: '', status: 'pending', position: 1 },
    ], 'turn-1')
    assert.equal(useStore.getState().messages.filter((m: { role: string }) => m.role === 'fusion_status').length, 2)

    // 2. Replay idempotente no reattach não duplica card nem posições
    useStore.getState().setFusionStatuses([
      { model_id: 'p1/m1', provider_id: '', status: 'pending', position: 0 },
      { model_id: 'p2/m2', provider_id: '', status: 'pending', position: 1 },
    ], 'turn-1')
    assert.equal(useStore.getState().messages.filter((m: { role: string }) => m.role === 'fusion_status').length, 2)

    // 3. Evento tardio de outro turno nunca muta o card ativo nem o histórico
    useStore.getState().updateFusionStatus({
      model_id: 'p1/m1',
      position: 0,
      status: 'error',
      error_reason: 'timeout',
      turn_id: 'turn-stale',
    })
    const card1Before = useStore.getState().messages.find((m: { turn_id?: string | null }) => m.turn_id === 'turn-1')!
    assert.equal(card1Before.fusion_statuses![0].status, 'pending')

    // 4. Evento válido atualiza fallback, attempt, duration_ms e partial timeout por posição
    useStore.getState().updateFusionStatus({
      model_id: 'p1/m1_alt',
      position: 0,
      resolved_model_id: 'p1/m1_alt',
      original_model_id: 'p1/m1',
      was_fallback: true,
      provider_id: 'p1',
      attempt: 2,
      duration_ms: 510,
      status: 'done',
      turn_id: 'turn-1',
    })
    useStore.getState().setFusionPartial(true, 'turn-1')

    const card1After = useStore.getState().messages.find((m: { turn_id?: string | null }) => m.turn_id === 'turn-1')!
    assert.equal(card1After.fusion_statuses!.length, 2)
    assert.equal(card1After.fusion_statuses![0].was_fallback, true)
    assert.equal(card1After.fusion_statuses![0].resolved_model_id, 'p1/m1_alt')
    assert.equal(card1After.fusion_statuses![0].attempt, 2)
    assert.equal(card1After.fusion_statuses![0].duration_ms, 510)
    assert.equal(card1After.fusion_is_partial, true)

    // Histórico permanece intocado
    const oldCard = useStore.getState().messages.find((m: { id: string }) => m.id === 'fusion-persisted-old')!
    assert.equal(oldCard.fusion_statuses![0].model_id, 'old/m')
  } finally {
    if (prevDoc === undefined) delete (globalThis as Record<string, unknown>).document
    else (globalThis as Record<string, unknown>).document = prevDoc
    if (prevWindow === undefined) delete (globalThis as Record<string, unknown>).window
    else (globalThis as Record<string, unknown>).window = prevWindow
    if (prevStorage === undefined) delete (globalThis as Record<string, unknown>).localStorage
    else (globalThis as Record<string, unknown>).localStorage = prevStorage
    await rm(dir, { recursive: true, force: true })
  }
})
