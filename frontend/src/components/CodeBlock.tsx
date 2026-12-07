import { useState, useCallback, useMemo, useRef, useEffect } from 'react'
import { Copy, Check } from 'lucide-react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { useTranslation } from 'react-i18next'
import { copyToClipboard, nextStatusAnnouncement } from '../lib/clipboard'

interface CodeBlockProps {
  language?: string
  children: string
}

import { highlightCode } from '../lib/codeHighlight'
export { highlightCode } from '../lib/codeHighlight'

export function CodeBlock({ language, children }: CodeBlockProps) {
  const { t } = useTranslation()
  const [copied, setCopied] = useState(false)
  const [copyFailed, setCopyFailed] = useState(false)
  const [copyStatus, setCopyStatus] = useState('')
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const statusTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const lastStatusRef = useRef('')
  const [activeTab, setActiveTab] = useState<'code' | 'preview'>('code')
  const [hovered, setHovered] = useState(false)

  useEffect(() => {
    return () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current)
      if (statusTimerRef.current) clearTimeout(statusTimerRef.current)
    }
  }, [])

  const handleCopy = useCallback(() => {
    if (copyTimerRef.current) {
      clearTimeout(copyTimerRef.current)
      copyTimerRef.current = null
    }
    if (statusTimerRef.current) {
      clearTimeout(statusTimerRef.current)
      statusTimerRef.current = null
    }

    void copyToClipboard(children)
      .then((ok) => {
        const msg = nextStatusAnnouncement(
          lastStatusRef.current,
          ok
            ? t('common.copied', { defaultValue: 'Copiado' })
            : t('common.copyFailed', { defaultValue: 'Não foi possível copiar' }),
        )
        lastStatusRef.current = msg
        setCopyStatus(msg)

        if (ok) {
          setCopyFailed(false)
          setCopied(true)
          copyTimerRef.current = setTimeout(() => setCopied(false), 2000)
          statusTimerRef.current = setTimeout(() => setCopyStatus(''), 2000)
        } else {
          setCopied(false)
          setCopyFailed(true)
          copyTimerRef.current = setTimeout(() => setCopyFailed(false), 2000)
          statusTimerRef.current = setTimeout(() => setCopyStatus(''), 2000)
        }
      })
      .catch((err) => {
        console.warn('[Clipboard] copy failed:', err)
        setCopied(false)
        setCopyFailed(true)
        const msg = nextStatusAnnouncement(
          lastStatusRef.current,
          t('common.copyFailed', { defaultValue: 'Não foi possível copiar' }),
        )
        lastStatusRef.current = msg
        setCopyStatus(msg)
        copyTimerRef.current = setTimeout(() => setCopyFailed(false), 2000)
        statusTimerRef.current = setTimeout(() => setCopyStatus(''), 2000)
      })
  }, [children, t])

  const cleanLang = (language?.replace(/^language-/, '') || '').trim().toLowerCase()
  const langLabel = cleanLang || t('chat.code', { defaultValue: 'code' })
  const isMarkdown = cleanLang === 'markdown' || cleanLang === 'md'
  const highlighted = useMemo(
    () => highlightCode(children, cleanLang),
    [children, cleanLang]
  )

  return (
    <div
      className="code-block"
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      <div className="code-block-header">
        <div className="code-block-tabs">
          <span className="code-lang">{langLabel}</span>
          {isMarkdown && (
            <div className="code-tab-group">
              <button
                type="button"
                className={`code-tab-btn ${activeTab === 'preview' ? 'active' : ''}`}
                onClick={() => setActiveTab('preview')}
              >
                {t('chat.preview', { defaultValue: 'Prévia' })}
              </button>
              <button
                type="button"
                className={`code-tab-btn ${activeTab === 'code' ? 'active' : ''}`}
                onClick={() => setActiveTab('code')}
              >
                {t('chat.code', { defaultValue: 'Código' })}
              </button>
            </div>
          )}
        </div>
        <button
          type="button"
          className={`code-copy-btn custom-tooltip-trigger ${hovered || copied || copyFailed ? 'is-visible' : ''}`}
          onClick={handleCopy}
          aria-label={
            copied
              ? t('common.copied', { defaultValue: 'Copiado' })
              : copyFailed
                ? t('common.copyFailed', { defaultValue: 'Não foi possível copiar' })
                : t('chat.copyCode', { defaultValue: 'Copiar código' })
          }
          data-tooltip={
            copied
              ? t('common.copied', { defaultValue: 'Copiado' })
              : copyFailed
                ? t('common.copyFailed', { defaultValue: 'Não foi possível copiar' })
                : t('chat.copyCode', { defaultValue: 'Copiar código' })
          }
        >
          {copied ? <Check size={14} strokeWidth={2} aria-hidden="true" /> : <Copy size={14} strokeWidth={1.75} aria-hidden="true" />}
        </button>
        <span className="nexus-ui-sr-only" role="status">{copyStatus}</span>
      </div>

      {isMarkdown && activeTab === 'preview' ? (
        <div className="markdown-preview-container">
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{children}</ReactMarkdown>
        </div>
      ) : (
        <pre className="code-block-pre">
          <code
            className={language ?? `language-${cleanLang}`}
            dangerouslySetInnerHTML={{ __html: highlighted }}
          />
        </pre>
      )}
    </div>
  )
}
