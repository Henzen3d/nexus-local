import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'

const css = readFileSync(new URL('../index.css', import.meta.url), 'utf8')
const swSource = readFileSync(new URL('../sw.ts', import.meta.url), 'utf8')

test('T-10: content-visibility adiado só nas mensagens antigas e com contain-intrinsic-size', () => {
  const at = css.indexOf('@supports (content-visibility: auto)')
  assert.ok(at >= 0, 'index.css precisa do bloco @supports (content-visibility: auto)')

  const blockEnd = css.indexOf('\n}\n', css.indexOf('{', at))
  const block = css.slice(at, blockEnd)
  assert.ok(
    block.includes('.messages-area .message:nth-last-child(n + 4):not(.generating)'),
    'o deferimento deve excluir as 3 últimas mensagens e a bolha generating',
  )
  assert.ok(block.includes('content-visibility: auto;'))
  assert.ok(
    block.includes('contain-intrinsic-size: auto none auto 120px;'),
    'content-visibility: auto exige contain-intrinsic-size para evitar saltos de layout',
  )
})

test('T-10: service worker chama clientsClaim() para assumir as abas já abertas', () => {
  assert.match(swSource, /import \{[^}]*clientsClaim[^}]*\} from 'workbox-core'/)
  const skipAt = swSource.indexOf('self.skipWaiting()')
  const claimAt = swSource.indexOf('clientsClaim()')
  assert.ok(skipAt >= 0, 'sw.ts mantém self.skipWaiting()')
  assert.ok(claimAt > skipAt, 'clientsClaim() deve rodar depois de self.skipWaiting()')
})
