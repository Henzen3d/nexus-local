import { useState, useRef, useEffect, useLayoutEffect } from 'react'
import {
  Plus,
  ChevronLeft,
  ChevronRight,
  Paperclip,
  Sparkles,
  Loader2,
  Globe,
  Search,
  CircleOff,
  Dna,
  Check,
  Camera,
  Image as ImageIcon,
  FolderOpen,
  FolderPlus,
  Brain,
  Telescope,
} from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { useStore } from '../store/useStore'
import { useIsMobile } from '../hooks/useIsMobile'
import type { WebSearchMode } from '../types'

interface PlusActionMenuProps {
  onOpenFilePicker: () => void
  onOpenPhotoPicker?: () => void
  onOpenCameraPicker?: () => void
  onOpenLibrary?: () => void
  onUploadToProject?: () => void
  hasActiveProject?: boolean
  contextMode?: 'chat' | 'project'
  onEnhance: () => void
  enhancing: boolean
  hasText: boolean
  enhancerReady: boolean
  disabled?: boolean
  /** Pesquisa aprofundada (04B): abre o painel de plano. */
  onOpenDeepResearch?: () => void
  /**
   * Há pesquisas existentes conhecidas (refs locais semeadas pelo histórico).
   * Com a flag desligada o item permanece para consultar/cancelar; criar/iniciar
   * continua bloqueado no painel e no servidor.
   */
  hasExistingDeepResearch?: boolean
}

type MenuPage = 'actions' | 'web'
type FocusTarget = 'first' | 'last' | 'selected' | 'web'

function MenuItem({
  icon: Icon, label, description, checked, radio, disabled, onClick,
}: {
  icon: typeof Globe
  label: string
  description?: string
  checked?: boolean
  radio?: boolean
  disabled?: boolean
  onClick: () => void
}) {
  return (
    <button
      type="button"
      className="plus-menu-item"
      role={radio ? 'menuitemradio' : checked === undefined ? 'menuitem' : 'menuitemcheckbox'}
      aria-checked={checked}
      title={description}
      aria-description={description}
      disabled={disabled}
      onClick={onClick}
    >
      <Icon size={16} strokeWidth={1.8} aria-hidden="true" className={Icon === Loader2 ? 'spin' : undefined} />
      <span className="plus-menu-label">{label}</span>
      {checked && <Check size={16} strokeWidth={2.3} aria-hidden="true" className="plus-menu-check" />}
    </button>
  )
}

