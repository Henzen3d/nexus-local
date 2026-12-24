/**
 * Tempo relativo curto ("agora há pouco", "há 5 min", "ontem", "12 de nov.").
 *
 * Era duplicado em `ArtifactsPanel`, `LibraryPanel` e `ConversationsPanel`, com
 * regras ligeiramente diferentes. Aqui fica a versão única: `differenceInLocalDays`
 * (fronteira de meia-noite local, não 24 h corridas) + chaves `time.*` do i18n.
 */

import { differenceInLocalDays, parseUtc } from './dates.ts'

type Translate = (key: string, options?: Record<string, unknown>) => string

export interface RelativeTimeOptions {
  /** Momento de referência (default: agora). Útil para testes e para listas. */
  now?: Date
  /** Locale para datas absolutas (default: `pt-BR`). */
  locale?: string
  /** Retorno quando o timestamp é vazio/inválido (default: string vazia). */
  fallback?: string
}

export function getRelativeTime(
  timestamp: string | null | undefined,
  t: Translate,
  options: RelativeTimeOptions = {},
): string {
  const time = parseUtc(timestamp)
  if (time === null) return options.fallback ?? ''

  const now = options.now ?? new Date()
  const locale = options.locale ?? 'pt-BR'
  const date = new Date(time)
  const daysAgo = differenceInLocalDays(date, now)

  if (daysAgo === 1) return t('time.yesterday')
  if (daysAgo >= 7) return date.toLocaleDateString(locale, { day: 'numeric', month: 'short' })
  if (daysAgo > 1) return t('time.daysAgo', { count: daysAgo })

  const diffMins = Math.floor((now.getTime() - time) / 60_000)
  if (diffMins <= 1) return t('time.justNow')
  if (diffMins < 60) return t('time.minutesAgo', { count: diffMins })
  // `count` faz o i18next resolver `time.hoursAgo_one` / `time.hoursAgo_other`.
  return t('time.hoursAgo', { count: Math.floor(diffMins / 60) })
}

/** `getRelativeTime` com a primeira letra maiúscula (linhas de lista). */
export function getCapitalizedRelativeTime(
  timestamp: string | null | undefined,
  t: Translate,
  options: RelativeTimeOptions = {},
): string {
  const text = getRelativeTime(timestamp, t, options)
  return text.charAt(0).toUpperCase() + text.slice(1)
}
