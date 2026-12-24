# 00.5 · Migração dos dados persistentes para fora do checkout

**Etapa 00.5E.1 em revisão local sobre 990b8ca.** Base inicial de 00.5A e 00.5B em `cdcca2776fee9c9b0893d75ec6f307085d24fef9`. Trabalho local, dados sintéticos, sem produção. Arquiteto: Hermes. Revisor: Codex.

**Entrada.** Contenção de 00 sem aceite completo; banco, storage e backups ainda dentro do checkout. **Saída.** Arquitetura documentada, caminhos auditados, script operacional obedecendo `DB_PATH`, proteção opt-in contra banco ausente, `docker-compose.persistent.yml` candidato, sincronização de storage verificada por manifesto e testes sintéticos aprovados. A migração real é a etapa 00.5E.2, com autorização e janela próprias.

A revisão 00.5B corrige quatro pontos da preparação: ensaio Docker **isolado** (sem nomes, redes, volumes, túnel ou portas de produção), ensaio Docker **real** além do `compose config`, sincronização de storage com **staging vazio + manifesto** (arquivo excluído não reaparece) e **isolamento de ambiente** nos subprocessos de teste.

[Ponto de retomada](STATUS.md) · [Índice geral](../STATUS.md) · [Decisões](../DECISOES.md) · [Pendências](../PENDENCIAS.md)

## 1. Problema

O banco (`backend/nexuslocal.db`), o storage (`backend/storage`) e os backups vivem dentro da árvore do Git. Isso mantém dados de usuários em um diretório versionado, expõe o arquivo a limpezas de checkout, força bind mounts por arquivo (`nexuslocal.db`, `-wal`, `-shm` separados) e já produziu o incidente de 2026-11-20, em que o WAL ficou na overlay do container e 376 modelos se perderam do host.

A etapa separa **código** de **dados**: os dados passam a viver em um diretório do host fora do clone, montado como um único diretório no container.

## 2. Arquitetura

Layout no servidor (fora de qualquer clone Git):

```
/home/osmar/nexusdata/
├── database/    nexuslocal.db + -wal + -shm        → /app/nexusdata
├── storage/     attachments, project_files, benchmark_logs → /app/backend/storage
├── secrets/     backend.env, cloudflared.env       → env_file (não é mount)
├── backups/     cópias .backup, não montado no container
└── logs/        app.log                            → /app/logs
```

| Item | Host | Container | Mecanismo |
|---|---|---|---|
| SQLite | `.../nexusdata/database` | `/app/nexusdata` | um bind de diretório; `DB_PATH=/app/nexusdata/nexuslocal.db` |
| Storage | `.../nexusdata/storage` | `/app/backend/storage` | bind de diretório (anexos, projetos, imagens, medições) |
| Logs | `.../nexusdata/logs` | `/app/logs` | bind de diretório (`main.py` grava `/app/logs/app.log`) |
| Config privada | `.../nexusdata/secrets` | — | `env_file` lido pelo Compose; não entra na imagem |
| Backups | `.../nexusdata/backups` | — | só host; cópia com backend parado |
| Cache de embeddings | volume Docker | `/root/.cache/fastembed` | volume nomeado `fastembed_cache`, preservado |

Decisões que sustentam o desenho:

- **Um único bind para o SQLite.** `.db`, `-wal` e `-shm` no mesmo sistema de arquivos do host. Montar só o `.db` recria a falha de WAL na overlay.
- **`create_host_path: false` em todo bind.** Caminho ausente interrompe o `up`; o Compose não cria diretório vazio nem um banco novo "válido".
- **Configuração privada externa.** `backend.env`, `frontend.env` e futuramente `cloudflared.env` ficam em `secrets/`, fora do Git e fora do checkout, com permissão `600`. Hoje tudo vem do `.env` do projeto, que mistura token do túnel com chaves de provedores.
- **Token do túnel independente.** `cloudflared` tem `env_file` próprio; migrar dados não redistribui chaves de provedores nem reusa `CLOUDFLARE_TOKEN`.
- **`VITE_API_URL`/`VITE_WS_URL` preservados** como argumentos de build interpolados, como hoje.
- **Banco protegido no boot.** `DB_REQUIRE_EXISTING=1` no candidato faz o backend recusar banco ausente, vazio ou sem esquema em vez de recriar um arquivo vazio.
- **Candidato separado.** `docker-compose.persistent.yml` não é lido por `docker compose` sem `-f`. O `docker-compose.yml` de produção não muda nesta etapa.

