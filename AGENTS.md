# 🛡️ Diretrizes e Regras Operacionais para Agentes de IA (AGENTS.md)
**Multi+ / NexusLocal**

Este arquivo é a base de conhecimento de regras de comportamento e restrições operacionais para agentes de IA (Antigravity, Gemini, Claude, Hermes Agent e outros colaboradores automatizados).

## 0. Continuidade entre Codex, OpenCode e Hermes

O repositório é a referência compartilhada. Uma mensagem de chat ou arquivo local ignorado não comprova que outra máquina recebeu uma mudança.

1. **Antes de editar**, leia [STATUS](melhorias/STATUS.md), as entradas pertinentes em [DECISOES](melhorias/DECISOES.md) e [PENDENCIAS](melhorias/PENDENCIAS.md), o STATUS da iniciativa e o plano em andamento. Confira `git status --short --branch`, `git rev-parse HEAD` e o último commit que alterou a iniciativa. Confira a referência remota quando disponível. Se a base divergir, identifique o trabalho pendente antes de sincronizar. No host, siga 1.C antes de qualquer pull.
2. **Delimite a tarefa** com o responsável. Uma pessoa ou agente por frente na mesma árvore. Preserve arquivos alheios e alterações não publicadas. Não use reset destrutivo, limpeza geral, troca forçada de branch nem push forçado para resolver divergências.
3. **Durante a execução**, registre o ponto de retomada em `melhorias/<iniciativa>/STATUS.md` antes de trocar de agente ou ao concluir uma parte. Informe data, agente, base, escopo, arquivos, testes e códigos de saída, limitações e próxima ação. Use dados sintéticos. Mantenha credenciais, dados de usuários, backups e evidências restritas fora do Git, dos prompts e dos logs.
4. **Ao entregar**, atualize o índice geral quando o estado mudar. Registre decisões e pendências com identificador, responsável e critério de conclusão. Separe implementação local, validação, publicação e implantação. Ao retomar após compactação, confirme o estado no disco. Um teste interrompido não equivale a saída zero.
5. **Para publicar com autorização**, selecione explicitamente os caminhos da entrega, incluindo novos arquivos. Confira `git diff --cached --name-status`, `git diff --cached --check` e rode `.venv/Scripts/python.exe scripts/check_sensitive_files.py --staged` (Linux usa `.venv/bin/python`). Pare em qualquer erro. Valide o build conforme 2.B. Confira o commit efetivo com `git show --stat HEAD` e valide todos os commits a enviar com `scripts/check_sensitive_files.py --range <base> <ponta>` usando o mesmo Python e SHAs completos. Respeite a proteção da branch. Após push, confirme o SHA remoto e siga 1.D se o destino foi `origin/main`.
6. **Na passagem**, entregue branch, SHA confirmado ou estado local, evidências e uma próxima ação precisa. Obtenha o SHA do próprio registro com `git log -1 --format=%H -- melhorias/<iniciativa>/STATUS.md`. O SHA escrito dentro do registro identifica a base anterior. Deploy só com autorização e confirmação do Hermes. Se uma etapa estiver bloqueada, não declare aceite nem inicie integrações reais.

---

## 🚨 1. Regras Férreas de Produção e Host (Hermes Agent)

### A. Banco de Dados ao Vivo (`nexuslocal.db`)
1. **Estado Real de Produção:** O banco ativo em produção (`nexuslocal.db`) contém dados vitais: ~1633 modelos cadastrados, logs de auditoria de uso, quotas, configurações de provedores e conversas de usuários.
2. **Integridade Obrigatória:** Antes de qualquer alteração de esquema ou deploy crítico, a integridade deve ser atestada via:
   ```sql
   PRAGMA integrity_check;
   ```
3. **ISOLAMENTO TOTAL DE TESTES:**
   * **NUNCA execute `pytest`, testes unitários ou scripts de teste contra o `nexuslocal.db` ao vivo.**
   * Todas as execuções de teste devem ocorrer obrigatoriamente em uma **cópia temporária**, banco em memória (`:memory:`) ou arquivo temporário descartável (`tempfile.mkstemp(suffix='.db')`).
   * Testes rodando no banco vivo causam corrupção de dados, locks de escrita no WAL (`aiosqlite`) e perda de histórico de usuários.

### B. Ausência de Índice GitNexus no Host
1. **Host sem GitNexus:** Este servidor/host de execução **NÃO possui** índice GitNexus e **NÃO realiza** indexação semântica de código para o Hermes Agent.
2. **Proibido nos Prompts de Deploy:** **JAMAIS** inclua instruções como "reindexar o código no GitNexus" ou "gerar embeddings do repositório" nos prompts ou scripts destinados ao Hermes Agent ou ao deploy em produção.

