import { type CSSProperties, type ReactNode } from 'react'
import { X } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { ModalDialog } from './ModalDialog'

export interface BottomSheetProps {
  open: boolean
  onClose: () => void
  title?: string
  children: ReactNode
  /** Extra class on the sheet panel */
  className?: string
  /** Accessible name when title is omitted */
  ariaLabel?: string
  showHandle?: boolean
  /** Max height of the sheet (CSS value) */
  maxHeight?: string
}

/**
 * Shared mobile bottom sheet: native <dialog> top-layer, backdrop dismiss,
 * Escape/back-gesture close, handle + close + title. Works in light and dark via design tokens.
 */
export function BottomSheet({
  open,
  onClose,
  title,
  children,
  className = '',
  ariaLabel,
  showHandle = true,
  maxHeight,
}: BottomSheetProps) {
  const { t } = useTranslation()
  const dialogStyle = maxHeight
    ? ({ '--nl-sheet-max-h': maxHeight } as CSSProperties)
    : undefined

  return (
    <ModalDialog
      open={open}
      onClose={onClose}
      closedBy="any"
      className="nl-dialog-sheet"
      style={dialogStyle}
      ariaLabel={ariaLabel || title}
    >
      <div
        className={`nl-sheet ${className}`.trim()}
        style={maxHeight ? { maxHeight } : undefined}
      >
        {showHandle && <div className="nl-sheet-handle" aria-hidden="true" />}
        <div className="nl-sheet-header">
          <button
            type="button"
            className="nl-sheet-close"
            onClick={onClose}
            aria-label={t('common.close')}
          >
            <X size={18} />
          </button>
          <span className="nl-sheet-title">{title || ''}</span>
          <span className="nl-sheet-header-spacer" aria-hidden="true" />
        </div>
        <div className="nl-sheet-body">{children}</div>
      </div>
    </ModalDialog>
  )
}