## 3. Dependências e limites

| Dependência | Estado e condição |
|---|---|
| 00 (contenção) | Em andamento; não bloqueia desenho e teste sintético (D-003). A migração real exige autorização separada. |
| P-004 (dados fora do contexto de build) | Arquitetura entregue aqui; execução no host pendente. |
| P-005 (cópias e remoção de arquivos rastreados) | Pré-requisito para retirar `backend/nexuslocal.db` e backups do índice. Não executado. |
| Hermes | Dono do host: cria diretórios, `secrets/`, backup, janela e ensaio do candidato em ambiente isolado. |
| Pipeline do AGENTS.md 1.C | Atualização 00.5E.1 nos dois layouts. Ver §7. |

## 4. Auditoria de caminhos

Consumidores de `DB_PATH` (todos leem `backend.database.DB_PATH`, portanto seguem `DB_PATH` por env):

| Caminho | Uso |
|---|---|
| `backend/database.py:17` | definição (`DB_PATH`, `init_db`, `get_db`, migrações) |
| `backend/main.py` | boot, integridade, recuperações de Dream/Proactive/Deep Research/chat/projetos |
| `backend/cache/manager.py`, `backend/projects/{vector_store,memory_job,indexer,history_retrieval,context_builder,context_assembler}.py`, `backend/orchestration/{turn_runner,build_context,background_jobs}.py`, `backend/memory.py`, `backend/memory_dream.py`, `backend/deep_research.py`, `backend/tools/dispatcher.py` | conexões diretas e trabalhos de fundo |
| `backend/reset_admin_pwd.py`, `backend/data/test_scorer.py` | scripts manuais de operação/desenvolvimento |
| `backend/tests/**`, `backend/tests/conftest.py` | testes; `conftest` redireciona `DB_PATH` para diretório temporário antes do import |

Referências fixas ao arquivo (não seguem `DB_PATH` por herança):

| Caminho | Situação nesta etapa |
|---|---|
| `backend/data/populate_model_rankings.py:7` | **Corrigido**: usa `DB_PATH` do ambiente com fallback local; não importa `backend.database`. |
| `backend/data/seed_families.py:6` | **Corrigido**: idem. |
| `docker-compose.yml:16,23,24` | Mantido. Três binds por arquivo; substituído apenas pelo candidato. |
| `scripts/deploy.sh` | Delega a scripts/deploy.py com verificação dos mounts e backup antes do pull. |
| `AGENTS.md` §1.C | Procedimento compatível com os dois layouts. |
| `.gitignore`, `backend/.dockerignore` | Filtros de `.db`, `-wal`, `-shm`, `.bak`; permanecem. |

Storage e logs (constantes do pacote, cobertas pelo bind de diretório):

| Caminho | Uso |
|---|---|
| `backend/attachments/storage.py:10` | `backend/storage/attachments` (anexos e imagens geradas, incluindo `unsent/`) |
| `backend/main.py:46` | cria `backend/storage/attachments` no boot |
| `backend/routers/projects.py:64` | `backend/storage/project_files` (documentos de projetos), `mkdir` no import |
| `backend/metrics/task_benchmark.py:24` | `backend/storage/benchmark_logs` |
| `backend/main.py:10` | `/app/logs/app.log` (absoluto, igual nos dois composes) |

Auditoria feita por leitura de código e `grep`. Nenhum banco existente, backup, `.env`, volume ou container foi aberto.

## 5. Compatibilidade do backend

Comportamento padrão inalterado:

