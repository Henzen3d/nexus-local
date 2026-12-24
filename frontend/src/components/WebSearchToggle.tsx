import { Globe } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { useStore } from '../store/useStore'
import { nextWebSearchMode } from '../lib/webSearchMode'
import type { WebSearchMode } from '../types'

const MODE_LABEL_KEYS: Record<WebSearchMode, { key: string; defaultValue: string }> = {
  auto: { key: 'chat.webSearchModeAuto', defaultValue: 'Automática' },
  on: { key: 'chat.webSearchModeOn', defaultValue: 'Buscar neste turno' },
  off: { key: 'chat.webSearchModeOff', defaultValue: 'Desligada' },
}

export function WebSearchToggle() {
  const { t } = useTranslation()
  const { webSearchMode, setWebSearchMode } = useStore()
  const labelInfo = MODE_LABEL_KEYS[webSearchMode]
  const label = t(labelInfo.key, { defaultValue: labelInfo.defaultValue })

  return (
    <button
      type="button"
      className={`composer-tool-btn web-search-toggle custom-tooltip-trigger tooltip-up ${webSearchMode !== 'auto' ? 'active' : ''}`}
      onClick={() => setWebSearchMode(nextWebSearchMode(webSearchMode))}
      data-tooltip={label}
      aria-pressed={webSearchMode === 'on'}
      aria-label={label}
    >
      <Globe size={15} strokeWidth={1.75} />
    </button>
  )
}
