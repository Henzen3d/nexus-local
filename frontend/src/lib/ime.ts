export interface KeyboardLikeEvent {
  key?: string
  keyCode?: number
  nativeEvent?: { isComposing?: boolean; keyCode?: number }
  isComposing?: boolean
}

/**
 * Detecta composição IME em andamento (Chrome/Edge/Firefox via `isComposing`
 * e fallback Safari WebKit bug 165004 via `keyCode === 229` / `VK_PROCESSKEY`).
 */
export function isImeComposing(e: KeyboardLikeEvent): boolean {
  return Boolean(
    e.nativeEvent?.isComposing ||
      e.isComposing ||
      e.keyCode === 229 ||
      e.nativeEvent?.keyCode === 229,
  )
}
