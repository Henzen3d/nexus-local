import { useState, useRef, useEffect, useCallback } from 'react'
import {
  Plus,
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
  const [open, setOpen] = useState(false)
  const [menuMaxHeight, setMenuMaxHeight] = useState<number | undefined>(undefined)
  const [menuPlacement, setMenuPlacement] = useState<'above' | 'below'>('above')
  const menuRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  // Foco pendente quando o menu abre pelo teclado (Enter/Espaço/Setas no trigger).
  const pendingFocusRef = useRef<'first' | 'last' | null>(null)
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
  const showDeepResearch =
    Boolean(onOpenDeepResearch) && (deepResearchSettings?.enabled === true || hasExistingDeepResearch)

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

  /**
   * Posição e altura máxima do menu a partir da posição real do botão + e da
   * área visível (`visualViewport`, que reflete o teclado virtual). Acima é o
   * padrão; quando falta espaço acima — um piso fixo estouraria o teto visual
   * e cortaria os primeiros itens — o menu vira para baixo, se couber melhor
   * abaixo. A altura nunca excede o espaço do lado escolhido até a borda
   * visível, e o conteúdo rola internamente até o último item.
   */
  const getMenuLayout = useCallback((): { maxHeight: number; placement: 'above' | 'below' } => {
    const trigger = triggerRef.current
    if (!trigger) return { maxHeight: 440, placement: 'above' }
    const rect = trigger.getBoundingClientRect()
    const vv = typeof window !== 'undefined' ? window.visualViewport : null
    const visibleTop = vv ? vv.offsetTop : 0
    const visibleHeight = vv ? vv.height : window.innerHeight
    const visibleBottom = visibleTop + visibleHeight
    const gap = isMobile ? 12 : 10
    const margin = 8
    const aboveAvail = rect.top - visibleTop - gap - margin
    const belowAvail = visibleBottom - rect.bottom - gap - margin
    const MIN_ABOVE = 160
    const placement: 'above' | 'below' =
      aboveAvail < MIN_ABOVE && belowAvail > aboveAvail ? 'below' : 'above'
    const floored = Math.floor(placement === 'below' ? belowAvail : aboveAvail)
    const maxHeight = floored >= 48 ? floored : Math.max(floored, 0)
    return { maxHeight, placement }
  }, [isMobile])

  const getMenuItems = useCallback((): HTMLButtonElement[] => {
    const root = menuRef.current?.querySelector<HTMLElement>('[role="menu"]')
    if (!root) return []
    return Array.from(root.querySelectorAll<HTMLButtonElement>('button:not([disabled])'))
  }, [])

  const focusMenuItem = useCallback((item: HTMLElement | null | undefined) => {
    if (!item) return
    item.focus({ preventScroll: true })
    const menuEl = item.closest<HTMLElement>('[role="menu"]')
    if (menuEl) {
      const menuRect = menuEl.getBoundingClientRect()
      const r = item.getBoundingClientRect()
      if (r.top < menuRect.top) {
        menuEl.scrollTop -= menuRect.top - r.top
      } else if (r.bottom > menuRect.bottom) {
        menuEl.scrollTop += r.bottom - menuRect.bottom
      }
    }
  }, [])

  const openMenu = useCallback(
    (focusTarget: 'first' | 'last' | null) => {
      pendingFocusRef.current = focusTarget
      // Calcula antes da primeira pintura: nada de flash estourando o topo.
      const layout = getMenuLayout()
      setMenuMaxHeight(layout.maxHeight)
      setMenuPlacement(layout.placement)
      setOpen(true)
    },
    [getMenuLayout],
  )

  // Ao abrir: recalcula a altura (layout/teclado virtual) e, se a abertura foi
  // pelo teclado, move o foco para o primeiro (ou último, com ArrowUp) item.
  useEffect(() => {
    if (!open) return
    const updateHeight = () => {
      const layout = getMenuLayout()
      setMenuMaxHeight(layout.maxHeight)
      setMenuPlacement(layout.placement)
    }
    updateHeight()
    const raf = requestAnimationFrame(() => {
      updateHeight()
      const target = pendingFocusRef.current
      if (target) {
        pendingFocusRef.current = null
        const items = getMenuItems()
        focusMenuItem(target === 'last' ? items[items.length - 1] : items[0])
      }
    })
    const vv = window.visualViewport
    vv?.addEventListener('resize', updateHeight)
    vv?.addEventListener('scroll', updateHeight)
    window.addEventListener('resize', updateHeight)
    window.addEventListener('orientationchange', updateHeight)
    return () => {
      cancelAnimationFrame(raf)
      vv?.removeEventListener('resize', updateHeight)
      vv?.removeEventListener('scroll', updateHeight)
      window.removeEventListener('resize', updateHeight)
      window.removeEventListener('orientationchange', updateHeight)
    }
  }, [open, getMenuLayout, getMenuItems, focusMenuItem])

  const handleTriggerClick = (e: React.MouseEvent<HTMLButtonElement>) => {
    if (disabled) return
    if (!open) {
      // `detail === 0` = ativação por teclado (Enter/Espaço); mouse/toque não move o foco.
      openMenu(e.detail === 0 ? 'first' : null)
    } else {
      setOpen(false)
    }
  }

  const handleTriggerKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>) => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
    e.preventDefault()
    const target = e.key === 'ArrowDown' ? 'first' : 'last'
    if (!open) {
      openMenu(target)
      return
    }
    const items = getMenuItems()
    focusMenuItem(target === 'last' ? items[items.length - 1] : items[0])
  }

  // Setas/Home/End movem o foco entre os itens (Enter/Espaço ativam o botão
  // focado nativamente); Escape fecha e devolve o foco ao botão +.
  const handleMenuKeyDown = (e: React.KeyboardEvent<HTMLElement>) => {
    if (e.key === 'Escape') {
      e.preventDefault()
      e.stopPropagation()
      setOpen(false)
      triggerRef.current?.focus()
      return
    }
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp' && e.key !== 'Home' && e.key !== 'End') return
    const items = getMenuItems()
    if (items.length === 0) return
    e.preventDefault()
    const currentIndex = items.findIndex((item) => item === document.activeElement)
    let nextIndex = 0
    if (e.key === 'End') nextIndex = items.length - 1
    else if (e.key === 'ArrowDown') nextIndex = currentIndex < 0 ? 0 : (currentIndex + 1) % items.length
    else if (e.key === 'ArrowUp') nextIndex = currentIndex < 0 ? items.length - 1 : (currentIndex - 1 + items.length) % items.length
    focusMenuItem(items[nextIndex])
  }

  // Acima: só o teto de altura (o CSS ancora em `bottom`). Abaixo: troca a
  // âncora para `top` logo sob o trigger, mantendo o teto calculado.
  const menuStyle: React.CSSProperties = {}
  if (menuMaxHeight) menuStyle.maxHeight = `${menuMaxHeight}px`
  if (menuPlacement === 'below') {
    menuStyle.top = isMobile ? 'calc(100% + 12px)' : 'calc(100% + 10px)'
    menuStyle.bottom = 'auto'
    menuStyle.transformOrigin = 'top left'
  }

  // Fechar ao clicar fora (desktop e mobile)
  useEffect(() => {
    if (!open) return
    const handleClickOutside = (e: MouseEvent | TouchEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setOpen(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    document.addEventListener('touchstart', handleClickOutside)
    return () => {
      document.removeEventListener('mousedown', handleClickOutside)
      document.removeEventListener('touchstart', handleClickOutside)
    }
  }, [open])

  // Fechar ao pressionar Escape, devolvendo o foco ao botão +
  useEffect(() => {
    if (!open) return
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setOpen(false)
        triggerRef.current?.focus()
      }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [open])

  const handleToggleFusion = (e: React.MouseEvent) => {
    e.stopPropagation()
    setFusionMode(!fusionMode)
  }

  const handleTogglePersonalMemory = (e: React.MouseEvent) => {
    e.stopPropagation()
    setUsePersonalMemory(!usePersonalMemory)
  }

  const handleSelectWebSearchMode = (mode: WebSearchMode) => {
    setWebSearchMode(mode)
    setOpen(false)
    triggerRef.current?.focus()
  }

  const handleFileClick = () => {
    setOpen(false)
    onOpenFilePicker()
  }

  const handlePhotoClick = () => {
    setOpen(false)
    if (onOpenPhotoPicker) {
      onOpenPhotoPicker()
    } else {
      onOpenFilePicker()
    }
  }

  const handleCameraClick = () => {
    setOpen(false)
    if (onOpenCameraPicker) {
      onOpenCameraPicker()
    } else {
      onOpenFilePicker()
    }
  }

  const handleLibraryClick = () => {
    setOpen(false)
    if (onOpenLibrary) {
      onOpenLibrary()
    } else {
      useStore.getState().setView('library')
    }
  }

  const handleEnhanceClick = () => {
    if (!hasText || !enhancerReady || enhancing) return
    setOpen(false)
    onEnhance()
  }

  /* ────────── Desktop Render ────────── */
  const renderDesktopMenu = () => (
    <div
      className="plus-menu-popover"
      role="menu"
      aria-label={t('chat.plusMenu', { defaultValue: 'Ações e ferramentas' })}
      style={menuStyle}
      onKeyDown={handleMenuKeyDown}
    >
      {/* 1. Adicionar fotos e arquivos (ou ao projeto) */}
      <button
        type="button"
        className="plus-menu-item touch-target"
        onClick={handleFileClick}
        role="menuitem"
        aria-label={
          contextMode === 'project'
            ? t('projects.addToProjectFiles', { defaultValue: 'Adicionar aos arquivos do projeto' })
            : t('chat.attachToMessage', { defaultValue: 'Anexar a esta mensagem' })
        }
      >
        <span className="plus-menu-item-icon">
          <Paperclip size={18} strokeWidth={1.8} />
        </span>
        <div className="plus-menu-item-content">
          <span className="plus-menu-item-label">
            {contextMode === 'project'
              ? t('projects.addToProjectFiles', { defaultValue: 'Adicionar aos arquivos do projeto' })
              : t('chat.attachToMessage', { defaultValue: 'Anexar a esta mensagem' })}
          </span>
          <span className="plus-menu-item-sub">
            {contextMode === 'project'
              ? t('projects.addToProjectFilesSub', { defaultValue: 'Envia para o acervo deste projeto' })
              : t('chat.attachToMessageSub', { defaultValue: 'Válido apenas nesta conversa' })}
          </span>
        </div>
      </button>

      {contextMode !== 'project' && hasActiveProject && onUploadToProject && (
        <button
          type="button"
          className="plus-menu-item touch-target"
          onClick={() => {
            setOpen(false)
            onUploadToProject()
          }}
          role="menuitem"
          aria-label={t('projects.makeAvailableInProject', { defaultValue: 'Disponibilizar no projeto' })}
        >
          <span className="plus-menu-item-icon">
            <FolderPlus size={18} strokeWidth={1.8} />
          </span>
          <div className="plus-menu-item-content">
            <span className="plus-menu-item-label">
              {t('projects.makeAvailableInProject', { defaultValue: 'Disponibilizar no projeto' })}
            </span>
            <span className="plus-menu-item-sub">
              {t('projects.makeAvailableInProjectSub', { defaultValue: 'Adiciona aos arquivos do projeto ativo' })}
            </span>
          </div>
        </button>
      )}

      {/* 2. Adicionar da biblioteca */}
      <button
        type="button"
        className="plus-menu-item touch-target"
        onClick={handleLibraryClick}
        role="menuitem"
        aria-label={t('chat.fromLibrary', { defaultValue: 'Adicionar da biblioteca' })}
      >
        <span className="plus-menu-item-icon">
          <FolderOpen size={18} strokeWidth={1.8} />
        </span>
        <div className="plus-menu-item-content">
          <span className="plus-menu-item-label">
            {t('chat.fromLibrary', { defaultValue: 'Adicionar da biblioteca' })}
          </span>
          <span className="plus-menu-item-sub">
            {t('chat.fromLibrarySub', { defaultValue: 'Explore e pesquise seus arquivos' })}
          </span>
        </div>
      </button>

      {/* 3. Melhorar prompt atual */}
      <button
        type="button"
        className="plus-menu-item touch-target"
        onClick={handleEnhanceClick}
        disabled={!hasText || !enhancerReady || enhancing}
        role="menuitem"
        aria-label={t('chat.enhanceTitle', { defaultValue: 'Melhorar prompt atual' })}
      >
        <span className="plus-menu-item-icon">
          {enhancing ? (
            <Loader2 size={18} className="spin" />
          ) : (
            <Sparkles size={18} strokeWidth={1.8} />
          )}
        </span>
        <div className="plus-menu-item-content">
          <span className="plus-menu-item-label">
            {t('chat.enhanceTitle', { defaultValue: 'Melhorar prompt atual' })}
          </span>
          <span className="plus-menu-item-sub">
            {!enhancerReady
              ? t('chat.enhanceNotConfigured', { defaultValue: 'Não configurado' })
              : !hasText
                ? t('chat.enhanceDisabledEmpty', { defaultValue: 'Digite algo primeiro' })
                : t('chat.enhanceDesc', { defaultValue: 'Reescreve e enriquece sua mensagem' })}
          </span>
        </div>
      </button>

      {/* Pesquisa aprofundada (04B): plano editável + relatório durável */}
      {showDeepResearch && (
        <button
          type="button"
          className="plus-menu-item touch-target"
          onClick={() => {
            setOpen(false)
            onOpenDeepResearch?.()
          }}
          role="menuitem"
          aria-label={t('deepResearch.menuLabel', { defaultValue: 'Pesquisa aprofundada' })}
        >
          <span className="plus-menu-item-icon">
            <Telescope size={18} strokeWidth={1.8} />
          </span>
          <div className="plus-menu-item-content">
            <span className="plus-menu-item-label">
              {t('deepResearch.menuLabel', { defaultValue: 'Pesquisa aprofundada' })}
            </span>
            <span className="plus-menu-item-sub">
              {t('deepResearch.menuSub', {
                defaultValue: 'Plano editável, fontes e relatório com citações',
              })}
            </span>
          </div>
        </button>
      )}

      <div className="plus-menu-divider" />

      {/* 4. Busca na web: modo do turno (automática / neste turno / desligada) */}
      <div
        className="plus-menu-websearch-group"
        role="radiogroup"
        aria-labelledby="plus-websearch-mode-label"
      >
        <div className="plus-menu-websearch-caption" id="plus-websearch-mode-label">
          {t('chat.webSearchModeLabel', { defaultValue: 'Modo de busca na web' })}
        </div>
        {webSearchOptions.map((option) => {
          const Icon = option.icon
          const isSelected = webSearchMode === option.mode
          return (
            <button
              key={option.mode}
              type="button"
              className={`plus-menu-item touch-target ${isSelected ? 'is-selected' : ''}`}
              onClick={() => handleSelectWebSearchMode(option.mode)}
              role="menuitemradio"
              aria-checked={isSelected}
              aria-label={option.label}
            >
              <span className="plus-menu-item-icon">
                <Icon size={18} strokeWidth={1.8} />
              </span>
              <div className="plus-menu-item-content">
                <span className="plus-menu-item-label">{option.label}</span>
                <span className="plus-menu-item-sub">{option.desc}</span>
              </div>
              <div className="plus-menu-item-right">
                {isSelected && (
                  <Check size={16} className="plus-menu-check" strokeWidth={2.5} />
                )}
              </div>
            </button>
          )
        })}
      </div>

      {/* 5. Memória pessoal do turno (uso + extração) */}
      <button
        type="button"
        className="plus-menu-item touch-target"
        onClick={handleTogglePersonalMemory}
        role="menuitemcheckbox"
        aria-checked={usePersonalMemory}
        aria-label={t('chat.usePersonalMemory', { defaultValue: 'Usar memória pessoal' })}
      >
        <span className="plus-menu-item-icon">
          <Brain size={18} strokeWidth={1.8} />
        </span>
        <div className="plus-menu-item-content">
          <span className="plus-menu-item-label">
            {t('chat.usePersonalMemory', { defaultValue: 'Usar memória pessoal' })}
          </span>
          <span className="plus-menu-item-sub">
            {t('chat.usePersonalMemoryDesc', {
              defaultValue: 'Desligar não usa nem extrai memória pessoal neste turno; histórico, anexos e projeto continuam',
            })}
          </span>
        </div>
        <div className="plus-menu-item-right">
          <span
            className={`nexus-toggle-switch ${usePersonalMemory ? 'active' : ''}`}
            aria-hidden="true"
          >
            <span className="nexus-toggle-thumb" />
          </span>
        </div>
      </button>

      {/* 6. Modo Fusion (Intermediário / Avançado) */}
      {uiLevel !== 'simple' && (
        <button
          type="button"
          className="plus-menu-item touch-target"
          onClick={handleToggleFusion}
          role="menuitemcheckbox"
          aria-checked={fusionMode}
          aria-label={t('chat.fusionMode', { defaultValue: 'Modo Fusion' })}
        >
          <span className="plus-menu-item-icon">
            <Dna size={18} strokeWidth={1.8} />
          </span>
          <div className="plus-menu-item-content">
            <span className="plus-menu-item-label">
              {t('chat.fusionMode', { defaultValue: 'Modo Fusion' })}
            </span>
            <span className="plus-menu-item-sub">
              {t('chat.fusionModeSub', {
                defaultValue: 'Combina respostas de múltiplos modelos',
              })}
            </span>
          </div>
          <div className="plus-menu-item-right">
            <span
              className={`nexus-toggle-switch ${fusionMode ? 'active' : ''}`}
              aria-hidden="true"
            >
              <span className="nexus-toggle-thumb" />
            </span>
          </div>
        </button>
      )}
    </div>
  )

  /* ────────── Mobile Render (Floating Island Pill) ────────── */
  const renderMobileMenu = () => (
    <>
      <div
        className="plus-menu-backdrop"
        onClick={() => setOpen(false)}
        aria-hidden="true"
      />
      <div
        className="plus-mobile-menu"
        role="menu"
        aria-label={t('chat.plusMenu', { defaultValue: 'Ações e ferramentas' })}
        style={menuStyle}
        onKeyDown={handleMenuKeyDown}
      >
        {/* 1. Câmera */}
        <button
          type="button"
          className="plus-mobile-item touch-target"
          onClick={handleCameraClick}
          role="menuitem"
          aria-label={t('chat.camera', { defaultValue: 'Câmera' })}
        >
          <div className="plus-mobile-item-icon-badge">
            <Camera size={19} strokeWidth={1.9} />
          </div>
          <span className="plus-mobile-item-label">
            {t('chat.camera', { defaultValue: 'Câmera' })}
          </span>
        </button>

        {/* 2. Fotos */}
        <button
          type="button"
          className="plus-mobile-item touch-target"
          onClick={handlePhotoClick}
          role="menuitem"
          aria-label={t('chat.photos', { defaultValue: 'Fotos' })}
        >
          <div className="plus-mobile-item-icon-badge">
            <ImageIcon size={19} strokeWidth={1.9} />
          </div>
          <span className="plus-mobile-item-label">
            {t('chat.photos', { defaultValue: 'Fotos' })}
          </span>
        </button>

        {/* 3. Arquivos / destino explícito */}
        <button
          type="button"
          className="plus-mobile-item touch-target"
          onClick={handleFileClick}
          role="menuitem"
          aria-label={
            contextMode === 'project'
              ? t('projects.addToProjectFiles', { defaultValue: 'Adicionar aos arquivos do projeto' })
              : t('chat.attachToMessage', { defaultValue: 'Anexar a esta mensagem' })
          }
        >
          <div className="plus-mobile-item-icon-badge">
            <Paperclip size={19} strokeWidth={1.9} />
          </div>
          <span className="plus-mobile-item-label">
            {contextMode === 'project'
              ? t('projects.addToProjectFiles', { defaultValue: 'Adicionar aos arquivos do projeto' })
              : t('chat.attachToMessage', { defaultValue: 'Anexar a esta mensagem' })}
          </span>
        </button>

        {contextMode !== 'project' && hasActiveProject && onUploadToProject && (
          <button
            type="button"
            className="plus-mobile-item touch-target"
            onClick={() => {
              setOpen(false)
              onUploadToProject()
            }}
            role="menuitem"
            aria-label={t('projects.makeAvailableInProject', { defaultValue: 'Disponibilizar no projeto' })}
          >
            <div className="plus-mobile-item-icon-badge">
              <FolderPlus size={19} strokeWidth={1.9} />
            </div>
            <span className="plus-mobile-item-label">
              {t('projects.makeAvailableInProject', { defaultValue: 'Disponibilizar no projeto' })}
            </span>
          </button>
        )}

        {/* 4. Biblioteca */}
        <button
          type="button"
          className="plus-mobile-item touch-target"
          onClick={handleLibraryClick}
          role="menuitem"
          aria-label={t('chat.library', { defaultValue: 'Biblioteca' })}
        >
          <div className="plus-mobile-item-icon-badge">
            <FolderOpen size={19} strokeWidth={1.9} />
          </div>
          <span className="plus-mobile-item-label">
            {t('chat.library', { defaultValue: 'Biblioteca' })}
          </span>
        </button>

        {/* 5. Busca na web: modo do turno (automática / neste turno / desligada) */}
        <div
          className="plus-menu-websearch-group"
          role="radiogroup"
          aria-labelledby="plus-websearch-mode-label"
        >
          <div className="plus-menu-websearch-caption" id="plus-websearch-mode-label">
            {t('chat.webSearchModeLabel', { defaultValue: 'Modo de busca na web' })}
          </div>
          {webSearchOptions.map((option) => {
            const Icon = option.icon
            const isSelected = webSearchMode === option.mode
            return (
              <button
                key={option.mode}
                type="button"
                className={`plus-mobile-item touch-target ${isSelected ? 'is-selected' : ''}`}
                onClick={() => handleSelectWebSearchMode(option.mode)}
                role="menuitemradio"
                aria-checked={isSelected}
                aria-label={option.label}
              >
                <div
                  className={`plus-mobile-item-icon-badge ${isSelected && option.mode === 'on' ? 'active-web' : ''}`}
                >
                  <Icon size={19} strokeWidth={1.9} />
                </div>
                <span className="plus-mobile-item-label">{option.label}</span>
                {isSelected && (
                  <div className="plus-mobile-item-right">
                    <Check size={16} className="plus-menu-check" strokeWidth={2.5} />
                  </div>
                )}
              </button>
            )
          })}
        </div>

        {/* 6. Memória pessoal do turno (uso + extração) */}
        <button
          type="button"
          className="plus-mobile-item touch-target"
          onClick={handleTogglePersonalMemory}
          role="menuitemcheckbox"
          aria-checked={usePersonalMemory}
          aria-label={`${t('chat.usePersonalMemory', { defaultValue: 'Usar memória pessoal' })}. ${t('chat.usePersonalMemoryDesc', {
            defaultValue: 'Desligar não usa nem extrai memória pessoal neste turno; histórico, anexos e projeto continuam',
          })}`}
        >
          <div
            className={`plus-mobile-item-icon-badge ${usePersonalMemory ? 'active-memory' : ''}`}
          >
            <Brain size={19} strokeWidth={1.9} />
          </div>
          <span className="plus-mobile-item-content">
            <span className="plus-mobile-item-label">
              {t('chat.usePersonalMemory', { defaultValue: 'Usar memória pessoal' })}
            </span>
            <span className="plus-mobile-item-sub">
              {t('chat.usePersonalMemoryDesc', {
                defaultValue: 'Desligar não usa nem extrai memória pessoal neste turno; histórico, anexos e projeto continuam',
              })}
            </span>
          </span>
          <div className="plus-mobile-item-right">
            <span
              className={`nexus-toggle-switch ${usePersonalMemory ? 'active' : ''}`}
              aria-hidden="true"
            >
              <span className="nexus-toggle-thumb" />
            </span>
          </div>
        </button>

        {/* 7. Modo Fusion (se intermediário/avançado) */}
        {uiLevel !== 'simple' && (
          <button
            type="button"
            className="plus-mobile-item touch-target"
            onClick={handleToggleFusion}
            role="menuitemcheckbox"
            aria-checked={fusionMode}
            aria-label={t('chat.fusionMode', { defaultValue: 'Modo Fusion' })}
          >
            <div
              className={`plus-mobile-item-icon-badge ${fusionMode ? 'active-fusion' : ''
                }`}
            >
              <Dna size={19} strokeWidth={1.9} />
            </div>
            <span className="plus-mobile-item-label">
              {t('chat.fusionMode', { defaultValue: 'Modo Fusion' })}
            </span>
            {fusionMode && (
              <div className="plus-mobile-item-right">
                <Check size={16} className="plus-menu-check" strokeWidth={2.5} />
              </div>
            )}
          </button>
        )}

        {/* Pesquisa aprofundada (04B) */}
        {showDeepResearch && (
          <button
            type="button"
            className="plus-mobile-item touch-target"
            onClick={() => {
              setOpen(false)
              onOpenDeepResearch?.()
            }}
            role="menuitem"
            aria-label={t('deepResearch.menuLabel', { defaultValue: 'Pesquisa aprofundada' })}
          >
            <div className="plus-mobile-item-icon-badge">
              <Telescope size={19} strokeWidth={1.9} />
            </div>
            <span className="plus-mobile-item-label">
              {t('deepResearch.menuLabel', { defaultValue: 'Pesquisa aprofundada' })}
            </span>
          </button>
        )}

        {/* Melhorar prompt */}
        <button
          type="button"
          className="plus-mobile-item touch-target"
          onClick={handleEnhanceClick}
          disabled={!hasText || !enhancerReady || enhancing}
          role="menuitem"
          aria-label={t('chat.enhanceTitle', { defaultValue: 'Melhorar prompt atual' })}
        >
          <div className="plus-mobile-item-icon-badge">
            {enhancing ? (
              <Loader2 size={19} className="spin" />
            ) : (
              <Sparkles size={19} strokeWidth={1.9} />
            )}
          </div>
          <span className="plus-mobile-item-label">
            {t('chat.enhanceShort', { defaultValue: 'Melhorar prompt' })}
          </span>
        </button>
      </div>
    </>
  )

  return (
    <div className="plus-menu-container" ref={menuRef}>
      <button
        ref={triggerRef}
        type="button"
        className={`composer-plus-btn touch-target ${open ? 'active' : ''}`}
        onClick={handleTriggerClick}
        onKeyDown={handleTriggerKeyDown}
        disabled={disabled}
        aria-expanded={open}
        aria-haspopup="menu"
        aria-label={t('chat.plusMenu', { defaultValue: 'Ações e ferramentas' })}
        data-tooltip={t('chat.plusMenu', { defaultValue: 'Ações e ferramentas' })}
      >
        <Plus size={16} strokeWidth={2.2} />
      </button>

      {open && (isMobile ? renderMobileMenu() : renderDesktopMenu())}
    </div>
  )
}
