import test from 'node:test'
import assert from 'node:assert/strict'
import {
  budgetLine,
  buildExecutionSteps,
  cleanPlanText,
  deepResearchErrorCode,
  gapKind,
  isActiveDeepResearchStatus,
  isCancellableDeepResearchStatus,
  isDeepResearchContextCurrent,
  isTerminalDeepResearchStatus,
  jobBelongsToConversation,
  loadPersistedJobs,
  makeIdempotencyKey,
  messageFromJob,
  messagesIncludeJob,
  normalizePlanDraft,
  parseAllowedDomainsInput,
  removePersistedJob,
  reportPayloadFromJob,
  savePersistedJob,
  validatePlanDraft,
} from './deepResearch.ts'
import type { DeepResearchJob } from '../types.ts'
import type { StorageLike } from './draftPersistence.ts'

function fakeStorage(): StorageLike & { map: Map<string, string> } {
  const map = new Map<string, string>()
  return {
    map,
    getItem: (k) => (map.has(k) ? map.get(k)! : null),
    setItem: (k, v) => void map.set(k, v),
    removeItem: (k) => void map.delete(k),
  }
}

function baseJob(overrides: Partial<DeepResearchJob> = {}): DeepResearchJob {
  return {
    id: 'dr_abc',
    user_id: 'user-1',
    conversation_id: 'conv-1',
    project_id: null,
    plan: {
      objective: 'Objetivo',
      questions: ['Q1?'],
      scope: 'Web pública',
      allowed_domains: [],
      revision: 2,
    },
    frozen_plan: null,
    config: { limits: { max_rounds: 3, max_queries: 8, max_urls: 12, max_model_calls: 2, max_tokens: 8000, total_seconds: 120 } },
    status: 'draft',
    status_reason: null,
    error_code: null,
    budget: {
      limits: { max_rounds: 3, max_queries: 8, max_urls: 12, max_model_calls: 2, max_tokens: 8000, total_seconds: 120 },
      used: { rounds: 1, queries: 2, urls: 3, model_calls: 1, tokens: 1200 },
    },
    attempts: 0,
    progress: {},
    result: null,
    started_at: null,
    deadline_at: null,
    created_at: '2026-01-01 00:00:00',
    updated_at: '2026-01-01 00:00:00',
    completed_at: null,
    cancelled_at: null,
    ...overrides,
  }
}

test('statuses: terminal / active / cancellable', () => {
  for (const s of ['completed', 'partial', 'failed', 'cancelled']) {
    assert.equal(isTerminalDeepResearchStatus(s), true, s)
    assert.equal(isActiveDeepResearchStatus(s), false, s)
  }
  for (const s of ['draft', 'queued']) {
    assert.equal(isTerminalDeepResearchStatus(s), false, s)
  }
  assert.equal(isActiveDeepResearchStatus('queued'), true)
  assert.equal(isActiveDeepResearchStatus('running'), true)
  assert.equal(isActiveDeepResearchStatus('draft'), false)
  assert.equal(isCancellableDeepResearchStatus('draft'), true)
  assert.equal(isCancellableDeepResearchStatus('queued'), true)
  assert.equal(isCancellableDeepResearchStatus('running'), true)
  assert.equal(isCancellableDeepResearchStatus('completed'), false)
  assert.equal(isCancellableDeepResearchStatus('cancelled'), false)
  assert.equal(isTerminalDeepResearchStatus(null), false)
  assert.equal(isTerminalDeepResearchStatus(undefined), false)
})

test('makeIdempotencyKey is unique per call and namespaced by job+revision', () => {
  const a = makeIdempotencyKey('dr_abc', 2)
  const b = makeIdempotencyKey('dr_abc', 2)
  assert.notEqual(a, b)
  assert.ok(a.startsWith('dr-dr_abc-2-'))
  assert.ok(a.length <= 200)
})

test('cleanPlanText collapses whitespace and truncates', () => {
  assert.equal(cleanPlanText('  olá \n\t mundo  ', 100), 'olá mundo')
  assert.equal(cleanPlanText('abcdef', 3), 'abc')
  assert.equal(cleanPlanText(null, 10), '')
  assert.equal(cleanPlanText(undefined, 10), '')
})

test('parseAllowedDomainsInput splits, trims, lowercases and dedupes', () => {
  assert.deepEqual(
    parseAllowedDomainsInput('Example.COM, www.foo.org\nbar.net; example.com'),
    ['example.com', 'www.foo.org', 'bar.net'],
  )
  assert.deepEqual(parseAllowedDomainsInput(''), [])
  assert.deepEqual(parseAllowedDomainsInput(' , \n '), [])
})

