import { useEffect, useRef } from 'react'
import { useStore } from '../store/useStore'

/**
 * Aplica o tema no `<html>` sem repintar a árvore do app.
 *
 * Antes, a leitura de `theme` acontecia em `App.tsx`, então cada toggle
 * re-renderizava o app inteiro (sidebar + lista de conversas + chat) enquanto
 * as transições CSS de cor/fundo interpolavam — dando a impressão de ~1 s em
 * estado quebrado (cartões cinza com texto escuro, badges vazios).
 *
 * Aqui o tema é lido num componente folha que não renderiza nada, e a troca é
 * atômica: as transições são desligadas durante o swap (`html.theme-switching`,
 * ver `index.css`) e religadas depois de um frame já pintado.
 */
export function ThemeSync() {
  const theme = useStore((s) => s.theme)
  const swapFramesRef = useRef<number | null>(null)

  useEffect(() => {
    const root = document.documentElement

    const applyTheme = () => {
      const resolvedTheme: 'light' | 'dark' =
        theme === 'system'
          ? window.matchMedia('(prefers-color-scheme: dark)').matches
            ? 'dark'
            : 'light'
          : theme

      // Cancela o desligamento pendente de uma troca anterior (cliques rápidos).
      if (swapFramesRef.current !== null) {
        cancelAnimationFrame(swapFramesRef.current)
        swapFramesRef.current = null
      }

      // Swap atômico: nenhuma transição roda enquanto o tema muda.
      root.classList.add('theme-switching')
      root.setAttribute('data-theme', resolvedTheme)

      const metaColorScheme = document.querySelector('meta[name="color-scheme"]')
      if (metaColorScheme) {
        metaColorScheme.setAttribute('content', theme === 'system' ? 'light dark' : theme)
      }
      const meta = document.querySelector('meta[name="theme-color"]')
      if (meta) {
        meta.setAttribute('content', resolvedTheme === 'light' ? '#ffffff' : '#1f1f1e')
      }

      // Duplo rAF: garante um frame pintado com o atributo novo antes de
      // religar as transições (setTimeout(0) não substitui).
      swapFramesRef.current = requestAnimationFrame(() => {
        swapFramesRef.current = requestAnimationFrame(() => {
          swapFramesRef.current = null
          root.classList.remove('theme-switching')
        })
      })
    }

    applyTheme()

    if (theme === 'system') {
      const media = window.matchMedia('(prefers-color-scheme: dark)')
      media.addEventListener('change', applyTheme)
      return () => {
        media.removeEventListener('change', applyTheme)
      }
    }
  }, [theme])

  // Sincroniza o tema entre abas (ex.: outra aba trocou claro/escuro).
  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.storageArea && e.storageArea !== window.localStorage) return
      if (e.key !== 'nexuslocal_theme' && e.key !== null) return
      const raw = e.key === null ? null : e.newValue
      const next: 'light' | 'dark' | 'system' =
        raw === 'light' || raw === 'dark' || raw === 'system' ? raw : 'system'
      if (useStore.getState().theme !== next) {
        useStore.getState().syncThemeFromStorage(next)
      }
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [])

  useEffect(() => {
    return () => {
      if (swapFramesRef.current !== null) {
        cancelAnimationFrame(swapFramesRef.current)
        swapFramesRef.current = null
      }
      document.documentElement.classList.remove('theme-switching')
    }
  }, [])

  return null
}
