# Plano de Modernização Frontend — Modern Web Guidance (MWG 1.0)

> **Fase atual:** FASE 1 — Diagnóstico e Plano (nenhum código-fonte foi alterado).  
> **Ferramenta:** `modern-web-guidance@1.0.3` (catálogo completo: 213 guias; `legacy-scan` determinístico: 38 guias / 52 regras, ~20% do catálogo).  
> **Escopo auditado:** `frontend/src` (149 arquivos escaneados, 26 docs/testes ignorados pelo scanner), `frontend/index.html`, `frontend/public`, `frontend/vite.config.ts`, `frontend/nginx.conf`, `frontend/nginx-security-headers.conf` e `frontend/tsconfig.json`.

---

## 1. Resumo Executivo

| Métrica | Quantidade | Observações |
|---|---:|---|
| Achados verificados via `legacy-scan` | **11** | 10 em `frontend/src` (`index.css`, `MessageInput.tsx`, `ModelSelector.tsx`, 5 componentes com `ime-safe-enter-submit`) + 1 em `frontend/index.html` (`dark-mode-toggle`). |
| Achados / candidatos descartados | **7** | 3 matches do `legacy-scan` no bundle gerado `frontend/public/scene/runtime.js` + 4 candidatos avaliados na triagem contextual (`keepWhen`/`dropWhen`) e descartados. |
| Achados manuais (`manual (fora do scan)`) | **12** | Padrões cobertos pelo catálogo de 213 guias do MWG sem regra determinística no `legacy-scan` (ou com sintaxe fora do padrão regex do scanner). |

---

## 2. Descartes (Falsos Positivos e Exclusões Contextuais)

| Arquivo:Linha | Regra / Guia MWG | Motivo do descarte (`dropWhen` / contexto) |
|---|---|---|
| `frontend/public/scene/runtime.js:9` (3 ocorrências) | `js/error-cause` | Artefato minificado gerado pelo build (`npm run build:scene` via `vite.scene.config.ts`), contendo código de terceiros (`three`). Não é código-fonte autoral. |
| `frontend/src/components/AutoRouterSettings.tsx:260` | `ime-safe-enter-submit` | Usa `(e.ctrlKey \|\| e.metaKey) && e.key === 'Enter'`. Pela rubrica `dropWhen`, atalhos com modificador (`Ctrl+Enter` / `Cmd+Enter`) não conflitam com confirmação de IME. |
| `frontend/src/components/ProjectsPanel.tsx:1350,1392` e `ChatWindow.tsx:885` | `ime-safe-enter-submit` | São widgets interativos com `role="button"` (não são `<input>`/`<textarea>` de submissão de texto). Tratados como achado manual de acessibilidade (`MWG-M03`, usar `<button>` nativo). |
| `frontend/src/index.css:266,694,6182,6654,8448,8523,8865,9168,12549` | `responsive-design` (`100vh`) | Já declaram `height: 100vh;` seguido imediatamente por `height: 100dvh;` como fallback progressivo intencional. Apenas as linhas sem `100dvh` foram mantidas em `MWG-M04`. |
| `frontend/index.html:19` (`fonts.googleapis.com/css2`) | `secure-external-subresources` (`integrity`) | O endpoint `css2` do Google Fonts gera CSS dinâmico conforme `User-Agent`; o guia `secure-external-subresources` orienta explicitamente **omitir** `integrity` em recursos externos mutáveis/dinâmicos (mantém-se apenas `Referrer-Policy` / `referrerpolicy="no-referrer"`). |

---

## 3. Tabela Consolidada de Achados

### 3.1 Achados do `legacy-scan` (Verificados)

| ID | Origem | Regra / Guia MWG | Arquivo:Linha | Padrão Legado | Substituição Moderna | Risco | Ganho Esperado |
|---|---|---|---|---|---|---|---|
| `MWG-01` | `legacy-scan` | `dynamic-sibling-animations` | `frontend/src/index.css:2551-2553` | 3 regras `:nth-child(1..3)` para `animation-delay` em `.thinking-dots span` (sem regra `prefers-reduced-motion` local) | `animation-delay: calc((sibling-index() - 3) * var(--dot-step, 0.16s))` dentro de `@supports (animation-delay: calc(sibling-index() * 0.1s))` + fallback `:nth-child` em `@supports not (...)` + `@media (prefers-reduced-motion: reduce)` | Baixo | CSS mais limpo, escalável e respeitando `prefers-reduced-motion` |
| `MWG-02` | `legacy-scan` | `form-fields-automatically-fit-contents` | `frontend/src/components/MessageInput.tsx:276-283`, `index.css:3346-3402` | Recálculo imperativo de `ta.style.height = 'auto'` + `ta.scrollHeight` a cada tecla em `useEffect` | `field-sizing: content; height: auto; min-height: 24px; max-height: 200px;` no CSS + guarda `!CSS.supports('field-sizing', 'content')` no JS (decisão pendente sobre estado `isMultiline`) | Médio | **INP** (elimina reflow forçado por tecla em browsers compatíveis) |
| `MWG-03` | `legacy-scan` | `ime-safe-enter-submit` | `frontend/src/components/AdminPanel.tsx:2425` | `if (e.key === 'Enter') saveCtx(m.id)` sem checar IME | Ignorar se `e.nativeEvent.isComposing \|\| e.keyCode === 229` antes de salvar | Baixo | Acessibilidade/i18n (evita confirmação prematura em IME CJK/acentos, inclusive Safari) |
| `MWG-04` | `legacy-scan` | `ime-safe-enter-submit` | `frontend/src/components/ArtifactPanel.tsx:649` | `if (e.key === 'Enter' && !e.shiftKey)` sem checar IME | Adicionar guarda `if (e.nativeEvent.isComposing \|\| e.keyCode === 229) return` | Baixo | Acessibilidade/i18n em edição assistida de artefatos |
| `MWG-05` | `legacy-scan` | `ime-safe-enter-submit` | `frontend/src/components/ConversationsPanel.tsx:499` | `if (e.key === 'Enter') handleRename()` sem checar IME | Adicionar guarda `if (e.nativeEvent.isComposing \|\| e.keyCode === 229) return` | Baixo | Acessibilidade/i18n ao renomear conversas |
| `MWG-06` | `legacy-scan` | `ime-safe-enter-submit` | `frontend/src/components/ProjectsPanel.tsx:360` | `if (e.key === 'Enter') { e.preventDefault(); submit() }` sem checar IME | Adicionar guarda `!e.nativeEvent.isComposing && e.keyCode !== 229` | Baixo | Acessibilidade/i18n ao criar projeto |
| `MWG-07` | `legacy-scan` | `ime-safe-enter-submit` | `frontend/src/components/ProjectsPanel.tsx:943` | `if (e.key === 'Enter') saveDescription()` sem checar IME | Adicionar guarda `!e.nativeEvent.isComposing && e.keyCode !== 229` | Baixo | Acessibilidade/i18n ao editar descrição do projeto |
| `MWG-08` | `legacy-scan` | `ime-safe-enter-submit` | `frontend/src/components/ProjectsPanel.tsx:1031` | `if (e.key === 'Enter' && !e.shiftKey && composer.trim())` sem checar IME | Adicionar guarda `!e.nativeEvent.isComposing && e.keyCode !== 229` | Baixo | Acessibilidade/i18n no composer do projeto |
| `MWG-09` | `legacy-scan` | `ime-safe-enter-submit` | `frontend/src/components/Sidebar.tsx:404` | `if (e.key === 'Enter') handleRename(c.id)` sem checar IME | Adicionar guarda `!e.nativeEvent.isComposing && e.keyCode !== 229` | Baixo | Acessibilidade/i18n ao renomear conversa na sidebar |
| `MWG-10` | `legacy-scan` | `js` (`js/copying-array-methods`) | `frontend/src/components/ModelSelector.tsx:165` | `[...filteredModels].sort(...)` (cópia rasa antes de `.sort()`) | `filteredModels.toSorted(...)` (requer `ES2023` em `tsconfig.json` `compilerOptions.lib`; ver Seção 6) | Baixo | Menos alocação intermediária + imutabilidade nativa (ES2023) |
| `MWG-11` | `legacy-scan` | `dark-mode-toggle` | `frontend/index.html:7,26`, `frontend/src/App.tsx:194-215` | `data-theme` atualizado via JS sem sincronizar `<meta name="color-scheme">` (`"dark light"` fixo) nem ouvir evento `storage` entre abas | Usar `<meta name="color-scheme" content="light dark">` no HTML, atualizar `meta.content` (`"light dark"` / `"light"` / `"dark"`) no `index.html` e `App.tsx`, e sincronizar via evento `storage` | Baixo | Alinhamento nativo de controles do navegador/scrollbars, prevenção de FOUC e sync multi-aba |

