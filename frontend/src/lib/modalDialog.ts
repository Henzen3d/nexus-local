export type ModalClosedBy = 'any' | 'closerequest' | 'none'

export interface Point2D {
  clientX: number
  clientY: number
}

export interface RectLike {
  left: number
  right: number
  top: number
  bottom: number
}

/**
 * Hit-test pointer coordinates against a dialog's bounding box.
 * Used as Safari fallback when `<dialog closedby="any">` is unsupported,
 * because `event.target === dialog` also matches dialog padding and gaps.
 */
export function isPointOutsideRect(point: Point2D, rect: RectLike): boolean {
  return (
    point.clientX < rect.left ||
    point.clientX > rect.right ||
    point.clientY < rect.top ||
    point.clientY > rect.bottom
  )
}

/**
 * Feature-detect native `<dialog closedby>` support safely in SSR/Node probes.
 */
export function supportsDialogClosedBy(): boolean {
  return typeof HTMLDialogElement !== 'undefined' && 'closedBy' in HTMLDialogElement.prototype
}

/**
 * Dismiss on backdrop click only when both pointerdown and pointerup
 * happened outside the dialog box (prevents closing on text-selection drags),
 * `closedBy === 'any'`, and optional `canClose` guard permits it.
 */
export function shouldDismissOnBackdropClick(
  pressedOutside: boolean,
  releasedOutside: boolean,
  closedBy: ModalClosedBy,
  canClose?: () => boolean,
): boolean {
  if (closedBy !== 'any') return false
  if (!pressedOutside || !releasedOutside) return false
  if (canClose && !canClose()) return false
  return true
}

const dialogOpenListeners = new Set<() => void>()

/**
 * Subscribe to `showModal()` openings so top-layer `popover="manual"` toasts
 * can re-promote themselves above newly opened dialogs.
 */
export function onDialogOpened(listener: () => void): () => void {
  dialogOpenListeners.add(listener)
  return () => {
    dialogOpenListeners.delete(listener)
  }
}

export function notifyDialogOpened(): void {
  for (const listener of dialogOpenListeners) {
    try {
      listener()
    } catch {
      /* ignore listener errors */
    }
  }
}
