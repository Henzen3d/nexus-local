import {
  useEffect,
  useLayoutEffect,
  useRef,
  type CSSProperties,
  type ReactNode,
} from 'react'
import {
  isPointOutsideRect,
  notifyDialogOpened,
  shouldDismissOnBackdropClick,
  supportsDialogClosedBy,
  type ModalClosedBy,
} from '../../lib/modalDialog'

export interface ModalDialogProps {
  open: boolean
  onClose: () => void
  closedBy?: ModalClosedBy
  canClose?: () => boolean
  className?: string
  style?: CSSProperties
  ariaLabelledBy?: string
  ariaLabel?: string
  children: ReactNode
}

const useIsomorphicLayoutEffect =
  typeof window !== 'undefined' ? useLayoutEffect : useEffect

export function ModalDialog({
  open,
  onClose,
  closedBy = 'any',
  canClose,
  className,
  style,
  ariaLabelledBy,
  ariaLabel,
  children,
}: ModalDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null)
  const openRef = useRef(open)
  const onCloseRef = useRef(onClose)
  const canCloseRef = useRef(canClose)
  const closedByRef = useRef(closedBy)
  const suppressCloseRef = useRef(false)

  openRef.current = open
  onCloseRef.current = onClose
  canCloseRef.current = canClose
  closedByRef.current = closedBy

  useEffect(() => {
    const el = dialogRef.current
    if (!el || typeof el.addEventListener !== 'function') return

    const onCancel = (e: Event) => {
      if (
        closedByRef.current === 'none' ||
        (canCloseRef.current && !canCloseRef.current())
      ) {
        e.preventDefault()
      }
    }

    const onNativeClose = () => {
      if ('returnValue' in el) {
        el.returnValue = ''
      }
      if (!suppressCloseRef.current && openRef.current) {
        onCloseRef.current()
      }
    }

    el.addEventListener('cancel', onCancel)
    el.addEventListener('close', onNativeClose)

    let cleanupPointerFallback: (() => void) | undefined
    if (!supportsDialogClosedBy()) {
      let pressedOutside = false
      const onPointerDown = (e: PointerEvent) => {
        if (
          closedByRef.current !== 'any' ||
          !el.open ||
          typeof el.getBoundingClientRect !== 'function'
        ) {
          pressedOutside = false
          return
        }
        pressedOutside = isPointOutsideRect(e, el.getBoundingClientRect())
      }
      const onPointerUp = (e: PointerEvent) => {
        const wasPressedOutside = pressedOutside
        pressedOutside = false
        if (!el.open || typeof el.getBoundingClientRect !== 'function') return
        const releasedOutside = isPointOutsideRect(e, el.getBoundingClientRect())
        if (
          shouldDismissOnBackdropClick(
            wasPressedOutside,
            releasedOutside,
            closedByRef.current,
            canCloseRef.current,
          ) &&
          typeof el.close === 'function'
        ) {
          el.close()
        }
      }
      el.addEventListener('pointerdown', onPointerDown)
      el.addEventListener('pointerup', onPointerUp)
      cleanupPointerFallback = () => {
        el.removeEventListener('pointerdown', onPointerDown)
        el.removeEventListener('pointerup', onPointerUp)
      }
    }

    return () => {
      el.removeEventListener('cancel', onCancel)
      el.removeEventListener('close', onNativeClose)
      cleanupPointerFallback?.()
    }
  }, [])

  useIsomorphicLayoutEffect(() => {
    const el = dialogRef.current
    if (!el) return

    if (open) {
      suppressCloseRef.current = false
      if (typeof el.showModal === 'function' && !el.open) {
        el.showModal()
        notifyDialogOpened()
      }
      return () => {
        suppressCloseRef.current = true
        if (typeof el.close === 'function' && el.open) {
          el.close()
        }
      }
    }

    if (typeof el.close === 'function' && el.open) {
      suppressCloseRef.current = true
      el.close()
    }
  }, [open])

  const classes = className ? `nl-dialog ${className}` : 'nl-dialog'

  return (
    <dialog
      ref={dialogRef}
      className={classes}
      style={style}
      aria-labelledby={ariaLabelledBy}
      aria-label={ariaLabel}
      {...({ closedby: closedBy } as Record<string, unknown>)}
    >
      {open ? children : null}
    </dialog>
  )
}