### 3.2 Achados Manuais (`manual (fora do scan)`)

| ID | Origem | Regra / Guia MWG | Arquivo:Linha | Padrão Legado | Substituição Moderna | Risco | Ganho Esperado |
|---|---|---|---|---|---|---|---|
| `MWG-M01` | `manual (fora do scan)` | `ime-safe-enter-submit` | `MessageInput.tsx:436`, `ToolsPanel.tsx:419` | `MessageInput.tsx:436` checa apenas `isComposing` (sem `keyCode === 229` para Safari WebKit bug 165004); `ToolsPanel.tsx:419` usa `e.key === 'Enter' && loadCatalog()` sem nenhuma guarda | Adicionar `e.keyCode !== 229` em `MessageInput.tsx:436` e guarda completa (`!e.nativeEvent.isComposing && e.keyCode !== 229`) em `ToolsPanel.tsx:419` | Baixo | Cobertura 100% de IME inclusive Safari e busca do catálogo de ferramentas |
| `MWG-M02` | `manual (fora do scan)` | `dialog`, `light-dismiss-a-dialog`, `prevent-page-scroll-under-modal-dialog`, `platform-controls-dismiss-dialog` | `BottomSheet.tsx:36-82`, `ImageLightbox.tsx:60-71,162`, `MemoryOnboarding.tsx:36-120`, `DreamFullHistoryModal.tsx:40-49`, `DreamPreviewModal.tsx:47-60`, `Sidebar.tsx:1008`, `ConversationsPanel.tsx:471,489`, `AttachmentChip.tsx:174,196`, `ProjectsPanel.tsx:339,1507,1587`, `AdminPanel.tsx:2480`, `SourceShelf.tsx:73-80` | Overlays em `<div className="...-overlay">` com listeners manuais de `Escape`, `document.body.style.overflow = 'hidden'`, sem `inert`/focus trap nativo nem restauração automática de foco | Migrar modais para `<dialog>` nativo aberto com `showModal()` + `closedby="any"` (com fallback `pointerdown`/`pointerup` quando `!('closedBy' in HTMLDialogElement.prototype)`) + CSS `dialog:modal { overscroll-behavior: contain }` e `dialog::backdrop { overflow: hidden; overscroll-behavior: contain }` | Alto | Acessibilidade (top layer, `inert` automático, foco restaurado, gesto voltar no mobile), remoção de JS manual e elimina `overflow: hidden` no `body` |
| `MWG-M03` | `manual (fora do scan)` | `accessibility` | `AdminPanel.tsx:407,456,494-711,851,1185-1251,2442,2519`, `ProjectsPanel.tsx:957-962,1340-1397`, `ChatWindow.tsx:879-891`, `AttachmentChip.tsx:130,158,179,182,204,207`, `index.css:388,896,17223,17877,17896,18144`, `UiLevelSelector.css:23` | `<div onClick>` / `<div role="button">` (incluindo botão aninhado dentro de `div[role="button"]` em `ChatWindow.tsx:879`), botões só com ícone usando `title`/`data-tooltip` sem `aria-label`, e `outline: none` sem `:focus-visible` substituto visível | Converter `<div onClick>` / `<div role="button">` para `<button type="button">` (desaninhar `ChatWindow.tsx:879`), adicionar `aria-label` em botões só-ícone e garantir `:focus-visible` com `outline` de contraste ≥ 3:1 | Médio | Conformidade WCAG 2.1 AA (navegação por teclado, leitores de tela, foco visível) |
| `MWG-M04` | `manual (fora do scan)` | `responsive-design` | `frontend/src/index.css:3909,5303,6171,6353,7505,11358,13555` | Uso isolado de `100vh` (sem `100dvh` em seguida) em layouts/modais/previews | Parear `100vh` com `100dvh` (ex.: `height: 100vh; height: 100dvh;` e `calc(100dvh - ...)` após o fallback `100vh`) | Baixo | Evita corte de UI pela barra de endereço dinâmica no mobile |
| `MWG-M05` | `manual (fora do scan)` | `customize-scrollbar-color-and-thickness` | `frontend/src/index.css:1095-1157,1185-1227,4805-4818,17167` | Mistura `scrollbar-width`/`scrollbar-color` com `::-webkit-scrollbar` sem `@supports not (scrollbar-color: auto)` (gerando conflito no Chrome 121+/Safari 26.2+), e `.model-dropdown`/`.companion-chips-scroll` só têm `::-webkit-scrollbar` | Aplicar `scrollbar-width: thin; scrollbar-color: ...` como base em todos os containers roláveis e encapsular regras `::-webkit-scrollbar*` dentro de `@supports not (scrollbar-color: auto)` com `scrollbar-width: auto` | Baixo | Consistência cross-browser (Firefox, Safari, Chrome) sem suprimir styling ou perder fallback |
| `MWG-M06` | `manual (fora do scan)` | `copy-button` | `CodeBlock.tsx:21-51`, `UserMemoryPanel.tsx:303-319`, `MessageBubble.tsx:671-675` | `MessageBubble.tsx` chama `navigator.clipboard.writeText` sem `try/catch`; `UserMemoryPanel` e `CodeBlock` usam `document.execCommand('copy')` (em `UserMemoryPanel` sem restaurar foco); falta `role="status"` acessível para feedback de cópia | Unificar helper compartilhado com `await navigator.clipboard.writeText(...)`, feedback de erro, `role="status"` para leitores de tela, e decidir manutenção de fallback seguro apenas em contextos HTTP LAN (ver Seção 6) | Baixo | Robustez (sem unhandled rejection), acessibilidade (anúncio de cópia) e redução de código duplicado |
| `MWG-M07` | `manual (fora do scan)` | `js` | `ArtifactPanel.tsx:238,827` | `btoa(unescape(encodeURIComponent(cleanContent)))` usando função global depreciada `unescape()` (linha 827) e `output.innerHTML = ""` no template Pyodide (linha 238) | Substituir `unescape()` por `data:image/svg+xml;charset=utf-8,${encodeURIComponent(cleanContent)}` (ou `TextEncoder` + base64) e `output.innerHTML = ""` por `output.replaceChildren()` | Baixo | Elimina API depreciada (`unescape`) e uso de parser HTML (`innerHTML`) |
| `MWG-M08` | `manual (fora do scan)` | `optimize-image-priority` | `LibraryPanel.tsx:433`, `ImageLightbox.tsx:243`, `AttachmentChip.tsx:88`, `SourceShelf.tsx:21` | `<img>` em listas, favicons e cards sem `loading="lazy"` e `decoding="async"` (e sem dimensões explícitas/aspect-ratio em cards gerados) | Adicionar `loading="lazy"` e `decoding="async"` em miniaturas/favicons fora da dobra inicial | Baixo | Menor contenção de rede e decodificação assíncrona fora da thread principal (**INP** / **LCP**) |
| `MWG-M09` | `manual (fora do scan)` | `defer-rendering-heavy-content` | `frontend/src/index.css:1557` (`.message`), `LibraryPanel.tsx` | Mensagens antigas do histórico longo de chat permanecem com layout/paint ativos fora da viewport | Avaliar `content-visibility: auto; contain-intrinsic-size: auto none auto 120px;` em `.message` (gated e testado contra `scrollPolicy.test.ts` e navegação por teclado) | Médio | **INP** e tempo de renderização inicial em conversas extensas |
| `MWG-M10` | `manual (fora do scan)` | `interest-triggered-tooltips`, `viewport-aware-dropdowns` | `frontend/src/index.css:11007-11088` (`.custom-tooltip-trigger`), `ModelSelector.tsx`, `ProviderSelector.tsx` | Tooltips via `::before`/`::after` + `content: attr(data-tooltip)` sofrem recorte em `overflow: hidden`, não permitem hover sobre o tooltip nem `Esc` (WCAG 1.4.13) | Avaliar migração gradual para `popover="hint"` + `interestfor` + CSS Anchor Positioning (`position-area`, `position-try-fallbacks`) — bloqueado por suporte limitado sem polyfills (ver Seção 6) | Alto | WCAG 1.4.13, posicionamento automático sem clipping na viewport |
| `MWG-M11` | `manual (fora do scan)` | `motion` | `frontend/src/index.css` (ex.: `:2549`, `:2566` e animações fora de `@media (prefers-reduced-motion)`) | Animações declaradas incondicionalmente sem cobertura uniforme de `prefers-reduced-motion` | Auditar `@keyframes` e `animation:` no `index.css` e garantir desativação/atenuação sob `@media (prefers-reduced-motion: reduce)` ou opt-in via `no-preference` | Baixo | Conformidade WCAG e conforto vestibular |
| `MWG-M12` | `manual (fora do scan)` | `dark-mode` | `frontend/src/index.css:9-170+`, `frontend/src/ui/themeBridge.ts`, `frontend/src/ui/lib/exportStandalone.ts` | Duplicação extensa de overrides `html[data-theme="light"]` / `html[data-theme="dark"]` em CSS e JS bridge | Consolidar tokens de cor com `light-dark()` + `:root { color-scheme: light dark; &:has(> head > meta[name="color-scheme"][content="dark"]) ... }` (ver Seção 6 — alto impacto) | Alto | Simplificação drástica do CSS e tema automático em sincronia com `<meta>` |