- `DB_PATH` continua opcional; sem a variável, o alvo é `backend/nexuslocal.db`.
- `DB_REQUIRE_EXISTING` desligado por padrão: desenvolvimento e testes continuam criando bancos novos com `init_db()`.
- Nenhuma migração de esquema nova; nenhuma tabela alterada.

Proteção opt-in (implementação em `backend/db_guard.py`, somente stdlib, reexportada por `backend/database.py`):

| Função | Papel |
|---|---|
| `database_readiness(path)` | devolve motivo curto (ausente, não-arquivo, vazio, não-SQLite, esquema incompleto) ou `None`. Só lê; nunca cria ou grava. |
| `validate_existing_database(path)` | levanta `DatabaseNotReadyError` com o motivo. |
| `enforce_existing_database(path)` | aplica a validação apenas com `DB_REQUIRE_EXISTING=1/true/yes/on`. Chamada no início de `init_db()`. |

O módulo somente stdlib é o mesmo usado pelo ensaio Docker (§6): o ensaio não importa o pacote `backend` nem inicializa banco por efeito colateral.

"Vazio" significa arquivo de 0 byte, cabeçalho inválido ou SQLite válido sem a tabela `users`. Um banco com esquema aplicado e nenhum dado é aceito. A abertura de verificação usa `mode=rw` (não cria) e preserva o `-shm` exigido pelo WAL.

Scripts operacionais: `populate_model_rankings.py` e `seed_families.py` resolvem `Path(os.getenv("DB_PATH") or padrão_local)` **sem** importar o pacote `backend`, para não inicializar banco por efeito colateral de import.

`.env.example` documenta `DB_REQUIRE_EXISTING` (comentado, sem valor).

## 6. Configuração candidata

Arquivo: `docker-compose.persistent.yml` (raiz). Só entra em uso com `-f` explícito.

| Variável | Padrão | Uso |
|---|---|---|
| `NEXUS_DATA_ROOT` | `/home/osmar/nexusdata` | raiz dos dados; `database/` é montado em `/app/nexusdata` |
| `NEXUS_STORAGE_DIR` | `/home/osmar/nexusdata/storage` | storage; em ensaio, apontar para o diretório temporário |
| `NEXUS_LOG_DIR` | `/home/osmar/nexusdata/logs` | logs do backend |
| `NEXUS_SECRETS_DIR` | `/home/osmar/nexusdata/secrets` | `backend.env`, `frontend.env` e futuramente `cloudflared.env` |
| `VITE_API_URL`, `VITE_WS_URL` | vazio | iguais ao compose atual (proxy Nginx) |

Contratos verificados por teste: quatro serviços (`backend`, `frontend`, `cloudflared`, `computer`), rede `nexus_net`, volume `fastembed_cache`, exatamente um bind em `/app/nexusdata`, binds de `/app/backend/storage` e `/app/logs`, todos com `create_host_path: false`, nenhum mount de `nexuslocal.db`/`-wal`/`-shm`, `DB_PATH` e `DB_REQUIRE_EXISTING` no ambiente do backend, token do túnel em `cloudflared.env` próprio e ausência de credenciais literais.

Requisitos do host: Docker Compose v2 atualizado (o `create_host_path` do bind longo precisa ser respeitado; versões antigas ignoram a chave e voltam a criar diretórios), `sqlite3` CLI e `rsync`. Como o backend usa `restart: always`, um guard disparado mantém o container reiniciando com erro até o banco ser restaurado — é o comportamento desejado, mas exige atenção nos logs.

Preparação no host (operador, fora do agente):

```bash
install -d -m 700 /home/osmar/nexusdata/{database,storage,secrets,backups,logs}
# secrets/backend.env: as mesmas chaves do .env atual, exceto CLOUDFLARE_TOKEN.
# secrets/frontend.env contém somente as duas variáveis públicas VITE. Túnel preservado.
chmod 600 /home/osmar/nexusdata/secrets/*.env
```

Para o ensaio use somente a rotina da seção 9 em um host de testes com Docker local isolado e imagem python:3.11-slim já aprovada e disponível. O candidato com nomes de produção serve apenas para validar a configuração. Nunca executar up nele como teste.