### C. Infraestrutura do Host & Fluxo Padrão de Deploy (Hermes Agent)
1. **Ambiente Baseado em Docker:** O host roda estritamente sob **Docker / Docker Compose** (`docker-compose.yml`). **NÃO utiliza PM2 nem systemd** para gerenciar o NexusLocal.
2. **Aviso de Portas (Porta 8000 é do Portainer):** A porta `8000` no host pertence ao painel web do **Portainer**! O backend do FastAPI roda dentro da rede Docker isolada (`nexus_net`), escutando internamente na porta 8000 do container `nexus_backend`, com o frontend Nginx e o túnel Cloudflare (`cloudflared`) servindo o tráfego. Nunca tente acessar `http://localhost:8000` no host esperando a API do NexusLocal.
3. **Pipeline Oficial de Deploy no Host:**
   1. **Confirmar o layout ativo.** No host Linux, na raiz do checkout de produção, execute `bash scripts/deploy.sh` sem argumentos. A consulta valida os mounts, o caminho do SQLite, os inodes no host e no container, o projeto Compose e o túnel. Não faz pull, backup nem parada. Se falhar ou mostrar outro layout, interrompa e investigue. Nunca selecione o banco por data ou mera existência do arquivo.
   2. **Autorização e pré-requisitos.** Confira o SHA completo autorizado, branch main limpa, Docker local, projeto nexuslocal, Python 3.11+ da .venv e flock. Prepare previamente /home/osmar/nexusdata/backups privado (0700) fora do checkout. Preserve uma imagem de reversão. O script atende somente atualizações no mesmo layout. Para a primeira instalação do novo procedimento, migração ou reversão siga o [plano operacional](melhorias/MCP-google/00.5-migracao-dados-persistentes.md#7-procedimento-de-migração-005e).
   3. **Deploy autorizado.** Execute `bash scripts/deploy.sh --layout LAYOUT --apply SHA_COMPLETO`, substituindo LAYOUT por `legacy` ou `persistent` conforme confirmado. O script valida integridade, faz backup online SQLite via Connection.backup e verifica a cópia antes de `git pull --ff-only origin main`. Confere SHA e configuração antes do build. Se o próprio procedimento mudou, revise e execute a nova versão. Não execute o script antigo.
   4. **Build e recriação.** O script seleciona explicitamente o Compose, usa `build --no-cache backend frontend`, para o backend e recria apenas backend e frontend com `up -d --no-deps --no-build --force-recreate backend frontend`. Não recrie o túnel nem o computer. A configuração persistente usa arquivos privados externos e o Compose candidato como arquivo independente, nunca sobreposto ao legado.
   5. **SQLite.** No layout legacy, após a parada e qualquer comando SQLite, recuse diretórios ou links em `backend/nexuslocal.db{-wal,-shm}`. Preserve o container para investigação se houver anomalia. O script prepara ambos com touch imediatamente antes da recriação. No persistent, monte o diretório inteiro e deixe o SQLite gerenciar os auxiliares. Nunca faça touch do banco principal nem abra o caminho legado como fallback. Em erro após parada, não repita comandos às cegas. Siga o plano de recuperação.
   6. **Aceite.** Aguarde o health interno e verificação dos mounts e do túnel pelo script. Examine localmente `docker compose ps` e `docker compose logs --tail=40 backend` com os mesmos parâmetros globais do layout (ver plano). Não divulgue conteúdo privado. Verifique URL externa, login, conversa, WS até terminal de sucesso, menu + e anexo com conta de teste. Só após saúde, smoke e reversão confirmados execute `docker image prune -f`. Nunca automatize essa limpeza antes do aceite.

### D. Protocolo Obrigatório Pós-Commit/Push: Prompt Automático para o Hermes Agent
1. **Ausência de CI/CD de Deploy Automático:** Como o deploy em produção no host não é disparado automaticamente via webhook de CI, o redeploy é executado pelo Hermes Agent no host Linux.
2. **Geração Obrigatória do Prompt de Deploy:** Todo agente colaborador (Antigravity, Claude, etc.) que concluir um commit e push para `origin/main` deve **obrigatoriamente gerar na sua resposta final** um bloco de prompt formatado e pronto para o usuário encaminhar ao Hermes Agent.
3. **Estrutura Padrão do Prompt de Deploy:**
   - SHA do commit publicado e resumo da entrega.
   - Instruções do Pipeline Oficial (integridade e backup SQLite, `git pull --ff-only origin main`, rebuild `--no-cache`, parada do backend e preparo de WAL/SHM somente em legacy, recriação dos containers, health check e logs).
   - Solicitação de teste de fumaça (smoke test) quando aplicável.
4. **Credenciais para Testes em Produção (Vault):** O Hermes Agent pode manter a credencial de teste admin no cofre (`hermes vault add` ou Desktop → Settings → Passwords & Logins) para testes de fumaça via WebSocket/REST sem necessidade de gerar JWT manual via operador.

---

## 🛠️ 2. Padrões de Desenvolvimento no Repositório

### A. Python / Backend
* **Ambiente Virtual:** Sempre utilizar o Python do `.venv` (`.venv/Scripts/python.exe` no Windows ou `.venv/bin/python` no Linux).
* **Migrações Incrementais:** Novas tabelas e colunas devem ser adicionadas em blocos `try/except sqlite3.OperationalError` dentro de `init_db()` em `backend/database.py`, garantindo retrocompatibilidade total com bancos existentes de produção.
* **Índices SQLite:** Nunca criar índices diretamente no `SCHEMA` de inicialização para colunas criadas incrementalmente via `ALTER TABLE`. Índices devem ser criados após o bloco de migração das colunas.

### B. Frontend
* **Vanilla CSS First:** Utilizar o sistema de design tokens (`var(--primary)`, `var(--surface-soft)`, `var(--hairline)`, `var(--ink)`) e arquivos CSS puros. Não adicionar Tailwind CSS sem solicitação explícita.
* **Radical Aesthetics:** Manter estilo glassmórfico refinado, tooltips contextuais, animações suaves e contraste impecável tanto no tema claro quanto no escuro.
* **I18n Rigoroso:** Todas as novas strings devem possuir correspondentes em `pt-BR.json`, `en-US.json` e `es-ES.json`.
* **TypeScript Estrito:** A compilação `npm run build` deve sempre passar com 0 erros de tipagem antes de qualquer commit.

## 🧭 3. Módulo "Assistente Proativo" (`backend/proactive/`, `frontend/src/components/Proactive*.tsx`)

Pesquisa espontânea opt-in: detecta interesse na mensagem do usuário, pesquisa na web e entrega um resumo curto com fontes **sem interromper** a conversa. Plano, contratos e critérios de aceite vivem em `melhorias/assistente-proativo/` (índice no `README.md` da pasta; guia da família em `docs/guia-assistente-proativo.md`).

* **Invariantes (não quebrar):** opt-in por usuário (`proactive_user_settings.enabled`, padrão 0); nunca pesquisa `private_person`; insights só do dono (IDOR ⇒ 404); entrega só após o fim do turno (`service.TurnGuard`/`wait_turn_end`); nunca entrega expirado; máx. `max_pending` pendentes; URLs privadas/locais nunca são buscadas nem listadas (`web_search.reader.is_safe_public_url` + `researcher.is_public_looking_url`); texto sintetizado ≤ `synthesizer.MAX_TEXT_CHARS`.
* **Config:** `proactive.config.load_config()` — `meta` (`proactive_*`, painel admin) > env `PROACTIVE_*` > padrão. Kill-switch = `enabled_global`; rollout do convite = `onboarding_enabled`.
* **Tarefas assíncronas:** nunca `asyncio.create_task` solto — use `service.track_task(...)` (cancelamento no kill-switch, contagem em `pending_tasks()` e no admin-stats). Boot: `main.recover_interrupted_proactive()` marca `detected|researching` órfãos como `failed:restart`.
* **Logs:** `service.log_stage(...)` — sempre `insight_id`, `stage`, `latency_ms`; **jamais** o texto do usuário nem o texto sintetizado (vale também para `GET /api/proactive/logs`, que só expõe `LOG_COLUMNS`).
* **Testes:** `backend/tests/test_proactive_*.py` com os fakes compartilhados de `backend/tests/fakes/proactive.py` (`FakeProvider`, `FakeSearch`, `FakeReader`, `FakeSocket`). Rodar da raiz: `.venv/bin/python -m pytest backend/tests -q` (o `conftest.py` já aponta `DB_PATH` para um SQLite temporário).
* **Frontend:** strings novas em `proactive.*` nos 8 locales; `npm run check:i18n` compara as chaves de `pt-BR` com os demais (`check:i18n:all` cobre o app inteiro). Mensagens `kind: 'proactive'` não alimentam o auto-TTS.
