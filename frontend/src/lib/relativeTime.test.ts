import assert from 'node:assert/strict'
import { test } from 'node:test'
import { getCapitalizedRelativeTime, getRelativeTime } from './relativeTime.ts'

/** Tradutor fake que devolve a chave + contagem, sem depender do i18next. */
const t = (key: string, options?: Record<string, unknown>) =>
  options && 'count' in options ? `${key}:${String(options.count)}` : key

/** Instante UTC a partir de uma data LOCAL — evita depender do fuso do runner. */
const iso = (date: Date) => date.toISOString()

test('retorna vazio para timestamp ausente ou inválido', () => {
  assert.equal(getRelativeTime(null, t), '')
  assert.equal(getRelativeTime(undefined, t), '')
  assert.equal(getRelativeTime('invalid', t), '')
  assert.equal(getRelativeTime(null, t, { fallback: '—' }), '—')
})

test('usa as chaves de tempo relativo do i18n', () => {
  const now = new Date(2026, 10, 20, 12, 0, 0)
  assert.equal(getRelativeTime(iso(new Date(now.getTime() - 30_000)), t, { now }), 'time.justNow')
  assert.equal(getRelativeTime(iso(new Date(now.getTime() - 30 * 60_000)), t, { now }), 'time.minutesAgo:30')
  assert.equal(getRelativeTime(iso(new Date(now.getTime() - 4 * 3_600_000)), t, { now }), 'time.hoursAgo:4')
  assert.equal(getRelativeTime(iso(new Date(2026, 10, 19, 12, 0, 0)), t, { now }), 'time.yesterday')
  assert.equal(getRelativeTime(iso(new Date(2026, 10, 17, 12, 0, 0)), t, { now }), 'time.daysAgo:3')
})

test('datas com mais de uma semana viram data absoluta no locale pedido', () => {
  const now = new Date(2026, 10, 20, 12, 0, 0)
  const text = getRelativeTime(iso(new Date(2026, 10, 1, 12, 0, 0)), t, { now, locale: 'en-US' })
  assert.match(text, /Nov/)
})

test('capitaliza a primeira letra para linhas de lista', () => {
  const now = new Date(2026, 10, 20, 12, 0, 0)
  assert.equal(
    getCapitalizedRelativeTime(iso(new Date(2026, 10, 19, 12, 0, 0)), t, { now }),
    'Time.yesterday',
  )
})
