/**
 * Destino do botão "Apoiar o NexusLocal".
 *
 * Regra: **nunca** deixar um link genérico/morto na UI. Se `SUPPORT_URL` ficar
 * vazio, os botões não são renderizados (ver `ChatWindow.tsx`). Para trocar o
 * destino sem mexer no código, defina `VITE_SUPPORT_URL` no build.
 */
const FALLBACK_SUPPORT_URL = 'https://github.com/Henzen3d/nexus-local'

const configured = (import.meta.env?.VITE_SUPPORT_URL ?? FALLBACK_SUPPORT_URL).trim()

export const SUPPORT_URL: string | null = configured.length > 0 ? configured : null
