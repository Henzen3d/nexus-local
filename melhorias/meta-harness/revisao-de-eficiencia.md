# Eficiência do Harness

Revisão local de 8 de dezembro de 2026, no checkout com HEAD em `c59d76e` e arquivos da etapa 01 ainda fora do commit. A economia mais fácil de aproveitar hoje está no ciclo de desenvolvimento. Para o chat, há duas hipóteses pequenas que podem ser avaliadas independentemente.

## 1. Reduzir o tempo de cada iteração do OpenCode

Em Windows, com a `.venv`, split de desenvolvimento, provedores falsos e SQLite descartável, a suíte completa passou duas vezes em **64,23 s e 65,98 s** (27 testes). Em cada rodada, o teste de reprodutibilidade executou mais duas vezes os 23 casos do JSON e consumiu **26,48 s e 27,38 s**. O cenário de WebSocket é o 24.º caso e roda em teste próprio. [Implementação](../../backend/tests/test_meta_harness_runner.py#L197)

Excluindo somente esse teste de repetição, a suíte levou **36,96 s** (26 testes passaram, um foi desmarcado). Os 24 registros exportados tiveram o mesmo SHA-256 da última rodada completa. Use essa configuração entre edições e rode a suíte completa para aceitar uma etapa ou uma mudança no avaliador. Assim cada edição ainda verifica todos os cenários do baseline. Para investigar um caso específico, o CLI atual também aceita `--case`.

Da raiz, em PowerShell, use a seleção abaixo. O temporário exclusivo evita que o pytest reutilize um diretório com dados anteriores.

```powershell
$harnessTmp = Join-Path ([IO.Path]::GetTempPath()) ('mh-iter-' + [guid]::NewGuid().ToString('N'))
.\.venv\Scripts\python.exe -m pytest backend/tests/test_meta_harness_runner.py -q -k 'not reproducible_two_runs' --durations=6 -p no:cacheprovider --basetemp $harnessTmp
```

O caso de memória ligada levou **4,16–4,58 s** nas três execuções. Mesmo com fakes do provedor de chat, o teste entrou na inicialização do FastEmbed e emitiu um aviso de pooling. Antes de mudar a infraestrutura SQLite, meça separadamente inicialização do esquema, embeddings e recuperação. Se o custo estiver no embedder, use um vetor determinístico no perfil que testa escopo e preserve um teste de integração separado para busca vetorial real.

## 2. Evitar carregar a conversa inteira para a triagem no modo manual

Em conversa existente, a primeira consulta de `_run_turn` carrega todas as mensagens anteriores para `raw_history`. No caminho com modelo escolhido manualmente, a triagem atual usa o texto da mensagem, e a coleta de evidência recebe somente as quatro anteriores. Mais tarde, `load_history` consulta o histórico para montar a entrada do modelo. No modo Auto, o classificador também usa o tamanho total do histórico e sinais de multimodalidade. Comece a otimização apenas no modo manual. [Primeira leitura](../../backend/routers/chat.py#L703) · [Consumidores](../../backend/routers/chat.py#L810) · [Classificador Auto](../../backend/ranking/smart_router.py#L399)

**Medição da primeira consulta.** Usei SQLite descartável com o índice de conversa/data, textos sintéticos de 800 caracteres e datas empatadas a cada três mensagens. Comparei a consulta do código com a mesma condição de conversa e de retry, ordenando por data e rowid decrescentes, limitando a quatro e revertendo o resultado em Python. Alternei a ordem A/B, descartei dois aquecimentos e tirei a mediana de dez amostras por consulta. A janela retornada foi idêntica ao sufixo do controle em todos os cenários.

- 41 mensagens, turno normal — **1,925 ms** para ler todas e **1,781 ms** para ler quatro.
- 401 mensagens — **2,717 ms** e **1,782 ms**.
- 2.001 mensagens — **12,433 ms** e **1,807 ms**. No retry com corte no meio da mesma conversa, a leitura caiu de 1.000 para quatro linhas, de **4,175 ms** para **2,086 ms**.

**Aceite do candidato.** Repetir a comparação no fluxo do chat com modelo manual, histórico vazio/curto/longo, empates de data, retries, busca contextual e anexos. Preservar as mesmas decisões, evidências e mensagens enviadas ao provedor, incluindo a fronteira temporal da retomada. Medir linhas lidas, tempo dessa consulta e TTFT separadamente. A diferença de 10,6 ms se refere só à consulta sintética de 2.001 mensagens.

**Oportunidade seguinte.** Com essas mesmas 2.001 mensagens, a montagem real produziu 2.001 entradas, e a poda real reteve 19 para um orçamento de 4.096 tokens, sem anexos ou reserva adicional. A consulta de anexos também materializa textos extraídos de toda a conversa. Avalie carregar o histórico em páginas recentes e adiar a leitura de anexos antigos. Essa mudança exige validar custos multimodais, última pergunta, contexto anterior relevante, comportamento de Fusion e payload final. Faça-a em um candidato separado. [Montagem do histórico](../../backend/orchestration/handle_attachments.py#L221) · [Anexos](../../backend/orchestration/handle_attachments.py#L390) · [Poda no chat](../../backend/routers/chat.py#L1280)

## 3. Evitar uma consulta auxiliar em saudações inequívocas

O caso `mh_greeting_es` (“hola, ¿qué tal?”) registra uma tentativa de resolver o modelo auxiliar. O caso trivial em português registra zero. No fluxo normal a triagem é aguardada antes da coleta de evidências. O prazo de 1 s no código cobre a chamada de streaming da triagem após resolver o provedor. O ensaio offline mede tentativas do resolvedor, sem custo ou latência de uma API real. [Triagem](../../backend/orchestration/pre_router.py#L297) · [Casos de desenvolvimento](../../backend/tests/fixtures/meta_harness/cases_v1.json)

**Experimento.** Expandir apenas o reconhecimento de saudações completas e inequívocas no detector compartilhado. Aceitar zero tentativas auxiliares em “hola, ¿qué tal?” e variações equivalentes. Usar como controles pedidos concretos com saudação no início, como “Hola, ¿qué tiempo hará hoy en Madrid?”, retomadas com anexo e perguntas que exigem busca. Conferir a decisão de rota, resposta final e número de chamadas aos fakes. A economia de tempo percebida depende do provedor e da frequência dessas mensagens.

## Ordem para o OpenCode

1. **Agora, na etapa 01.** Usar a seleção rápida entre edições. Corrigir a instrumentação antes de usar o relatório para escolher candidatos. Hoje `quality` copia os valores esperados e há durações fixadas pelo executor. No perfil de correção, medir resultados observáveis e registrar dimensões sem evidência como nulas. Em uma saída separada de desempenho, registrar (com relógio monotônico) primeiro status, primeiro texto visível e terminal. Preservar o teste de reprodutibilidade com campos determinísticos. Reaproveitar `client_ttft` do caminho normal de streaming e cobrir também os caminhos de cache, falha e Fusion. [Executor](../../backend/tests/meta_harness_executors.py#L44) · [Streaming](../../backend/orchestration/resolve_request.py#L797)
2. **Ainda antes do aceite.** Fechar os itens da revisão anterior: diretório temporário exclusivo no CLI, split reservado carregável fora do checkout com IDs próprios e testes de cancelamento/reconexão que confiram os eventos e o efeito persistido. Rodar a suíte completa no final.
3. **Após aceitar a etapa 01.** Comparar uma mudança de produto por vez, começando pela leitura do histórico no modo manual e depois pelas saudações. Para cada uma, fixar modelo, corpus e cache. Medir consultas/chamadas, decisões e TTFT; comparar p50/p95 em condições equivalentes antes de promover. Os ensaios acima ocorreram em laboratório e não mediram o TTFT de produção.
