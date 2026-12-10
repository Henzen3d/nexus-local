# Meta-Harness do Multi+ / NexusLocal

O NexusLocal pode aplicar a ideia do Meta-Harness com a arquitetura atual. A proposta é medir o chat como o usuário o usa, reproduzir falhas em laboratório e comparar mudanças no código e nas políticas com um controle. O primeiro ganho visível deve vir de decidir melhor quando responder, pesquisar ou pedir esclarecimento, mantendo a resposta simples rápida. Em seguida vêm memória com controle por turno e pesquisa aprofundada.

O DeepSeek no OpenCode atua como agente de desenvolvimento e proponente de experimentos. O NexusLocal continua atendendo pelos provedores e modelos configurados no produto. A comparação com ChatGPT e Claude usa comportamentos observáveis e mede o que o NexusLocal consegue entregar com seus próprios modelos.

## Ordem de execução

A [revisão de eficiência](revisao-de-eficiencia.md) traz as medições locais da etapa 01, o comando rápido para o OpenCode e dois experimentos priorizados para o chat.

1. [Avaliação e linha de base](01-avaliacao-e-linha-de-base.md) — reproduzir casos com WebSocket, SQLite temporário e provedores falsos. Registrar decisões, evidências, resultado e custo.
2. [Política do turno, busca e ferramentas](02-politica-do-turno.md) — compor as decisões existentes e entregar uma fatia vertical com fontes, resposta parcial quando necessário e limites de tempo.
3. [Contexto, memória e projetos](03-contexto-memoria-e-projetos.md) — controlar leitura e escrita de memória pessoal no turno, preservar escopo e mostrar a origem do contexto usado.
4. [Pesquisa aprofundada](04-pesquisa-aprofundada.md) — criar um modo explícito com plano, progresso, cancelamento e relatório citado.
5. [Ciclo experimental Meta-Harness](05-ciclo-meta-harness.md) — usar o DeepSeek para propor mudanças a partir dos rastros, medir contra controle e revisar antes de promover.

Cada etapa tem condições de aceite e entrega a evidência que a próxima usa. As etapas 01 e 02 formam a primeira entrega. A etapa 05 começa sem automação de promoção. O [diagnóstico técnico](diagnostico.md) explica as escolhas e aponta os componentes existentes para reaproveitar.

## Executar no OpenCode

1. Abra o OpenCode na raiz do repositório. Conecte seu provedor DeepSeek, se necessário, e escolha o modelo disponível em `/models`. Use o agente `Build` para implementar. O agente `Plan` serve para inspecionar o escopo antes das edições. [Modelos](https://opencode.ai/docs/models/) · [Agentes](https://opencode.ai/docs/agents/) · [Permissões](https://opencode.ai/docs/permissions/)
2. Execute uma etapa por sessão. Revise o diff e a evidência de aceite antes de passar para a próxima. Registre o SHA da implementação, os comandos e seus resultados, as métricas relevantes e a configuração usada no relatório local da etapa.
3. Use um checkout de desenvolvimento e revise quem pode ler os arquivos do checkout antes de conectar o modelo. Mantenha credenciais, bancos reais e backups fora do escopo do agente. Para a etapa 05, separe também o conjunto reservado e os rastros correspondentes do ambiente que o DeepSeek pode ler.

Envie esta instrução para começar. Nas próximas sessões, troque o arquivo da etapa e aponte a evidência aceita da anterior.

> Leia AGENTS.md, melhorias/meta-harness/README.md, melhorias/meta-harness/diagnostico.md e melhorias/meta-harness/01-avaliacao-e-linha-de-base.md. Confirme o estado do código e execute apenas a etapa 01. Reutilize os componentes e testes indicados. Verifique os critérios de aceite com a .venv e fixtures sintéticas em SQLite descartável, sem credenciais nem chamadas reais. Preserve alterações locais que não sejam desta etapa. Entregue o diff e um resumo com os comandos executados, resultados, caminho do relatório e pendências. Deixe commit, push, deploy e ativação em produção para a revisão do operador.

## Regras transversais

- Use a `.venv` e o isolamento definido em [AGENTS.md](../../AGENTS.md). Todo teste ou replay usa banco descartável e diretório de anexos separado. Scripts CLI próprios devem definir e validar `DB_PATH` **antes** de importar `backend.database`. Testes sob `backend/tests` contam com a proteção de `conftest.py`.
- Reuse a autorização dos recursos, o contrato WebSocket, os serviços de ferramentas e as regras de persistência. Preserve opt-in, escopo, cancelamento e entrega pós-turno do Assistente Proativo. Perfis experimentais e novas funcionalidades entram desligados por padrão quando alteram comportamento do usuário.
- Em UI, use tokens e CSS do projeto, valide claro, escuro, teclado e mobile. Cubra os oito locales para cada chave nova deste projeto. `npm run check:i18n` cobre apenas o namespace `proactive` e `npm run check:i18n:all` é informativo. Para novos namespaces, use o checker em modo estrito por namespace e rode `npm run build` em `frontend`.
- Quando houver uma publicação autorizada em `origin/main`, siga o protocolo de prompt para o Hermes em AGENTS.md. O rollout é revisado por pessoas e opera pelo fluxo Docker documentado.
