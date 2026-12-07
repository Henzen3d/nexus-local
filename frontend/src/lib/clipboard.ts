/**
 * Utilitário unificado de cópia para a área de transferência.
 *
 * Caminho primário: Async Clipboard API (`navigator.clipboard.writeText`).
 * Fallback HTTP LAN (`http://192.168.x.x` sem contexto seguro ou permissão negada):
 * `document.execCommand('copy')` isolado com `<textarea readonly>` fora da tela
 * e restauração de foco (`preventScroll: true`).
 */

export function legacyCopy(text: string): boolean {
  if (!text || typeof document === 'undefined' || !document.body) {
    return false
  }

  const previousFocus = document.activeElement as HTMLElement | null
  const field = document.createElement('textarea')
  field.value = text
  field.readOnly = true
  field.setAttribute('readonly', '')
  field.style.cssText = 'position:fixed;inset-block-start:0;opacity:0'

  if (typeof document.body.append === 'function') {
    document.body.append(field)
  } else {
    document.body.appendChild(field)
  }

  try {
    if (typeof field.select === 'function') {
      field.select()
    }
    return typeof document.execCommand === 'function' ? Boolean(document.execCommand('copy')) : false
  } catch {
    return false
  } finally {
    if (typeof field.remove === 'function') {
      field.remove()
    } else {
      document.body.removeChild(field)
    }
    if (previousFocus && typeof previousFocus.focus === 'function') {
      previousFocus.focus({ preventScroll: true })
    }
  }
}

export async function copyToClipboard(text: string): Promise<boolean> {
  if (!text) return false

  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // Fallback para contextos HTTP LAN sem suporte ou quando writeText rejeita
    }
  }

  return legacyCopy(text)
}

/**
 * Alterna sufixo `\u00A0` quando o texto do anúncio `role="status"` repete
 * o valor anterior, garantindo que o VoiceOver anuncie cliques repetidos.
 */
export function nextStatusAnnouncement(prev: string, next: string): string {
  if (!next) return ''
  return next === prev ? `${next}\u00A0` : next
}
