import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import {
  Eye, EyeOff, Save, ToggleLeft, ToggleRight, Database, Sparkles, Users, Trash2, X, Monitor, Sun, Moon, Search, ChevronDown, ChevronRight,
  ChevronLeft, Info, Settings, CreditCard, Shield, Sliders, Volume2, Lock, Link2, LogOut, Check, User, Palette, Type, Smartphone, Trash, Activity,
  Award, Languages, Brain, Share2, ExternalLink, Key, Compass, Image as ImageIcon, Radar, Terminal, Plus
} from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { api } from '../api/client'
import { SUPPORTED_LOCALES, changeLocale } from '../i18n'
import { useStore } from '../store/useStore'
import type { Provider } from '../types'
import { getProviderApiKeyUrl } from '../config/providerApiKeys'
import { CachePanel } from './CachePanel'
import { EnhancerSettings } from './EnhancerSettings'
import { FusionSettings } from './FusionSettings'
import { VisionRelaySettings } from './VisionRelaySettings'
import { ImageGenSettings } from './ImageGenSettings'
import { WebSearchSettings } from './WebSearchSettings'
import { IntelligentUiSettings } from './IntelligentUiSettings'
import { FreeRegistrySettings } from './FreeRegistrySettings'
import { FamilySettings } from './FamilySettings'
import { UsageDashboard } from './UsageDashboard'
import { RankingWeightsSettings } from './RankingWeightsSettings'
import { RankingsView } from './RankingsView'
import { ToolsPanel } from './ToolsPanel'
import { UserMemoryPanel } from './UserMemoryPanel'
import { LogsPanel } from './LogsPanel'
import { AutoRouterSettings } from './AutoRouterSettings'
import { CreateFamilyUser, FamilyUserKeys } from './FamilyAccountTools'
import { canShowRegisterUserButton } from '../lib/registerUser'
import { isImeComposing } from '../lib/ime'
import { playSpeech, saveTtsPrefs, useTtsPrefs } from '../lib/ttsPlayer'
import { useIsMobile } from '../hooks/useIsMobile'
import { UiLevelSelector } from './ui/UiLevelSelector'
import { ModalDialog } from './ui/ModalDialog'
import { CustomProviderModal } from './CustomProviderModal'

type Tab = 'general' | 'providers' | 'router' | 'rankings' | 'cache' | 'tools' | 'users' | 'dashboard' | 'memory' | 'proactive' | 'logs'

export function AdminPanel() {
  const isMobile = useIsMobile()
  
  if (isMobile) {
    return <AdminPanelMobile />
  }
  return <AdminPanelDesktop />
}

// ─────────────────────────────────────────────────────────────────────────────
// 📱 MOBILE SETTINGS VIEW
// ─────────────────────────────────────────────────────────────────────────────