## 6.1 Ensaio Docker isolado

O candidato acima é produção. O ensaio automatizado usa um fixture próprio em `scripts/tests/docker/rehearsal/` (`compose.yml`, `Dockerfile`, `app.py`), deliberadamente separado:

- **sem** `container_name`, `nexus_backend`, `nexus_frontend`, `nexus_tunnel` ou `nexus_net`;
- **sem** redes ou volumes nomeados — network_mode=none;
- **sem** `cloudflared`, `ports` ou `expose`;
- binds **somente** em `${REHEARSAL_DATA_ROOT}` (diretório temporário criado pelo teste), com `create_host_path: false`;
- `app.py` importa o `db_guard.py` real do produto, provando o contrato sem carregar o backend inteiro.

O teste cria um `--env-file` explícito e temporário com `REHEARSAL_DATA_ROOT` e `DB_REQUIRE_EXISTING`, usa um nome de projeto único (`-p nexusrehearsal<uuid>`) e roda `down --rmi local --remove-orphans` ao final. O `app.py` oferece `init`, `write`, `count`, `hold`, `backup`, `restore` e `verify` para o ensaio real de §9.

## 7. Procedimento de migração (00.5E)

**00.5E.1 apenas prepara o procedimento.** A autorização P-009 ainda está pendente. Os ensaios anteriores usaram 990b8ca. Repetir os testes do novo SHA em laboratório antes da janela. Nunca usar o Compose de produção para o laboratório. A troca de dados e a manutenção do túnel têm autorizações independentes.

### Atualizações e primeira instalação

- Em produção, o operador usa Docker local, projeto `nexuslocal`, Python da .venv e Compose com suporte a env_file opcional. Verificar a versão e os caminhos efetivos. Manter o checkout e os arquivos privados sob controle do operador. Não exibir `docker inspect`, `compose config` completo ou valores dos segredos.
- O host em cdcca27 ainda possui o script antigo. Para a primeira atualização autorizada, conferir origin/main e o SHA antes do pull. Com backend ativo, confirmar os três binds legados e igualdade dos inodes entre host e container, arquivos regulares sem links e banco não vazio. Preparar diretório externo de backups com 0700 e umask 077. Como operador, verificar `PRAGMA integrity_check` na origem, criar backup online único por `.backup` em modo de leitura e validar a cópia. Se qualquer uma das verificações falhar, parar. Só então executar `git pull --ff-only origin main`, conferir SHA exato e revisar o novo script. Não executar a versão antiga antes do pull.
- Para atualizar sem migrar, executar `bash scripts/deploy.sh` e, somente com autorização explícita e layout confirmado, `bash scripts/deploy.sh --layout legacy --apply SHA_COMPLETO` ou a variante `persistent`. A execução verifica novamente o SHA e faz novo backup. O script não muda o layout, não abre o banco alternativo, não cria segredos, não faz limpeza e não autoriza uma janela por conta própria. Se houver falha após stop, manter escritores parados e investigar. Se necessário recuperar no mesmo layout, verificar estado real e aplicar a regra de retomada abaixo antes do up explícito.
- Para operações manuais autorizadas, usar de forma consistente estas funções na raiz. Verificar previamente que não existem overrides por ambiente, perfis ou remoção automática de órfãos. Não misturar os arquivos com dois argumentos -f.

```bash
legacy() { COMPOSE_REMOVE_ORPHANS=0 docker compose --env-file .env -p nexuslocal -f docker-compose.yml "$@"; }
persistent() { COMPOSE_REMOVE_ORPHANS=0 docker compose --env-file /home/osmar/nexusdata/secrets/frontend.env -p nexuslocal -f docker-compose.persistent.yml "$@"; }
```

**Regra de retomada legacy.** Nunca iniciar diretamente o container antigo após parar e manipular SQLite. Conferir banco não vazio, íntegro e regular, sem links. Depois do último acesso SQLite, com os escritores parados, confirmar que os dois caminhos auxiliares não são links nem diretórios. Qualquer anomalia exige preservar o container e investigar o WAL. Quando válidos, executar `touch backend/nexuslocal.db-wal backend/nexuslocal.db-shm` imediatamente antes de `legacy up -d --no-deps --no-build --force-recreate backend frontend`. Na versão persistent não preparar auxiliares manualmente.

