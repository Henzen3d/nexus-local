# `_unused/` — fontes de design e sobras de gerador de favicon

Nada aqui é servido pelo app nem copiado para `dist/` (só o conteúdo de
`frontend/public/` é). Ficam versionados apenas como registro histórico.

- `Gemini_Generated_Image_*.png`, `ChatGPT Image *.png`, `krea-*.png`,
  `grok-*.jpg/jpeg`, `favorito.png`, `favicontransparente.png`: imagens usadas
  como referência para criar a logo do NexusLocal (~20 MB no total).
- `favicon_io.zip`, `android-chrome-*.png`, `favicon-16x16.png`,
  `favicon-32x32.png`, `site.webmanifest`: sobras do gerador de favicon/PWA.
  O manifest real é gerado pelo `vite-plugin-pwa` (`/manifest.webmanifest`) e os
  ícones usados são `favicon.ico`, `apple-touch-icon.png`, `pwa-192x192.png` e
  `pwa-512x512.png`.
- `project-knowledge-*-mode.svg`: variantes não referenciadas (o app usa
  `project-knowledge-dark.svg` / `project-knowledge-light.svg`).
- `NexusLogo.svg`: export antigo da logo (o app usa `NexusLogoIcon`, SVG inline).