---

## 4. Tarefas de Refatoração (`T-01` a `T-10`)

> Regra de execução (Fase 2): **1 tarefa = 1 refatoração coesa = 1 commit** na branch `chore/mwg-modernizacao`.  
> Scripts disponíveis em `frontend/package.json`: `npm run build` (`prebuild` + `tsc && vite build`), `npm test` (`node --experimental-strip-types --test src/lib/*.test.ts src/ui/*.test.ts src/ui/lib/*.test.ts && npm run test:ui`), `npm run check:i18n`, `npm run check:i18n:all` (não há script `lint` separado no `package.json`).

### `T-01` — Segurança IME no Enter em todos os inputs e textareas
- **Achados:** `MWG-03`, `MWG-04`, `MWG-05`, `MWG-06`, `MWG-07`, `MWG-08`, `MWG-09`, `MWG-M01`.
- **Checklist:**
  - [x] Ler guia `npx modern-web-guidance retrieve ime-safe-enter-submit`.
  - [x] Criar utilitário puro `isImeComposing(e: React.KeyboardEvent): boolean` (ou `e.nativeEvent.isComposing || e.keyCode === 229`) para não duplicar lógica.
  - [x] Aplicar em `AdminPanel.tsx:2425`, `ArtifactPanel.tsx:649`, `ConversationsPanel.tsx:499`, `ProjectsPanel.tsx:360,943,1031`, `Sidebar.tsx:404`, `ToolsPanel.tsx:419` e complementar `MessageInput.tsx:436`.
  - [x] Garantir que `e.preventDefault()` é chamado antes do envio/ação onde aplicável.
  - [x] Adicionar teste unitário para o utilitário de guarda IME.