### P-011 e P-012 · proteção de imagens e cache

O script instalado em 906113a ainda não contém a preservação automática. Quando uma atualização autorizada mudar o próprio script, ele interromperá a execução após o pull, antes do build. Conferir a revisão local e executar novamente a versão nova apenas para o mesmo SHA e layout autorizados.

1. Antes do build, o novo procedimento consulta os containers ativos do projeto e guarda tags locais `nexuslocal-backend:rollback-<id>` e `nexuslocal-frontend:rollback-<id>`. Cada sufixo é o SHA-256 completo da respectiva imagem, sem o prefixo `sha256:`. Registrar o par e a configuração correspondente em registro privado. O SHA do checkout pode já ser o da próxima versão.
2. Uma tag conflitante ou que perde a referência interrompe o procedimento. O script confere o par antes e depois do build e após o health. Essas tags preservam imagens locais para a próxima atualização. Não recuperam imagens antigas já ausentes, não são cópias externas e não garantem compatibilidade com um esquema mais novo. Não apagar tags automaticamente. Em incidente, verificar os IDs, compatibilidade do banco e configuração anterior antes de autorizar a reutilização do par. Manter o banco ativo e respeitar a regra de retomada do layout. Uma reversão de dados segue o §8.
3. Os dois layouts preservam o volume `fastembed_cache`. O ambiente do backend define `FASTEMBED_CACHE_PATH=/root/.cache/fastembed`. Sem o modelo local, a primeira carga pode exigir rede. A retentativa após falha aguarda 1, 5, 15 e depois 60 minutos por ciclo, além do tempo interno da biblioteca. Há um carregador por processo. Dependência ausente exige intervenção. A consulta de estatísticas não dispara downloads.
4. Em laboratório isolado, usar volumes novos e dados sintéticos. Confirmar o par de imagens inclusive quando o checkout avançar e quando a tag latest mudar. Validar a recusa com tag conflitante e destino de cache fora do volume. Com modelo de teste disponível no volume, recriar o backend sem rede e verificar que o mesmo texto produz vetor válido e idêntico antes e depois. Semear falha transitória com fake, conferir o painel e a recuperação. Não usar o volume real nem iniciar o script apontando para produção.
5. A imagem 906113a continua no servidor até autorização. P-007 e o tratamento do backup pré-pull em P-011 seguem independentes. Nenhum ensaio libera P-009 automaticamente.

### P-009 · troca única, sem reinício intermediário

1. **Antes da janela.** Aprovar data, operador, reversão, SHA e critério de indisponibilidade. Usar o diagnóstico do host como referência, não garantia de duração. Evitar suspensão noturna. Rever espaço livre inclusive para builds, snapshots e staging. Conferir o mesmo sistema de arquivos do staging e destino em ambos os sentidos. Preservar os dois auxiliares órfãos encontrados no storage em área de contingência restrita, com inventário e autorização antes de retirar qualquer arquivo. Não excluir automaticamente.
2. **Proteger os dois caminhos.** Com o código autorizado já publicado e validado em legacy, preservar imagens de retorno, configuração antiga, rede e volume de cache. Preparar database, storage, secrets, backups e logs sob /home/osmar/nexusdata com acesso mínimo. Criar backend.env e frontend.env em secrets, modo 0600, apenas VITE_API_URL e VITE_WS_URL no segundo. Preservar as variáveis necessárias ao backend. A configuração privada do túnel fica para outra janela. Confirmar com o operador uma opção segura de recuperação do túnel sem revelar o token. Não trocar token, perfil, rede nem container cloudflared nesta janela. Se o roteamento depender da recriação do túnel ou de IP fixo do frontend, interromper.
3. **Pré-validação.** Executar `legacy config --quiet` e `persistent config --quiet`. Verificar projeto, imagens, nomes, cache, destinos, parâmetros do frontend, caminho do banco, DB_REQUIRE_EXISTING=1 e mounts sem criação automática. Registrar ID, início e conectividade do túnel e computer. Confirmar acesso de teste e janela sem escritores concorrentes. Reservar uma cópia online validada antes da parada. Não seguir se a origem tiver esquema incompatível (ver nota abaixo).
4. **Uma parada.** Suspender tráfego de escrita e tarefas externas. Executar `legacy stop backend`, confirmar ausência de escritores e verificar o WAL. Manter frontend, túnel e computer. Validar integridade e fazer backup final consistente do SQLite parado, em arquivo novo exclusivo, pelo operador. Validar integridade, esquema e contagens agregadas na cópia antes de instalar em database/nexuslocal.db. Nunca substituir destino preexistente sem conciliação. Não copiar ou apagar auxiliares para forçar a troca.
5. **Storage final.** Usar staging novo, manifesto único, snapshot e gravações suspensas. Substituir DATA por um identificador único. Confirmar os caminhos antes da execução.