export function PlusActionMenu({
  onOpenFilePicker,
  onOpenPhotoPicker,
  onOpenCameraPicker,
  onOpenLibrary,
  onUploadToProject,
  hasActiveProject = false,
  contextMode = 'chat',
  onEnhance,
  enhancing,
  hasText,
  enhancerReady,
  disabled = false,
  onOpenDeepResearch,
  hasExistingDeepResearch = false,
}: PlusActionMenuProps) {
  const { t } = useTranslation()
  const [page, setPage] = useState<MenuPage | null>(null)
  const open = page !== null
  const containerRef = useRef<HTMLDivElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const pendingFocus = useRef<FocusTarget | null>(null)
  const isMobile = useIsMobile()

  const {
    fusionMode,
    setFusionMode,
    webSearchMode,
    setWebSearchMode,
    usePersonalMemory,
    setUsePersonalMemory,
    uiLevel,
    deepResearchSettings,
  } = useStore()

  // Pesquisa aprofundada (04B): visível com a flag ligada OU quando já existem
  // pesquisas do dono (consultar/cancelar preservados no rollback por flag).
  const showDeepResearch = deepResearchSettings?.enabled === true || hasExistingDeepResearch

  const webSearchOptions: { mode: WebSearchMode; icon: typeof Globe; label: string; desc: string }[] = [
    {
      mode: 'auto',
      icon: Globe,
      label: t('chat.webSearchModeAuto', { defaultValue: 'Automática' }),
      desc: t('chat.webSearchModeAutoDesc', { defaultValue: 'O app decide quando buscar' }),
    },
    {
      mode: 'on',
      icon: Search,
      label: t('chat.webSearchModeOn', { defaultValue: 'Buscar neste turno' }),
      desc: t('chat.webSearchModeOnDesc', { defaultValue: 'Consulta a web nesta resposta' }),
    },
    {
      mode: 'off',
      icon: CircleOff,
      label: t('chat.webSearchModeOff', { defaultValue: 'Desligada' }),
      desc: t('chat.webSearchModeOffDesc', { defaultValue: 'Responde sem buscar na web' }),
    },
  ]

  const webMode = webSearchOptions.find(option => option.mode === webSearchMode) ?? webSearchOptions[0]
  const webLabel = t('chat.webSearch')
  const menuLabel = t('chat.plusMenu')
  const projectFiles = contextMode === 'project'
  const fileLabel = projectFiles
    ? t('projects.makeAvailableInProject')
    : hasActiveProject ? t('chat.attachToMessage') : t('chat.attachFilesShort')

  // Na tela inicial, abra abaixo do compositor se o menu couber. Em conversas,
  // prefira abrir acima. O teclado virtual pode reduzir o espaço de ambos os lados.
  useLayoutEffect(() => {
    const trigger = triggerRef.current
    const menu = menuRef.current
    if (!trigger || !menu) return
    const viewport = window.visualViewport
    const position = () => {
      const rect = trigger.getBoundingClientRect()
      const top = viewport?.offsetTop ?? 0
      const bottom = top + (viewport?.height ?? window.innerHeight)
      const gap = 8
      const margin = 8
      const above = rect.top - top - gap - margin
      const below = bottom - rect.bottom - gap - margin
      const height = menu.scrollHeight + menu.offsetHeight - menu.clientHeight
      // O submenu mais curto não deve saltar para o outro lado do botão.
      const preferBelow = page === 'web'
        ? menu.dataset.placement === 'below'
        : !!trigger.closest('.input-card.empty-mode')
      const placeBelow = below >= height ? preferBelow || above < height : below > above
      menu.dataset.placement = placeBelow ? 'below' : 'above'
      menu.style.maxHeight = Math.max(0, Math.floor(placeBelow ? below : above)) + 'px'
    }
    position()
    viewport?.addEventListener('resize', position)
    viewport?.addEventListener('scroll', position)
    window.addEventListener('resize', position)
    window.addEventListener('orientationchange', position)
    return () => {
      viewport?.removeEventListener('resize', position)
      viewport?.removeEventListener('scroll', position)
      window.removeEventListener('resize', position)
      window.removeEventListener('orientationchange', position)
    }
  }, [page, isMobile, showDeepResearch, hasActiveProject, uiLevel, menuLabel])

  function showPage(next: MenuPage, focus: FocusTarget | null) {
    pendingFocus.current = focus
    setPage(next)
  }

  function closeMenu() {
    setPage(null)
    triggerRef.current?.focus({ preventScroll: true })
  }

  function menuItems() {
    return Array.from(menuRef.current?.querySelectorAll<HTMLButtonElement>('button:enabled') ?? [])
  }

  function focusItem(item?: HTMLButtonElement) {
    if (!item) return
    item.focus({ preventScroll: true })
    const menu = menuRef.current
    if (!menu) return
    // Role apenas o menu, sem mover a conversa.
    if (item.offsetTop < menu.scrollTop) menu.scrollTop = item.offsetTop
    else if (item.offsetTop + item.offsetHeight > menu.scrollTop + menu.clientHeight) {
      menu.scrollTop = item.offsetTop + item.offsetHeight - menu.clientHeight
    }
  }

  useLayoutEffect(() => {
    const target = pendingFocus.current
    if (!page || !target) return
    pendingFocus.current = null
    const items = menuItems()
    if (target === 'web') focusItem(items.find(item => item.hasAttribute('aria-haspopup')))
    else if (target === 'selected') focusItem(items.find(item => item.getAttribute('aria-checked') === 'true'))
    else focusItem(target === 'last' ? items.at(-1) : items[0])
  }, [page])

  useEffect(() => {
    if (!open) return
    const outside = (e: Event) => {
      if (!containerRef.current?.contains(e.target as Node)) setPage(null)
    }
    const escape = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      e.preventDefault()
      if (page === 'web') showPage('actions', 'web')
      else closeMenu()
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('focusin', outside)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('focusin', outside)
      document.removeEventListener('keydown', escape)
    }
  }, [open, page])

  function handleMenuKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    if (page === 'web' && e.key === 'ArrowLeft') {
      e.preventDefault()
      showPage('actions', 'web')
      return
    }
    const items = menuItems()
    const current = items.findIndex(item => item === document.activeElement)
    if (!items.length) return
    let next: number
    switch (e.key) {
      case 'Home': next = 0; break
      case 'End': next = items.length - 1; break
      case 'ArrowDown': next = (current + 1) % items.length; break
      case 'ArrowUp': next = current <= 0 ? items.length - 1 : current - 1; break
      default: return
    }
    e.preventDefault()
    focusItem(items[next])
  }

  function runAction(action: () => void) {
    closeMenu()
    action()
  }

  return (
    <div className="plus-menu-container" ref={containerRef}>
      <button
        ref={triggerRef}
        type="button"
        className={`composer-plus-btn touch-target ${open ? 'active' : ''}`}
        onClick={e => open ? closeMenu() : showPage('actions', e.detail === 0 ? 'first' : null)}
        onKeyDown={e => {
          if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
          e.preventDefault()
          const last = e.key === 'ArrowUp'
          if (open) focusItem(menuItems().at(last ? -1 : 0))
          else showPage('actions', last ? 'last' : 'first')
        }}
        disabled={disabled}
        aria-expanded={open}
        aria-haspopup="menu"
        aria-label={menuLabel}
        data-tooltip={menuLabel}
      >
        <Plus size={16} strokeWidth={2.2} />
      </button>

      {open && isMobile && <div className="plus-menu-backdrop" onClick={closeMenu} aria-hidden="true" />}
      {open && (
        <div
          ref={menuRef}
          className="plus-menu-popover"
          role="menu"
          aria-label={page === 'web' ? t('chat.webSearchModeLabel') : menuLabel}
          onKeyDown={handleMenuKeyDown}
        >
          {page === 'web' ? (
            <>
              <button
                type="button"
                className="plus-menu-item plus-menu-back"
                role="menuitem"
                aria-label={`${t('common.back')} · ${webLabel}`}
                onClick={() => showPage('actions', 'web')}
              >
                <ChevronLeft size={16} aria-hidden="true" />
                {webLabel}
              </button>
              <div className="plus-menu-divider" role="separator" />
              {webSearchOptions.map(option => (
                <MenuItem
                  key={option.mode}
                  icon={option.icon}
                  label={option.label}
                  description={option.desc}
                  checked={webMode.mode === option.mode}
                  radio
                  onClick={() => runAction(() => setWebSearchMode(option.mode))}
                />
              ))}
            </>
          ) : (
            <>
              {isMobile && (
                <div className="plus-menu-media" role="group" aria-label={t('chat.photos')}>
                  <MenuItem icon={Camera} label={t('chat.camera')} onClick={() => runAction(onOpenCameraPicker ?? onOpenFilePicker)} />
                  <MenuItem icon={ImageIcon} label={t('chat.photos')} onClick={() => runAction(onOpenPhotoPicker ?? onOpenFilePicker)} />
                </div>
              )}
              <MenuItem
                icon={Paperclip}
                label={fileLabel}
                description={projectFiles ? t('projects.addToProjectFilesSub') : t('chat.attachToMessageSub')}
                onClick={() => runAction(onOpenFilePicker)}
              />
              {!projectFiles && hasActiveProject && onUploadToProject && (
                <MenuItem
                  icon={FolderPlus}
                  label={t('projects.makeAvailableInProject')}
                  description={t('projects.makeAvailableInProjectSub')}
                  onClick={() => runAction(onUploadToProject)}
                />
              )}
              <MenuItem
                icon={FolderOpen}
                label={t('chat.fromLibrary')}
                description={t('chat.fromLibrarySub')}
                onClick={() => runAction(onOpenLibrary ?? (() => useStore.getState().setView('library')))}
              />
              <MenuItem
                icon={enhancing ? Loader2 : Sparkles}
                label={t('chat.enhanceShort')}
                description={!enhancerReady ? t('chat.enhanceNotConfigured') : !hasText ? t('chat.enhanceDisabledEmpty') : t('chat.enhanceDesc')}
                disabled={!hasText || !enhancerReady || enhancing}
                onClick={() => runAction(onEnhance)}
              />
              {showDeepResearch && onOpenDeepResearch && (
                <MenuItem
                  icon={Telescope}
                  label={t('deepResearch.menuLabel')}
                  description={t('deepResearch.menuSub')}
                  onClick={() => runAction(onOpenDeepResearch)}
                />
              )}
              <div className="plus-menu-divider" role="separator" />
              <button
                type="button"
                className="plus-menu-item"
                role="menuitem"
                aria-haspopup="menu"
                aria-expanded={false}
                title={webMode.desc}
                onClick={() => showPage('web', 'selected')}
                onKeyDown={e => {
                  if (e.key === 'ArrowRight') {
                    e.preventDefault()
                    showPage('web', 'selected')
                  }
                }}
              >
                <Globe size={16} strokeWidth={1.8} aria-hidden="true" />
                <span className="plus-menu-label">{webLabel}</span>
                <span className="plus-menu-mode">
                  {webMode.mode === 'on' ? t('chat.webSearchTurnShort') : webMode.label}
                  <ChevronRight size={14} aria-hidden="true" />
                </span>
              </button>
              <MenuItem
                icon={Brain}
                label={t('chat.personalMemoryShort')}
                description={t('chat.usePersonalMemoryDesc')}
                checked={usePersonalMemory}
                onClick={() => setUsePersonalMemory(!usePersonalMemory)}
              />
              {uiLevel !== 'simple' && (
                <MenuItem
                  icon={Dna}
                  label={t('chat.fusionMode')}
                  description={t('chat.fusionModeSub')}
                  checked={fusionMode}
                  onClick={() => setFusionMode(!fusionMode)}
                />
              )}
            </>
          )}
        </div>
      )}
    </div>
  )
}
