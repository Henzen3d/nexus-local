import assert from 'node:assert/strict'
import test from 'node:test'
import {
  clearAllUserDrafts,
  clearComposerDraft,
  loadComposerDraft,
  loadPendingTurn,
  reconcilePendingTurnWithServer,
  saveComposerDraft,
  savePendingTurn,
  type PendingTurnSnapshot,
  type StorageLike,
} from './draftPersistence.ts'
import type { ChatRequest } from '../types.ts'

function createMemoryStorage(): StorageLike {
  const map = new Map<string, string>()
  return {
    get length() {
      return map.size
    },
    key(index: number) {
      return Array.from(map.keys())[index] ?? null
    },
    getItem(k: string) {
      return map.has(k) ? map.get(k)! : null
    },
    setItem(k: string, v: string) {
      map.set(k, v)
    },
    removeItem(k: string) {
      map.delete(k)
    },
  }
}

function makeReq(overrides: Partial<ChatRequest> = {}): ChatRequest {
  return {
    request_id: 'turn-req-123',
    conversation_id: 'conv-1',
    message: 'Resuma os contratos',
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

test('rascunhos são isolados por (userId, conversationId, projectId) e limpos no logout', () => {
  const st = createMemoryStorage()
  saveComposerDraft('u1', 'conv-a', 'proj-1', { text: 'Texto no projeto 1', attachments: [] }, st)
  saveComposerDraft('u1', 'conv-b', 'proj-2', { text: 'Texto no projeto 2', attachments: [] }, st)
  saveComposerDraft('u2', 'conv-a', 'proj-1', { text: 'Outro usuario', attachments: [] }, st)

  assert.equal(loadComposerDraft('u1', 'conv-a', 'proj-1', st)?.text, 'Texto no projeto 1')
  assert.equal(loadComposerDraft('u1', 'conv-b', 'proj-2', st)?.text, 'Texto no projeto 2')
  assert.equal(loadComposerDraft('u1', null, null, st), null)

  clearComposerDraft('u1', 'conv-a', 'proj-1', st)
  assert.equal(loadComposerDraft('u1', 'conv-a', 'proj-1', st), null)
  assert.equal(loadComposerDraft('u1', 'conv-b', 'proj-2', st)?.text, 'Texto no projeto 2')

  clearAllUserDrafts('u1', st)
  assert.equal(loadComposerDraft('u1', 'conv-b', 'proj-2', st), null)
  // Outro usuário na mesma máquina permanece intacto
  assert.equal(loadComposerDraft('u2', 'conv-a', 'proj-1', st)?.text, 'Outro usuario')
})

test('reconcilePendingTurnWithServer recarrega quando turno concluiu no servidor e preserva parcial quando interrompido', () => {
  const st = createMemoryStorage()
  const snap: PendingTurnSnapshot = {
    request: makeReq({ conversation_id: null }),
    conversationId: 'conv-created',
    projectId: null,
    status: 'streaming',
    partialContent: 'Inicio local',
    updatedAt: Date.now(),
  }
  savePendingTurn('u1', snap, st)
  assert.equal(loadPendingTurn('u1', st)?.request.request_id, 'turn-req-123')

  const completed = reconcilePendingTurnWithServer(snap, {
    found: true,
    request_id: 'turn-req-123',
    status: 'completed',
    conversation_id: 'conv-created',
    partial_content: 'Resposta completa no servidor',
  })
  assert.equal(completed.action, 'completed_reload')
  assert.equal(completed.conversationId, 'conv-created')

  const incomplete = reconcilePendingTurnWithServer(snap, {
    found: true,
    request_id: 'turn-req-123',
    status: 'incomplete',
    conversation_id: 'conv-created',
    partial_content: 'Inicio local + trecho salvo no banco',
  })
  assert.equal(incomplete.action, 'show_incomplete')
  assert.equal(incomplete.status, 'incomplete')
  assert.equal(incomplete.partialContent, 'Inicio local + trecho salvo no banco')

  const stopped = reconcilePendingTurnWithServer(snap, {
    found: true,
    request_id: 'turn-req-123',
    status: 'stopped',
    conversation_id: 'conv-created',
    partial_content: '',
  })
  assert.equal(stopped.action, 'show_incomplete')
  assert.equal(stopped.status, 'stopped')
  assert.equal(stopped.partialContent, 'Inicio local')

  clearAllUserDrafts('u1', st)
  assert.equal(loadPendingTurn('u1', st), null)
})

test('pendingTurn persistido preserva web_search_mode=off para o retry pós-reload', () => {
  const st = createMemoryStorage()
  const snap: PendingTurnSnapshot = {
    request: makeReq({ web_search_mode: 'off', web_search: false }),
    conversationId: 'conv-1',
    projectId: null,
    status: 'failed',
    partialContent: '',
    updatedAt: Date.now(),
  }
  savePendingTurn('u1', snap, st)
  const loaded = loadPendingTurn('u1', st)
  assert.equal(loaded?.request.web_search_mode, 'off')
  assert.equal(loaded?.request.web_search, false)
  assert.equal(loaded?.request.request_id, snap.request.request_id)
})

test('pendingTurn persistido preserva use_memory=false para o retry pós-reload', () => {
  const st = createMemoryStorage()
  const snap: PendingTurnSnapshot = {
    request: makeReq({ use_memory: false }),
    conversationId: 'conv-1',
    projectId: null,
    status: 'failed',
    partialContent: '',
    updatedAt: Date.now(),
  }
  savePendingTurn('u1', snap, st)
  const loaded = loadPendingTurn('u1', st)
  assert.equal(loaded?.request.use_memory, false)
  assert.equal(loaded?.request.request_id, snap.request.request_id)
})

test('reconciliação: servidor desligado vence snapshot ligado; null legado mantém o snapshot', () => {
  const snap: PendingTurnSnapshot = {
    request: makeReq({ use_memory: true }),
    conversationId: 'conv-1',
    projectId: null,
    status: 'failed',
    partialContent: '',
    updatedAt: Date.now(),
  }

  const serverOff = reconcilePendingTurnWithServer(snap, {
    found: true,
    request_id: 'turn-req-123',
    status: 'failed',
    conversation_id: 'conv-1',
    partial_content: '',
    use_memory: false,
    memory_enabled: false,
  })
  assert.equal(serverOff.useMemory, false)

  const legacyNull = reconcilePendingTurnWithServer(snap, {
    found: true,
    request_id: 'turn-req-123',
    status: 'failed',
    conversation_id: 'conv-1',
    partial_content: '',
    use_memory: null,
    memory_enabled: null,
  })
  assert.equal(legacyNull.useMemory, true)

  const snapOff: PendingTurnSnapshot = { ...snap, request: makeReq({ use_memory: false }) }
  const legacyKeepsSnapshotOff = reconcilePendingTurnWithServer(snapOff, {
    found: true,
    request_id: 'turn-req-123',
    status: 'failed',
    conversation_id: 'conv-1',
    partial_content: '',
    use_memory: null,
  })
  assert.equal(legacyKeepsSnapshotOff.useMemory, false)

  const notFound = reconcilePendingTurnWithServer(snapOff, null)
  assert.equal(notFound.useMemory, false)
})

test('reconcilePendingTurnWithServer mapeia accepted/streaming para status streaming ate concluir', () => {
  const snap: PendingTurnSnapshot = {
    request: makeReq({ conversation_id: 'conv-bg' }),
    conversationId: 'conv-bg',
    projectId: null,
    status: 'streaming',
    partialContent: '',
    updatedAt: Date.now(),
  }

  const stillAccepted = reconcilePendingTurnWithServer(snap, {
    found: true,
    request_id: 'turn-req-123',
    status: 'accepted',
    conversation_id: 'conv-bg',
    partial_content: '',
  })
  assert.equal(stillAccepted.action, 'show_incomplete')
  assert.equal(stillAccepted.status, 'streaming')

  const streaming = reconcilePendingTurnWithServer(snap, {
    found: true,
    request_id: 'turn-req-123',
    status: 'streaming',
    conversation_id: 'conv-bg',
    partial_content: 'Trecho em progresso',
  })
  assert.equal(streaming.action, 'show_incomplete')
  assert.equal(streaming.status, 'streaming')
  assert.equal(streaming.partialContent, 'Trecho em progresso')

  const done = reconcilePendingTurnWithServer(
    { ...snap, status: 'streaming', partialContent: streaming.partialContent },
    {
      found: true,
      request_id: 'turn-req-123',
      status: 'completed',
      conversation_id: 'conv-bg',
      partial_content: 'Trecho em progresso completo',
    },
  )
  assert.equal(done.action, 'completed_reload')
  assert.equal(done.conversationId, 'conv-bg')
})