```bash
.venv/bin/python scripts/storage_sync.py \
  --source backend/storage --target /home/osmar/nexusdata/storage \
  --staging /home/osmar/nexusdata/backups/staging-DATA \
  --snapshot-dir /home/osmar/nexusdata/backups/storage-anterior-DATA \
  --manifest-out /home/osmar/nexusdata/backups/storage-DATA.json
```

6. **Ativar.** Verificar novamente os caminhos. Executar somente `persistent up -d --no-deps --no-build --force-recreate backend frontend`. Não executar up genérico nem down. Validar health, `bash scripts/deploy.sh --layout persistent`, `persistent ps`, logs privados, inodes e o bind único. Conferir ID e início inalterados do túnel e computer, URL externa, login, conversa antiga, anexo, documento, resposta WS e gravação de teste autorizada. Se houver erro, suspender gravações, avaliar qual árvore contém as últimas escritas e seguir §8. Manter a origem antiga restrita, fora do fluxo de gravação. Após aceite, planejar sua retirada segura do checkout. Bloquear execução manual do Compose antigo até eventual reversão autorizada.
7. **Encerramento.** Registrar SHA, layout, resultados, limites, tempo real e evidências sem dados privados. Só liberar após aceitação funcional. A manutenção do túnel exige procedimento separado com secrets/cloudflared.env válido, origem conferida e autorização. O perfil tunnel-maintenance fica inativo por padrão.

**Compatibilidade.** Na referência 990b8ca o Hermes informou 38 testes Docker e migração aprovados, backup pelo operador sem sudo com WAL ativo e 12 verificações do backend sintético. Um banco mais antigo sem user_memory.fact_key, users.created_at ou models.confirmed_free pode falhar durante a inicialização. Confirmar essas colunas por metadados antes da janela autorizada. A guarda de presença do banco não comprova compatibilidade completa. Não abrir a produção para ensaios.

## 8. Reversão

- Se o novo backend nunca gravou e a origem antiga íntegra é comprovadamente a referência mais recente, aplicar a regra de retomada legacy. Se houver dúvida, não assumir que o checkout está atualizado.
- Se houve possibilidade de novas escritas, interromper tráfego, parar o backend novo com `persistent stop backend` e confirmar ausência de escritores. Preservar ambos os estados. Gerar backup SQLite consistente no sentido inverso para arquivo novo, conferir integridade e últimas gravações. Arquivar como conjunto restrito o banco antigo e eventuais auxiliares com todos os processos parados. Não apagar WAL para corrigir divergências.
- Com staging e snapshot inéditos, sincronizar o storage no sentido inverso. A árvore antiga é preservada até confirmar a recuperação.

```bash
.venv/bin/python scripts/storage_sync.py \
  --source /home/osmar/nexusdata/storage --target backend/storage \
  --staging /home/osmar/nexusdata/backups/staging-reversao-DATA \
  --snapshot-dir /home/osmar/nexusdata/backups/storage-checkout-DATA \
  --manifest-out /home/osmar/nexusdata/backups/storage-reversao-DATA.json
```

