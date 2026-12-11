// Regressão 04B (revisão 3) — store REAL com API simulada (api/client stub).
// Cobre: cartão de A visível → mover conversa p/ B (e p/ null) remove o cartão
// mesmo com o servidor devolvendo []; mensagem normal permanece; controle com
// cartão autorizado aparece uma única vez; resposta atrasada de outro projeto
// é descartada.
import test from 'node:test'
import assert from 'node:assert/strict'
import { useStore } from '../../src/store/useStore'
import { api } from '../../src/api/client'
import { messageFromJob } from '../../src/lib/deepResearch'
import type { Conversation, DeepResearchJob, Message } from '../../src/types'

const CONV = 'conv-a'
const USER = 'user-1'

type ApiFakes = {
  listDeepResearchConversationPlans: (conversationId: string) => Promise<DeepResearchJob[]>
  updateConversation: (id: string, data: { project_id?: string | null }) => Promise<unknown>
}
const fakes = api as unknown as ApiFakes

function jobFixture(overrides: Partial<DeepResearchJob> = {}): DeepResearchJob {
  return {
    id: 'dr_1',
    user_id: USER,
    conversation_id: CONV,
    project_id: 'proj-a',
    plan: {
      objective: 'Objetivo da pesquisa',
      questions: ['Q1?'],
      scope: 'Web pública',
      allowed_domains: [],
      revision: 1,
    },
    frozen_plan: null,
    config: {
      limits: { max_rounds: 3, max_queries: 8, max_urls: 12, max_model_calls: 2, max_tokens: 8000, total_seconds: 120 },
    },
    status: 'completed',
    status_reason: null,
    error_code: null,
    budget: {
      limits: { max_rounds: 3, max_queries: 8, max_urls: 12, max_model_calls: 2, max_tokens: 8000, total_seconds: 120 },
      used: { rounds: 1, queries: 2, urls: 1, model_calls: 1, tokens: 100 },
    },
    attempts: 1,
    progress: {},
    result: {
      report: '# Relatório\n\nEvidência [1].',
      sources: [{ index: 1, title: 'Fonte', url: 'https://example.com', snippet: 's' }],
      gaps: [],
      coverage: [],
      rounds: [],
      metrics: null,
      generated_at: '2026-01-01T00:01:00Z',
    },
    started_at: '2026-01-01T00:00:00Z',
    deadline_at: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:01:00Z',
    completed_at: '2026-01-01T00:01:00Z',
    cancelled_at: null,
    ...overrides,
  }
}

function normalMessage(): Message {
  return { id: 'm-normal', role: 'user', content: 'pergunta normal' } as Message
}

function seedStore(projectId: string | null, cards: Message[]): void {
  const conv = { id: CONV, title: 'Conversa', project_id: projectId } as Conversation
  useStore.setState({
    user: { id: USER } as never,
    activeConversationId: CONV,
    activeConversation: conv,
    conversations: [conv],
    activeProjectId: projectId,
    messages: [normalMessage(), ...cards],
  } as never)
}

const tick = async (): Promise<void> => {
  await new Promise((r) => setTimeout(r, 0))
  await new Promise((r) => setTimeout(r, 0))
}

function drCards(): Message[] {
  return useStore.getState().messages.filter((m) => m.kind === 'deep_research')
}

function assertNormalIntact(): void {
  assert.ok(
    useStore.getState().messages.some((m) => m.id === 'm-normal' && m.content === 'pergunta normal'),
    'mensagem normal preservada',
  )
}

test('A→B: cartão de A sai da tela após PATCH + server [] (reconciliação)', async () => {
  const card = messageFromJob(jobFixture())
  seedStore('proj-a', [card])
  assert.equal(drCards().length, 1)
  fakes.updateConversation = async () => ({ ok: true })
  fakes.listDeepResearchConversationPlans = async () => []

  await useStore.getState().setConversationProjectId(CONV, 'proj-b')
  await tick()

  assert.equal(useStore.getState().conversations[0].project_id, 'proj-b')
  assert.equal(drCards().length, 0)
  assertNormalIntact()

  // Nova consulta com resposta vazia bem-sucedida mantém zero cartões.
  await useStore.getState().ensureDeepResearchCards(CONV)
  assert.equal(drCards().length, 0)
  assertNormalIntact()
})

test('A→sem projeto: cartão de A sai da tela após desvínculo', async () => {
  const card = messageFromJob(jobFixture())
  seedStore('proj-a', [card])
  fakes.updateConversation = async () => ({ ok: true })
  fakes.listDeepResearchConversationPlans = async () => []

  await useStore.getState().setConversationProjectId(CONV, null)
  await tick()

  assert.equal(useStore.getState().conversations[0].project_id, null)
  assert.equal(drCards().length, 0)
  assertNormalIntact()
})

test('controle: cartão autorizado continua e aparece uma única vez', async () => {
  const card = messageFromJob(jobFixture())
  seedStore('proj-a', [card])
  fakes.updateConversation = async () => ({ ok: true })
  fakes.listDeepResearchConversationPlans = async () => [jobFixture()]

  await useStore.getState().ensureDeepResearchCards(CONV)
  await useStore.getState().ensureDeepResearchCards(CONV)

  assert.equal(drCards().length, 1)
  assert.equal(drCards()[0].deep_research_job_id, 'dr_1')
  assertNormalIntact()
})

test('resposta atrasada de outro projeto é descartada (não insere cartão)', async () => {
  seedStore('proj-a', [])
  let resolveList: ((jobs: DeepResearchJob[]) => void) | null = null
  fakes.listDeepResearchConversationPlans = () =>
    new Promise<DeepResearchJob[]>((resolve) => {
      resolveList = resolve
    })

  const pending = useStore.getState().ensureDeepResearchCards(CONV)
  await tick()

  // Projeto muda enquanto a consulta está pendente (metadados atualizados).
  const convB = { id: CONV, title: 'Conversa', project_id: 'proj-b' } as Conversation
  useStore.setState({
    activeConversation: convB,
    conversations: [convB],
    activeProjectId: 'proj-b',
  } as never)

  resolveList?.([jobFixture()])
  await pending

  assert.equal(drCards().length, 0)
  assertNormalIntact()
})
