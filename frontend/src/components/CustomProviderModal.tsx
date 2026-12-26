import { useState, type FormEvent } from 'react'
import { Eye, EyeOff, Lock, Plus, X } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { api } from '../api/client'
import { ModalDialog } from './ui/ModalDialog'

interface CustomProviderModalProps {
  open: boolean
  onClose: () => void
  onCreated: (result: { providerName: string; modelsCount: number; syncWarning?: string | null }) => void | Promise<void>
}

export function CustomProviderModal({ open, onClose, onCreated }: CustomProviderModalProps) {
  const { t } = useTranslation()
  const [name, setName] = useState('')
  const [baseUrl, setBaseUrl] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [showApiKey, setShowApiKey] = useState(false)
  const [isFree, setIsFree] = useState(false)
  const [manualModelId, setManualModelId] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  if (!open) return null

  const reset = () => {
    setName('')
    setBaseUrl('')
    setApiKey('')
    setShowApiKey(false)
    setIsFree(false)
    setManualModelId('')
    setError('')
  }

  const handleClose = () => {
    if (submitting) return
    reset()
    onClose()
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    setError('')

    const cleanName = name.trim()
    const cleanUrl = baseUrl.trim().replace(/\/+$/, '')
    const cleanKey = apiKey.trim()
    const cleanManual = manualModelId.trim()

    if (cleanName.length < 2 || cleanName.length > 60) {
      setError(t('settings.customProviderNameError', { defaultValue: 'Informe um nome entre 2 e 60 caracteres.' }))
      return
    }
    if (!cleanUrl.toLowerCase().startsWith('https://')) {
      setError(t('settings.customProviderUrlError', { defaultValue: 'A URL base deve começar com https://' }))
      return
    }
    if (!cleanKey) {
      setError(t('settings.customProviderKeyError', { defaultValue: 'Informe a chave de API do provedor.' }))
      return
    }

    setSubmitting(true)
    try {
      const res = await api.createCustomProvider({
        name: cleanName,
        base_url: cleanUrl,
        api_key: cleanKey,
        is_free: isFree,
        manual_model_id: cleanManual || undefined,
      })
      reset()
      await onCreated({
        providerName: res.provider.name,
        modelsCount: res.provider.models_count ?? 0,
        syncWarning: res.sync_warning,
      })
      onClose()
    } catch (err: any) {
      setError(err?.detail || err?.message || t('settings.customProviderCreateError', { defaultValue: 'Não foi possível cadastrar o provedor.' }))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <ModalDialog
      open={open}
      onClose={handleClose}
      ariaLabel={t('settings.customProviderModalTitle', { defaultValue: 'Novo provedor OpenAI-compatível' })}
      className="modal-card"
      style={{ maxWidth: '480px', width: '92vw', padding: 0, overflow: 'hidden' }}
    >
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: '18px 20px',
          borderBottom: '1px solid var(--hairline)',
        }}
      >
        <div>
          <h3 style={{ margin: 0, fontSize: '16px', fontWeight: 600, color: 'var(--ink)' }}>
            {t('settings.customProviderModalTitle', { defaultValue: 'Novo provedor OpenAI-compatível' })}
          </h3>
          <p style={{ margin: '4px 0 0', fontSize: '12.5px', color: 'var(--muted)', display: 'flex', alignItems: 'center', gap: '5px' }}>
            <Lock size={12} aria-hidden="true" />
            {t('settings.customProviderPrivateHint', { defaultValue: 'Privado: visível e utilizável apenas na sua conta.' })}
          </p>
        </div>
        <button
          type="button"
          className="icon-btn"
          onClick={handleClose}
          disabled={submitting}
          aria-label={t('common.close', { defaultValue: 'Fechar' })}
        >
          <X size={18} />
        </button>
      </div>

      <form onSubmit={handleSubmit} style={{ padding: '18px 20px', display: 'flex', flexDirection: 'column', gap: '14px' }}>
        <div className="key-field" style={{ padding: 0, border: 'none' }}>
          <label htmlFor="custom-prov-name" style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', marginBottom: '6px' }}>
            {t('settings.customProviderName', { defaultValue: 'Nome do provedor' })}
          </label>
          <input
            id="custom-prov-name"
            type="text"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={t('settings.customProviderNamePlaceholder', { defaultValue: 'Ex.: Inferway' })}
            required
            maxLength={60}
            style={{
              width: '100%',
              background: 'var(--surface-soft)',
              border: '1px solid var(--hairline)',
              borderRadius: 'var(--radius-sm)',
              padding: '9px 12px',
              fontSize: '13.5px',
              color: 'var(--ink)',
            }}
          />
        </div>

        <div className="key-field" style={{ padding: 0, border: 'none' }}>
          <label htmlFor="custom-prov-url" style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', marginBottom: '6px' }}>
            {t('settings.customProviderBaseUrl', { defaultValue: 'URL base (HTTPS)' })}
          </label>
          <input
            id="custom-prov-url"
            type="url"
            value={baseUrl}
            onChange={(e) => setBaseUrl(e.target.value)}
            placeholder="https://api.inferway.ai/v1"
            required
            style={{
              width: '100%',
              background: 'var(--surface-soft)',
              border: '1px solid var(--hairline)',
              borderRadius: 'var(--radius-sm)',
              padding: '9px 12px',
              fontSize: '13.5px',
              fontFamily: 'var(--font-mono)',
              color: 'var(--ink)',
            }}
          />
        </div>

        <div className="key-field" style={{ padding: 0, border: 'none' }}>
          <label htmlFor="custom-prov-key" style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', marginBottom: '6px' }}>
            {t('settings.apiKey', { defaultValue: 'Chave de API' })}
          </label>
          <div className="key-input-row">
            <input
              id="custom-prov-key"
              type={showApiKey ? 'text' : 'password'}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder={t('settings.customProviderKeyPlaceholder', { defaultValue: 'Cole sua chave de API' })}
              autoComplete="new-password"
              required
              style={{ flex: 1 }}
            />
            <button
              type="button"
              className="icon-btn"
              onClick={() => setShowApiKey((v) => !v)}
              aria-label={showApiKey ? t('login.hidePassword', { defaultValue: 'Ocultar chave' }) : t('login.showPassword', { defaultValue: 'Mostrar chave' })}
            >
              {showApiKey ? <EyeOff size={16} /> : <Eye size={16} />}
            </button>
          </div>
        </div>

        <div className="key-field" style={{ padding: 0, border: 'none' }}>
          <label htmlFor="custom-prov-manual-model" style={{ display: 'block', fontSize: '12px', fontWeight: 600, color: 'var(--muted)', marginBottom: '6px' }}>
            {t('settings.customProviderManualModel', { defaultValue: 'ID de modelo manual (opcional)' })}
          </label>
          <input
            id="custom-prov-manual-model"
            type="text"
            value={manualModelId}
            onChange={(e) => setManualModelId(e.target.value)}
            placeholder="qwen/qwen4-35b-a3b-uncensored"
            style={{
              width: '100%',
              background: 'var(--surface-soft)',
              border: '1px solid var(--hairline)',
              borderRadius: 'var(--radius-sm)',
              padding: '9px 12px',
              fontSize: '13px',
              fontFamily: 'var(--font-mono)',
              color: 'var(--ink)',
            }}
          />
          <span style={{ display: 'block', fontSize: '11.5px', color: 'var(--muted)', marginTop: '4px' }}>
            {t('settings.customProviderManualModelHint', { defaultValue: 'Usado caso a API não liste modelos em /models.' })}
          </span>
        </div>

        <label
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: '8px',
            fontSize: '13px',
            color: 'var(--ink)',
            cursor: 'pointer',
          }}
        >
          <input
            type="checkbox"
            checked={isFree}
            onChange={(e) => setIsFree(e.target.checked)}
          />
          {t('settings.customProviderIsFree', { defaultValue: 'Provedor com plano gratuito / testes' })}
        </label>

        {error && (
          <div
            role="alert"
            style={{
              padding: '10px 12px',
              borderRadius: 'var(--radius-sm)',
              background: 'rgba(220, 38, 38, 0.1)',
              border: '1px solid rgba(220, 38, 38, 0.3)',
              color: '#ef4444',
              fontSize: '12.5px',
            }}
          >
            {error}
          </div>
        )}

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px', paddingTop: '6px' }}>
          <button
            type="button"
            className="sync-btn"
            onClick={handleClose}
            disabled={submitting}
          >
            {t('common.cancel', { defaultValue: 'Cancelar' })}
          </button>
          <button
            type="submit"
            className="save-btn"
            disabled={submitting}
            style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}
          >
            <Plus size={14} aria-hidden="true" />
            {submitting
              ? t('settings.customProviderCreating', { defaultValue: 'Salvando e sincronizando...' })
              : t('settings.customProviderSubmit', { defaultValue: 'Adicionar provedor' })}
          </button>
        </div>
      </form>
    </ModalDialog>
  )
}