- Instalar o banco restaurado por rename no mesmo sistema de arquivos. Conferir a correspondência com o manifesto e a integridade. Só então aplicar a regra de retomada legacy de §7. Confirmar saúde, autenticação, conversa e anexo recentes, caminho correto e continuidade do túnel. Nunca reabrir tráfego com banco e storage de momentos distintos.
- Em queda entre renomeações, manter o backend parado. Identificar a cópia correta por manifesto e pelas últimas escritas confirmadas. Preservar staging e storage-previous-* sem remoção automática, inclusive diretórios root-owned. Não eleger uma árvore só pelo nome.

## 9. Testes

Python da `.venv`, SQLite sintético e diretórios temporários. Nenhum teste abre `backend/nexuslocal.db`, backups, `.env` ou volumes.

| Comando | Cobertura |
|---|---|
| `.venv/Scripts/python.exe -m pytest backend/tests/test_persistence_paths.py -q` | `DB_PATH` por env e padrão; comportamento anterior preservado; guarda contra ausente/vazio/sem esquema; opt-in; persistência após reabertura; WAL; backup e restauração; caminhos com espaços |
| `.venv/Scripts/python.exe -m pytest scripts/tests/test_persistent_data_migration.py -q` | scripts operacionais obedecendo `DB_PATH` sem importar o pacote; estrutura do compose candidato; **fixture de ensaio isolado** (sem nomes/redes/volumes/túnel/portas de produção, binds temporários); **sincronização por staging+manifesto** (adição, alteração, exclusão, staging não vazio, falha na publicação, snapshot); migração e reversão com anexos/documentos/imagens posteriores; WAL na cópia; ausência de credenciais; **ambiente de subprocesso sem herança de `os.environ`** |
| `CHECK_DOCKER=1 .venv/Scripts/python.exe -m pytest scripts/tests/test_persistent_data_migration.py -q` | além do `docker compose config` do candidato: **ensaio Docker real** do fixture isolado — criação, escrita, WAL/SHM no host, recriação de container, persistência, backup, restauração e guarda contra banco ausente/vazio (`init`/`write`/`count`/`hold`/`backup`/`restore`/`verify`) |

Limitação registrada: **Docker não está disponível na máquina desta rodada** (`docker` não encontrado). O ensaio real, a classe `DockerRehearsal` e o `compose config` ficam preparados atrás de `CHECK_DOCKER=1` e devem ser executados pelo Hermes em ambiente isolado, antes de qualquer uso em produção.

Os subprocessos de teste não herdam `os.environ`: `minimal_env()` monta o ambiente por lista de chaves de sistema e descarta prefixos de configuração (`DB_`, `NEXUS_`, `JWT_`, `CLOUDFLARE_`, `VITE_`, `PROACTIVE_`, `ATTACHMENTS_`). O Compose recebe `--env-file` explícito e temporário, nunca o `.env` do checkout.

### Resultados observados em 12/12/2026 (Windows, Python 3.11 da `.venv`)

| Execução | Resultado |
|---|---|
| `pytest backend/tests/test_persistence_paths.py -q` | 12 passaram, saída 0 |
| `pytest scripts/tests/test_persistent_data_migration.py -q` | 30 passaram, 6 ignorados (Docker), saída 0 |
| `scripts/tests/test_check_sensitive_files.py -v` | 5 passaram, saída 0 |
| `scripts/tests/test_build_context.py -v` | 1 passou, saída 0 |
| `check_sensitive_files.py --artifacts <18 caminhos das mudanças>` | 18 arquivos, 0 alertas, saída 0 |
| `git diff --check` | limpo, saída 0 |

A suíte completa de `backend/tests` foi executada duas vezes nesta árvore para comparar com o HEAD `cdcca27` (mesma máquina, sem estas mudanças: 1084 passaram, 21 falharam, 1 ignorado):