test('validatePlanDraft mirrors backend constraints', () => {
  assert.equal(validatePlanDraft({ objective: 'O', questions: ['Q?'], scope: 'S' }), null)
  assert.equal(validatePlanDraft({ objective: ' ', questions: ['Q?'], scope: 'S' }), 'objectiveRequired')
  assert.equal(validatePlanDraft({ objective: 'O', questions: ['Q?'], scope: '' }), 'scopeRequired')
  assert.equal(validatePlanDraft({ objective: 'O', questions: [], scope: 'S' }), 'questionsRequired')
  assert.equal(validatePlanDraft({ objective: 'O', questions: [' '], scope: 'S' }), 'questionsRequired')
  assert.equal(
    validatePlanDraft({ objective: 'O', questions: ['1', '2', '3', '4', '5', '6', '7', '8', '9'], scope: 'S' }),
    'tooManyQuestions',
  )
  assert.equal(
    validatePlanDraft({ objective: 'x'.repeat(1001), questions: ['Q?'], scope: 'S' }),
    'objectiveRequired',
  )
  assert.equal(
    validatePlanDraft({ objective: 'O', questions: ['x'.repeat(501)], scope: 'S' }),
    'questionsRequired',
  )
})

test('normalizePlanDraft cleans and dedupes questions case-insensitively', () => {
  const out = normalizePlanDraft({
    objective: '  Meu   objetivo ',
    questions: [' Pergunta um? ', 'pergunta UM?', 'Outra?'],
    scope: ' Escopo ',
  })
  assert.equal(out.objective, 'Meu objetivo')
  assert.deepEqual(out.questions, ['Pergunta um?', 'Outra?'])
  assert.equal(out.scope, 'Escopo')
})

test('deepResearchErrorCode maps HTTP status + backend detail', () => {
  assert.equal(deepResearchErrorCode(401, undefined), 'unauthorized')
  assert.equal(deepResearchErrorCode(403, 'deep_research_disabled'), 'disabled')
  assert.equal(deepResearchErrorCode(404, 'deep_research_not_found'), 'notFound')
  assert.equal(deepResearchErrorCode(404, 'other'), 'notFound')
  assert.equal(deepResearchErrorCode(409, 'revision_mismatch'), 'revisionMismatch')
  assert.equal(deepResearchErrorCode(409, 'plan_frozen'), 'planFrozen')
  assert.equal(deepResearchErrorCode(409, 'already_started'), 'alreadyStarted')
  assert.equal(deepResearchErrorCode(409, 'active_research_exists'), 'activeExists')
  assert.equal(deepResearchErrorCode(409, 'idempotency_key_reuse'), 'idempotencyReuse')
  assert.equal(deepResearchErrorCode(422, 'invalid_deep_research_plan'), 'invalidPlan')
  assert.equal(deepResearchErrorCode(422, 'other'), 'invalidPlan')
  assert.equal(deepResearchErrorCode(0, null), 'network')
  assert.equal(deepResearchErrorCode(500, 'boom'), 'network')
  assert.equal(deepResearchErrorCode(418, 'teapot'), 'unknown')
})

test('gapKind classifies uncovered vs conflicting', () => {
  assert.equal(gapKind({ code: 'uncovered_question' }), 'uncovered')
  assert.equal(gapKind({ code: 'conflicting_sources' }), 'conflicting')
  assert.equal(gapKind({ code: 'something_else' }), 'other')
  assert.equal(gapKind(null), 'other')
  assert.equal(gapKind(undefined), 'other')
})

test('budgetLine reads used + limits with defaults fallback', () => {
  const line = budgetLine(baseJob())
  assert.equal(line.roundsUsed, 1)
  assert.equal(line.roundsLimit, 3)
  assert.equal(line.queriesUsed, 2)
  assert.equal(line.queriesLimit, 8)
  assert.equal(line.urlsUsed, 3)
  assert.equal(line.urlsLimit, 12)
  assert.equal(line.tokensUsed, 1200)
  assert.equal(line.tokensLimit, 8000)
  assert.equal(line.totalSeconds, 120)

  const noLimits = baseJob({
    budget: { limits: {}, used: { rounds: 0, queries: 0, urls: 0, model_calls: 0, tokens: 0 } },
    config: { limits: {} },
  })
  assert.equal(budgetLine(noLimits).queriesLimit, 8)
  assert.equal(budgetLine(noLimits).totalSeconds, 120)
})

