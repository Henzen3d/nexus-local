import type { WebSearchSource } from '../types'

export function sourceHost(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return url
  }
}

export function faviconUrl(url: string): string {
  const host = sourceHost(url)
  return `https://www.google.com/s2/favicons?domain=${encodeURIComponent(host)}&sz=64`
}

export function pageCountKey(count: number): 'chat.pagesCount_one' | 'chat.pagesCount_other' {
  return count === 1 ? 'chat.pagesCount_one' : 'chat.pagesCount_other'
}

export function normalizeComparableUrl(raw: string): string {
  const trimmed = raw.trim()
  const match = /^(https?):\/\/([^/?#\s]+)(\/[^?#\s]*)?([?#]\S*)?$/i.exec(trimmed)
  if (!match || /[@\\]/.test(match[2])) return trimmed
  try {
    const url = new URL(trimmed)
    const scheme = match[1].toLowerCase()
    const authority = match[2].toLowerCase()
    const host = url.port === '' ? authority.replace(/:\d+$/, '') : authority
    return `${scheme}://${host}${match[3] ?? '/'}${match[4] ?? ''}`
  } catch {
    return trimmed
  }
}

const SOURCES_HEADING = /^(?:fontes(?:[ \t]+(?:de informação|consultadas|utilizadas|citadas|e referências))?|referências|sources|references|fuentes(?:[ \t]+consultadas)?|referencias)$/iu

/**
 * Mapa índice efetivo → URL canônica, com o mesmo campo do SourceShelf
 * (`source.index ?? posição+1`). O primeiro índice vence em duplicatas.
 * Usado pelo componente de link do parser Markdown (ver citationLink.ts):
 * só links que o parser já reconheceu são vinculados — código (fence,
 * indentado ou inline) e texto puro nunca chegam aqui como link.
 */
export function buildCitationUrlMap(
  sources?: WebSearchSource[] | null,
): Map<number, string> {
  const byIndex = new Map<number, string>()
  if (!sources) return byIndex
  sources.forEach((source, idx) => {
    if (!source || typeof source.url !== 'string' || !source.url) return
    const effective = source.index ?? idx + 1
    if (Number.isSafeInteger(effective) && effective > 0 && !byIndex.has(effective)) {
      byIndex.set(effective, source.url)
    }
  })
  return byIndex
}

const CITATION_LABEL_RE = /^(\d{1,6})$/

/**
 * Índice numérico quando o conteúdo do link é exatamente um número.
 * No nó do parser, `[n](url)` chega como texto `n` (os colchetes são a
 * sintaxe do link e são consumidos); o componente de vínculo restaura os
 * colchetes ao desenhar `[n]`. Conteúdo fragmentado em strings/números é
 * juntado; qualquer outro conteúdo não é citação inline e retorna null.
 */
export function citationIndexFromChildren(children: unknown): number | null {
  let text: string | null = null
  if (typeof children === 'string') {
    text = children
  } else if (typeof children === 'number') {
    text = String(children)
  } else if (
    Array.isArray(children)
    && children.every((child) => typeof child === 'string' || typeof child === 'number')
  ) {
    text = children.join('')
  }
  if (text === null) return null
  const match = CITATION_LABEL_RE.exec(text)
  if (!match) return null
  const index = Number(match[1])
  return Number.isSafeInteger(index) ? index : null
}

function sourceSectionEntry(line: string): string | null {
  if (/^\s/.test(line)) return null
  let heading = line.trimEnd().replace(/^#{1,6}[ \t]+/, '').replace(/[ \t]+#+$/, '')
  const emphasis = /^(\*{1,2}|_{1,2})(.+?)\1(?=[ \t]*:|[ \t]|$)/.exec(heading)
  if (emphasis) {
    heading = emphasis[2] + heading.slice(emphasis[0].length)
  }
  const colon = heading.indexOf(':')
  const label = colon === -1 ? heading : heading.slice(0, colon).trimEnd()
  return SOURCES_HEADING.test(label) ? (colon === -1 ? '' : heading.slice(colon + 1).trim()) : null
}

function sourceEntryUrl(line: string): string | null {
  // A linha deve conter só a citação. Marcadores de lista, por si sós, não autorizam remover a prosa.
  if (/^(?:[ \t]*\t| {4})/.test(line)) return null
  const entry = line.trim()
    .replace(/^(?:[-*+•]|\d+[.)])[ \t]+/, '')
    .replace(/^\[\d+\][ \t]+/, '')
  const link = /^\[(?:[^\]\\]|\\.)+\]\((https?:\/\/[^\s<>]+)\)$/i.exec(entry)
  if (link) return link[1]
  const autolink = /^<(https?:\/\/[^\s<>]+)>$/i.exec(entry)
  if (autolink) return autolink[1]
  return /^https?:\/\/[^\s<>\[\]]+$/i.test(entry) ? entry : null
}

/**
 * Helper puro de apresentação para remover apenas seção final reconhecível
 * de fontes/referências duplicadas quando todos os links já constam na lista estruturada (T4.2).
 * Preserva links inéditos, blocos de código e texto substantivo.
 */
export function stripDuplicateTrailingSources(
  content: string,
  sources?: WebSearchSource[] | null,
): string {
  if (!content || !sources || sources.length === 0) {
    return content
  }

  const lines = content.split('\n')
  let fence: string | null = null
  let header: { line: number; inlineEntry: string } | null = null
  for (const [index, line] of lines.entries()) {
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line.trimEnd())
    if (fence) {
      if (marker && marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2]) {
        fence = null
      }
      continue
    }
    if (marker) {
      fence = marker[1]
      continue
    }
    const inlineEntry = sourceSectionEntry(line)
    if (inlineEntry !== null) header = { line: index, inlineEntry }
  }
  if (fence || !header) return content

  const entries = [header.inlineEntry, ...lines.slice(header.line + 1)].filter((line) => line.trim())
  if (entries.length === 0) return content

  const knownUrls = new Set(sources.map((source) => normalizeComparableUrl(source.url)))
  const allEntriesAreDuplicates = entries.every((entry) => {
    const url = sourceEntryUrl(entry)
    return url !== null && knownUrls.has(normalizeComparableUrl(url))
  })
  if (!allEntriesAreDuplicates) return content

  const body = lines.slice(0, header.line).join('\n').trimEnd()
  return body.trim() ? body : content
}
