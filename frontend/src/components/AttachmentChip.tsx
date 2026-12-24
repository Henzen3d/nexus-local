import { FileText, Image, FileCode, X, Download, FolderPlus, Check } from 'lucide-react'
import type { Attachment } from '../types'
import { useId, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { api } from '../api/client'
import { useStore } from '../store/useStore'
import { ModalDialog } from './ui/ModalDialog'

interface Props {
  attachment: Attachment
  readonly?: boolean
  onRemove?: () => void
  projectId?: string | null
}

export function AttachmentChip({ attachment, readonly = false, onRemove, projectId }: Props) {
  const { t } = useTranslation()
  const showToast = useStore((s) => s.showToast)
  const storeProjectId = useStore((s) => s.activeProjectId)
  const targetProjectId = projectId !== undefined ? projectId : storeProjectId
  const [lightboxOpen, setLightboxOpen] = useState(false)
  const [docPreviewOpen, setDocPreviewOpen] = useState(false)
  const [promoting, setPromoting] = useState(false)
  const [promoted, setPromoted] = useState(false)
  const lightboxTitleId = useId()
  const docTitleId = useId()

  const handlePromoteToProject = async (e: React.MouseEvent) => {
    e.stopPropagation()
    if (!targetProjectId || promoting || promoted) return
    setPromoting(true)
    try {
      await api.promoteAttachmentToProject(targetProjectId, attachment.id)
      setPromoted(true)
      showToast(t('projects.promotedAttachment', { defaultValue: 'Arquivo disponibilizado no projeto' }), 'success')
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : t('projects.promoteError', { defaultValue: 'Não foi possível adicionar ao projeto' })
      showToast(msg, msg.includes('duplicado') ? 'info' : 'error')
    } finally {
      setPromoting(false)
    }
  }

  const formatSize = (bytes: number) => {
    if (bytes === 0) return '0 B'
    const k = 1024
    const sizes = ['B', 'KB', 'MB']
    const i = Math.floor(Math.log(bytes) / Math.log(k))
    return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i]
  }

  const getIcon = () => {
    if (attachment.file_type === 'image') return <Image size={14} className="text-green-500" />
    if (attachment.mime_type.includes('csv') || attachment.filename.endsWith('.csv')) {
      return <FileCode size={14} className="text-purple-500" />
    }
    return <FileText size={14} className="text-orange-500" />
  }

  const handleDownload = (e: React.MouseEvent) => {
    e.stopPropagation()
    const a = document.createElement('a')
    a.href = attachment.file_url || `/attachments/${attachment.id}_${attachment.filename}`
    a.download = attachment.filename
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
  }

  // Resolve static files local dev server paths
  const backendUrl = import.meta.env.VITE_API_URL || ''
  const cleanBackendUrl = backendUrl.endsWith('/api') ? backendUrl.slice(0, -4) : backendUrl
  const fileUrl = attachment.file_url ? (attachment.file_url.startsWith('http') ? attachment.file_url : cleanBackendUrl + attachment.file_url) : ''
  const thumbnailUrl = attachment.thumbnail_url ? (attachment.thumbnail_url.startsWith('http') ? attachment.thumbnail_url : cleanBackendUrl + attachment.thumbnail_url) : ''

  const isPreviewable = readonly && (attachment.file_type === 'image' || attachment.file_type === 'document')

  const chipBody = (
    <>
      {attachment.file_type === 'image' && (attachment.thumbnail_url || attachment.file_url) ? (
        <img 
          src={thumbnailUrl || fileUrl} 
          alt={attachment.filename} 
          className="attachment-chip-thumb" 
          loading="lazy"
          decoding="async"
          onError={(e) => {
            // Fallback to paperclip on load error
            e.currentTarget.style.display = 'none'
          }}
        />
      ) : (
        <span className="attachment-chip-icon">{getIcon()}</span>
      )}

      <span className="attachment-chip-info">
        <span className="attachment-chip-name" title={attachment.filename}>
          {attachment.filename}
        </span>
        {readonly && (
          <span className="attachment-chip-size">
            {formatSize(attachment.size_bytes)}
          </span>
        )}
      </span>
    </>
  )

  return (
    <>
      <div className={`attachment-chip ${readonly ? 'readonly' : 'removable'}`}>
        {isPreviewable ? (
          <button
            type="button"
            className="attachment-chip-trigger"
            onClick={() => {
              if (attachment.file_type === 'image') {
                setLightboxOpen(true)
              } else if (attachment.file_type === 'document') {
                setDocPreviewOpen(true)
              }
            }}
            aria-label={attachment.filename}
          >
            {chipBody}
          </button>
        ) : (
          chipBody
        )}

        {readonly ? (
          <div className="attachment-chip-actions">
            {targetProjectId && attachment.file_type === 'document' && (
              <button
                type="button"
                className="attachment-chip-action-btn custom-tooltip-trigger tooltip-up"
                onClick={handlePromoteToProject}
                disabled={promoting || promoted}
                data-tooltip={
                  promoted
                    ? t('projects.promotedAttachment', { defaultValue: 'Disponível no projeto' })
                    : t('projects.makeAvailableInProject', { defaultValue: 'Disponibilizar no projeto' })
                }
                aria-label={t('projects.makeAvailableInProject', { defaultValue: 'Disponibilizar no projeto' })}
              >
                {promoted ? <Check size={12} /> : <FolderPlus size={12} />}
              </button>
            )}
            <button 
              type="button" 
              className="attachment-chip-action-btn custom-tooltip-trigger tooltip-up"
              onClick={handleDownload}
              data-tooltip={t('artifacts.download')}
              aria-label={t('library.download', { defaultValue: 'Baixar' })}
            >
              <Download size={12} />
            </button>
          </div>
        ) : (
          <div className="attachment-chip-actions">
            {targetProjectId && attachment.file_type === 'document' && (
              <button
                type="button"
                className="attachment-chip-action-btn custom-tooltip-trigger tooltip-up"
                onClick={handlePromoteToProject}
                disabled={promoting || promoted}
                data-tooltip={
                  promoted
                    ? t('projects.promotedAttachment', { defaultValue: 'Disponível no projeto' })
                    : t('projects.makeAvailableInProject', { defaultValue: 'Disponibilizar no projeto' })
                }
                aria-label={t('projects.makeAvailableInProject', { defaultValue: 'Disponibilizar no projeto' })}
              >
                {promoted ? <Check size={12} /> : <FolderPlus size={12} />}
              </button>
            )}
            <button 
              type="button" 
              className="attachment-chip-remove custom-tooltip-trigger tooltip-up" 
              onClick={(e) => {
                e.stopPropagation()
                onRemove?.()
              }}
              data-tooltip={t('common.remove')}
              aria-label={t('common.remove')}
            >
              <X size={12} />
            </button>
          </div>
        )}
      </div>

      {/* Lightbox para Imagens */}
      <ModalDialog
        open={lightboxOpen}
        onClose={() => setLightboxOpen(false)}
        closedBy="any"
        className="nl-dialog-auto"
        ariaLabelledBy={lightboxTitleId}
      >
        <div className="lightbox-card">
          <div className="lightbox-header">
            <span id={lightboxTitleId} className="lightbox-title">{attachment.filename}</span>
            <div className="flex gap-2">
              <button
                type="button"
                className="icon-btn custom-tooltip-trigger"
                onClick={handleDownload}
                data-tooltip={t('artifacts.downloadOriginal')}
                aria-label={t('library.download', { defaultValue: 'Baixar' })}
              >
                <Download size={16} />
              </button>
              <button
                type="button"
                className="icon-btn custom-tooltip-trigger"
                onClick={() => setLightboxOpen(false)}
                data-tooltip={t('common.close')}
                aria-label={t('common.close')}
              >
                <X size={16} />
              </button>
            </div>
          </div>
          <div className="lightbox-body">
            <img src={fileUrl} alt={attachment.filename} className="lightbox-img" />
          </div>
        </div>
      </ModalDialog>

      {/* Modal de visualização de texto para Documentos */}
      <ModalDialog
        open={docPreviewOpen}
        onClose={() => setDocPreviewOpen(false)}
        closedBy="any"
        className="nl-dialog-auto"
        ariaLabelledBy={docTitleId}
      >
        <div className="confirm-delete-modal-card doc-preview-modal">
          <div className="flex justify-between items-center mb-4 pb-2 border-b border-hairline">
            <h3 id={docTitleId} className="text-lg font-semibold flex items-center gap-2">
              <FileText size={18} className="text-orange-500" />
              {attachment.filename}
            </h3>
            <div className="flex gap-2">
              <button
                type="button"
                className="icon-btn custom-tooltip-trigger"
                onClick={handleDownload}
                data-tooltip={t('artifacts.download')}
                aria-label={t('library.download', { defaultValue: 'Baixar' })}
              >
                <Download size={14} />
              </button>
              <button
                type="button"
                className="icon-btn custom-tooltip-trigger"
                onClick={() => setDocPreviewOpen(false)}
                data-tooltip={t('common.close')}
                aria-label={t('common.close')}
              >
                <X size={14} />
              </button>
            </div>
          </div>
          <div className="doc-preview-content">
            {attachment.extracted_text ? (
              <pre>{attachment.extracted_text}</pre>
            ) : (
              <div className="doc-preview-loading">
                {t('chat.loadingDocContent')}
              </div>
            )}
          </div>
        </div>
      </ModalDialog>
    </>
  )
}