test('buildExecutionSteps turns progress into search/navigate steps + running marker', () => {
  const labels = { searching: 'Buscando', reading: 'Lendo', queued: 'Na fila', researching: 'Pesquisando', synthesizing: 'Sintetizando' }
  const job = baseJob({
    status: 'running',
    progress: {
      queries_executed: ['consulta um', 'consulta dois'],
      read_urls: ['https://example.com/a'],
      sources: [],
    },
  })
  const steps = buildExecutionSteps(job, labels)
  assert.equal(steps.length, 4)
  assert.equal(steps[0].type, 'search')
  assert.equal(steps[0].detail, 'consulta um')
  assert.equal(steps[0].status, 'completed')
  assert.equal(steps[2].type, 'navigate')
  assert.equal(steps[3].status, 'running')
  assert.equal(steps[3].title, 'Pesquisando')

  assert.deepEqual(buildExecutionSteps(baseJob({ status: 'completed' }), labels), [])
  const queued = buildExecutionSteps(baseJob({ status: 'queued' }), labels)
  assert.equal(queued[0].title, 'Na fila')
})

test('reportPayloadFromJob prefers result, falls back to progress', () => {
  const withResult = baseJob({
    status: 'partial',
    result: {
      report: '# Relatório\n\n- [1] evidência',
      sources: [{ index: 1, title: 'Ex', url: 'https://example.com', snippet: 's' }],
      gaps: [{ code: 'uncovered_question', question: 'Q2?' }],
      coverage: [{ question: 'Q1?', supporting_source_indexes: [1] }],
      rounds: [],
      metrics: { rounds_used: 1, queries_used: 2, urls_used: 1, model_calls_used: 1, tokens_used: 10, elapsed_ms: 5 },
      generated_at: '2026-01-01 00:01:00',
    },
  })
  const payload = reportPayloadFromJob(withResult)
  assert.equal(payload.status, 'partial')
  assert.equal(payload.report, '# Relatório\n\n- [1] evidência')
  assert.equal(payload.sources.length, 1)
  assert.equal(payload.gaps[0].code, 'uncovered_question')
  assert.equal(payload.objective, 'Objetivo')

  const progressOnly = baseJob({
    status: 'running',
    progress: { sources: [{ title: 'P', url: 'https://p.example' }], gaps: [] },
  })
  const p2 = reportPayloadFromJob(progressOnly)
  assert.equal(p2.report, null)
  assert.equal(p2.sources.length, 1)
  // O payload carrega o projeto gravado no job (reconciliação ao trocar de projeto).
  assert.equal(payload.project_id, null)
  assert.equal(reportPayloadFromJob(baseJob({ project_id: 'proj-a' })).project_id, 'proj-a')
})

test('messageFromJob builds a deep_research bubble dedupable by job id', () => {
  const job = baseJob({ status: 'completed', completed_at: '2026-01-01 00:02:00' })
  const message = messageFromJob(job)
  assert.equal(message.kind, 'deep_research')
  assert.equal(message.role, 'assistant')
  assert.equal(message.deep_research_job_id, 'dr_abc')
  assert.equal(message.content, 'Objetivo')
  assert.equal(message.created_at, '2026-01-01 00:02:00')
  assert.equal(messagesIncludeJob([message], 'dr_abc'), true)
  assert.equal(messagesIncludeJob([message], 'dr_other'), false)
  assert.equal(messagesIncludeJob([], 'dr_abc'), false)
})

test('jobBelongsToConversation revalidates scope', () => {
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1' }, 'c1'), true)
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1' }, 'c2'), false)
  assert.equal(jobBelongsToConversation({ conversation_id: null }, 'c1'), false)
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1' }, null), false)
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1' }, undefined), false)
})

test('jobBelongsToConversation validates current project when known', () => {
  // Mesmo projeto: pertence. Mudança A→B ou desvínculo (null): sai do histórico.
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1', project_id: 'p1' }, 'c1', 'p1'), true)
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1', project_id: 'p1' }, 'c1', 'p2'), false)
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1', project_id: 'p1' }, 'c1', null), false)
  // Conversa sem projeto + job sem projeto: permanece.
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1', project_id: null }, 'c1', null), true)
  // Job sem projeto numa conversa que ganhou projeto: fora pelo projeto atual.
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1', project_id: null }, 'c1', 'p1'), false)
  // Projeto atual omitido (undefined): só a conversa decide (compat).
  assert.equal(jobBelongsToConversation({ conversation_id: 'c1', project_id: 'p1' }, 'c1'), true)
})