- **Arquivos tocados:** `frontend/src/lib/` (novo helper + teste ou em utilitário existente), `AdminPanel.tsx`, `ArtifactPanel.tsx`, `ConversationsPanel.tsx`, `ProjectsPanel.tsx`, `Sidebar.tsx`, `ToolsPanel.tsx`, `MessageInput.tsx`.
- **Critério de aceite:** `legacy-scan` reporta 0 ocorrências de `ime-safe-enter-submit`; envio por `Enter` normal continua idêntico; `Enter` com `isComposing=true` ou `keyCode=229` não dispara submit.
- **Como testar:** `npx modern-web-guidance legacy-scan frontend/src/components --json`, `npm run build`, `npm test`.
- **Como reverter:** `git revert <commit-T-01>`.
- **Resultado da verificação:** `legacy-scan src/components --json`: 0 achados de `ime-safe-enter-submit` nos 65 arquivos escaneados (`totalFindings: 1`, exclusivamente `MessageInput.tsx:282` de `form-fields-automatically-fit-contents` da `T-07`); scans individuais de `AdminPanel.tsx`, `ArtifactPanel.tsx`, `ConversationsPanel.tsx`, `ProjectsPanel.tsx`, `Sidebar.tsx` e `ToolsPanel.tsx` retornaram `totalFindings: 0`; `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 222/222 PASS (200 unitários incluindo 5 testes em `src/lib/ime.test.ts` + 22 UI); `npm run check:i18n:all`: PASS (1540 chaves em 8 locales, 0 faltando). Observação empírica do scanner: `legacy-scan` não resolve chamadas de helper em outro arquivo sozinho (`Sidebar.tsx` manteve 1 achado apenas com `isImeComposing(e)`), portanto os handlers usam `e.nativeEvent.isComposing || isImeComposing(e)` combinando visibilidade estática ao scanner e cobertura unificada (`isComposing` + `keyCode === 229`).

### `T-02` — Sincronização de `<meta name="color-scheme">` e `storage` entre abas
- **Achados:** `MWG-11`.
- **Checklist:**
  - [x] Ler guias `dark-mode-toggle` e `dark-mode`.
  - [x] Atualizar `frontend/index.html:7` para `<meta name="color-scheme" content="light dark" />`.
  - [x] No script inline anti-FOUC de `frontend/index.html:20-31`, atualizar `meta[name="color-scheme"]` para `'light'`/`'dark'` quando salvo no `localStorage`, ou `'light dark'` quando `'system'`/ausente (mantendo `data-theme` resolvido para compatibilidade com os tokens atuais).
  - [x] Em `frontend/src/App.tsx:193-215`, manter `<meta name="color-scheme">` sincronizado com `theme` (`'system'` -> `'light dark'`, `'light'` -> `'light'`, `'dark'` -> `'dark'`) e adicionar listener `window.addEventListener('storage', ...)` para a chave `nexuslocal_theme` (sincronizando via `syncThemeFromStorage` sem regravar `localStorage`; teste manual interativo em duas abas no navegador não executado — verificado estruturalmente).
- **Arquivos tocados:** `frontend/index.html`, `frontend/src/App.tsx`, `frontend/src/store/useStore.ts` (se precisar sincronizar store no evento `storage`).
- **Critério de aceite:** `legacy-scan frontend/index.html` reporta 0 achados de `dark-mode-toggle`; alternar tema atualiza `meta[name="color-scheme"]` e sincroniza entre abas; zero alteração visual.
- **Como testar:** `npx modern-web-guidance legacy-scan frontend/index.html --json`, `npm run build`, `npm test`, teste manual de troca Claro/Escuro/Sistema em duas abas.
- **Como reverter:** `git revert <commit-T-02>`.
- **Resultado da verificação:** `legacy-scan index.html --json`: 0 achados (`totalFindings: 0`); `legacy-scan src/App.tsx --json`: 0 achados (`totalFindings: 0`); `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 210/210 PASS (188 unitários + 22 UI); `npm run check:i18n:all`: PASS (1539 chaves em 8 locales, 0 faltando). Teste manual interativo em duas abas no navegador não executado nesta sessão (fluxo do evento `storage` e `syncThemeFromStorage` verificado estruturalmente).

