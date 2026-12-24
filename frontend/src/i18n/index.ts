import i18n from 'i18next'
import { initReactI18next } from 'react-i18next'

import ptBR from './locales/pt-BR.json'
import enUS from './locales/en-US.json'

export const SUPPORTED_LOCALES = [
  { code: 'pt-BR', nativeName: 'Português (Brasil)' },
  { code: 'en-US', nativeName: 'English (United States)' },
  { code: 'fr-FR', nativeName: 'Français (France)' },
  { code: 'de-DE', nativeName: 'Deutsch (Deutschland)' },
  { code: 'ja', nativeName: '日本語' },
  { code: 'ko', nativeName: '한국어' },
  { code: 'es-419', nativeName: 'Español (Latinoamérica)' },
  { code: 'es-ES', nativeName: 'Español (España)' },
] as const

export type LocaleCode = (typeof SUPPORTED_LOCALES)[number]['code']

export const LOCALE_STORAGE_KEY = 'nexuslocal_locale'

// Only pt-BR (reference) and en-US (fallback) ship in the initial bundle.
// Every other locale is a separate chunk fetched the first time it is needed.
const resources = {
  'pt-BR': { translation: ptBR },
  'en-US': { translation: enUS },
}

type LocaleModule = { default: Record<string, unknown> }

const LAZY_LOCALE_LOADERS: Record<string, () => Promise<LocaleModule>> = {
  'fr-FR': () => import('./locales/fr-FR.json'),
  'de-DE': () => import('./locales/de-DE.json'),
  ja: () => import('./locales/ja.json'),
  ko: () => import('./locales/ko.json'),
  'es-419': () => import('./locales/es-419.json'),
  'es-ES': () => import('./locales/es-ES.json'),
}

const loadedLocales = new Set<string>(Object.keys(resources))
const localeLoads = new Map<string, Promise<void>>()

function isSupportedLocale(lng: string): lng is LocaleCode {
  return SUPPORTED_LOCALES.some((l) => l.code === lng)
}

/**
 * Makes sure the resource bundle for `lng` is available. Bundled locales
 * resolve immediately; the rest are fetched on demand (once per page load).
 */
export function ensureLocale(lng: string): Promise<void> {
  if (loadedLocales.has(lng)) return Promise.resolve()
  const load = LAZY_LOCALE_LOADERS[lng]
  if (!load) return Promise.resolve()

  const inFlight = localeLoads.get(lng)
  if (inFlight) return inFlight

  const promise = load()
    .then((mod) => {
      i18n.addResourceBundle(lng, 'translation', mod.default ?? mod, true, true)
      loadedLocales.add(lng)
    })
    .catch((err) => {
      // Keep the app usable: fall back to English instead of blocking the UI.
      console.error(`[i18n] failed to load locale "${lng}"`, err)
    })
    .finally(() => {
      localeLoads.delete(lng)
    })

  localeLoads.set(lng, promise)
  return promise
}

/** Loads the bundle (if needed), switches language and remembers the choice. */
export async function changeLocale(lng: string): Promise<void> {
  if (!isSupportedLocale(lng)) return
  await ensureLocale(lng)
  await i18n.changeLanguage(lng)
  try {
    localStorage.setItem(LOCALE_STORAGE_KEY, lng)
  } catch {
    /* ignore */
  }
}

/** Map browser language tags to our supported codes */
export function mapBrowserLanguage(lang: string | undefined | null): LocaleCode {
  // Unsupported / missing browser lang → English (global default)
  if (!lang) return 'en-US'
  const lower = lang.toLowerCase()
  if (lower.startsWith('pt')) return 'pt-BR'
  if (lower.startsWith('en')) return 'en-US'
  if (lower.startsWith('fr')) return 'fr-FR'
  if (lower.startsWith('de')) return 'de-DE'
  if (lower.startsWith('ja')) return 'ja'
  if (lower.startsWith('ko')) return 'ko'
  // Latin America Spanish variants
  if (
    lower === 'es-419' ||
    lower.startsWith('es-mx') ||
    lower.startsWith('es-ar') ||
    lower.startsWith('es-co') ||
    lower.startsWith('es-cl') ||
    lower.startsWith('es-pe') ||
    lower.startsWith('es-ve') ||
    lower.startsWith('es-uy') ||
    lower.startsWith('es-py') ||
    lower.startsWith('es-bo') ||
    lower.startsWith('es-ec') ||
    lower.startsWith('es-gt') ||
    lower.startsWith('es-cr') ||
    lower.startsWith('es-pa') ||
    lower.startsWith('es-do') ||
    lower.startsWith('es-hn') ||
    lower.startsWith('es-sv') ||
    lower.startsWith('es-ni') ||
    lower.startsWith('es-cu') ||
    lower.startsWith('es-pr')
  ) {
    return 'es-419'
  }
  if (lower.startsWith('es')) return 'es-ES'
  return 'en-US'
}

export function detectInitialLocale(): LocaleCode {
  try {
    const stored = localStorage.getItem(LOCALE_STORAGE_KEY)
    if (stored && SUPPORTED_LOCALES.some((l) => l.code === stored)) {
      return stored as LocaleCode
    }
  } catch {
    /* ignore */
  }
  if (typeof navigator !== 'undefined') {
    return mapBrowserLanguage(navigator.language)
  }
  return 'en-US'
}

export function applyDocumentLang(locale: string) {
  if (typeof document !== 'undefined') {
    const root = document.documentElement
    root.lang = locale
    // Keep browser auto-translate off (app ships its own i18n)
    root.setAttribute('translate', 'no')
    root.classList.add('notranslate')
  }
}

const initialLng = typeof window !== 'undefined' ? detectInitialLocale() : 'en-US'

i18n.use(initReactI18next).init({
  resources,
  lng: initialLng,
  // Missing keys fall back to English; unsupported browser langs also map to en-US
  fallbackLng: 'en-US',
  interpolation: { escapeValue: false },
  returnNull: false,
})

if (typeof window !== 'undefined') {
  applyDocumentLang(i18n.language)
  i18n.on('languageChanged', (lng) => applyDocumentLang(lng))
}

export default i18n