test('persisted jobs round-trip per user with cap and removal', () => {
  const storage = fakeStorage()
  assert.deepEqual(loadPersistedJobs('u1', storage), [])
  savePersistedJob('u1', { id: 'dr_1', conversation_id: 'c1', project_id: null }, storage)
  savePersistedJob('u1', { id: 'dr_2', conversation_id: null, project_id: 'p1' }, storage)
  // Same id updates in place (no duplicate)
  savePersistedJob('u1', { id: 'dr_1', conversation_id: 'c9', project_id: null }, storage)
  const loaded = loadPersistedJobs('u1', storage)
  assert.equal(loaded.length, 2)
  assert.equal(loaded[0].id, 'dr_1')
  assert.equal(loaded[0].conversation_id, 'c9')
  // Per-user isolation
  assert.deepEqual(loadPersistedJobs('u2', storage), [])
  // Removal
  removePersistedJob('u1', 'dr_1', storage)
  assert.deepEqual(loadPersistedJobs('u1', storage).map((r) => r.id), ['dr_2'])
  removePersistedJob('u1', 'dr_2', storage)
  assert.equal(storage.getItem('nexuslocal_deep_research_jobs_u1'), null)
})

test('persisted jobs are capped and survive corrupt storage', () => {
  const storage = fakeStorage()
  for (let i = 0; i < 15; i++) {
    savePersistedJob('u1', { id: `dr_${i}`, conversation_id: null, project_id: null }, storage)
  }
  assert.equal(loadPersistedJobs('u1', storage).length, 10)
  storage.setItem('nexuslocal_deep_research_jobs_u1', '{not json')
  assert.deepEqual(loadPersistedJobs('u1', storage), [])
  storage.setItem('nexuslocal_deep_research_jobs_u1', JSON.stringify([{ nope: 1 }, null]))
  assert.deepEqual(loadPersistedJobs('u1', storage), [])
  assert.deepEqual(loadPersistedJobs(null, storage), [])
  assert.deepEqual(savePersistedJob(null, { id: 'x', conversation_id: null, project_id: null }, storage), [])
})

test('context guard rejects responses arriving after account/conversation switch', () => {
  const expected = { userId: 'user-a', conversationId: 'conv-1' }
  // Mesma conta + mesma conversa: aplica.
  assert.equal(isDeepResearchContextCurrent(expected, { userId: 'user-a', conversationId: 'conv-1' }), true)
  // Conta trocada enquanto a requisição estava pendente: descarta.
  assert.equal(isDeepResearchContextCurrent(expected, { userId: 'user-b', conversationId: 'conv-1' }), false)
  // Conversa trocada: descarta (nunca insere na conversa errada).
  assert.equal(isDeepResearchContextCurrent(expected, { userId: 'user-a', conversationId: 'conv-2' }), false)
  // Logout / ausência de contexto: descarta qualquer captura concreta.
  assert.equal(isDeepResearchContextCurrent(expected, { userId: null, conversationId: null }), false)
  assert.equal(isDeepResearchContextCurrent(expected, { userId: 'user-a', conversationId: null }), false)
  // Contextos vazios só coincidem entre si.
  assert.equal(
    isDeepResearchContextCurrent({ userId: null, conversationId: null }, { userId: null, conversationId: null }),
    true,
  )
  // Projeto capturado: mudança A→B ou A→null descarta a resposta atrasada.
  const withProject = { userId: 'user-a', conversationId: 'conv-1', projectId: 'proj-a' }
  assert.equal(
    isDeepResearchContextCurrent(withProject, { userId: 'user-a', conversationId: 'conv-1', projectId: 'proj-a' }),
    true,
  )
  assert.equal(
    isDeepResearchContextCurrent(withProject, { userId: 'user-a', conversationId: 'conv-1', projectId: 'proj-b' }),
    false,
  )
  assert.equal(
    isDeepResearchContextCurrent(withProject, { userId: 'user-a', conversationId: 'conv-1', projectId: null }),
    false,
  )
  // Sem projeto na captura (undefined): guard não atua sobre o projeto.
  assert.equal(
    isDeepResearchContextCurrent(expected, { userId: 'user-a', conversationId: 'conv-1', projectId: 'proj-b' }),
    true,
  )
})

test('two terminal reports in one conversation produce distinct dedupable cards', () => {
  const first = messageFromJob(baseJob({ id: 'dr_1', status: 'completed' }))
  const second = messageFromJob(baseJob({ id: 'dr_2', status: 'partial' }))
  const messages = [first, second]
  assert.equal(messagesIncludeJob(messages, 'dr_1'), true)
  assert.equal(messagesIncludeJob(messages, 'dr_2'), true)
  assert.equal(messagesIncludeJob(messages, 'dr_3'), false)
  assert.notEqual(first.id, second.id)
  assert.equal(second.deep_research?.status, 'partial')
})