| Execução completa | Resultado | Leitura |
|---|---|---|
| 1ª | 1096 passaram, 21 falharam, 1 ignorado | A diferença de 12 aprovados é exatamente `test_persistence_paths.py`; o total de falhas é igual ao HEAD. Nenhuma falha nos arquivos desta etapa. |
| 2ª | 1072 passaram, 45 falharam, 1 ignorado | O conjunto extra são testes de WebSocket/evidência parcial/meta-harness que já falham de forma intermitente por poluição entre testes (portas, estado global). Não altera o diagnóstico. |

O teste `test_projects_astra_e2e` alterna entre passar e falhar. Quatro falhas reproduzem isoladas no HEAD (`test_sqlite_connection_lifecycle`, `test_dream_edge_cases`) e as demais são poluição entre testes de WebSocket. Os módulos alterados passam isolados (42 passaram, 6 ignorados) e a primeira execução completa reproduziu o baseline. Não há regressão desta etapa.

## 10. Critérios de aceite

1. Documento, auditoria de caminhos e Compose candidato publicados em 990b8ca. A revisão local protege também os três binds SQLite do Compose legado.
2. `DB_PATH` honrado pelo backend e pelos dois scripts de dados; import do pacote não inicializa banco.
3. `DB_REQUIRE_EXISTING` bloqueia banco ausente, vazio e sem esquema; desligado não altera dev/testes.
4. Candidato com único bind de diretório para o SQLite, `create_host_path: false`, storage, logs, config privada externa, token do túnel independente, `fastembed_cache` e `VITE_*` preservados.
5. Migração e reversão documentadas com sincronização final de banco **e** storage, incluindo conteúdo posterior à troca.
6. Testes do §9 executados com saída 0; revisão do Codex sem bloqueio.
7. Revalidar o procedimento 00.5E.1 em laboratório. Janela real somente com autorização P-009.

## 11. Riscos e limites

- Sem o ensaio Docker desta rodada, o candidato é verificado por estrutura e teste unitário, não por execução real.
- `create_host_path: false` transforma diretório ausente em falha de `up`; o operador precisa criar o layout antes.
- `secrets/` fora do checkout exige disciplina de backup; perder o arquivo não perde dados, mas derruba o boot do backend.
- O túnel passa a compartilhar `nexus_net` no candidato para que `http://nexus_frontend:80` resolva; confirmar no ensaio.
- A sincronização por manifesto **espelha** o destino: arquivo removido na origem sai do destino. É o comportamento correto para reversão, mas exige `--snapshot-dir` antes de publicar, para não perder uma versão anterior por engano.
- Docker real continua fora desta máquina; o ensaio (`CHECK_DOCKER=1`) precisa rodar em ambiente isolado com o binário disponível.
- Jamais usar o script antigo após a troca. O layout ativo é determinado pelos mounts e conferido com a configuração desejada.
- Guard ligado em um banco legítimo porém corrompido impede o boot: é o comportamento desejado, com restauração a partir de `.backup`.

## Revisão incremental 00.5B · Codex

44 testes focados passaram e 6 foram ignorados por depender de Docker. O ensaio usa ENTRYPOINT Python e não conecta a aplicação à rede. O teste de configuração não inicia o Compose de produção. Antes de executar, confirmar contexto Docker de laboratório, imagem local e ausência de dados reais. Verificar zero skips na execução do Hermes e conferir a limpeza dos recursos gerados. A aplicação mínima não comprova o boot do NexusLocal completo.

Para a troca do storage, parar escritores, reservar staging novo e privado fora do Git no mesmo sistema de arquivos do destino e manter origens, destino, manifesto e snapshot separados. Preservar snapshot antes de publicar. A troca move o destino anterior para storage-previous-*/storage ao lado do staging e instala a árvore inteira verificada. O staging é consumido no sucesso. Em caso de erro de instalação ou validação, o script tenta recolocar o destino anterior. As duas renomeações não são uma transação contra queda de energia. Se houver interrupção abrupta ou erro na recuperação, manter o backend parado, preservar todas as cópias e identificar a árvore íntegra pelos manifestos antes de restaurar. Nunca reiniciar com destino ausente. Não executar a migração real até P-009.