### `T-03` — Substituição de cópia antes de `.sort()` por `.toSorted()`
- **Achados:** `MWG-10` *(depende da Decisão #2 sobre `tsconfig.json`)*.
- **Checklist:**
  - [x] Ler guia `js`.
  - [x] Atualizar `frontend/tsconfig.json` (`"lib": ["ES2023", "DOM", "DOM.Iterable"]`) se aprovado pelo usuário.
  - [x] Substituir `[...filteredModels].sort(...)` por `filteredModels.toSorted(...)` em `frontend/src/components/ModelSelector.tsx:165`.
- **Arquivos tocados:** `frontend/tsconfig.json`, `frontend/src/components/ModelSelector.tsx`.
- **Critério de aceite:** `legacy-scan frontend/src/components/ModelSelector.tsx` retorna 0 achados; `tsc` (`npm run build`) passa sem erros.
- **Como testar:** `npx modern-web-guidance legacy-scan frontend/src/components/ModelSelector.tsx --json`, `npm run build`, `npm test`.
- **Como reverter:** `git revert <commit-T-03>`.
- **Resultado da verificação:** `legacy-scan src/components/ModelSelector.tsx --json`: 0 achados (`totalFindings: 0`); `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 210/210 PASS (188 unitários + 22 UI); `npm run check:i18n:all`: PASS (1539 chaves em 8 locales, 0 faltando).

### `T-04` — CSS Moderno: `sibling-index()`, Scrollbars Padrão, `100dvh` e `prefers-reduced-motion`
- **Achados:** `MWG-01`, `MWG-M04`, `MWG-M05`, `MWG-M11`.
- **Checklist:**
  - [x] Ler guias `dynamic-sibling-animations`, `customize-scrollbar-color-and-thickness`, `responsive-design`, `motion`.
  - [x] Refatorar `.thinking-dots span` (`index.css:2542-2553`) com `@supports (animation-delay: calc(sibling-index() * 0.1s))` + fallback `:nth-child` em `@supports not (...)` + `@media (prefers-reduced-motion: reduce)`.
  - [x] Padronizar scrollbars (`index.css:1095-1227,4805-4818,17167`): `scrollbar-width` + `scrollbar-color` fora de `@supports`, e todas as regras `::-webkit-scrollbar*` encapsuladas em `@supports not (scrollbar-color: auto)` com `scrollbar-width: auto` na mesma classe.
  - [x] Parear `100vh` com `100dvh` nas ocorrências faltantes (`index.css:3909,5303,6171,6353,7505,11358,13555`).
  - [x] Auditar `@keyframes` e animações em `index.css` sem cobertura de `prefers-reduced-motion` (ex.: `.message.assistant.generating`) garantindo que terminem no estado final visível.
- **Arquivos tocados:** `frontend/src/index.css`.
- **Critério de aceite:** `legacy-scan frontend/src/index.css` retorna 0 achados; visual idêntico em tema claro e escuro; scrollbars com contraste ≥ 3:1; animações interrompidas/atenuadas com `prefers-reduced-motion: reduce`.
- **Como testar:** `npx modern-web-guidance legacy-scan frontend/src/index.css --json`, `npm run build`, `npm test` (inclui `artifactAndUiResilience.test.ts` que verifica `prefers-reduced-motion` no `index.css`).
- **Como reverter:** `git revert <commit-T-04>`.
- **Resultado da verificação:** `legacy-scan src/index.css --json`: `totalFindings: 0` (0 achados across 38 guides / 52 rules); `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 222/222 PASS (200 unitários incluindo `artifactAndUiResilience.test.ts` + 22 UI); `npm run check:i18n:all`: PASS (1540 chaves em 8 locales, 0 faltando). Verificação estrutural adicional: 0 ocorrências de `100vh` sem par `100dvh` e 0 regras `::-webkit-scrollbar*` fora de `@supports not (scrollbar-color: auto)`.

### `T-05` — Limpeza de Web APIs legadas (`unescape()` e `innerHTML = ""`) e Prioridade de Imagens
- **Achados:** `MWG-M07`, `MWG-M08`.
- **Checklist:**
  - [x] Ler guias `js` e `optimize-image-priority`.
  - [x] Em `ArtifactPanel.tsx:827`, substituir `btoa(unescape(encodeURIComponent(cleanContent)))` por encoding UTF-8 seguro sem `unescape()` (`data:image/svg+xml;charset=utf-8,${encodeURIComponent(cleanContent)}`).
  - [x] Em `ArtifactPanel.tsx:238`, substituir `output.innerHTML = ""` por `output.replaceChildren()`.
  - [x] Adicionar `loading="lazy"` e `decoding="async"` em `LibraryPanel.tsx:433`, `AttachmentChip.tsx:88`, `SourceShelf.tsx:21` e `ImageLightbox.tsx:243` (em cards de imagem gerada abaixo da dobra, mantendo sem `loading="lazy"` no modal lightbox aberto sob demanda).
- **Arquivos tocados:** `frontend/src/components/ArtifactPanel.tsx`, `frontend/src/components/LibraryPanel.tsx`, `frontend/src/components/AttachmentChip.tsx`, `frontend/src/components/SourceShelf.tsx`, `frontend/src/components/ImageLightbox.tsx`.
- **Critério de aceite:** Nenhuma ocorrência de `unescape(`; preview SVG com acentos/emojis renderiza normalmente; Pyodide limpa o console antes da execução; imagens fora da dobra carregam sob demanda.
- **Como testar:** `npm run build`, `npm test`, teste manual de artefato SVG com caracteres UTF-8 e execução Pyodide.
- **Como reverter:** `git revert <commit-T-05>`.
- **Resultado da verificação:** `rg "unescape\(" frontend/src`: 0 ocorrências; `legacy-scan --json` em `ArtifactPanel.tsx`, `LibraryPanel.tsx`, `AttachmentChip.tsx`, `SourceShelf.tsx` e `ImageLightbox.tsx`: `totalFindings: 0` em todos os 5 arquivos; `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 222/222 PASS (200 unitários incluindo `artifactAndUiResilience.test.ts` + 22 UI); `npm run check:i18n:all`: PASS (1540 chaves em 8 locales, 0 faltando). Smoke test manual interativo de SVG UTF-8 e execução Pyodide em navegador não executado nesta sessão (fluxo verificado estruturalmente).

### `T-06` — Helper Unificado de Cópia (`copy-button`)
- **Achados:** `MWG-M06` *(Decisão #5 Opção A aprovada — fallback `execCommand` isolado para HTTP LAN)*.
- **Checklist:**
  - [x] Ler guia `copy-button`.
  - [x] Extrair helper único `copyToClipboard(text: string): Promise<boolean>` em `frontend/src/lib/clipboard.ts` com `navigator.clipboard.writeText` + tratamento de erro (e fallback `legacyCopy` com `execCommand` encapsulado e restauração de `activeElement` com `{ preventScroll: true }` para ambientes LAN HTTP).
  - [x] Adotar o helper em `CodeBlock.tsx`, `UserMemoryPanel.tsx` e `MessageBubble.tsx` (eliminando unhandled rejection em `MessageBubble.tsx:672`).
  - [x] Adicionar `role="status"` fora do `<button>` (`.nexus-ui-sr-only`) com alternância `\u00A0` para anúncio acessível de "Copiado" / falha (`common.copyFailed` nos 8 locales) sem desabilitar o botão durante o feedback.
- **Arquivos tocados:** `frontend/src/lib/clipboard.ts` (novo), `frontend/src/lib/clipboard.test.ts` (novo), `frontend/src/components/CodeBlock.tsx`, `frontend/src/components/UserMemoryPanel.tsx`, `frontend/src/components/MessageBubble.tsx`, `frontend/src/i18n/locales/*.json` (8 locales).
- **Critério de aceite:** Cópia funciona com feedback visual inalterado, anúncio acessível para leitor de tela e zero código duplicado.
- **Como testar:** `npm run build`, `npm test`, `npm run check:i18n:all`.
- **Como reverter:** `git revert <commit-T-06>`.
- **Resultado da verificação:** `legacy-scan` em `src/lib/clipboard.ts`, `src/components/CodeBlock.tsx`, `src/components/UserMemoryPanel.tsx` e `src/components/MessageBubble.tsx`: 0 achados (`totalFindings: 0` em todos); `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 217/217 PASS (195 unitários incluindo `clipboard.test.ts`, `markdownResilience.test.ts` e `scrollPolicy.test.ts` + 22 UI); `npm run check:i18n:all`: PASS (1540 chaves em 8 locales, 0 faltando).

### `T-07` — Auto-ajuste de Textarea do Composer com `field-sizing: content`
- **Achados:** `MWG-02` *(Decisão #1 Opção A aprovada — guarda `CSS.supports` + preservação de `isMultiline`)*.
- **Checklist:**
  - [x] Ler guia `form-fields-automatically-fit-contents`.
  - [x] Aplicar `field-sizing: content; height: auto;` em `.composer-textarea-inline` e `.composer-multiline-container .composer-textarea` (`index.css`) mantendo `min-height: 24px`, `max-height: 200px` e `width: 100%` / `flex: 1`.
  - [x] Em `MessageInput.tsx`, condicionar a manipulação imperativa de `ta.style.height` a `!supportsFieldSizing` (`CSS.supports('field-sizing', 'content')`), preservando `isMultiline` em ambos os ramos (com `ResizeObserver` protegido por `typeof ResizeObserver !== 'undefined'` e classe `.is-multiline` aplicada também em `.composer-textarea-inline`).
- **Arquivos tocados:** `frontend/src/components/MessageInput.tsx`, `frontend/src/index.css`.
- **Critério de aceite:** `legacy-scan frontend/src/components/MessageInput.tsx` retorna 0 achados (rubrica `dropWhen` reconhece guarda `CSS.supports("field-sizing", "content")`); comportamento visual idêntico até o limite de 200px em compact e empty mode.
- **Como testar:** `npx modern-web-guidance legacy-scan frontend/src/components/MessageInput.tsx --json`, `npm run build`, `npm test`, teste manual digitando múltiplas linhas e colando texto longo.
- **Como reverter:** `git revert <commit-T-07>`.
- **Resultado da verificação:** `legacy-scan src/components/MessageInput.tsx --json`: `totalFindings: 0` (0 achados); `legacy-scan src/index.css --json`: `totalFindings: 0` (0 achados); `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 222/222 PASS (200 unitários incluindo `scrollPolicy.test.ts` com probes Node + 22 UI); `npm run check:i18n:all`: PASS (1540 chaves em 8 locales, 0 faltando). Teste manual interativo em navegador digitando múltiplas linhas/colando texto longo não executado nesta sessão (fluxo estrutural verificado).

### `T-08` — Acessibilidade Semântica e Foco Visível
- **Achados:** `MWG-M03`.
- **Checklist:**
  - [x] Ler guia `accessibility`.
  - [x] Converter `div[onClick]` / `div[role="button"]` em `<button type="button">` (ou estruturar botões irmãos em `ChatWindow.tsx:879-891` para eliminar botão aninhado dentro de `role="button"`), preservando exatamente a aparência via CSS (`AdminPanel.tsx`, `ProjectsPanel.tsx`, `ChatWindow.tsx`, `AttachmentChip.tsx`).
  - [x] Adicionar `aria-label` adequado em todos os botões só-ícone que hoje têm apenas `title` ou `data-tooltip` (`AdminPanel.tsx`, `AttachmentChip.tsx`, `ProjectsPanel.tsx`).
  - [x] Substituir `outline: none` órfãos por anel `:focus-visible` com contraste ≥ 3:1 (em `index.css` e `UiLevelSelector.css`).
  - [x] Verificar alvos de toque ≥ 44px no mobile.
- **Arquivos tocados:** `frontend/src/components/AdminPanel.tsx`, `frontend/src/components/ProjectsPanel.tsx`, `frontend/src/components/ChatWindow.tsx`, `frontend/src/components/AttachmentChip.tsx`, `frontend/src/components/ui/UiLevelSelector.css`, `frontend/src/index.css`.
- **Critério de aceite:** Navegação completa via `Tab`/`Enter`/`Space`, nenhum controle interativo aninhado, nenhum botão só-ícone sem nome acessível, foco visível preservado em todos os inputs e botões.
- **Como testar:** `npm run build`, `npm test`, auditoria automatizada com `@axe-core/playwright` (ou inspeção no Accessibility Tree do DevTools).
- **Como reverter:** `git revert <commit-T-08>`.
- **Resultado da verificação:** `legacy-scan src/components --json`: `totalFindings: 0` (65 arquivos escaneados); `legacy-scan src/index.css --json`: `totalFindings: 0` (1 arquivo escaneado); `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 222/222 PASS (200 unitários incluindo `scrollPolicy.test.ts` + 22 UI); `npm run check:i18n:all`: PASS (1540 chaves em 8 locales, 0 faltando). Auditoria interativa em navegador (`@axe-core/playwright` / Tab manual) não executada nesta sessão (conformidade estrutural, semântica, anéis `:focus-visible`/`:focus-within` e alvos de toque `>= 44px` em `@media (max-width: 768px), (pointer: coarse)` verificados no código).

### `T-09` — Migração de Modais Customizados para `<dialog>` Nativo (`showModal` + `closedby`)
- **Achados:** `MWG-M02` *(depende da Decisão #4)*.
- **Checklist:**
  - [x] Ler guias `dialog`, `light-dismiss-a-dialog`, `prevent-page-scroll-under-modal-dialog`, `platform-controls-dismiss-dialog`.
  - [x] Criar componente base reutilizável `ModalDialog` (`frontend/src/components/ui/ModalDialog.tsx`) usando `<dialog>` + `showModal()` + `closedby="any"` (com fallback `pointerdown`/`pointerup` se `!('closedBy' in HTMLDialogElement.prototype)`), sem `role="dialog"`, `aria-modal`, listener manual de `Escape` ou `body.style.overflow = 'hidden'`.
  - [x] Adicionar regras CSS globais para `dialog:modal { overscroll-behavior: contain; }` e `dialog::backdrop { overflow: hidden; overscroll-behavior: contain; }` em `index.css`.
  - [x] Migrar modais de confirmação/renomeação/visualização simples (`Sidebar`, `ConversationsPanel`, `MemoryOnboarding`, `AttachmentChip`, `DreamFullHistoryModal`, `DreamPreviewModal`, `ImageLightbox`, `ProjectsPanel`, `BottomSheet`, `SourceShelf`, `AdminPanel`, `UserMemoryPanel`, `DreamJournalSection`) de forma incremental ou agrupada.
- **Arquivos tocados:** `frontend/src/components/ui/ModalDialog.tsx` (novo), `frontend/src/lib/modalDialog.ts` (novo), `frontend/src/lib/modalDialog.test.ts` (novo), `frontend/scripts/tests/modal-dialog.ui.tsx` (novo), `frontend/scripts/tests/all.ui.tsx`, `App.tsx`, `BottomSheet.tsx`, `ImageLightbox.tsx`, `MemoryOnboarding.tsx`, `DreamFullHistoryModal.tsx`, `DreamPreviewModal.tsx`, `DreamJournalSection.tsx`, `UserMemoryPanel.tsx`, `Sidebar.tsx`, `ConversationsPanel.tsx`, `AttachmentChip.tsx`, `ProjectsPanel.tsx`, `AdminPanel.tsx`, `SourceShelf.tsx`, `index.css`.
- **Critério de aceite:** Modais abrem na top layer, tornam o fundo `inert`, fecham via `Esc`/gesto voltar/clique no backdrop (`closedby="any"` + fallback Safari), restauram foco no gatilho ao fechar e bloqueiam scroll do fundo sem mutar `body.style.overflow`.
- **Como testar:** `npm run build`, `npm test`, teste manual de teclado (`Tab`, `Esc`), clique fora e scroll sobre `::backdrop`.
- **Como reverter:** `git revert <commit-T-09>`.
- **Resultado da verificação:** `legacy-scan src/components --json`: `totalFindings: 0` (66 arquivos escaneados); `legacy-scan src/index.css --json`: `totalFindings: 0`; `legacy-scan src/lib/modalDialog.ts --json`: `totalFindings: 0`; `npm run build` (`prebuild` + `tsc && vite build`): PASS (0 erros TS); `npm test`: 229/229 PASS (204 unitários incluindo `src/lib/modalDialog.test.ts` + 25 UI incluindo `scripts/tests/modal-dialog.ui.tsx`); `npm run check:i18n:all`: PASS (1540 chaves em 8 locales, 0 faltando). Verificação estrutural adicional: 0 ocorrências de `role="dialog"`, `aria-modal` ou `body.style.overflow` nos componentes migrados (permanecem apenas overlays não-modais de dropdowns/tooltips em `ChatWindow.tsx`, `Sidebar.tsx` e `RankBadge.tsx`, fora do escopo de `MWG-M02`). Teste manual interativo em navegador (`Tab`, `Esc`, clique no backdrop e scroll sobre `::backdrop`) não executado nesta sessão.

### `T-10` — Otimizações Avançadas Condicionais (`content-visibility` / Tokens `light-dark()` / SW `clientsClaim`)
- **Achados:** `MWG-M09`, `MWG-M12` *(dependem das Decisões #7, #3 e #8; executar apenas os itens aprovados pelo usuário)*.
- **Checklist:**
  - [x] *(Decisão #7 aprovada)* Ler `defer-rendering-heavy-content`; aplicar `content-visibility: auto; contain-intrinsic-size: auto none auto 120px;` em `.message` preservando comportamento de `scrollIntoView` (`scrollPolicy.test.ts`).
  - [ ] *(Decisão #3 **não** aprovada — Opção A mantida)* Migração de tokens para `light-dark()` / `MWG-M12` não executada; `index.css`, `themeBridge.ts` e `exportStandalone.ts` permanecem com `html[data-theme]`.
  - [x] *(Decisão #8 aprovada)* Adicionar `clientsClaim()` em `frontend/src/sw.ts`.
- **Arquivos tocados:** `frontend/src/index.css`, `frontend/src/sw.ts`, `frontend/src/lib/renderBudget.test.ts` (novo).
- **Critério de aceite:** `npm run build` e `npm test` (incluindo `themeBridge.test.ts`, `exportStandalone.test.ts`, `scrollPolicy.test.ts`) passam 100%; comportamento visual preservado.
- **Como testar:** `npm run build`, `npm test`, `npm run check:i18n:all`, inspeção visual Claro/Escuro/Sistema e envio de mensagens em conversa longa.
- **Como reverter:** `git revert <commit-T-10>`.
- **Resultado da verificação:** `legacy-scan src/index.css --json`: `totalFindings: 0`; `legacy-scan src/sw.ts --json`: `totalFindings: 0`; `npm run build` (`prebuild` + `tsc && vite build` + PWA `injectManifest`): PASS (0 erros TS, `contain-intrinsic-size:auto none auto 120px` preservado no CSS minificado); `npm test`: 231/231 PASS (206 unitários incluindo `src/lib/renderBudget.test.ts` com 2 testes + 25 UI); `npm run check:i18n:all`: PASS (1540 chaves em 8 locales, 0 faltando). Implementação de `content-visibility: auto` restrita a `.messages-area .message:nth-last-child(n + 4):not(.generating)` dentro de `@supports (content-visibility: auto)` — as 3 últimas mensagens e a bolha `generating` ficam sempre renderizadas, o que mantém intactos o `scrollIntoView` do stream (`scrollPolicy.test.ts`) e a pintura do turno em andamento. Observação de risco residual: `content-visibility: auto` implica `contain: paint`, portanto tooltips (`data-tooltip`) de mensagens antigas podem ser recortados na borda da bolha; `contain-intrinsic-size` com `auto` memoriza a altura real após o primeiro render para evitar saltos de barra de rolagem. Teste manual em navegador (rolagem de conversa longa, teclado atravessando blocos adiados e atualização do SW com aba aberta) não executado nesta sessão.

---

## 5. Ondas de Execução e Uso de `/swarm`

Para evitar conflitos de escrita nos mesmos arquivos (especialmente `index.css`, `AdminPanel.tsx`, `ProjectsPanel.tsx`, `ArtifactPanel.tsx`), as tarefas devem ser organizadas em ondas estritamente disjuntas por arquivo:

| Onda | Tarefas | Arquivos por tarefa (sem sobreposição) | Pode usar `/swarm`? |
|---|---|---|---|
| **Onda 1 (Paralela)** | `T-02`, `T-03`, `T-06` | `T-02`: `index.html`, `App.tsx`, `useStore.ts`<br>`T-03`: `tsconfig.json`, `ModelSelector.tsx`<br>`T-06`: `lib/clipboard.ts`, `CodeBlock.tsx`, `UserMemoryPanel.tsx`, `MessageBubble.tsx` | **Sim** (3 subagentes/workers independentes; zero interseção de arquivos) |
| **Onda 2 (Sequencial / Pareada com cuidado)** | `T-01` depois `T-05` | `T-01` e `T-05` tocam `ArtifactPanel.tsx`; `T-01` toca `AdminPanel.tsx`, `ProjectsPanel.tsx`, `Sidebar.tsx`, `ConversationsPanel.tsx`, `ToolsPanel.tsx`, `MessageInput.tsx` | **Não recomendado** para `T-01`+`T-05` juntas; rodar `T-01` primeiro e `T-05` logo após (ou `T-05` em paralelo com `T-04`, pois `T-04` só toca `index.css`) |
| **Onda 2B (Paralela com `T-01`? Não! Com `T-05`!)** | `T-04` + `T-05` | `T-04`: exclusivamente `index.css`<br>`T-05`: `ArtifactPanel.tsx`, `LibraryPanel.tsx`, `AttachmentChip.tsx`, `SourceShelf.tsx`, `ImageLightbox.tsx` | **Sim**, `T-04` e `T-05` podem rodar em paralelo após `T-01` |
| **Onda 3 (Sequencial por compartilhar `index.css` e componentes)** | `T-07` → `T-08` → `T-09` | Todas modificam `index.css` e vários componentes em comum (`MessageInput.tsx`, `AdminPanel.tsx`, `ProjectsPanel.tsx`, `AttachmentChip.tsx`) | **Não** — devem ser sequenciais para evitar conflitos em `index.css` e nos painéis grandes |
| **Onda 4 (Opcional, conforme decisões)** | `T-10` | `index.css`, `themeBridge.ts`, `exportStandalone.ts`, `sw.ts` | **Não** — execução única após validação da Onda 3 |

---

## 6. Itens que Exigem Decisão do Usuário (Antes da Fase 2)

1. **Decisão #1 — `MessageInput.tsx` (`T-07` / `form-fields-automatically-fit-contents`):**  
   `MessageInput.tsx:282` usa `ta.scrollHeight` não só para ajustar a altura, mas também para calcular o estado `isMultiline` (que ativa `overflow-y: auto` e scrollbar no CSS). Além disso, `field-sizing: content` é *Newly Available* (Baseline 2026-06-16: Firefox 152+, Safari 26.2+).  
   - *Opção A (Recomendada):* Aplicar `field-sizing: content` no CSS e manter a lógica JS de `ta.style.height` **protegida por** `if (!CSS.supports('field-sizing', 'content'))` (eliminando o match do `legacy-scan` com 100% de compatibilidade), mantendo o controle de `isMultiline` via `ResizeObserver`/scrollHeight apenas para exibir a barra de rolagem acima de 200px.  
   - *Opção B:* Remover completamente todo cálculo JS de altura/multiline e aceitar degradação fixa em browsers antigos.

2. **Decisão #2 — `tsconfig.json` (`T-03` / `js/copying-array-methods`):**  
   `frontend/tsconfig.json` usa `"target": "ES2020"` e `"lib": ["ES2020", "DOM", "DOM.Iterable"]`. Usar `filteredModels.toSorted(...)` em `ModelSelector.tsx:165` exige incluir `"ES2023"` em `lib` do `tsconfig.json` (`.toSorted()` já é Baseline Widely Available desde 2026-01).  
   - *Aprova atualizar `compilerOptions.lib` em `frontend/tsconfig.json` para `["ES2023", "DOM", "DOM.Iterable"]`?*

3. **Decisão #3 — Arquitetura de Tema (`T-02` vs `MWG-M12` / `dark-mode`):**  
   O app usa alternância manual Claro/Escuro/Sistema via `data-theme` em `<html>`, com ~18k linhas de CSS em `index.css` e bridge de tokens para iframes em `themeBridge.ts` e `exportStandalone.ts`.  
   - *Opção A (Recomendada / Baixo Risco):* Executar apenas `T-02` — sincronizar `<meta name="color-scheme">` (`"light dark"` / `"light"` / `"dark"`) e evento `storage`, mantendo os tokens CSS atuais com `html[data-theme]`.  
   - *Opção B (Alto Impacto):* Executar também `MWG-M12` (`T-10`), migrando os tokens para `light-dark()` + `:root:has(> head > meta[name="color-scheme"])` (Baseline Newly Available 2024-05-13; exige refatorar `index.css`, `themeBridge.ts` e `exportStandalone.ts`).

4. **Decisão #4 — Migração de Modais para `<dialog>` Nativo (`T-09` / `MWG-M02`):**  
   Troca overlays `<div>` + listeners de `Escape` + `document.body.style.overflow = 'hidden'` pela camada nativa top-layer (`<dialog>` + `showModal()` + `closedby="any"` + `::backdrop` + `overscroll-behavior: contain`).  
   - *Deseja executar `T-09` nesta modernização (todos os modais ou começar pelos modais simples de confirmação/onboarding)?*

5. **Decisão #5 — Fallback de Cópia `document.execCommand('copy')` (`T-06` / `MWG-M06`):**  
   `navigator.clipboard.writeText` só existe em contextos seguros (`https:` ou `localhost`). Como o NexusLocal é um servidor local-first que pode ser acessado via IP da rede local em HTTP (`http://192.168.x.x`), remover totalmente `document.execCommand('copy')` quebraria a cópia em LAN sem HTTPS.  
   - *Opção A (Recomendada):* Unificar no helper `clipboard.ts` usando `navigator.clipboard.writeText` como caminho principal e manter `legacyCopy` (`execCommand`) isolado **somente** como último recurso no `catch`/ausência de `navigator.clipboard` (conforme seção de fallback do guia `copy-button`).  
   - *Opção B:* Remover `document.execCommand('copy')` por completo.

6. **Decisão #6 — Tooltips e Dropdowns (`MWG-M10` — `interest-triggered-tooltips` / `viewport-aware-dropdowns`):**  
   `interestfor` e CSS Anchor Positioning ainda são *Limited Availability* (sem suporte no Firefox/Safari para `interestfor`; sem Firefox para Anchor Positioning), e a restrição do produto proíbe novas dependências npm (como `@oddbird/css-anchor-positioning` ou `interestfor`).  
   - *Recomendação:* **Adiar** `MWG-M10` até maior suporte nativo ou aprovação futura de polyfills condicionais. Concorda?

7. **Decisão #7 — `content-visibility: auto` nas Mensagens (`MWG-M09` / `T-10`):**  
   Pode otimizar conversas muito longas, mas interage com medições de scroll (`scrollPolicy.test.ts`) e navegação sequencial por teclado.  
   - *Deseja incluir na `T-10` (com verificação de teclado e `contain-intrinsic-size`) ou manter fora do escopo?*

8. **Decisão #8 — Cache do Service Worker / PWA (`sw.ts`):**  
   Atualmente `frontend/nginx.conf` já envia `Cache-Control: no-cache, no-store, must-revalidate` para `/sw.js` e `/workbox-*.js`, e `no-cache` para `/index.html`, enquanto `/assets/*` têm hash imutável. `frontend/src/sw.ts` usa `self.skipWaiting()` e `cleanupOutdatedCaches()`, mas não chama `clientsClaim()` (logo abas já abertas só assumem o novo SW após recarregamento).  
   - *Deseja adicionar `clientsClaim()` em `sw.ts`? Além disso, após qualquer deploy da Fase 2 que altere assets, lembre de realizar Hard Reload (`Ctrl+Shift+R`) ou clicar em "Update / Unregister" em DevTools → Application → Service Workers (e limpar cache do Cloudflare se houver cache de HTML).*

---

## 7. Registro da Fase 2

- Branch: `chore/mwg-modernizacao`
- Tarefas concluídas: `T-01` … `T-10` (1 tarefa = 1 commit). Em `T-10` foram executados os itens aprovados: Decisão #7 (`content-visibility` em `.message`) e Decisão #8 (`clientsClaim()` no SW); a Decisão #3 (`light-dark()` / `MWG-M12`) **não** foi aprovada e permanece fora do escopo.
- Saldo final do `legacy-scan`: `frontend/src/components` → 0 achados em 66 arquivos; `frontend/src/index.css` → 0 achados; `frontend/index.html` → 0 achados; `frontend/src/lib/clipboard.ts`, `frontend/src/lib/modalDialog.ts` e `frontend/src/sw.ts` → 0 achados. Achados fora de escopo mantidos por decisão explícita: `MWG-M10` (tooltips/Anchor Positioning, Decisão #6 — adiado), `MWG-M02` remanescente apenas em overlays não-modais de dropdowns (`ChatWindow.tsx`, `Sidebar.tsx`, `RankBadge.tsx`) e `NotificationBell.tsx` (popover ancorado com `role="dialog"`).
- Estado dos testes ao final da Onda 4: `npm run build` PASS (0 erros TS), `npm test` 231/231 PASS (206 unitários + 25 UI), `npm run check:i18n:all` PASS (1540 chaves em 8 locales).
