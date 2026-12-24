// Stub de `src/api/client` para o teste do store REAL (04B revisão 3).
// Apenas os métodos usados pelos fluxos testados; cada teste substitui as
// implementações no objeto `api` compartilhado.

export class ApiError extends Error {
  status: number
  detail: string
  constructor(status: number, detail: string) {
    super(detail)
    this.status = status
    this.detail = detail
  }
}

export const api = {
  listDeepResearchConversationPlans: async (_conversationId: string): Promise<unknown[]> => [],
  updateConversation: async (
    _id: string,
    _data: { project_id?: string | null },
  ): Promise<unknown> => ({ ok: true }),
  getDeepResearchSettings: async (): Promise<unknown> => ({ enabled: true, limits: {} }),
}