function AdminPanelMobile() {
  const { t } = useTranslation()
  const {
    closeSettings, setView, loadModels, user, theme, setTheme, chatFont, setChatFont,
    hapticFeedback, setHapticFeedback, displayName, fullName, occupation,
    customInstructions, setProfile, logout, locale, setLocale,
    uiLevel, setUiLevel, selectModel, showToast, settingsInitialTab,
  } = useStore()
  const tts = useTtsPrefs()

  // Stack navigation state
  const [screenStack, setScreenStack] = useState<string[]>(['list'])
  const [activeBottomSheet, setActiveBottomSheet] = useState<'theme' | 'font' | 'language' | 'uiLevel' | null>(null)

  useEffect(() => {
    if (settingsInitialTab === 'providers') {
      setScreenStack(['list', 'capacidades'])
      useStore.setState({ settingsInitialTab: null })
    } else if (settingsInitialTab === 'router' || settingsInitialTab === 'rankings' || settingsInitialTab === 'memory' || settingsInitialTab === 'proactive') {
      setScreenStack(['list', settingsInitialTab])
      useStore.setState({ settingsInitialTab: null })
    } else if (settingsInitialTab) {
      useStore.setState({ settingsInitialTab: null })
    }
  }, [settingsInitialTab])
  const handleLocaleChange = (code: string) => {
    // Keeps the store in sync for components reading `locale` (dates, numbers).
    setLocale(code)
    void changeLocale(code)
  }

  // Profile temporary edit state
  const [tempFullName, setTempFullName] = useState(fullName)
  const [tempDisplayName, setTempDisplayName] = useState(displayName)
  const [tempOccupation, setTempOccupation] = useState(occupation)
  const [tempInstructions, setTempInstructions] = useState(customInstructions)
  const [profileSaved, setProfileSaved] = useState(false)

  // System states load
  const [providers, setProviders] = useState<Provider[]>([])
  const [keys, setKeys] = useState<Record<string, string>>({})
  const [showKey, setShowKey] = useState<Record<string, boolean>>({})
  const [saved, setSaved] = useState<Record<string, boolean>>({})
  const [cfAccountId, setCfAccountId] = useState('')
  const [syncingAll, setSyncingAll] = useState(false)
  const [syncing, setSyncing] = useState<Record<string, boolean>>({})
  const [showCustomModal, setShowCustomModal] = useState(false)
  const [searchQueries, setSearchQueries] = useState<Record<string, string>>({})
  const [freeFilters, setFreeFilters] = useState<Record<string, boolean>>({})
  const [expandedProviders, setExpandedProviders] = useState<Record<string, boolean>>({})
  const [editingModelId, setEditingModelId] = useState<string | null>(null)
  const [tempCtx, setTempCtx] = useState('')
  const [showAllModels, setShowAllModels] = useState<Record<string, boolean>>({})
  const [shareKeysEnabled, setShareKeysEnabled] = useState(false)

  // Users management state
  const [usersList, setUsersList] = useState<any[]>([])
  const [loadingUsers, setLoadingUsers] = useState(false)
  const [userError, setUserError] = useState('')

  // Tool counters (dynamic check)
  const [toolsCount, setToolsCount] = useState(0)

  const activeModelsCount = providers.flatMap(p => p.models).filter(m => m.enabled).length

  const load = async () => {
    try {
      const data = await api.getProviders()
      setProviders(data)
      const cf = data.find((p) => p.id === 'cloudflare')
      if (cf) {
        const match = cf.base_url.match(/\/accounts\/([^/]+)\/ai/)
        if (match && match[1] !== '{account_id}') {
          setCfAccountId(match[1])
        }
      }
      if (user?.role === 'admin') {
        const shareCfg = await api.getShareConfig()
        setShareKeysEnabled(shareCfg.share_admin_keys)
      }
    } catch (e) {
      console.error(e)
    }
  }

  const handleToggleShareKeys = async () => {
    const newValue = !shareKeysEnabled
    try {
      await api.updateShareConfig(newValue)
      setShareKeysEnabled(newValue)
      await load()
    } catch (err) {
      console.error('Failed to update key sharing config', err)
    }
  }

  /** Compartilhamento individual da chave de admin para um provedor */
  const handleToggleShareProviderKey = async (providerId: string, current: boolean) => {
    try {
      await api.updateProvider(providerId, { share_admin_key: !current })
      await load()
      await loadModels()
    } catch (err) {
      console.error('Failed to update per-provider key sharing', err)
    }
  }

  const loadTools = async () => {
    try {
      const [cfgEnh, cfgFus, cfgVis, cfgWeb, cfgImg] = await Promise.all([
        api.getEnhancerConfig().then(c => c.enhancer_enabled ? 1 : 0).catch(() => 0),
        api.getFusionConfig().then(c => c.enabled ? 1 : 0).catch(() => 0),
        api.getVisionRelayConfig().then(c => c.enabled ? 1 : 0).catch(() => 0),
        api.getWebSearchConfig().then(c => c.heuristic_enabled || c.api_key ? 1 : 0).catch(() => 0),
        api.getImageGenConfig().then(c => c.enabled ? 1 : 0).catch(() => 0),
      ])
      setToolsCount(cfgEnh + cfgFus + cfgVis + cfgWeb + cfgImg)
    } catch {}
  }

  const fetchUsers = async () => {
    if (user?.role !== 'admin') return
    setLoadingUsers(true)
    setUserError('')
    try {
      const data = await api.getUsers()
      setUsersList(data)
    } catch (err: any) {
      console.error(err)
      setUserError(t('settings.loadUsersError'))
    } finally {
      setLoadingUsers(false)
    }
  }

  const saveKey = async (id: string) => {
    if (keys[id]?.trim()) {
      await api.setOwnProviderKey(id, keys[id].trim(), id === 'cloudflare' ? cfAccountId.trim() : undefined)
    }
    if (user?.role === 'admin' && id === 'cloudflare') {
      await api.updateProvider(id, {
        base_url: `https://api.cloudflare.com/client/v4/accounts/${cfAccountId.trim()}/ai/v1`,
        account_id: cfAccountId.trim(),
      })
    }
    setSaved((s) => ({ ...s, [id]: true }))
    setTimeout(() => setSaved((s) => ({ ...s, [id]: false })), 2000)
    await load()
    await loadModels()
  }

  const toggleProvider = async (id: string, enabled: boolean) => {
    try {
      await api.updateProvider(id, { enabled })
      await load()
      await loadModels()
      showToast(
        enabled
          ? t('settings.providerActivated', { defaultValue: 'Provedor ativado com sucesso' })
          : t('settings.providerDeactivated', { defaultValue: 'Provedor desativado com sucesso' }),
        'success'
      )
    } catch (err: any) {
      console.error(err)
      showToast(
        err?.detail || t('settings.updateProviderError', { defaultValue: 'Erro ao alterar provedor' }),
        'error'
      )
    }
  }

  const toggleModel = async (modelId: string, enabled: boolean) => {
    try {
      await api.toggleModel(modelId, enabled)
      await load()
      await loadModels()
      showToast(
        enabled
          ? t('settings.modelActivated', { defaultValue: 'Modelo ativado com sucesso' })
          : t('settings.modelDeactivated', { defaultValue: 'Modelo desativado com sucesso' }),
        'success'
      )
    } catch (err: any) {
      console.error(err)
      showToast(
        err?.detail || t('settings.updateModelError', { defaultValue: 'Erro ao alterar modelo' }),
        'error'
      )
    }
  }

  const handleConfirmFree = async (modelId: string) => {
    if (!window.confirm(t('settings.confirmFreePrompt'))) return
    try {
      await api.confirmModelFree(modelId)
      await load()
      await loadModels()
    } catch (err) {
      console.error(err)
      alert(t('settings.confirmModelError'))
    }
  }

  const handleSync = async (id: string) => {
    setSyncing((s) => ({ ...s, [id]: true }))
    try {
      const res = await api.syncProviderModels(id)
      await Promise.all([load(), loadModels()])
      const rep = res?.sync_report
      if (rep) {
        const exc = rep.excluded || {}
        const excludedTotal =
          (exc.non_chat_endpoint || 0) +
          (exc.paid_or_not_free || 0) +
          (exc.inactive || 0) +
          (exc.no_longer_free || 0) +
          (exc.removed_from_remote || 0)
        showToast(
          t('settings.syncSummaryToast', {
            active: rep.active_enabled_count,
            remote: rep.remote_total,
            excluded: excludedTotal,
            defaultValue: `Catálogo atualizado: ${rep.active_enabled_count} ativos de ${rep.remote_total} remotos (${excludedTotal} filtrados/desativados).`,
          }),
          'success'
        )
      }
    } catch (err) {
      console.error(err)
      showToast(t('settings.syncError'), 'error')
    } finally {
      setSyncing((s) => ({ ...s, [id]: false }))
    }
  }

  const handleSyncAll = async () => {
    setSyncingAll(true)
    try {
      const result = await api.syncAllProvidersModels()
      await Promise.all([load(), loadModels()])
      if (!result.ok) showToast(t('settings.syncError'), 'error')
    } catch (err) {
      console.error(err)
      showToast(t('settings.syncError'), 'error')
    } finally {
      setSyncingAll(false)
    }
  }

  const handleCustomProviderCreated = async (res: { providerName: string; modelsCount: number; syncWarning?: string | null }) => {
    await Promise.all([load(), loadModels()])
    if (res.syncWarning) {
      showToast(
        t('settings.customProviderCreatedWarning', {
          name: res.providerName,
          warning: res.syncWarning,
          defaultValue: `${res.providerName} salvo, mas a sincronização falhou: ${res.syncWarning}`,
        }),
        'error'
      )
    } else {
      showToast(
        t('settings.customProviderCreatedSuccess', {
          name: res.providerName,
          count: res.modelsCount,
          defaultValue: `${res.providerName} adicionado (${res.modelsCount} modelos)`,
        }),
        'success'
      )
    }
  }

  const handleDeleteCustomProvider = async (prov: Provider) => {
    if (!window.confirm(t('settings.customProviderDeleteConfirm', {
      name: prov.name,
      defaultValue: `Excluir o provedor privado "${prov.name}" e todos os seus modelos?`,
    }))) {
      return
    }
    try {
      await api.deleteCustomProvider(prov.id)
      await Promise.all([load(), loadModels()])
      showToast(t('settings.customProviderDeleted', { name: prov.name, defaultValue: `${prov.name} removido` }), 'success')
    } catch (err: any) {
      showToast(err?.detail || t('settings.customProviderDeleteError', { defaultValue: 'Erro ao excluir provedor' }), 'error')
    }
  }

  const handleToggleAll = async (providerId: string, enabled: boolean) => {
    try {
      await api.toggleAllModels(providerId, enabled)
      await load()
      await loadModels()
      showToast(
        enabled
          ? t('settings.allModelsActivated', { defaultValue: 'Todos os modelos foram ativados' })
          : t('settings.allModelsDeactivated', { defaultValue: 'Todos os modelos foram desativados' }),
        'success'
      )
    } catch (err: any) {
      console.error(err)
      showToast(
        err?.detail || t('settings.updateModelError', { defaultValue: 'Erro ao alterar modelos' }),
        'error'
      )
    }
  }

  const handleDeleteUser = async (id: string, username: string) => {
    if (!window.confirm(t('settings.deleteUserConfirm', { username }))) {
      return
    }
    try {
      await api.deleteUser(id)
      setUsersList((prev) => prev.filter((u) => u.id !== id))
    } catch (err: any) {
      console.error(err)
      alert(t('settings.deleteUserFail'))
    }
  }

  const startEditing = (modelId: string, currentVal: number) => {
    setEditingModelId(modelId)
    setTempCtx(currentVal.toString())
  }

  const saveCtx = async (modelId: string) => {
    const val = parseInt(tempCtx)
    if (!isNaN(val) && val > 0) {
      await api.updateModel(modelId, { context_length: val })
      await load()
      await loadModels()
    }
    setEditingModelId(null)
  }

  useEffect(() => {
    load()
    loadTools()
  }, [])

  // Stack navigation with Browser history synchronization
  useEffect(() => {
    const initialStack = ['list']
    setScreenStack(initialStack)
    window.history.pushState({ inSettings: true, screenStack: initialStack }, '')

    const handlePopState = (e: PopStateEvent) => {
      if (e.state && e.state.inSettings && e.state.screenStack) {
        if (hapticFeedback && typeof navigator !== 'undefined' && navigator.vibrate) {
          navigator.vibrate(8)
        }
        setScreenStack(e.state.screenStack)
      } else {
        closeSettings()
      }
    }

    window.addEventListener('popstate', handlePopState)
    return () => window.removeEventListener('popstate', handlePopState)
  }, [setView])

  const pushScreen = (screenName: string) => {
    if (hapticFeedback && typeof navigator !== 'undefined' && navigator.vibrate) {
      navigator.vibrate(10)
    }
    const nextStack = [...screenStack, screenName]
    setScreenStack(nextStack)
    window.history.pushState({ inSettings: true, screenStack: nextStack }, '')
  }

  const popScreen = () => {
    window.history.back()
  }

  const currentScreen = screenStack[screenStack.length - 1]

  useEffect(() => {
    if (currentScreen === 'usuarios') {
      fetchUsers()
    }
  }, [currentScreen])

  // Custom vibrate helper
  const triggerHaptic = (ms = 12) => {
    if (hapticFeedback && typeof navigator !== 'undefined' && navigator.vibrate) {
      try { navigator.vibrate(ms) } catch {}
    }
  }

  // Reusable header component for sub-screens
  function Header({ title }: { title: string }) {
    return (
      <header className="settings-mobile-header">
        <button type="button" className="settings-mobile-header-btn" onClick={popScreen} title={t("common.back")} aria-label={t("settings.backToPrevious")}>
          <ChevronLeft size={20} />
        </button>
        <h1 className="settings-mobile-header-title">{title}</h1>
        <button type="button" className="settings-mobile-header-btn" onClick={() => alert('NexusLocal v1.0.0 (Local-First AI Server)')} title={t("common.info")} aria-label={t("common.info")}>
          <Info size={18} />
        </button>
      </header>
    )
  }

  const handleUpdateProfile = () => {
    setProfile({
      fullName: tempFullName,
      displayName: tempDisplayName,
      occupation: tempOccupation,
      customInstructions: tempInstructions
    })
    setProfileSaved(true)
    triggerHaptic(20)
    setTimeout(() => setProfileSaved(false), 2000)
  }

  const handleToggleHaptic = (val: boolean) => {
    setHapticFeedback(val)
    if (val && typeof navigator !== 'undefined' && navigator.vibrate) {
      try { navigator.vibrate(20) } catch {}
    }
  }

  // Permissões Mock State
  const [micPerm, setMicPerm] = useState(true)
  const [camPerm, setCamPerm] = useState(false)
  const [notifPerm, setNotifPerm] = useState(true)
  const [locPerm, setLocPerm] = useState(false)

  // Privacidade Mock State
  const [telemetry, setTelemetry] = useState(false)
  const [localHistory, setLocalHistory] = useState(true)

  // Voz Mock State
  const [selectedVoice, setSelectedVoice] = useState('auto')

  return (
    <>
      {/* SCREEN 1: Main Settings List */}
      {currentScreen === 'list' && (
        <div className="settings-mobile-container-view">
          <header className="settings-mobile-header">
            <button type="button" className="settings-mobile-header-btn" onClick={() => closeSettings()} title={t("common.back")} aria-label={t("settings.backToPrevious")}>
              <ChevronLeft size={20} />
            </button>
            <h1 className="settings-mobile-header-title">{t("settings.title")}</h1>
            <button type="button" className="settings-mobile-header-btn" onClick={() => alert('NexusLocal v1.0.0 (Local-First AI Server)')} title={t("settings.information")} aria-label={t("settings.information")}>
              <Info size={18} />
            </button>
          </header>

          <div className="settings-mobile-content">
            {/* User Profile Summary Card */}
            <button 
              type="button"
              className="settings-card-section settings-card-btn" 
              style={{ padding: '16px', display: 'flex', flexDirection: 'row', alignItems: 'center', gap: '14px', cursor: 'pointer' }}
              onClick={() => pushScreen('perfil')}
            >
              <span style={{
                width: '46px',
                height: '46px',
                borderRadius: '50%',
                background: 'var(--primary)',
                color: '#fff',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                fontSize: '18px',
                fontWeight: 'bold',
                flexShrink: 0
              }}>
                {displayName.charAt(0).toUpperCase()}
              </span>
              <span style={{ flex: 1, textAlign: 'left' }}>
                <span style={{ display: 'block', fontWeight: 600, fontSize: '15px', color: 'var(--ink)' }}>{displayName}</span>
                <span style={{ display: 'block', fontSize: '12px', color: 'var(--muted)', marginTop: '2px' }}>{t("settings.viewUpdateProfile")}</span>
              </span>
              <ChevronRight size={16} style={{ color: 'var(--muted)' }} />
            </button>

            {/* General Preferences Section */}
            <div className="settings-card-section">
              <h2 className="settings-card-section-title">{t("settings.appearancePrefs")}</h2>

              <button type="button" className="settings-list-item" onClick={() => { setActiveBottomSheet('uiLevel'); triggerHaptic() }}>
                <span className="settings-list-item-left">
                  <Sliders size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("settings.uiLevelTitle")}</span>
                    <span className="settings-list-item-subtitle">
                      {uiLevel === 'simple' ? t('settings.uiLevelSimpleTitle') : uiLevel === 'intermediate' ? t('settings.uiLevelIntermediateTitle') : t('settings.uiLevelAdvancedTitle')}
                    </span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>
              
              <button type="button" className="settings-list-item" onClick={() => { setActiveBottomSheet('theme'); triggerHaptic() }}>
                <span className="settings-list-item-left">
                  <Palette size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("settings.colorMode")}</span>
                    <span className="settings-list-item-subtitle">
                      {theme === 'system' ? t('settings.themeSystem') : theme === 'light' ? t('settings.themeLight') : t('settings.themeDark')}
                    </span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => { setActiveBottomSheet('font'); triggerHaptic() }}>
                <span className="settings-list-item-left">
                  <Type size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("settings.fontStyle")}</span>
                    <span className="settings-list-item-subtitle">
                      {chatFont === 'sans'
                        ? t('settings.fontSans')
                        : chatFont === 'serif'
                          ? t('settings.fontSerifShort')
                          : t('settings.fontMono')}
                    </span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => { setActiveBottomSheet('language'); triggerHaptic() }}>
                <span className="settings-list-item-left">
                  <Languages size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t('settings.language')}</span>
                    <span className="settings-list-item-subtitle">
                      {SUPPORTED_LOCALES.find(l => l.code === locale)?.nativeName || locale}
                    </span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <div className="toggle-row">
                <div className="toggle-row-info">
                  <span className="toggle-row-title">{t("settings.haptic")}</span>
                  <span className="toggle-row-desc">{t("settings.hapticDesc")}</span>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={hapticFeedback}
                  aria-label={t("settings.haptic")}
                  className={`toggle-btn ${hapticFeedback ? 'on' : 'off'}`}
                  onClick={() => handleToggleHaptic(!hapticFeedback)}
                >
                  {hapticFeedback ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                </button>
              </div>
            </div>

            {/* Model capabilities & Tools */}
            <div className="settings-card-section">
              <h2 className="settings-card-section-title">{t("settings.modelsAgents")}</h2>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('capacidades')}>
                <span className="settings-list-item-left">
                  <Sliders size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("settings.capabilities")}</span>
                    <span className="settings-list-item-subtitle">{t("settings.capabilitiesSub")}</span>
                  </span>
                </span>
                <span className="settings-list-item-right">
                  {activeModelsCount > 0 && <span className="settings-list-item-counter">{t('settings.activatedCount', { count: activeModelsCount })}</span>}
                  <ChevronRight size={16} />
                </span>
              </button>

              <button type="button" className="settings-list-item" onClick={() => { pushScreen('router'); triggerHaptic() }}>
                <span className="settings-list-item-left">
                  <Compass size={16} style={{ color: 'var(--primary)' }} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("autoRouter.title", { defaultValue: "Roteador Inteligente" })}</span>
                    <span className="settings-list-item-subtitle">{t("autoRouter.subtitle", { defaultValue: "Políticas de roteamento automático" })}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => { pushScreen('rankings'); triggerHaptic() }}>
                <span className="settings-list-item-left">
                  <Award size={16} style={{ color: 'var(--primary)' }} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("settings.modelRankings")}</span>
                    <span className="settings-list-item-subtitle">{t("settings.rankingsSub")}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('conectores')}>
                <span className="settings-list-item-left">
                  <Sparkles size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("settings.connectors")}</span>
                    <span className="settings-list-item-subtitle">{t("settings.connectorsSub")}</span>
                  </span>
                </span>
                <span className="settings-list-item-right">
                  {toolsCount > 0 && <span className="settings-list-item-counter">{t('settings.activeToolsCount', { count: toolsCount })}</span>}
                  <ChevronRight size={16} />
                </span>
              </button>

              {user?.role === 'admin' && (
                <button type="button" className="settings-list-item" onClick={() => pushScreen('usuarios')}>
                  <span className="settings-list-item-left">
                    <Users size={16} className="settings-list-item-icon" />
                    <span>
                      <span className="settings-list-item-label">{t("settings.manageUsers")}</span>
                      <span className="settings-list-item-subtitle">{t("settings.manageUsersSub")}</span>
                    </span>
                  </span>
                  <ChevronRight size={16} />
                </button>
              )}

              <button type="button" className="settings-list-item" onClick={() => { pushScreen('memory'); triggerHaptic() }}>
                <span className="settings-list-item-left">
                  <Brain size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("settings.memory")}</span>
                    <span className="settings-list-item-subtitle">Contexto pessoal e fatos aprendidos</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => { pushScreen('proactive'); triggerHaptic() }}>
                <span className="settings-list-item-left">
                  <Radar size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("proactive.settingsTitle")}</span>
                    <span className="settings-list-item-subtitle">{t("proactive.settingsMenuSub")}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>
            </div>

            {/* System Info & Permissions */}
            <div className="settings-card-section">
              <h2 className="settings-card-section-title">{t("settings.systemSecurity")}</h2>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('permissoes')}>
                <span className="settings-list-item-left">
                  <Smartphone size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">
                      {t('settings.permissions', { defaultValue: 'Permissões' })}
                      <span className="settings-coming-soon-badge">{t('settings.comingSoon', { defaultValue: 'Em breve' })}</span>
                    </span>
                    <span className="settings-list-item-subtitle">{t('settings.permissionsSub', { defaultValue: 'Microfone, câmera e notificações' })}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('privacy')}>
                <span className="settings-list-item-left">
                  <Shield size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">
                      {t('settings.privacyData', { defaultValue: 'Privacidade & Dados' })}
                      <span className="settings-coming-soon-badge">{t('settings.comingSoon', { defaultValue: 'Em breve' })}</span>
                    </span>
                    <span className="settings-list-item-subtitle">{t('settings.privacyDataSub', { defaultValue: 'Persistência e telemetria' })}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('shared_links')}>
                <span className="settings-list-item-left">
                  <Link2 size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">
                      {t('settings.sharedLinks', { defaultValue: 'Links Compartilhados' })}
                      <span className="settings-coming-soon-badge">{t('settings.comingSoon', { defaultValue: 'Em breve' })}</span>
                    </span>
                    <span className="settings-list-item-subtitle">{t('settings.sharedLinksSub', { defaultValue: 'Conversas públicas' })}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('cobranca')}>
                <span className="settings-list-item-left">
                  <CreditCard size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">
                      {t('settings.billing', { defaultValue: 'Cobrança' })}
                      <span className="settings-coming-soon-badge">{t('settings.comingSoon', { defaultValue: 'Em breve' })}</span>
                    </span>
                    <span className="settings-list-item-subtitle">{t('settings.billingSub', { defaultValue: 'Community Edition' })}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('voice')}>
                <span className="settings-list-item-left">
                  <Volume2 size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">
                      {t('settings.voiceSettings', { defaultValue: 'Leitura de Voz' })}
                    </span>
                    <span className="settings-list-item-subtitle">{t('settings.voiceSettingsSub', { defaultValue: 'Vozes TTS do chat' })}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>
            </div>

            {/* Logout Card */}
            <div className="settings-card-section">
              <button 
                type="button"
                className="settings-list-item settings-list-item-danger" 
                onClick={() => { triggerHaptic(25); logout() }}
              >
                <span className="settings-list-item-left">
                  <LogOut size={16} className="settings-list-item-icon" />
                  <span className="settings-list-item-label">Sair da Conta</span>
                </span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* SCREEN 2: Perfil Edit Screen */}
      {currentScreen === 'perfil' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.editProfile")} />
          <div className="settings-mobile-content">
            <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', margin: '16px 0', gap: '8px' }}>
              <div style={{
                width: '64px',
                height: '64px',
                borderRadius: '50%',
                background: 'var(--primary)',
                color: '#fff',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                fontSize: '24px',
                fontWeight: 'bold',
                border: '2px solid var(--hairline)'
              }}>
                {displayName.charAt(0).toUpperCase()}
              </div>
              <span style={{ fontSize: '13px', color: 'var(--muted)' }}>{t("settings.initialsHint")}</span>
            </div>

            <div className="settings-card-section" style={{ padding: '16px', gap: '14px' }}>
              <div>
                <label htmlFor="mobile-settings-full-name" style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', textTransform: 'uppercase', marginBottom: '6px' }}>{t("settings.fullName")}</label>
                <input 
                  id="mobile-settings-full-name"
                  type="text" 
                  value={tempFullName} 
                  onChange={(e) => setTempFullName(e.target.value)}
                  style={{ width: '100%', padding: '10px 12px', background: 'var(--surface-soft)', border: '1px solid var(--hairline)', borderRadius: 'var(--radius-md)', color: 'var(--ink)', fontSize: '14px' }}
                />
              </div>

              <div>
                <label htmlFor="mobile-settings-display-name" style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', textTransform: 'uppercase', marginBottom: '6px' }}>{t("settings.howToCall")}</label>
                <input 
                  id="mobile-settings-display-name"
                  type="text" 
                  value={tempDisplayName} 
                  onChange={(e) => setTempDisplayName(e.target.value)}
                  style={{ width: '100%', padding: '10px 12px', background: 'var(--surface-soft)', border: '1px solid var(--hairline)', borderRadius: 'var(--radius-md)', color: 'var(--ink)', fontSize: '14px' }}
                />
              </div>

              <div>
                <label htmlFor="mobile-settings-occupation" style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', textTransform: 'uppercase', marginBottom: '6px' }}>{t("settings.occupation")}</label>
                <select 
                  id="mobile-settings-occupation"
                  value={tempOccupation} 
                  onChange={(e) => setTempOccupation(e.target.value)}
                  style={{ width: '100%', padding: '10px 12px', background: 'var(--surface-soft)', border: '1px solid var(--hairline)', borderRadius: 'var(--radius-md)', color: 'var(--ink)', fontSize: '14px' }}
                >
                  <option value="">{t("common.select")}</option>
                  <option value="Desenvolvedor">{t("settings.occupationDev")}</option>
                  <option value="Designer">{t("settings.occupationDesigner")}</option>
                  <option value="Gerente">{t("settings.occupationManager")}</option>
                  <option value="Estudante">{t("settings.occupationStudent")}</option>
                  <option value="Outro">{t("settings.occupationOther")}</option>
                </select>
              </div>

              <div>
                <label htmlFor="mobile-settings-instructions" style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', textTransform: 'uppercase', marginBottom: '6px' }}>{t("settings.customInstructions")}</label>
                <textarea 
                  id="mobile-settings-instructions"
                  value={tempInstructions} 
                  onChange={(e) => setTempInstructions(e.target.value)}
                  placeholder={t("settings.instructionsPlaceholder")}
                  style={{ width: '100%', height: '100px', padding: '10px 12px', background: 'var(--surface-soft)', border: '1px solid var(--hairline)', borderRadius: 'var(--radius-md)', color: 'var(--ink)', fontSize: '14px', resize: 'none' }}
                />
              </div>
            </div>

            <div className="settings-card-section" style={{ padding: '16px' }}>
              <h4 style={{ fontWeight: 600, fontSize: '14px', color: 'var(--ink)', marginBottom: '4px' }}>{t("settings.accountActions")}</h4>
              <p style={{ fontSize: '12px', color: 'var(--muted)', marginBottom: '12px' }}>{t("settings.accountActionsDesc")}</p>
              <button 
                type="button"
                style={{ width: '100%', padding: '10px', background: 'rgba(198,69,69,0.08)', border: '1px solid var(--error)', borderRadius: 'var(--radius-md)', color: 'var(--error)', fontSize: '13px', fontWeight: 500 }}
                onClick={() => {
                  if (window.confirm(t('settings.deleteAccountConfirm'))) {
                    logout()
                  }
                }}
              >
                Excluir Conta
              </button>
            </div>
          </div>

          <div className="settings-mobile-sticky-footer">
            <button 
              type="button"
              className="settings-mobile-primary-btn" 
              onClick={handleUpdateProfile}
              disabled={profileSaved}
            >
              {profileSaved ? t('settings.profileUpdated') : t('settings.savePreferences')}
            </button>
          </div>
        </div>
      )}

      {/* SCREEN 3: Capacidades Screen */}
      {currentScreen === 'capacidades' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.capabilities")} />
          <div className="settings-mobile-content">
            <p style={{ fontSize: '13px', color: 'var(--muted)', padding: '0 4px', marginBottom: '8px' }}>
              {t('settings.capabilitiesDesc')}
            </p>

            <div className="settings-card-section">
              <button type="button" className="settings-list-item" onClick={() => pushScreen('cache_settings')}>
                <span className="settings-list-item-left">
                  <Database size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">{t("settings.smartCache")}</span>
                    <span className="settings-list-item-subtitle">{t("settings.cacheSettingsSub")}</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>
            </div>

            <div style={{ display: 'flex', gap: '8px', marginBottom: '4px' }}>
              <button
                type="button"
                className="save-btn"
                style={{ flex: 1, justifyContent: 'center', display: 'inline-flex', alignItems: 'center', gap: '6px' }}
                onClick={() => setShowCustomModal(true)}
              >
                <Plus size={14} aria-hidden="true" />
                {t('settings.addCustomProvider', { defaultValue: 'Novo provedor' })}
              </button>
              <button
                type="button"
                className="sync-btn"
                style={{ flex: 1, justifyContent: 'center' }}
                onClick={handleSyncAll}
                disabled={syncingAll || providers.every((p) => !p.has_key)}
              >
                {syncingAll ? t('common.syncing') : t('settings.syncAll')}
              </button>
            </div>

            {providers.some(p => p.is_custom) && (
              <>
                <h2 className="settings-card-section-title" style={{ marginTop: '12px' }}>
                  🔒 {t('settings.customProvidersSection', { defaultValue: 'Meus provedores privados' })}
                </h2>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
                  {providers.filter(p => p.is_custom).map(prov => (
                    <div key={prov.id} className="settings-card-section">
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '14px 16px', background: 'var(--surface-soft)', borderBottom: '1px solid var(--hairline)' }}>
                        <div style={{ minWidth: 0 }}>
                          <h4 style={{ fontSize: '14px', fontWeight: 600, color: 'var(--ink)', margin: 0 }}>{prov.name}</h4>
                          <span style={{ display: 'block', fontSize: '11.5px', color: 'var(--muted)', fontFamily: 'var(--font-mono)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: '200px' }}>
                            {prov.base_url}
                          </span>
                          <span className="tier-badge" style={{ marginTop: '6px', display: 'inline-flex', alignItems: 'center', gap: '4px' }}>
                            <Lock size={11} aria-hidden="true" />
                            {t('settings.customProviderPrivateBadge', { defaultValue: 'Privado' })}
                          </span>
                        </div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                          <button
                            type="button"
                            className="icon-btn"
                            onClick={() => handleDeleteCustomProvider(prov)}
                            aria-label={t('settings.customProviderDelete', { defaultValue: 'Excluir provedor' })}
                            title={t('settings.customProviderDelete', { defaultValue: 'Excluir provedor' })}
                          >
                            <Trash2 size={16} />
                          </button>
                          <button
                            type="button"
                            role="switch"
                            aria-checked={prov.enabled}
                            aria-label={prov.name}
                            className={`toggle-btn ${prov.enabled ? 'on' : 'off'}`}
                            onClick={() => toggleProvider(prov.id, !prov.enabled)}
                          >
                            {prov.enabled ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                          </button>
                        </div>
                      </div>
                      {prov.enabled && (
                        <div style={{ padding: '14px 16px', display: 'flex', flexDirection: 'column', gap: '12px' }}>
                          <button
                            type="button"
                            className="sync-btn"
                            style={{ width: '100%', justifyContent: 'center' }}
                            disabled={syncing[prov.id]}
                            onClick={() => handleSync(prov.id)}
                          >
                            {syncing[prov.id] ? t('common.syncing') : t('settings.syncModels')}
                          </button>
                          <div className="key-field" style={{ padding: 0, border: 'none' }}>
                            <label style={{ fontSize: '12px', color: 'var(--muted)', fontWeight: 600 }}>{t('settings.apiKey')}</label>
                            <div className="key-input-row" style={{ marginTop: '6px' }}>
                              <input
                                type={showKey[prov.id] ? 'text' : 'password'}
                                placeholder={prov.has_key ? '••••••••••••••••' : 'Cole sua chave aqui'}
                                value={keys[prov.id] ?? ''}
                                onChange={(e) => setKeys({ ...keys, [prov.id]: e.target.value })}
                                style={{ flex: 1, padding: '8px 12px', background: 'var(--surface-soft)', border: '1px solid var(--hairline)', borderRadius: 'var(--radius-sm)', color: 'var(--ink)', fontSize: '13px' }}
                              />
                              <button
                                type="button"
                                className={`save-btn ${saved[prov.id] ? 'saved' : ''}`}
                                onClick={() => saveKey(prov.id)}
                                disabled={!keys[prov.id]?.trim()}
                              >
                                {saved[prov.id] ? t('common.saved') : t('common.save')}
                              </button>
                            </div>
                          </div>
                          {prov.models.length > 0 && (
                            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                              {(showAllModels[prov.id] ? prov.models : prov.models.slice(0, 6)).map(model => (
                                <div
                                  key={model.id}
                                  style={{
                                    display: 'flex',
                                    alignItems: 'center',
                                    gap: '6px',
                                    padding: '4px 8px',
                                    background: model.enabled ? 'rgba(204,120,92,0.08)' : 'var(--surface-soft)',
                                    border: '1px solid',
                                    borderColor: model.enabled ? 'rgba(204,120,92,0.2)' : 'var(--hairline)',
                                    borderRadius: 'var(--radius-pill)',
                                    fontSize: '12px'
                                  }}
                                >
                                  <span style={{ color: model.enabled ? 'var(--ink)' : 'var(--muted)' }}>{model.display_name}</span>
                                  <button
                                    type="button"
                                    aria-pressed={model.enabled}
                                    aria-label={`${model.enabled ? t('common.deactivate') : t('common.activate')} ${model.display_name}`}
                                    onClick={() => toggleModel(model.id, !model.enabled)}
                                    style={{ display: 'flex', alignItems: 'center', color: model.enabled ? 'var(--primary)' : 'var(--muted)' }}
                                  >
                                    {model.enabled ? <ToggleRight size={18} /> : <ToggleLeft size={18} />}
                                  </button>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </>
            )}

            <h2 className="settings-card-section-title" style={{ marginTop: '12px' }}>🎁 Provedores Gratuitos/Testes</h2>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              {providers.filter(p => !p.is_custom && p.is_free).map(prov => {
                const apiKeyUrl = getProviderApiKeyUrl(prov.id)
                return (
                <div key={prov.id} className="settings-card-section">
                  <div style={{ display: 'flex', justifyContent: 'space-between', padding: '14px 16px', background: 'var(--surface-soft)', borderBottom: '1px solid var(--hairline)' }}>
                    <div>
                      <div className="provider-name-with-link">
                        <h4 style={{ fontSize: '14px', fontWeight: 600, color: 'var(--ink)', margin: 0 }}>{prov.name}</h4>
                        {apiKeyUrl && (
                          <a
                            href={apiKeyUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="provider-key-link"
                            title={t('settings.openApiKeyPage')}
                            aria-label={t('settings.openApiKeyPage')}
                          >
                            <ExternalLink size={15} />
                          </a>
                        )}
                      </div>
                      <span className="tier-badge free" style={{ marginTop: '6px' }} title={t("settings.offersFree")}>
                        <span className="tier-badge-dot" aria-hidden="true" />
                        <span className="tier-badge-label">{t("settings.offersFree")}</span>
                      </span>
                    </div>
                    <button 
                      type="button"
                      role="switch"
                      aria-checked={prov.enabled}
                      aria-label={prov.name}
                      className={`toggle-btn ${prov.enabled ? 'on' : 'off'}`}
                      onClick={() => toggleProvider(prov.id, !prov.enabled)}
                      title={prov.enabled ? t('common.active') : t('common.inactive')}
                    >
                      {prov.enabled ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                    </button>
                  </div>

                  {prov.enabled && (
                    <div style={{ padding: '14px 16px', display: 'flex', flexDirection: 'column', gap: '12px' }}>
                      {prov.has_key ? (
                        <button 
                          type="button"
                          className="sync-btn" 
                          style={{ width: '100%', justifyContent: 'center' }} 
                          disabled={syncing[prov.id]}
                          onClick={() => handleSync(prov.id)}
                        >
                          {syncing[prov.id] ? t('common.syncing') : t('settings.syncModels')}
                        </button>
                      ) : apiKeyUrl ? (
                        <a
                          href={apiKeyUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="sync-btn get-key-btn"
                          style={{ width: '100%', justifyContent: 'center' }}
                        >
                          {t('settings.getApiKey')}
                        </a>
                      ) : null}
                      
                      <div className="key-field" style={{ padding: 0, border: 'none' }}>
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px' }}>
                          <label style={{ fontSize: '12px', color: 'var(--muted)', fontWeight: 600 }}>{t("settings.apiKey")}</label>
                        </div>
                        <div className="key-input-row" style={{ marginTop: '6px' }}>
                          <input 
                            type={showKey[prov.id] ? 'text' : 'password'}
                            placeholder={prov.has_key ? '••••••••••••••••' : (prov.is_shared ? 'Usando chave compartilhada' : 'Cole sua chave aqui')}
                            value={keys[prov.id] ?? ''}
                            onChange={(e) => setKeys({ ...keys, [prov.id]: e.target.value })}
                            style={{ flex: 1, padding: '8px 12px', background: 'var(--surface-soft)', border: '1px solid var(--hairline)', borderRadius: 'var(--radius-sm)', color: 'var(--ink)', fontSize: '13px' }}
                          />
                          <button 
                            type="button"
                            className={`save-btn ${saved[prov.id] ? 'saved' : ''}`}
                            onClick={() => saveKey(prov.id)}
                            disabled={!keys[prov.id]?.trim()}
                          >
                            {saved[prov.id] ? t('common.saved') : t('common.save')}
                          </button>
                        </div>
                        {prov.is_shared && (
                          <span style={{ fontSize: '12px', color: 'var(--primary)', marginTop: '4px', display: 'block' }}>
                            Usando chave compartilhada do administrador
                          </span>
                        )}
                        {user?.role === 'admin' && prov.share_admin_key && (
                          <span style={{ fontSize: '12px', color: 'var(--primary)', marginTop: '4px', display: 'block' }}>
                            {t('settings.sharingThisKey', { defaultValue: 'Chave deste provedor compartilhada com outros usuários' })}
                          </span>
                        )}
                      </div>

                      {/* Models List */}
                      <div style={{ marginTop: '6px' }}>
                        <label style={{ fontSize: '12px', color: 'var(--muted)', fontWeight: 600, display: 'block', marginBottom: '8px' }}>{t("settings.enabledModels")}</label>
                        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                          {(showAllModels[prov.id] ? prov.models : prov.models.slice(0, 6)).map(model => (
                            <div 
                              key={model.id} 
                              style={{ 
                                display: 'flex', 
                                alignItems: 'center', 
                                gap: '6px', 
                                padding: '4px 8px', 
                                background: model.enabled ? 'rgba(204,120,92,0.08)' : 'var(--surface-soft)', 
                                border: '1px solid',
                                borderColor: model.enabled ? 'rgba(204,120,92,0.2)' : 'var(--hairline)',
                                borderRadius: 'var(--radius-pill)',
                                fontSize: '12px'
                              }}
                            >
                              <span style={{ color: model.enabled ? 'var(--ink)' : 'var(--muted)', display: 'inline-flex', alignItems: 'center', gap: '3px' }}>
                                {model.display_name}
                                {model.confirmed_free && (
                                  <span style={{ color: 'var(--cyan)', fontSize: '12px' }} title="Confirmado Free">✓</span>
                                )}
                              </span>
                              <button 
                                type="button"
                                aria-pressed={model.enabled}
                                aria-label={`${model.enabled ? t('common.deactivate') : t('common.activate')} ${model.display_name}`}
                                onClick={() => toggleModel(model.id, !model.enabled)} 
                                title={model.enabled ? 'Desativar' : 'Ativar'}
                                style={{
                                  display: 'flex',
                                  alignItems: 'center',
                                  color: model.enabled ? 'var(--primary)' : 'var(--muted)'
                                }}
                              >
                                {model.enabled ? <ToggleRight size={18} /> : <ToggleLeft size={18} />}
                              </button>
                            </div>
                          ))}
                        </div>
                        {prov.models.length > 6 && (
                          <button
                            type="button"
                            onClick={() => setShowAllModels(prev => ({ ...prev, [prov.id]: !prev[prov.id] }))}
                            style={{
                              width: '100%',
                              padding: '6px 12px',
                              marginTop: '8px',
                              borderRadius: 'var(--radius-sm)',
                              border: '1px solid var(--hairline)',
                              background: 'var(--surface-soft)',
                              color: 'var(--primary)',
                              fontSize: '12px',
                              fontWeight: 500,
                              cursor: 'pointer',
                              textAlign: 'center'
                            }}
                          >
                            {showAllModels[prov.id] ? 'Mostrar menos' : `Mostrar todos (${prov.models.length})`}
                          </button>
                        )}
                      </div>
                    </div>
                  )}
                </div>
                )
              })}
            </div>

            <h2 className="settings-card-section-title" style={{ marginTop: '12px' }}>💎 Provedores Pagos</h2>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              {providers.filter(p => !p.is_custom && !p.is_free).map(prov => {
                const apiKeyUrl = getProviderApiKeyUrl(prov.id)
                return (
                <div key={prov.id} className="settings-card-section">
                  <div style={{ display: 'flex', justifyContent: 'space-between', padding: '14px 16px', background: 'var(--surface-soft)', borderBottom: '1px solid var(--hairline)' }}>
                    <div>
                      <div className="provider-name-with-link">
                        <h4 style={{ fontSize: '14px', fontWeight: 600, color: 'var(--ink)', margin: 0 }}>{prov.name}</h4>
                        {apiKeyUrl && (
                          <a
                            href={apiKeyUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="provider-key-link"
                            title={t('settings.openApiKeyPage')}
                            aria-label={t('settings.openApiKeyPage')}
                          >
                            <ExternalLink size={15} />
                          </a>
                        )}
                      </div>
                      <span className="tier-badge paid" style={{ marginTop: '6px', display: 'inline-block' }}>{t("settings.paidOnly")}</span>
                    </div>
                    <button 
                      type="button"
                      role="switch"
                      aria-checked={prov.enabled}
                      aria-label={prov.name}
                      className={`toggle-btn ${prov.enabled ? 'on' : 'off'}`}
                      onClick={() => toggleProvider(prov.id, !prov.enabled)}
                    >
                      {prov.enabled ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                    </button>
                  </div>

                  {prov.enabled && (
                    <div style={{ padding: '14px 16px', display: 'flex', flexDirection: 'column', gap: '12px' }}>
                      {prov.has_key ? (
                        <button 
                          type="button"
                          className="sync-btn" 
                          style={{ width: '100%', justifyContent: 'center' }} 
                          disabled={syncing[prov.id]}
                          onClick={() => handleSync(prov.id)}
                        >
                          {syncing[prov.id] ? t('common.syncing') : t('settings.syncModels')}
                        </button>
                      ) : apiKeyUrl ? (
                        <a
                          href={apiKeyUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="sync-btn get-key-btn"
                          style={{ width: '100%', justifyContent: 'center' }}
                        >
                          {t('settings.getApiKey')}
                        </a>
                      ) : null}
                      
                      <div className="key-field" style={{ padding: 0, border: 'none' }}>
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px' }}>
                          <label style={{ fontSize: '12px', color: 'var(--muted)', fontWeight: 600 }}>{t("settings.apiKey")}</label>
                        </div>
                        <div className="key-input-row" style={{ marginTop: '6px' }}>
                          <input 
                            type={showKey[prov.id] ? 'text' : 'password'}
                            placeholder={prov.has_key ? '••••••••••••••••' : 'Cole sua chave aqui'}
                            value={keys[prov.id] ?? ''}
                            onChange={(e) => setKeys({ ...keys, [prov.id]: e.target.value })}
                            style={{ flex: 1, padding: '8px 12px', background: 'var(--surface-soft)', border: '1px solid var(--hairline)', borderRadius: 'var(--radius-sm)', color: 'var(--ink)', fontSize: '13px' }}
                          />
                          <button 
                            type="button"
                            className={`save-btn ${saved[prov.id] ? 'saved' : ''}`}
                            onClick={() => saveKey(prov.id)}
                            disabled={!keys[prov.id]?.trim()}
                          >
                            {saved[prov.id] ? t('common.saved') : t('common.save')}
                          </button>
                        </div>
                        {user?.role === 'admin' && prov.share_admin_key && (
                          <span style={{ fontSize: '12px', color: 'var(--primary)', marginTop: '4px', display: 'block' }}>
                            {t('settings.sharingThisKey', { defaultValue: 'Chave deste provedor compartilhada com outros usuários' })}
                          </span>
                        )}
                      </div>

                      {/* Models List */}
                      <div style={{ marginTop: '6px' }}>
                        <label style={{ fontSize: '12px', color: 'var(--muted)', fontWeight: 600, display: 'block', marginBottom: '8px' }}>{t("settings.enabledModels")}</label>
                        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                          {(showAllModels[prov.id] ? prov.models : prov.models.slice(0, 6)).map(model => (
                            <div 
                              key={model.id} 
                              style={{ 
                                display: 'flex', 
                                alignItems: 'center', 
                                gap: '6px', 
                                padding: '4px 8px', 
                                background: model.enabled ? 'rgba(204,120,92,0.08)' : 'var(--surface-soft)', 
                                border: '1px solid',
                                borderColor: model.enabled ? 'rgba(204,120,92,0.2)' : 'var(--hairline)',
                                borderRadius: 'var(--radius-pill)',
                                fontSize: '12px'
                              }}
                            >
                              <span style={{ color: model.enabled ? 'var(--ink)' : 'var(--muted)' }}>{model.display_name}</span>
                              <button 
                                type="button"
                                aria-pressed={model.enabled}
                                aria-label={`${model.enabled ? t('common.deactivate') : t('common.activate')} ${model.display_name}`}
                                onClick={() => toggleModel(model.id, !model.enabled)} 
                                style={{ display: 'flex', alignItems: 'center', color: model.enabled ? 'var(--primary)' : 'var(--muted)' }}
                              >
                                {model.enabled ? <ToggleRight size={18} /> : <ToggleLeft size={18} />}
                              </button>
                            </div>
                          ))}
                        </div>
                        {prov.models.length > 6 && (
                          <button
                            type="button"
                            onClick={() => setShowAllModels(prev => ({ ...prev, [prov.id]: !prev[prov.id] }))}
                            style={{
                              width: '100%',
                              padding: '6px 12px',
                              marginTop: '8px',
                              borderRadius: 'var(--radius-sm)',
                              border: '1px solid var(--hairline)',
                              background: 'var(--surface-soft)',
                              color: 'var(--primary)',
                              fontSize: '12px',
                              fontWeight: 500,
                              cursor: 'pointer',
                              textAlign: 'center'
                            }}
                          >
                            {showAllModels[prov.id] ? 'Mostrar menos' : `Mostrar todos (${prov.models.length})`}
                          </button>
                        )}
                      </div>
                    </div>
                  )}
                </div>
                )
              })}
            </div>
          </div>
        </div>
      )}

      {/* SCREEN 4: Cache Settings Screen */}
      {currentScreen === 'cache_settings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.smartCache")} />
          <div className="settings-mobile-content">
            <CachePanel />
          </div>
        </div>
      )}

      {/* SCREEN 5: Conectores (Ferramentas) Screen */}
      {currentScreen === 'conectores' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.connectorsShort")} />
          <div className="settings-mobile-content">
            <p style={{ fontSize: '13px', color: 'var(--muted)', padding: '0 4px', marginBottom: '8px' }}>
              Gerencie conectores e agentes especiais de prompt, roteamento inteligente e busca externa.
            </p>

            <div className="settings-card-section">
              <button type="button" className="settings-list-item" onClick={() => pushScreen('enhancer_settings')}>
                <span className="settings-list-item-left">
                  <Sparkles size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">Melhorador de Prompt</span>
                    <span className="settings-list-item-subtitle">Otimização automática de prompts do usuário</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('fusion_settings')}>
                <span className="settings-list-item-left">
                  <Sliders size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">Modo Fusion</span>
                    <span className="settings-list-item-subtitle">Execução paralela com modelo consolidador Juiz</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('vision_relay_settings')}>
                <span className="settings-list-item-left">
                  <Monitor size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">Vision Relay</span>
                    <span className="settings-list-item-subtitle">Roteador para leitura de imagens sem visão nativa</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('image_gen_settings')}>
                <span className="settings-list-item-left">
                  <ImageIcon size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">Geração de Imagens</span>
                    <span className="settings-list-item-subtitle">Flux 1 Schnell via Cloudflare Workers AI</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('web_search_settings')}>
                <span className="settings-list-item-left">
                  <Info size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">Busca Web</span>
                    <span className="settings-list-item-subtitle">Conexão à internet via DuckDuckGo ou Brave Search</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('free_registry_settings')}>
                <span className="settings-list-item-left">
                  <Database size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">Free Registry</span>
                    <span className="settings-list-item-subtitle">Sincronização da base e thresholds de failover</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>

              <button type="button" className="settings-list-item" onClick={() => pushScreen('ranking_weights_settings')}>
                <span className="settings-list-item-left">
                  <Sliders size={16} className="settings-list-item-icon" />
                  <span>
                    <span className="settings-list-item-label">Calibração de Score</span>
                    <span className="settings-list-item-subtitle">Ajustar pesos de qualidade, popularidade e uso</span>
                  </span>
                </span>
                <ChevronRight size={16} />
              </button>
            </div>
          </div>
        </div>
      )}

      {/* SCREEN 6-9: Specific Tools Sub-screens */}
      {currentScreen === 'enhancer_settings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.enhancer")} />
          <div className="settings-mobile-content">
            <EnhancerSettings />
          </div>
        </div>
      )}

      {currentScreen === 'fusion_settings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.fusionMode")} />
          <div className="settings-mobile-content">
            <FusionSettings />
          </div>
        </div>
      )}

      {currentScreen === 'vision_relay_settings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.visionRelay")} />
          <div className="settings-mobile-content">
            <VisionRelaySettings />
          </div>
        </div>
      )}

      {currentScreen === 'image_gen_settings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("toolsSettings.imageGenTitle", { defaultValue: "Geração de Imagens" })} />
          <div className="settings-mobile-content">
            <ImageGenSettings />
          </div>
        </div>
      )}

      {currentScreen === 'web_search_settings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.webSearch")} />
          <div className="settings-mobile-content">
            <WebSearchSettings />
          </div>
        </div>
      )}

      {currentScreen === 'free_registry_settings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.freeRegistry")} />
          <div className="settings-mobile-content">
            <FreeRegistrySettings />
          </div>
        </div>
      )}

      {currentScreen === 'ranking_weights_settings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.scoreCalibration")} />
          <div className="settings-mobile-content">
            <RankingWeightsSettings />
          </div>
        </div>
      )}

      {currentScreen === 'rankings' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.modelRankings")} />
          <div className="settings-mobile-content" style={{ padding: '16px 8px calc(80px + env(safe-area-inset-bottom)) 8px' }}>
            <RankingsView />
          </div>
        </div>
      )}

      {/* SCREEN 10: Users Manager Screen */}
      {currentScreen === 'usuarios' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.users")} />
          <div className="settings-mobile-content">
            <h4 style={{ fontWeight: 600, fontSize: '15px', color: 'var(--ink)' }}>{t("settings.registeredUsers")}</h4>
            <p style={{ fontSize: '12px', color: 'var(--muted)' }}>Controle de acessos do servidor</p>
            {canShowRegisterUserButton(user?.role) && (
              <CreateFamilyUser onCreated={fetchUsers} />
            )}

            {loadingUsers ? (
              <div style={{ color: 'var(--muted)', textAlign: 'center', padding: '30px' }}>{t("settings.loadingUsers")}</div>
            ) : userError ? (
              <div className="login-error">{userError}</div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', marginTop: '12px' }}>
                {usersList.map((u) => (
                  <div 
                    key={u.id} 
                    className="settings-card-section" 
                    style={{ 
                      padding: '14px', 
                      gap: '8px', 
                      background: u.id === user?.id ? 'rgba(204,120,92,0.03)' : undefined,
                      borderColor: u.id === user?.id ? 'rgba(204,120,92,0.15)' : undefined
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                        <span className="user-td-avatar" style={{ width: '32px', height: '32px', fontSize: '13px', display: 'flex', alignItems: 'center', justifyContent: 'center', background: 'var(--surface-soft)', border: '1px solid var(--hairline)', borderRadius: '50%', color: 'var(--primary)', fontWeight: 'bold' }}>
                          {u.username.charAt(0).toUpperCase()}
                        </span>
                        <div>
                          <strong style={{ fontSize: '14px', color: 'var(--ink)' }}>
                            {u.username}
                          </strong>
                          {u.id === user?.id && <span className="badge-you" style={{ marginLeft: '6px' }}>Você</span>}
                        </div>
                      </div>
                      <span className={`role-tag role-${u.role}`} style={{ fontSize: '12px' }}>
                        {u.role === 'admin' ? t('common.admin') : t('common.user')}
                      </span>
                    </div>

                    <div style={{ fontSize: '12.5px', color: 'var(--body)', marginTop: '4px', display: 'flex', flexDirection: 'column', gap: '3px' }}>
                      <div>Email: {u.email || '-'}</div>
                      <div>Telefone: {u.phone || '-'}</div>
                      <div style={{ fontSize: '12px', color: 'var(--muted)', marginTop: '4px' }}>
                        Cadastrado em: {u.created_at ? new Date(u.created_at).toLocaleDateString('pt-BR') : '-'}
                      </div>
                    </div>

                    {u.id !== user?.id && (
                      <FamilyUserKeys userId={u.id} providers={providers} />
                    )}
                    {u.id !== user?.id && (
                      <button 
                        type="button"
                        className="user-delete-btn" 
                        style={{ alignSelf: 'flex-end', border: '1px solid var(--hairline)', padding: '6px 12px', background: 'rgba(198,69,69,0.05)', fontSize: '12px', width: 'auto', display: 'inline-flex', gap: '6px', marginTop: '6px' }}
                        onClick={() => handleDeleteUser(u.id, u.username)}
                        aria-label={t('settings.deleteUserTitle')}
                      >
                        <Trash2 size={13} />
                        Excluir Usuário
                      </button>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* SCREEN 11: Cobrança Screen */}
      {currentScreen === 'cobranca' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.billing")} />
          <div className="settings-mobile-content">
            <div className="settings-card-section" style={{ padding: '20px', gap: '16px' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <div>
                  <h4 style={{ fontWeight: 600, color: 'var(--ink)' }}>Plano Atual</h4>
                  <p style={{ fontSize: '12px', color: 'var(--muted)', marginTop: '2px' }}>NexusLocal Community Edition</p>
                </div>
                <span className="tier-badge free" title="Gratuito">
                  <span className="tier-badge-dot" aria-hidden="true" />
                  <span className="tier-badge-label">Gratuito</span>
                </span>
              </div>
              <div style={{ borderTop: '1px solid var(--hairline)', paddingTop: '16px' }}>
                <h4 style={{ fontWeight: 500, fontSize: '13px', color: 'var(--muted)', marginBottom: '8px' }}>Métricas de Uso Local</h4>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '13px' }}>
                    <span>Tokens Processados</span>
                    <strong style={{ color: 'var(--ink)' }}>2.4M</strong>
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '13px' }}>
                    <span>Economia Estimada (Semantic Cache)</span>
                    <strong style={{ color: 'var(--primary)' }}>$ 38.40</strong>
                  </div>
                </div>
              </div>
            </div>
            
            <div className="settings-card-section" style={{ padding: '20px', background: 'linear-gradient(135deg, rgba(204,120,92,0.12), rgba(204,120,92,0.03))', border: '1px solid rgba(204,120,92,0.2)', gap: '12px' }}>
              <h4 style={{ color: 'var(--primary)', fontWeight: 600 }}>Fazer upgrade para NexusLocal Pro</h4>
              <p style={{ fontSize: '12.5px', color: 'var(--body)', lineHeight: '1.5' }}>
                Obtenha suporte a multiplas instâncias, sincronização em nuvem segura, logs avançados e maior performance de cache distribuído.
              </p>
              <button type="button" className="settings-mobile-primary-btn" onClick={() => alert(t('settings.proInterest'))}>
                Upgrade para Pro
              </button>
            </div>
          </div>
        </div>
      )}

      {/* SCREEN 12: Permissões Screen */}
      {currentScreen === 'permissoes' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.permissions")} />
          <div className="settings-mobile-content">
            <div className="settings-coming-soon-banner">{t('settings.comingSoonPreview', { defaultValue: 'Prévia: esta seção ainda não afeta o sistema.' })}</div>
            <p style={{ fontSize: '13px', color: 'var(--muted)', marginBottom: '12px', padding: '0 4px' }}>
              {t('settings.permissionsDesc')}
            </p>
            <div className="settings-card-section">
              <div className="toggle-row">
                <div className="toggle-row-info">
                  <span className="toggle-row-title">Microfone</span>
                  <span className="toggle-row-desc">Permitir entrada de voz para transcrição de mensagens e prompts falados.</span>
                </div>
                <button type="button" role="switch" aria-checked={micPerm} aria-label="Microfone" className={`toggle-btn ${micPerm ? 'on' : 'off'}`} onClick={() => setMicPerm(!micPerm)}>
                  {micPerm ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                </button>
              </div>
              <div className="toggle-row">
                <div className="toggle-row-info">
                  <span className="toggle-row-title">Câmera</span>
                  <span className="toggle-row-desc">Permitir tirar fotos diretamente do chat para análise com modelos visuais.</span>
                </div>
                <button type="button" role="switch" aria-checked={camPerm} aria-label="Câmera" className={`toggle-btn ${camPerm ? 'on' : 'off'}`} onClick={() => setCamPerm(!camPerm)}>
                  {camPerm ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                </button>
              </div>
              <div className="toggle-row">
                <div className="toggle-row-info">
                  <span className="toggle-row-title">Notificações Push</span>
                  <span className="toggle-row-desc">Avisar quando execuções de agentes em segundo plano ou consolidações forem concluídas.</span>
                </div>
                <button type="button" role="switch" aria-checked={notifPerm} aria-label="Notificações Push" className={`toggle-btn ${notifPerm ? 'on' : 'off'}`} onClick={() => setNotifPerm(!notifPerm)}>
                  {notifPerm ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                </button>
              </div>
              <div className="toggle-row">
                <div className="toggle-row-info">
                  <span className="toggle-row-title">Serviços de Localização</span>
                  <span className="toggle-row-desc">Usar geolocalização sutil para refinar buscas web com contexto de relevância regional.</span>
                </div>
                <button type="button" role="switch" aria-checked={locPerm} aria-label="Serviços de Localização" className={`toggle-btn ${locPerm ? 'on' : 'off'}`} onClick={() => setLocPerm(!locPerm)}>
                  {locPerm ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* SCREEN 13: Privacidade Screen */}
      {currentScreen === 'privacy' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.privacy")} />
          <div className="settings-mobile-content">
            <div className="settings-card-section">
              <div className="toggle-row">
                <div className="toggle-row-info">
                  <span className="toggle-row-title">Telemetria Anônima</span>
                  <span className="toggle-row-desc">Compartilhar relatórios de erros totalmente limpos de dados sensíveis para ajudar a melhorar o app.</span>
                </div>
                <button type="button" role="switch" aria-checked={telemetry} aria-label="Telemetria Anônima" className={`toggle-btn ${telemetry ? 'on' : 'off'}`} onClick={() => setTelemetry(!telemetry)}>
                  {telemetry ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                </button>
              </div>
              <div className="toggle-row">
                <div className="toggle-row-info">
                  <span className="toggle-row-title">Persistir Histórico Local</span>
                  <span className="toggle-row-desc">Guardar conversas e artefatos apenas na base de dados SQLite local deste servidor.</span>
                </div>
                <button type="button" role="switch" aria-checked={localHistory} aria-label="Persistir Histórico Local" className={`toggle-btn ${localHistory ? 'on' : 'off'}`} onClick={() => setLocalHistory(!localHistory)}>
                  {localHistory ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
                </button>
              </div>
            </div>
            
            <div className="settings-card-section" style={{ padding: '16px', gap: '12px' }}>
              <h4 style={{ fontWeight: 600, fontSize: '14px', color: 'var(--ink)' }}>Segurança dos Dados</h4>
              <p style={{ fontSize: '12px', color: 'var(--muted)', lineHeight: '1.5' }}>
                Suas chaves de API de provedores de IA são encriptadas antes de serem salvas no banco de dados e nunca são compartilhadas com terceiros.
              </p>
              <button 
                type="button"
                style={{ padding: '10px 14px', border: '1px solid var(--hairline)', borderRadius: 'var(--radius-md)', fontSize: '13px', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '6px', cursor: 'pointer', color: 'var(--error)', background: 'rgba(198,69,69,0.05)', marginTop: '8px' }}
                onClick={() => {
                  if (window.confirm(t('settings.clearCacheConfirm'))) {
                    localStorage.clear()
                    window.location.reload()
                  }
                }}
              >
                <Trash size={14} />
                Limpar todos os dados locais (localStorage)
              </button>
            </div>
          </div>
        </div>
      )}

      {/* SCREEN 14: Shared Links Screen */}
      {currentScreen === 'shared_links' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.sharedLinks")} />
          <div className="settings-mobile-content" style={{ display: 'flex', flexDirection: 'column', justifyContent: 'center', alignItems: 'center', minHeight: '60vh', gap: '16px' }}>
            <Link2 size={36} style={{ color: 'var(--muted)', opacity: 0.5 }} />
            <div style={{ textAlign: 'center' }}>
              <h4 style={{ fontWeight: 600, color: 'var(--ink)', marginBottom: '4px' }}>Nenhum link público</h4>
              <p style={{ fontSize: '12.5px', color: 'var(--muted)', maxWidth: '250px', lineHeight: '1.5' }}>
                Qualquer chat ou artefato que você compartilhar gerará um link público que aparecerá listado aqui.
              </p>
            </div>
          </div>
        </div>
      )}

      {/* SCREEN 15: Voz Screen */}
      {currentScreen === 'voice' && (
        <div className="settings-mobile-container-view">
          <Header title={t("settings.voiceSettings")} />
          <div className="settings-mobile-content">
            <p style={{ fontSize: '13px', color: 'var(--muted)', marginBottom: '12px', padding: '0 4px' }}>
              {t('settings.voiceSettingsSub', { defaultValue: 'Vozes TTS do chat' })}. Edge TTS, sem chave.
            </p>
            <div className="settings-card-section">
              {[
                { id: 'antonio', name: 'Antonio' },
                { id: 'francisca', name: 'Francisca' },
                { id: 'thalita', name: 'Thalita' },
              ].map((v) => (
                <button
                  key={v.id}
                  type="button"
                  aria-pressed={tts.voice === v.id}
                  className="settings-list-item"
                  onClick={() => { saveTtsPrefs({ voice: v.id }).catch(() => {}); triggerHaptic(10) }}
                  style={{ background: tts.voice === v.id ? 'rgba(204,120,92,0.05)' : undefined }}
                >
                  <span style={{ fontSize: '13.5px', color: tts.voice === v.id ? 'var(--primary)' : 'var(--ink)', fontWeight: tts.voice === v.id ? 600 : 500 }}>
                    {v.name}
                  </span>
                  {tts.voice === v.id && <Check size={16} style={{ color: 'var(--primary)' }} />}
                </button>
              ))}
            </div>
            <div className="settings-card-section" style={{ marginTop: '12px' }}>
              <button
                type="button"
                role="switch"
                aria-checked={tts.auto}
                className="settings-list-item"
                onClick={() => { saveTtsPrefs({ auto: !tts.auto }).catch(() => {}); triggerHaptic(10) }}
              >
                <span>
                  <span className="settings-list-item-label">{t('settings.voiceAuto')}</span>
                  <span className="settings-list-item-subtitle">{t('settings.voiceAutoSub')}</span>
                </span>
                <span style={{ color: tts.auto ? 'var(--primary)' : 'var(--muted)', fontSize: '13px', fontWeight: 600 }}>
                  {tts.auto ? 'Ligada' : 'Desligada'}
                </span>
              </button>
            </div>
            <button
              type="button"
              className="register-user-btn"
              style={{ marginTop: '16px' }}
              onClick={() => { playSpeech('preview', 'Esta é a voz do Nexus Local.', tts.voice).catch(() => {}) }}
            >
              {t('settings.voicePreview')}
            </button>
          </div>
        </div>
      )}

      {/* SCREEN 16: Memória Adaptativa Screen */}
      {currentScreen === 'memory' && (
        <div className="settings-mobile-container-view">
          <Header title="Memória Adaptativa" />
          <div className="settings-mobile-content" style={{ padding: '16px' }}>
            <UserMemoryPanel />
          </div>
        </div>
      )}

      {/* SCREEN 17: Roteador Inteligente Screen */}
      {currentScreen === 'router' && (
        <div className="settings-mobile-container-view">
          <Header title={t("autoRouter.title", { defaultValue: "Roteador Inteligente" })} />
          <div className="settings-mobile-content" style={{ padding: '16px' }}>
            <AutoRouterSettings />
          </div>
        </div>
      )}


      {/* ─────────────────────────────────────────────────────────────────────────────
         BOTTOM SHEETS FOR QUICK SELECT preference rows
         ───────────────────────────────────────────────────────────────────────────── */}

      {/* Mobile Settings Bottom Sheets */}
      <ModalDialog
        open={activeBottomSheet !== null}
        onClose={() => setActiveBottomSheet(null)}
        closedBy="any"
        className="nl-dialog-sheet"
        ariaLabel={
          activeBottomSheet === 'theme'
            ? t('settings.colorMode')
            : activeBottomSheet === 'language'
            ? t('settings.languageTitle')
            : activeBottomSheet === 'font'
            ? t('settings.fontStyleChat')
            : t('settings.uiLevelTitle')
        }
      >
        <div className="bottom-sheet-container">
          {activeBottomSheet === 'theme' && (
            <>
              <div className="bottom-sheet-header">
                <span className="bottom-sheet-title">{t("settings.colorMode")}</span>
                <button
                  type="button"
                  className="bottom-sheet-close-btn"
                  style={{ padding: '6px', borderRadius: '50%', background: 'var(--surface-soft)' }}
                  onClick={() => setActiveBottomSheet(null)}
                  aria-label={t('common.close')}
                >
                  <X size={16} />
                </button>
              </div>
              <div className="bottom-sheet-options">
                {[
                  { id: 'system' as const, label: t('settings.themeDevice'), icon: <Monitor size={16} /> },
                  { id: 'light' as const, label: t('settings.themeLight'), icon: <Sun size={16} /> },
                  { id: 'dark' as const, label: t('settings.themeDark'), icon: <Moon size={16} /> }
                ].map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    className={`bottom-sheet-option ${theme === opt.id ? 'active' : ''}`}
                    onClick={() => {
                      setTheme(opt.id)
                      triggerHaptic(15)
                      setActiveBottomSheet(null)
                    }}
                  >
                    <span className="bottom-sheet-option-left">
                      {opt.icon}
                      <span>{opt.label}</span>
                    </span>
                    {theme === opt.id && <Check size={16} />}
                  </button>
                ))}
              </div>
            </>
          )}

          {activeBottomSheet === 'language' && (
            <>
              <div className="bottom-sheet-header">
                <span className="bottom-sheet-title">{t('settings.languageTitle')}</span>
                <button
                  type="button"
                  className="bottom-sheet-close-btn"
                  style={{ padding: '6px', borderRadius: '50%', background: 'var(--surface-soft)' }}
                  onClick={() => setActiveBottomSheet(null)}
                  aria-label={t('common.close')}
                >
                  <X size={16} />
                </button>
              </div>
              <div className="bottom-sheet-options">
                {SUPPORTED_LOCALES.map((opt) => (
                  <button
                    key={opt.code}
                    type="button"
                    className={`bottom-sheet-option ${locale === opt.code ? 'active' : ''}`}
                    onClick={() => {
                      handleLocaleChange(opt.code)
                      triggerHaptic(15)
                      setActiveBottomSheet(null)
                    }}
                  >
                    <span className="bottom-sheet-option-left">
                      <Languages size={16} />
                      <span>{opt.nativeName}</span>
                    </span>
                    {locale === opt.code && <Check size={16} />}
                  </button>
                ))}
              </div>
            </>
          )}

          {activeBottomSheet === 'font' && (
            <>
              <div className="bottom-sheet-header">
                <span className="bottom-sheet-title">{t("settings.fontStyleChat")}</span>
                <button
                  type="button"
                  className="bottom-sheet-close-btn"
                  style={{ padding: '6px', borderRadius: '50%', background: 'var(--surface-soft)' }}
                  onClick={() => setActiveBottomSheet(null)}
                  aria-label={t('common.close')}
                >
                  <X size={16} />
                </button>
              </div>
              <div className="bottom-sheet-options">
                {[
                  { id: 'sans' as const, label: t('settings.fontSans') },
                  { id: 'serif' as const, label: t('settings.fontSerif') },
                  { id: 'mono' as const, label: t('settings.fontMono') },
                ].map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    className={`bottom-sheet-option ${chatFont === opt.id ? 'active' : ''}`}
                    onClick={() => {
                      setChatFont(opt.id)
                      triggerHaptic(15)
                      setActiveBottomSheet(null)
                    }}
                  >
                    <span className="bottom-sheet-option-left">
                      <Type size={16} />
                      <span style={{ fontFamily: opt.id === 'sans' ? 'var(--font-body)' : opt.id === 'serif' ? 'var(--font-serif)' : 'var(--font-mono)' }}>
                        {opt.label}
                      </span>
                    </span>
                    {chatFont === opt.id && <Check size={16} />}
                  </button>
                ))}
              </div>
            </>
          )}

          {activeBottomSheet === 'uiLevel' && (
            <>
              <div className="bottom-sheet-header">
                <span className="bottom-sheet-title">{t('settings.uiLevelTitle')}</span>
                <button
                  type="button"
                  className="bottom-sheet-close-btn"
                  style={{ padding: '6px', borderRadius: '50%', background: 'var(--surface-soft)' }}
                  onClick={() => setActiveBottomSheet(null)}
                  aria-label={t('common.close')}
                >
                  <X size={16} />
                </button>
              </div>
              <div className="bottom-sheet-options">
                {[
                  { id: 'simple' as const, label: t('settings.uiLevelSimpleTitle'), desc: t('settings.uiLevelSimpleDesc') },
                  { id: 'intermediate' as const, label: t('settings.uiLevelIntermediateTitle'), desc: t('settings.uiLevelIntermediateDesc') },
                  { id: 'advanced' as const, label: t('settings.uiLevelAdvancedTitle'), desc: t('settings.uiLevelAdvancedDesc') },
                ].map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    className={`bottom-sheet-option ${uiLevel === opt.id ? 'active' : ''}`}
                    onClick={() => {
                      setUiLevel(opt.id)
                      if (opt.id === 'simple') selectModel('auto', 'auto')
                      triggerHaptic(15)
                      setActiveBottomSheet(null)
                    }}
                    style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-start', gap: '4px' }}
                  >
                    <span style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', width: '100%' }}>
                      <span style={{ fontWeight: 600 }}>{opt.label}</span>
                      {uiLevel === opt.id && <Check size={16} />}
                    </span>
                    <span style={{ fontSize: '12px', color: 'var(--muted)' }}>{opt.desc}</span>
                  </button>
                ))}
              </div>
            </>
          )}
        </div>
      </ModalDialog>
      <CustomProviderModal
        open={showCustomModal}
        onClose={() => setShowCustomModal(false)}
        onCreated={handleCustomProviderCreated}
      />
    </>
  )
}

// ─────────────────────────────────────────────────────────────────────────────
// 💻 DESKTOP SETTINGS VIEW
// ─────────────────────────────────────────────────────────────────────────────

function AdminPanelDesktop() {
  const { t } = useTranslation()
  const { closeSettings, setView, loadModels, user, theme, setTheme, chatFont, setChatFont, modelSortMode, setModelSortMode, displayName, fullName, occupation, customInstructions, setProfile, locale, setLocale, showToast, settingsInitialTab } = useStore()
  const handleLocaleChange = (code: string) => {
    // Keeps the store in sync for components reading `locale` (dates, numbers).
    setLocale(code)
    void changeLocale(code)
  }
  const [providers, setProviders] = useState<Provider[]>([])
  const [keys, setKeys] = useState<Record<string, string>>({})
  const [showKey, setShowKey] = useState<Record<string, boolean>>({})
  const [saved, setSaved] = useState<Record<string, boolean>>({})
  const [cfAccountId, setCfAccountId] = useState('')
  const [syncingAll, setSyncingAll] = useState(false)
  const [showCustomModal, setShowCustomModal] = useState(false)
  const [customBaseUrls, setCustomBaseUrls] = useState<Record<string, string>>({})
  const [savingBaseUrl, setSavingBaseUrl] = useState<Record<string, boolean>>({})
  const [searchQueries, setSearchQueries] = useState<Record<string, string>>({})
  const [freeFilters, setFreeFilters] = useState<Record<string, boolean>>({})
  const [expandedProviders, setExpandedProviders] = useState<Record<string, boolean>>({})
  const [tab, setTab] = useState<Tab>('general')
  const settingsScrollRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (settingsInitialTab) {
      setTab(settingsInitialTab)
      useStore.setState({ settingsInitialTab: null })
    }
  }, [settingsInitialTab])
  const [editingModelId, setEditingModelId] = useState<string | null>(null)
  const [tempCtx, setTempCtx] = useState('')
  const [usersList, setUsersList] = useState<any[]>([])
  const [loadingUsers, setLoadingUsers] = useState(false)
  const [userError, setUserError] = useState('')
  const [sidebarSearch, setSidebarSearch] = useState('')
  const [shareKeysEnabled, setShareKeysEnabled] = useState(false)

  useLayoutEffect(() => {
    if (settingsScrollRef.current) settingsScrollRef.current.scrollTop = 0
  }, [tab])
  // F5.2.5 — badge de alarme no menu "Assistente proativo" (admin): failed/total > 50 % em 24 h
  const [proactiveAlert, setProactiveAlert] = useState(false)

  const startEditing = (modelId: string, currentVal: number) => {
    setEditingModelId(modelId)
    setTempCtx(currentVal.toString())
  }

  const saveCtx = async (modelId: string) => {
    const val = parseInt(tempCtx)
    if (!isNaN(val) && val > 0) {
      await api.updateModel(modelId, { context_length: val })
      await load()
      await loadModels()
    }
    setEditingModelId(null)
  }

  const load = async () => {
    const data = await api.getProviders()
    setProviders(data)
    const cf = data.find((p) => p.id === 'cloudflare')
    if (cf) {
      const match = cf.base_url.match(/\/accounts\/([^/]+)\/ai/)
      if (match && match[1] !== '{account_id}') {
        setCfAccountId(match[1])
      }
    }
    if (user?.role === 'admin') {
      try {
        const shareCfg = await api.getShareConfig()
        setShareKeysEnabled(shareCfg.share_admin_keys)
      } catch (err) {
        console.error('Failed to load key sharing config', err)
      }
    }
  }

  const handleToggleShareKeys = async () => {
    const newValue = !shareKeysEnabled
    try {
      await api.updateShareConfig(newValue)
      setShareKeysEnabled(newValue)
      await load()
    } catch (err) {
      console.error('Failed to update key sharing config', err)
    }
  }

  const handleToggleShareProviderKey = async (providerId: string, current: boolean) => {
    try {
      await api.updateProvider(providerId, { share_admin_key: !current })
      await load()
      await loadModels()
    } catch (err) {
      console.error('Failed to update per-provider key sharing', err)
    }
  }

  const fetchUsers = async () => {
    if (user?.role !== 'admin') return
    setLoadingUsers(true)
    setUserError('')
    try {
      const data = await api.getUsers()
      setUsersList(data)
    } catch (err: any) {
      console.error(err)
      setUserError(t('settings.loadUsersError'))
    } finally {
      setLoadingUsers(false)
    }
  }

  const handleDeleteUser = async (id: string, username: string) => {
    if (!window.confirm(t('settings.deleteUserConfirm', { username }))) {
      return
    }
    try {
      await api.deleteUser(id)
      setUsersList((prev) => prev.filter((u) => u.id !== id))
    } catch (err: any) {
      console.error(err)
      alert(t('settings.deleteUserFail'))
    }
  }

  useEffect(() => {
    load()
  }, [])

  useEffect(() => {
    if (user?.role !== 'admin') return
    let cancelled = false
    api.getProactiveAdminStats(1)
      .then((stats) => { if (!cancelled) setProactiveAlert(Boolean(stats.alert?.active)) })
      .catch(() => { /* best-effort: sem badge se a API falhar */ })
    return () => { cancelled = true }
  }, [user?.role, tab])

  useEffect(() => {
    if (tab === 'users') {
      fetchUsers()
    }
  }, [tab])

  const saveKey = async (id: string) => {
    if (keys[id]?.trim()) {
      await api.setOwnProviderKey(id, keys[id].trim(), id === 'cloudflare' ? cfAccountId.trim() : undefined)
    }
    if (user?.role === 'admin' && id === 'cloudflare') {
      await api.updateProvider(id, {
        base_url: `https://api.cloudflare.com/client/v4/accounts/${cfAccountId.trim()}/ai/v1`,
        account_id: cfAccountId.trim(),
      })
    }
    setSaved((s) => ({ ...s, [id]: true }))
    setTimeout(() => setSaved((s) => ({ ...s, [id]: false })), 2000)
    await load()
    await loadModels()
  }

  const toggleProvider = async (id: string, enabled: boolean) => {
    try {
      await api.updateProvider(id, { enabled })
      await load()
      await loadModels()
      showToast(
        enabled
          ? t('settings.providerActivated', { defaultValue: 'Provedor ativado com sucesso' })
          : t('settings.providerDeactivated', { defaultValue: 'Provedor desativado com sucesso' }),
        'success'
      )
    } catch (err: any) {
      console.error(err)
      showToast(
        err?.detail || t('settings.updateProviderError', { defaultValue: 'Erro ao alterar provedor' }),
        'error'
      )
    }
  }

  const [syncing, setSyncing] = useState<Record<string, boolean>>({})

  const toggleModel = async (modelId: string, enabled: boolean) => {
    try {
      await api.toggleModel(modelId, enabled)
      await load()
      await loadModels()
      showToast(
        enabled
          ? t('settings.modelActivated', { defaultValue: 'Modelo ativado com sucesso' })
          : t('settings.modelDeactivated', { defaultValue: 'Modelo desativado com sucesso' }),
        'success'
      )
    } catch (err: any) {
      console.error(err)
      showToast(
        err?.detail || t('settings.updateModelError', { defaultValue: 'Erro ao alterar modelo' }),
        'error'
      )
    }
  }

  const handleConfirmFree = async (modelId: string) => {
    if (!window.confirm(t('settings.confirmFreePrompt'))) return
    try {
      await api.confirmModelFree(modelId)
      await load()
      await loadModels()
    } catch (err) {
      console.error(err)
      alert(t('settings.confirmModelError'))
    }
  }

  const handleSync = async (id: string) => {
    setSyncing((s) => ({ ...s, [id]: true }))
    try {
      const res = await api.syncProviderModels(id)
      await Promise.all([load(), loadModels()])
      const rep = res?.sync_report
      if (rep) {
        const exc = rep.excluded || {}
        const excludedTotal =
          (exc.non_chat_endpoint || 0) +
          (exc.paid_or_not_free || 0) +
          (exc.inactive || 0) +
          (exc.no_longer_free || 0) +
          (exc.removed_from_remote || 0)
        showToast(
          t('settings.syncSummaryToast', {
            active: rep.active_enabled_count,
            remote: rep.remote_total,
            excluded: excludedTotal,
            defaultValue: `Catálogo atualizado: ${rep.active_enabled_count} ativos de ${rep.remote_total} remotos (${excludedTotal} filtrados/desativados).`,
          }),
          'success'
        )
      }
    } catch (err) {
      console.error(err)
      showToast(t('settings.syncError'), 'error')
    } finally {
      setSyncing((s) => ({ ...s, [id]: false }))
    }
  }

  const handleSyncAll = async () => {
    setSyncingAll(true)
    try {
      const result = await api.syncAllProvidersModels()
      await Promise.all([load(), loadModels()])
      if (!result.ok) showToast(t('settings.syncError'), 'error')
    } catch (err) {
      console.error(err)
      showToast(t('settings.syncError'), 'error')
    } finally {
      setSyncingAll(false)
    }
  }

  const handleToggleAll = async (providerId: string, enabled: boolean) => {
    try {
      await api.toggleAllModels(providerId, enabled)
      await load()
      await loadModels()
      showToast(
        enabled
          ? t(providerId === 'openrouter' ? 'settings.freeModelsActivated' : 'settings.allModelsActivated')
          : t('settings.allModelsDeactivated', { defaultValue: 'Todos os modelos foram desativados' }),
        'success'
      )
    } catch (err: any) {
      console.error(err)
      showToast(
        err?.detail || t('settings.updateModelError', { defaultValue: 'Erro ao alterar modelos' }),
        'error'
      )
    }
  }

  const handleCustomProviderCreated = async (res: { providerName: string; modelsCount: number; syncWarning?: string | null }) => {
    await Promise.all([load(), loadModels()])
    if (res.syncWarning) {
      showToast(
        t('settings.customProviderCreatedWarning', {
          name: res.providerName,
          warning: res.syncWarning,
          defaultValue: `${res.providerName} salvo, mas a sincronização falhou: ${res.syncWarning}`,
        }),
        'error'
      )
    } else {
      showToast(
        t('settings.customProviderCreatedSuccess', {
          name: res.providerName,
          count: res.modelsCount,
          defaultValue: `${res.providerName} adicionado (${res.modelsCount} modelos)`,
        }),
        'success'
      )
    }
  }

  const handleDeleteCustomProvider = async (prov: Provider) => {
    if (!window.confirm(t('settings.customProviderDeleteConfirm', {
      name: prov.name,
      defaultValue: `Excluir o provedor privado "${prov.name}" e todos os seus modelos?`,
    }))) {
      return
    }
    try {
      await api.deleteCustomProvider(prov.id)
      await Promise.all([load(), loadModels()])
      showToast(t('settings.customProviderDeleted', { name: prov.name, defaultValue: `${prov.name} removido` }), 'success')
    } catch (err: any) {
      showToast(err?.detail || t('settings.customProviderDeleteError', { defaultValue: 'Erro ao excluir provedor' }), 'error')
    }
  }

  const handleSaveCustomBaseUrl = async (prov: Provider) => {
    const newUrl = (customBaseUrls[prov.id] ?? prov.base_url).trim().replace(/\/+$/, '')
    if (!newUrl) return
    setSavingBaseUrl((prev) => ({ ...prev, [prov.id]: true }))
    try {
      await api.updateProvider(prov.id, { base_url: newUrl })
      await load()
      showToast(t('settings.customProviderUrlSaved', { defaultValue: 'URL base atualizada' }), 'success')
    } catch (err: any) {
      showToast(err?.detail || t('settings.customProviderUrlError', { defaultValue: 'URL base inválida' }), 'error')
    } finally {
      setSavingBaseUrl((prev) => ({ ...prev, [prov.id]: false }))
    }
  }

  const customProviders = providers.filter((p) => p.is_custom)
  const freeProviders = providers.filter((p) => !p.is_custom && p.is_free)
  const paidProviders = providers.filter((p) => !p.is_custom && !p.is_free)

  const renderProvider = (prov: Provider) => {
    const q = (searchQueries[prov.id] || '').toLowerCase().trim()
    const freeOnly = freeFilters[prov.id] || false
    const isExpanded = expandedProviders[prov.id] || false
    const apiKeyUrl = getProviderApiKeyUrl(prov.id)

    const isFreeModel = (model: Provider['models'][number]) => prov.id === 'openrouter'
      ? model.confirmed_free
      : prov.is_free || model.id.includes(':free') || model.id.includes('/free') || model.display_name.toLowerCase().includes('free')

    const filteredModels = prov.models.filter((m) => {
      const matchesSearch = m.display_name.toLowerCase().includes(q) || m.id.toLowerCase().includes(q)
      return matchesSearch && (!freeOnly || isFreeModel(m))
    })

    return (
      <div key={prov.id} className="provider-card">
        <div 
          className="provider-header"
          style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}
        >
          <div className="provider-meta">
            <div className="provider-title-row" style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
              <button
                type="button"
                className="provider-header-trigger"
                aria-expanded={isExpanded}
                onClick={() => setExpandedProviders((prev) => ({ ...prev, [prov.id]: !isExpanded }))}
              >
                {isExpanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                <span className="provider-header-name">{prov.name}</span>
              </button>
              {apiKeyUrl && (
                <a
                  href={apiKeyUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="provider-key-link"
                  title={t('settings.openApiKeyPage')}
                  aria-label={t('settings.openApiKeyPage')}
                >
                  <ExternalLink size={15} />
                </a>
              )}
              {prov.is_custom && (
                <span className="tier-badge" style={{ display: 'inline-flex', alignItems: 'center', gap: '4px' }}>
                  <Lock size={11} aria-hidden="true" />
                  {t('settings.customProviderPrivateBadge', { defaultValue: 'Privado' })}
                </span>
              )}
              {prov.is_free ? (
                <span className="tier-badge free" title={t('settings.offersFree')}>
                  <span className="tier-badge-dot" aria-hidden="true" />
                  <span className="tier-badge-label">{t('settings.offersFree')}</span>
                </span>
              ) : (
                <span className="tier-badge paid">{t('settings.paidOnly')}</span>
              )}
            </div>
            <span className="provider-url">{prov.base_url}</span>
            {prov.last_sync_report && (
              <span className="provider-sync-summary">
                {t('settings.syncDeltaLine', {
                  active: prov.last_sync_report.active_enabled_count,
                  eligible: prov.last_sync_report.chat_eligible_count,
                  remote: prov.last_sync_report.remote_total,
                  defaultValue: `Ativos: ${prov.last_sync_report.active_enabled_count} · Chat elegíveis: ${prov.last_sync_report.chat_eligible_count}/${prov.last_sync_report.remote_total}`,
                })}
              </span>
            )}
          </div>
          <div style={{ display: 'flex', gap: '10px', alignItems: 'center' }}>
            {prov.has_key ? (
              <button
                type="button"
                className="sync-btn"
                onClick={() => handleSync(prov.id)}
                disabled={syncing[prov.id]}
              >
                {syncing[prov.id] ? t('common.syncing') : t('settings.syncModels')}
              </button>
            ) : apiKeyUrl ? (
              <a
                href={apiKeyUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="sync-btn get-key-btn"
              >
                {t('settings.getApiKey')}
              </a>
            ) : null}
            {prov.is_custom && (
              <button
                type="button"
                className="icon-btn"
                onClick={() => handleDeleteCustomProvider(prov)}
                title={t('settings.customProviderDelete', { defaultValue: 'Excluir provedor' })}
                aria-label={t('settings.customProviderDelete', { defaultValue: 'Excluir provedor' })}
              >
                <Trash2 size={16} />
              </button>
            )}
            <button
              type="button"
              role="switch"
              aria-checked={prov.enabled}
              aria-label={prov.name}
              className={`toggle-btn ${prov.enabled ? 'on' : 'off'}`}
              onClick={() => toggleProvider(prov.id, !prov.enabled)}
              title={prov.enabled ? t('common.active') : t('common.inactive')}
            >
              {prov.enabled ? <ToggleRight size={24} /> : <ToggleLeft size={24} />}
              {prov.enabled ? t('common.active') : t('common.inactive')}
            </button>
          </div>
        </div>

        {isExpanded && (
          <div className="provider-body" style={{ padding: '20px', borderTop: '1px solid var(--hairline)' }}>
            {prov.is_custom && (
              <div className="key-field" style={{ marginBottom: '14px' }}>
                <label style={{ display: 'block', marginBottom: '6px' }}>
                  {t('settings.customProviderBaseUrl', { defaultValue: 'URL base (HTTPS)' })}
                </label>
                <div className="key-input-row">
                  <input
                    type="url"
                    value={customBaseUrls[prov.id] ?? prov.base_url}
                    onChange={(e) => setCustomBaseUrls((prev) => ({ ...prev, [prov.id]: e.target.value }))}
                    style={{ fontFamily: 'var(--font-mono)', fontSize: '13px' }}
                  />
                  <button
                    type="button"
                    className="save-btn"
                    onClick={() => handleSaveCustomBaseUrl(prov)}
                    disabled={savingBaseUrl[prov.id] || (customBaseUrls[prov.id] ?? prov.base_url).trim().replace(/\/+$/, '') === prov.base_url.replace(/\/+$/, '')}
                  >
                    <Save size={14} />
                    {t('common.save')}
                  </button>
                </div>
              </div>
            )}
            <div className="key-field">
              {prov.id === 'cloudflare' && (
                <div style={{ marginBottom: '12px' }}>
                  <label style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', marginBottom: '8px', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                    Cloudflare Account ID
                  </label>
                  <input
                    type="text"
                    placeholder={t("settings.cloudflareId")}
                    value={cfAccountId}
                    onChange={(e) => setCfAccountId(e.target.value)}
                    style={{
                      width: '100%',
                      background: 'var(--surface-cream-strong)',
                      border: '1px solid var(--hairline)',
                      borderRadius: 'var(--radius-sm)',
                      padding: '8px 12px',
                      fontSize: '13.5px',
                      fontFamily: 'var(--font-mono)',
                      color: 'var(--ink)'
                    }}
                  />
                </div>
              )}
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px', marginBottom: '6px' }}>
                <label style={{ margin: 0 }}>{t("settings.apiKey")}</label>
              </div>
              <div className="key-input-row">
                <input
                  type={showKey[prov.id] ? 'text' : 'password'}
                  placeholder={prov.has_key ? (showKey[prov.id] ? (prov.masked_key || '••••••••••••••••') : '••••••••••••••••') : (prov.is_shared ? 'Usando chave compartilhada' : 'Cole sua chave aqui')}
                  value={keys[prov.id] ?? ''}
                  onChange={(e) => setKeys((k) => ({ ...k, [prov.id]: e.target.value }))}
                  autoComplete="new-password"
                  name={`api-key-${prov.id}`}
                />
                <button
                  type="button"
                  className="icon-btn"
                  onClick={() => setShowKey((s) => ({ ...s, [prov.id]: !s[prov.id] }))}
                  aria-label={showKey[prov.id] ? t('login.hidePassword', { defaultValue: 'Ocultar chave' }) : t('login.showPassword', { defaultValue: 'Mostrar chave' })}
                >
                  {showKey[prov.id] ? <EyeOff size={16} /> : <Eye size={16} />}
                </button>
                <button
                  type="button"
                  className={`save-btn ${saved[prov.id] ? 'saved' : ''}`}
                  onClick={() => saveKey(prov.id)}
                  disabled={prov.id === 'cloudflare' ? (!cfAccountId.trim() && !keys[prov.id]?.trim()) : !keys[prov.id]?.trim()}
                >
                  <Save size={14} />
                  {saved[prov.id] ? t('common.saved') : t('common.save')}
                </button>
              </div>
              {prov.is_shared && (
                <span style={{ fontSize: '12px', color: 'var(--primary)', marginTop: '4px', display: 'block' }}>
                  Usando chave compartilhada do administrador
                </span>
              )}
              {user?.role === 'admin' && prov.share_admin_key && (
                <span style={{ fontSize: '12px', color: 'var(--primary)', marginTop: '4px', display: 'block' }}>
                  {t('settings.sharingThisKey', { defaultValue: 'Chave deste provedor compartilhada com outros usuários' })}
                </span>
              )}
              {!prov.has_key && (
                <p className="key-hint">
                  🔑 Sem chave configurada: os modelos deste provider não aparecerão no seletor.
                </p>
              )}
              {prov.id === 'freetheai' && (
                <div style={{ marginTop: '12px', display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                  <a 
                    href="https://freetheai.org/checkin" 
                    target="_blank" 
                    rel="noopener noreferrer"
                    className="sync-btn"
                    style={{ 
                      textDecoration: 'none', 
                      display: 'inline-flex', 
                      alignItems: 'center', 
                      gap: '6px',
                      background: '#5865F2',
                      borderColor: '#5865F2',
                      color: 'white',
                      padding: '6px 12px',
                      borderRadius: 'var(--radius-sm)',
                      fontSize: '12.5px',
                      fontWeight: 500
                    }}
                  >
                    <span>💬 Check-in / Captcha</span>
                  </a>
                  <span style={{ fontSize: '12px', color: 'var(--muted)' }}>
                    Acesse <code>https://freetheai.org/checkin</code> ou use <code>/checkin</code> no Discord diariamente para liberar as chamadas.
                  </span>
                </div>
              )}
            </div>

            {prov.models.length > 5 && (
              <div style={{ display: 'flex', gap: '10px', padding: '10px 0', borderBottom: '1px solid var(--hairline)', alignItems: 'center' }}>
                <input
                  type="text"
                  placeholder={t("settings.searchModel")}
                  value={searchQueries[prov.id] || ''}
                  onChange={(e) => setSearchQueries((prev) => ({ ...prev, [prov.id]: e.target.value }))}
                  style={{
                    flex: 1,
                    background: 'var(--surface-cream-strong)',
                    border: '1px solid var(--hairline)',
                    borderRadius: 'var(--radius-sm)',
                    padding: '6px 12px',
                    fontSize: '13px',
                    color: 'var(--ink)'
                  }}
                />
                {(!prov.is_free || prov.id === 'openrouter') && prov.models.some(isFreeModel) && (
                  <button
                    type="button"
                    aria-pressed={freeOnly}
                    onClick={() => setFreeFilters((prev) => ({ ...prev, [prov.id]: !freeOnly }))}
                    style={{
                      padding: '6px 12px',
                      borderRadius: 'var(--radius-sm)',
                      fontSize: '12px',
                      fontWeight: 500,
                      border: '1px solid',
                      background: freeOnly ? 'rgba(93,184,166,0.10)' : 'var(--surface-cream-strong)',
                      color: freeOnly ? 'var(--cyan)' : 'var(--muted)',
                      borderColor: freeOnly ? 'rgba(93,184,166,0.25)' : 'var(--hairline)',
                      cursor: 'pointer'
                    }}
                  >
                    Apenas Gratuitos
                  </button>
                )}
              </div>
            )}

            {prov.models.length > 0 && (
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px', padding: '8px 0', borderBottom: '1px solid var(--hairline)' }}>
                <button
                  type="button"
                  onClick={() => handleToggleAll(prov.id, true)}
                  style={{
                    fontSize: '12px',
                    fontWeight: 500,
                    padding: '4px 10px',
                    borderRadius: 'var(--radius-sm)',
                    border: '1px solid rgba(93,184,166,0.25)',
                    background: 'rgba(93,184,166,0.08)',
                    color: 'var(--cyan)',
                    cursor: 'pointer'
                  }}
                >
                  {prov.id === 'openrouter' ? t('settings.activateFreeModels') : 'Ativar Todos'}
                </button>
                <button
                  type="button"
                  onClick={() => handleToggleAll(prov.id, false)}
                  style={{
                    fontSize: '12px',
                    fontWeight: 500,
                    padding: '4px 10px',
                    borderRadius: 'var(--radius-sm)',
                    border: '1px solid var(--hairline)',
                    background: 'var(--surface-cream-strong)',
                    color: 'var(--muted-soft)',
                    cursor: 'pointer'
                  }}
                >
                  Desativar Todos
                </button>
              </div>
            )}

            <div className="models-grid" style={{ padding: '12px 0 0' }}>
              {filteredModels.length === 0 ? (
                <span style={{ fontSize: '13px', color: 'var(--muted-soft)', padding: '6px 0' }}>
                  Nenhum modelo encontrado com os filtros atuais.
                </span>
              ) : (
                filteredModels.map((m) => {
                  const isModelFree = isFreeModel(m)
                  return (
                    <div key={m.id} className={`model-chip ${m.enabled ? 'enabled' : 'disabled'} ${isModelFree ? 'free-model' : ''}`}>
                      <span className="model-chip-name">{m.display_name}</span>
                      {m.confirmed_free ? (
                        <span className="model-chip-free-badge confirmed" title="Modelo confirmado como gratuito pela comunidade">
                          <Check size={10} /> Free confirmado
                        </span>
                      ) : (
                        <div style={{ display: 'flex', gap: '4px', alignItems: 'center' }}>
                          <span className="model-chip-free-badge not-confirmed" title="Não verificado como gratuito. Pode ser um modelo pago.">
                            Não verificado
                          </span>
                          <button
                            type="button"
                            onClick={(e) => { e.stopPropagation(); handleConfirmFree(m.id); }}
                            style={{
                              fontSize: '9px',
                              padding: '2px 6px',
                              borderRadius: '4px',
                              background: 'var(--surface-card)',
                              border: '1px solid var(--hairline)',
                              color: 'var(--muted)',
                              cursor: 'pointer',
                              display: 'flex',
                              alignItems: 'center',
                              gap: '2px'
                            }}
                            title="Confirmar manualmente como gratuito"
                          >
                            <Check size={10} /> Confirmar
                          </button>
                        </div>
                      )}
                      {editingModelId === m.id ? (
                        <input
                          type="number"
                          className="model-chip-ctx-input"
                          value={tempCtx}
                          onChange={(e) => setTempCtx(e.target.value)}
                          onBlur={() => saveCtx(m.id)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              if (e.nativeEvent.isComposing || isImeComposing(e)) return
                              e.preventDefault()
                              saveCtx(m.id)
                            }
                            if (e.key === 'Escape') setEditingModelId(null)
                          }}
                          autoFocus
                        />
                      ) : (
                        <button
                          type="button"
                          className={`model-chip-ctx source-${m.context_source || 'default'}`}
                          onClick={() => startEditing(m.id, m.context_length)}
                          title={t('settings.editContextTitle')}
                          aria-label={t('settings.editContextTitle')}
                        >
                          {m.context_length >= 1000000
                            ? `${(m.context_length / 1000000).toFixed(0)}M`
                            : `${(m.context_length / 1000).toFixed(0)}K`}
                        </button>
                      )}
                      <button
                        type="button"
                        className="chip-toggle"
                        onClick={() => toggleModel(m.id, !m.enabled)}
                        title={m.enabled ? t('common.deactivate') : t('common.activate')}
                        aria-pressed={m.enabled}
                        aria-label={`${m.enabled ? t('common.deactivate') : t('common.activate')} ${m.display_name}`}
                      >
                        {m.enabled ? <ToggleRight size={16} /> : <ToggleLeft size={16} />}
                      </button>
                    </div>
                  )
                })
              )}
            </div>
          </div>
        )}
      </div>
    )
  }

  const menuItems = [
    { id: 'general' as Tab, label: t('settings.general'), icon: <Monitor size={14} /> },
    { id: 'providers' as Tab, label: t('settings.providersModels'), icon: <Sparkles size={14} /> },
    { id: 'router' as Tab, label: t('autoRouter.title', { defaultValue: 'Roteador Inteligente' }), icon: <Compass size={14} /> },
    { id: 'rankings' as Tab, label: t('settings.modelRankings'), icon: <Award size={14} /> },
    // Dashboard is admin-only (API uses require_admin after security phase)
    ...(user?.role === 'admin' ? [{ id: 'dashboard' as Tab, label: t('settings.usage'), icon: <Activity size={14} /> }] : []),
    ...(user?.role === 'admin' ? [{ id: 'logs' as Tab, label: 'Logs do Sistema', icon: <Terminal size={14} /> }] : []),
    { id: 'cache' as Tab, label: t('settings.smartCache'), icon: <Database size={14} /> },
    { id: 'tools' as Tab, label: t('settings.tools'), icon: <Sparkles size={14} /> },
    { id: 'memory' as Tab, label: t('settings.memory'), icon: <Brain size={14} /> },
    { id: 'proactive' as Tab, label: t('proactive.settingsTitle'), icon: <Radar size={14} />, alert: proactiveAlert },
    ...(user?.role === 'admin' ? [{ id: 'users' as Tab, label: t('settings.users'), icon: <Users size={14} /> }] : [])
  ] as Array<{ id: Tab; label: string; icon: ReactNode; alert?: boolean }>

  const filteredMenuItems = menuItems.filter((item) =>
    item.label.toLowerCase().includes(sidebarSearch.toLowerCase())
  )

  return (
    <ModalDialog
      open={true}
      onClose={closeSettings}
      canClose={() => !editingModelId}
      closedBy={editingModelId ? 'none' : 'any'}
      className="nl-dialog-settings"
      ariaLabel={t('settings.title')}
    >
      <div className="settings-modal-container">
        
        <aside className="settings-sidebar">
          <div className="settings-search-container">
            <Search size={14} className="search-icon" />
            <input
              type="text"
              placeholder={t("settings.searchPlaceholder")}
              value={sidebarSearch}
              onChange={(e) => setSidebarSearch(e.target.value)}
              className="settings-search-input"
            />
          </div>

          <div className="settings-menu-group">
            <div className="settings-group-title">{t("settings.title")}</div>
            {filteredMenuItems.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`settings-menu-item ${tab === item.id ? 'active' : ''}`}
                onClick={() => setTab(item.id)}
              >
                {item.icon}
                <span>{item.label}</span>
                {item.alert && (
                  <span
                    className="settings-menu-badge alert"
                    title={t('proactive.dashboard.alertTooltip')}
                    aria-label={t('proactive.dashboard.alertTooltip')}
                    data-testid="proactive-menu-alert"
                  />
                )}
              </button>
            ))}
          </div>
        </aside>

        <main className="settings-content-pane">
          <button type="button" className="settings-close-btn" onClick={() => closeSettings()} title={t("common.close")} aria-label={t("common.close")}>
            <X size={18} />
          </button>

          <div className="settings-content-scroll" ref={settingsScrollRef}>
            
            {/* 1. General Tab */}
            {tab === 'general' && (
              <div>
                <h2 style={{ fontSize: '18px', fontWeight: 600, color: 'var(--ink)', marginBottom: '4px' }}>{t("settings.general")}</h2>
                <p style={{ fontSize: '13px', color: 'var(--muted)', marginBottom: '24px' }}>
                  {t('settings.generalDesc')}
                </p>

                <h3 style={{ borderBottom: '1px solid var(--hairline)', paddingBottom: '8px', marginBottom: '16px' }}>{t("settings.profile")}</h3>
                
                <div style={{ display: 'flex', alignItems: 'center', gap: '12px', marginBottom: '20px' }}>
                  <div style={{
                    width: '48px',
                    height: '48px',
                    borderRadius: '50%',
                    background: 'var(--primary)',
                    color: '#fff',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    fontSize: '20px',
                    fontWeight: 'bold'
                  }}>
                    {displayName.charAt(0).toUpperCase()}
                  </div>
                  <div>
                    <h4 style={{ fontWeight: 600, color: 'var(--ink)', fontSize: '14px' }}>{t("settings.avatar")}</h4>
                    <p style={{ fontSize: '12px', color: 'var(--muted)' }}>{t("settings.initialsHint")}</p>
                  </div>
                </div>

                <div style={{ marginBottom: '16px' }}>
                  <label htmlFor="settings-full-name" style={{ display: 'block', fontSize: '13px', fontWeight: 500, marginBottom: '6px', color: 'var(--ink)' }}>
                    {t('settings.fullNameAlt')}
                  </label>
                  <input
                    id="settings-full-name"
                    type="text"
                    value={fullName}
                    onChange={(e) => setProfile({ fullName: e.target.value })}
                    style={{
                      width: '100%',
                      padding: '8px 12px',
                      borderRadius: 'var(--radius-md)',
                      border: '1px solid var(--hairline)',
                      background: 'var(--surface-card)',
                      color: 'var(--ink)',
                      fontSize: '14px'
                    }}
                  />
                </div>

                <div style={{ marginBottom: '16px' }}>
                  <label htmlFor="settings-display-name" style={{ display: 'block', fontSize: '13px', fontWeight: 500, marginBottom: '6px', color: 'var(--ink)' }}>
                    {t('settings.howClaudeCall')}
                  </label>
                  <input
                    id="settings-display-name"
                    type="text"
                    value={displayName}
                    onChange={(e) => setProfile({ displayName: e.target.value })}
                    style={{
                      width: '100%',
                      padding: '8px 12px',
                      borderRadius: 'var(--radius-md)',
                      border: '1px solid var(--hairline)',
                      background: 'var(--surface-card)',
                      color: 'var(--ink)',
                      fontSize: '14px'
                    }}
                  />
                </div>

                <div style={{ marginBottom: '16px' }}>
                  <label htmlFor="settings-occupation" style={{ display: 'block', fontSize: '13px', fontWeight: 500, marginBottom: '6px', color: 'var(--ink)' }}>
                    {t('settings.occupationDesc')}
                  </label>
                  <select
                    id="settings-occupation"
                    value={occupation}
                    onChange={(e) => setProfile({ occupation: e.target.value })}
                    style={{
                      width: '100%',
                      padding: '8px 12px',
                      borderRadius: 'var(--radius-md)',
                      border: '1px solid var(--hairline)',
                      background: 'var(--surface-card)',
                      color: 'var(--ink)',
                      fontSize: '14px'
                    }}
                  >
                    <option value="">{t("common.select")}</option>
                    <option value="Desenvolvedor">{t("settings.occupationDev")}</option>
                    <option value="Designer">{t("settings.occupationDesigner")}</option>
                    <option value="Gerente">{t("settings.occupationManager")}</option>
                    <option value="Estudante">{t("settings.occupationStudent")}</option>
                    <option value="Outro">{t("settings.occupationOther")}</option>
                  </select>
                </div>

                <div style={{ marginBottom: '24px' }}>
                  <label htmlFor="settings-instructions" style={{ display: 'block', fontSize: '13px', fontWeight: 500, marginBottom: '4px', color: 'var(--ink)' }}>
                    {t('settings.instructionsForClaude')}
                  </label>
                  <p style={{ fontSize: '12px', color: 'var(--muted)', marginBottom: '8px', lineHeight: '1.4' }}>
                    {t('settings.instructionsHint')}
                  </p>
                  <textarea
                    id="settings-instructions"
                    value={customInstructions}
                    onChange={(e) => setProfile({ customInstructions: e.target.value })}
                    placeholder={t("settings.instructionsPlaceholder")}
                    style={{
                      width: '100%',
                      height: '90px',
                      padding: '8px 12px',
                      borderRadius: 'var(--radius-md)',
                      border: '1px solid var(--hairline)',
                      background: 'var(--surface-card)',
                      color: 'var(--ink)',
                      fontSize: '14px',
                      resize: 'none'
                    }}
                  />
                </div>

                <h3 style={{ borderBottom: '1px solid var(--hairline)', paddingBottom: '8px', marginBottom: '16px' }}>{t("settings.preferences")}</h3>
                
                <div style={{ marginBottom: '24px' }}>
                  <div style={{ marginBottom: '12px' }}>
                    <h4 style={{ fontSize: '14px', fontWeight: 500, color: 'var(--ink)', margin: 0 }}>{t("settings.uiLevelTitle")}</h4>
                    <p style={{ fontSize: '12px', color: 'var(--muted)', margin: '4px 0 0 0' }}>{t("settings.uiLevelDesc")}</p>
                  </div>
                  <UiLevelSelector />
                </div>

                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '20px' }}>
                  <div>
                    <h4 style={{ fontSize: '14px', fontWeight: 500, color: 'var(--ink)' }}>{t("settings.appearance")}</h4>
                    <p style={{ fontSize: '12px', color: 'var(--muted)' }}>{t("settings.appearanceDesc")}</p>
                  </div>
                  <div style={{
                    display: 'flex',
                    gap: '4px',
                    background: 'var(--surface-card)',
                    border: '1px solid var(--hairline)',
                    padding: '4px',
                    borderRadius: 'var(--radius-md)'
                  }}>
                    <button
                      type="button"
                      aria-pressed={theme === 'system'}
                      onClick={() => setTheme('system')}
                      style={{
                        padding: '6px 12px',
                        borderRadius: 'var(--radius-sm)',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '6px',
                        fontSize: '12px',
                        fontWeight: theme === 'system' ? 600 : 500,
                        background: theme === 'system' ? 'var(--canvas)' : 'transparent',
                        color: theme === 'system' ? 'var(--primary)' : 'var(--muted)',
                        cursor: 'pointer'
                      }}
                    >
                      <Monitor size={14} />
                      Dispositivo
                    </button>
                    <button
                      type="button"
                      aria-pressed={theme === 'light'}
                      onClick={() => setTheme('light')}
                      style={{
                        padding: '6px 12px',
                        borderRadius: 'var(--radius-sm)',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '6px',
                        fontSize: '12px',
                        fontWeight: theme === 'light' ? 600 : 500,
                        background: theme === 'light' ? 'var(--canvas)' : 'transparent',
                        color: theme === 'light' ? 'var(--primary)' : 'var(--muted)',
                        cursor: 'pointer'
                      }}
                    >
                      <Sun size={14} />
                      Claro
                    </button>
                    <button
                      type="button"
                      aria-pressed={theme === 'dark'}
                      onClick={() => setTheme('dark')}
                      style={{
                        padding: '6px 12px',
                        borderRadius: 'var(--radius-sm)',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '6px',
                        fontSize: '12px',
                        fontWeight: theme === 'dark' ? 600 : 500,
                        background: theme === 'dark' ? 'var(--canvas)' : 'transparent',
                        color: theme === 'dark' ? 'var(--primary)' : 'var(--muted)',
                        cursor: 'pointer'
                      }}
                    >
                      <Moon size={14} />
                      Escuro
                    </button>
                  </div>
                </div>

                
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '20px' }}>
                  <div>
                    <h4 style={{ fontSize: '14px', fontWeight: 500, color: 'var(--ink)' }}>{t('settings.language')}</h4>
                    <p style={{ fontSize: '12px', color: 'var(--muted)' }}>{t('settings.languageDesc')}</p>
                  </div>
                  <select
                    aria-label={t('settings.language')}
                    style={{
                      padding: '6px 12px',
                      borderRadius: 'var(--radius-md)',
                      border: '1px solid var(--hairline)',
                      background: 'var(--surface-card)',
                      color: 'var(--ink)',
                      fontSize: '13px',
                      maxWidth: '220px'
                    }}
                    value={locale}
                    onChange={(e) => handleLocaleChange(e.target.value)}
                  >
                    {SUPPORTED_LOCALES.map((l) => (
                      <option key={l.code} value={l.code}>{l.nativeName}</option>
                    ))}
                  </select>
                </div>

                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '20px' }}>
                  <div>
                    <h4 style={{ fontSize: '14px', fontWeight: 500, color: 'var(--ink)' }}>{t('settings.fontStyleChatTitle')}</h4>
                    <p style={{ fontSize: '12px', color: 'var(--muted)' }}>{t('settings.fontStyleChatDesc')}</p>
                  </div>
                  <select
                    aria-label={t('settings.fontStyleChatTitle')}
                    style={{
                      padding: '6px 12px',
                      borderRadius: 'var(--radius-md)',
                      border: '1px solid var(--hairline)',
                      background: 'var(--surface-card)',
                      color: 'var(--ink)',
                      fontSize: '13px'
                    }}
                    value={chatFont}
                    onChange={(e) => setChatFont(e.target.value as 'sans' | 'serif' | 'mono')}
                  >
                    <option value="sans">{t('settings.fontSans')}</option>
                    <option value="serif">{t('settings.fontSerif')}</option>
                    <option value="mono">{t('settings.fontMono')}</option>
                  </select>
                </div>

                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                  <div>
                    <h4 style={{ fontSize: '14px', fontWeight: 500, color: 'var(--ink)' }}>{t('settings.modelSortModeTitle')}</h4>
                    <p style={{ fontSize: '12px', color: 'var(--muted)' }}>{t('settings.modelSortModeDesc')}</p>
                  </div>
                  <select
                    aria-label={t('settings.modelSortModeTitle')}
                    style={{
                      padding: '6px 12px',
                      borderRadius: 'var(--radius-md)',
                      border: '1px solid var(--hairline)',
                      background: 'var(--surface-card)',
                      color: 'var(--ink)',
                      fontSize: '13px'
                    }}
                    value={modelSortMode}
                    onChange={(e) => setModelSortMode(e.target.value as 'ranking' | 'alphabetical')}
                  >
                    <option value="ranking">{t('settings.modelSortModeScore')}</option>
                    <option value="alphabetical">{t('settings.modelSortModeAlpha')}</option>
                  </select>
                </div>
              </div>
            )}

            {/* 2. Providers Tab */}
            {tab === 'providers' && (
              <div>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
                  <div>
                    <h2 style={{ fontSize: '18px', fontWeight: 600, color: 'var(--ink)', margin: 0 }}>{t('settings.providersTitle')}</h2>
                    <p style={{ fontSize: '13px', color: 'var(--muted)', marginTop: '2px' }}>{t('settings.providersDesc')}</p>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                    <button
                      type="button"
                      className="save-btn"
                      onClick={() => setShowCustomModal(true)}
                      style={{ padding: '8px 14px', borderRadius: 'var(--radius-md)', fontSize: '13px', display: 'inline-flex', alignItems: 'center', gap: '6px' }}
                    >
                      <Plus size={14} aria-hidden="true" />
                      {t('settings.addCustomProvider', { defaultValue: 'Novo provedor' })}
                    </button>
                    <button
                      type="button"
                      className="sync-btn"
                      onClick={handleSyncAll}
                      disabled={syncingAll || providers.every((p) => !p.has_key)}
                      style={{ padding: '8px 16px', borderRadius: 'var(--radius-md)', fontSize: '13px' }}
                    >
                      {syncingAll ? t('common.syncing') : t('settings.syncAll')}
                    </button>
                  </div>
                </div>

                <div className="providers-wrapper" style={{ display: 'flex', flexDirection: 'column', gap: '24px', marginTop: '16px' }}>
                  {customProviders.length > 0 && (
                    <>
                      <div className="admin-section">
                        <h3 className="section-title">🔒 {t('settings.customProvidersSection', { defaultValue: 'Meus provedores privados' })}</h3>
                        <p className="section-desc">{t('settings.customProvidersSectionDesc', { defaultValue: 'Provedores OpenAI-compatíveis cadastrados por você. Eles ficam disponíveis apenas na sua conta.' })}</p>
                        <div className="providers-list">
                          {customProviders.map(renderProvider)}
                        </div>
                      </div>
                      <div className="admin-divider" />
                    </>
                  )}
                  <div className="admin-section">
                    <h3 className="section-title">🎁 {t('settings.providersFreeSection')}</h3>
                    <p className="section-desc">{t('settings.providersFreeSectionDesc')}</p>
                    <div className="providers-list">
                      {freeProviders.map(renderProvider)}
                    </div>
                  </div>

                  <div className="admin-divider" />

                  <div className="admin-section">
                    <h3 className="section-title">💎 {t('settings.providersPaidSection')}</h3>
                    <p className="section-desc">{t('settings.providersPaidSectionDesc')}</p>
                    <div className="providers-list">
                      {paidProviders.map(renderProvider)}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* 3. Cache Tab */}
            {tab === 'cache' && (
              <div>
                <h2 style={{ fontSize: '18px', fontWeight: 600, color: 'var(--ink)', marginBottom: '4px' }}>{t('settings.cacheTitle')}</h2>
                <p style={{ fontSize: '13px', color: 'var(--muted)', marginBottom: '24px' }}>
                  {t('settings.cacheDesc')}
                </p>
                <CachePanel />
              </div>
            )}

            {/* 4. Tools Tab */}
            {tab === 'tools' && (
              <div>
                <h2 style={{ fontSize: '18px', fontWeight: 600, color: 'var(--ink)', marginBottom: '4px' }}>{t('settings.toolsTitle')}</h2>
                <p style={{ fontSize: '13px', color: 'var(--muted)', marginBottom: '24px' }}>
                  {t('settings.toolsDesc')}
                </p>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '24px', width: '100%' }}>
                  <ToolsPanel />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <EnhancerSettings />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <FusionSettings />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <VisionRelaySettings />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <ImageGenSettings />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <WebSearchSettings />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <IntelligentUiSettings />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <FreeRegistrySettings />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <FamilySettings />
                  <div className="admin-divider" style={{ margin: 0 }} />
                  <RankingWeightsSettings />
                </div>
              </div>
            )}

            {/* 5. Users Tab */}
            {tab === 'users' && (
              <div className="users-manager-section">
                <h2 style={{ fontSize: '18px', fontWeight: 600, color: 'var(--ink)', marginBottom: '4px' }}>{t('settings.usersTitle')}</h2>
                <p style={{ fontSize: '13px', color: 'var(--muted)', marginBottom: '24px' }}>
                  {t('settings.usersDesc')}
                </p>
                {canShowRegisterUserButton(user?.role) && (
                  <CreateFamilyUser onCreated={fetchUsers} />
                )}
                {loadingUsers ? (
                  <div style={{ color: 'var(--muted)', textAlign: 'center', padding: '20px' }}>{t("settings.loadingUsers")}</div>
                ) : userError ? (
                  <div className="login-error" style={{ margin: '20px 0' }}>{userError}</div>
                ) : (
                  <div className="users-table-wrapper">
                    <table className="users-table">
                      <thead>
                        <tr>
                          <th>{t('settings.userTableUser')}</th>
                          <th>{t('settings.userTableEmail')}</th>
                          <th>{t('settings.userTablePhone')}</th>
                          <th>{t('settings.userTableRole')}</th>
                          <th>{t('settings.userTableRegistered')}</th>
                          <th>{t('settings.userTableActions')}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {usersList.map((u) => (
                          <tr key={u.id} className={u.id === user?.id ? 'current-user-row' : ''}>
                            <td className="user-td-username">
                              <span className="user-td-avatar">{u.username.charAt(0).toUpperCase()}</span>
                              <span style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                                {u.username}
                                {u.id === user?.id && <span className="badge-you">{t('settings.userTableYou')}</span>}
                              </span>
                            </td>
                            <td>{u.email || <span className="text-muted-soft">-</span>}</td>
                            <td>{u.phone || <span className="text-muted-soft">-</span>}</td>
                            <td>
                              <span className={`role-tag role-${u.role}`}>
                                {u.role === 'admin' ? t('common.admin') : t('common.user')}
                              </span>
                            </td>
                            <td>{u.created_at ? new Date(u.created_at).toLocaleDateString(locale) : '-'}</td>
                            <td>
                              {u.id !== user?.id && (
                                <FamilyUserKeys userId={u.id} providers={providers} />
                              )}
                              {u.id !== user?.id && (
                                <button
                                  type="button"
                                  className="user-delete-btn"
                                  onClick={() => handleDeleteUser(u.id, u.username)}
                                  title={t("settings.deleteUserTitle")}
                                  aria-label={t("settings.deleteUserTitle")}
                                >
                                  <Trash2 size={14} />
                                </button>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            )}

            {/* 6. Dashboard Tab */}
            {tab === 'dashboard' && (
              <UsageDashboard />
            )}

            {/* 7. Rankings Tab */}
            {tab === 'rankings' && (
              <RankingsView />
            )}

            {/* 8. Memory Tab */}
            {tab === 'memory' && (
              <UserMemoryPanel />
            )}

            {/* 8c. Logs Tab (admin) */}
            {tab === 'logs' && (
              <LogsPanel />
            )}

            {/* 9. Router Tab */}
            {tab === 'router' && (
              <AutoRouterSettings />
            )}

          </div>
        </main>
      </div>
      <CustomProviderModal
        open={showCustomModal}
        onClose={() => setShowCustomModal(false)}
        onCreated={handleCustomProviderCreated}
      />
    </ModalDialog>
  )
}
