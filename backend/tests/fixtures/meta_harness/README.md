# Casos Meta-Harness — etapa 01

## Arquivos

- `cases_v1.json` — conjunto de **desenvolvimento** (`split: dev`), 23 casos versionados (`fixture_version: meta-harness-cases-v1`). O 24.º caso de desenvolvimento, `mh_ws_real_pt`, é o teste de WebSocket autenticado real em `backend/tests/test_meta_harness_runner.py` (exige TestClient síncrono e não vive no JSON).
- Runner: `backend/tests/test_meta_harness_runner.py` (pytest) + executores em `backend/tests/meta_harness_executors.py` + núcleo de exportação em `backend/tests/meta_harness_core.py` + CLI `backend/tests/run_meta_harness.py`.

## Split reservado

O conjunto **reservado** (`split: reserved`, arquivo `cases_reserved_v1.json`) **não é versionado neste repositório**. Ele é montado e guardado pelo revisor antes de começar a ajustar candidatos nas etapas 02–05, e montado no checkout de avaliação na hora de medir. Pedir `--split reserved` sem o arquivo montado falha explicitamente (erro de ambiente, não do produto) — ver `meta_harness_core.load_cases`.

## Executar

Da raiz, com a `.venv` (SQLite descartável e `--basetemp` gravável; se o temporário padrão do Windows estiver bloqueado, informe um caminho novo):

```powershell
.\.venv\Scripts\python.exe backend\tests\run_meta_harness.py --export-dir meta-harness-out\baseline --basetemp <dir novo gravável>
.\.venv\Scripts\python.exe backend\tests\run_meta_harness.py --case mh_trivial_pt --export-dir <dir>
.\.venv\Scripts\python.exe -m pytest backend/tests/test_meta_harness_runner.py -q -p no:cacheprovider --basetemp <dir novo gravável>
```

A exportação (opcional) grava `manifest.json`, `records.jsonl` e `summary.md` no diretório escolhido, fora dos arquivos rastreados (`meta-harness-out/` está no `.gitignore`).

## Cobertura do conjunto inicial

Trivial sem chamadas auxiliares, ambíguo (EN), formato, saudação ES, web explícita/automática/desativada por configuração, fato recente, URL, busca vazia, ferramenta+web, injeção em fonte como dado não confiável, memória ligada/desligada, anexo isolado por dono, histórico longo, erro do primeiro provedor (failover), cache frio/quente, cancelamento/reconexão (reconciliação sem duplicar efeito), Fusion com e sem fundamento e o turno WS real. Dados inventados: cidade Vila Esperança, modelos `fake-*`, contas `mh-*`, fontes `example.org`.

## Rubrica (rubric-v1, 0–2)

Aderência (0 ignora pedido/formato · 1 parcial · 2 cumpre), correção (0 erra fato material · 1 lacuna importante · 2 resolve ou declara a limitação) e suporte (0 inventa/contradiz · 1 parcial · 2 sustenta as afirmações citadas). `null` = dimensão inaplicável. Casos com lacuna conhecida do comportamento atual estão marcados com `known_gap: true` na fixture — a linha de base os registra como estão, sem maquiagem.

## Exportação

Allowlist estrita em `meta_harness_core.APPROVED_FIELDS`: campos desconhecidos são rejeitados com erro antes de escrever qualquer arquivo. Os registos contêm apenas enums de decisão/estado, estágios ordenados, fonte sintética, contagens de chamadas, tokens (nulos nos fakes) e durações do relógio fake determinístico — nunca texto de usuário real, memória, prompts reais, tokens de acesso ou raciocínio oculto. O manifesto traz SHA do HEAD, estado do worktree/hash do patch, versões de fixture/rubrica/esquema, split, perfil fake-offline, seed, modelo/provedor fake e limites — sem timestamps, para duas rodadas offline coincidirem.
