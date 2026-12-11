// Stub mínimo de i18n/react-i18next para o bundle do store real em Node:
// o store só usa `t()` para sanitização e detecção de locale no boot.

const i18n = {
  t: (key: string): string => key,
  language: 'pt-BR',
}

export function detectInitialLocale(): string {
  return 'pt-BR'
}

export function useTranslation(): { t: (key: string) => string } {
  return { t: (key: string) => key }
}

export default i18n
