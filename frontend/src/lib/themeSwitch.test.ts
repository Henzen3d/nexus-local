import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

test('troca de tema é atômica: transições desligadas durante o swap', () => {
  const css = read('../index.css')
  assert.ok(css.includes('html.theme-switching *'))
  assert.ok(css.includes('html.theme-switching *::before'))
  assert.ok(css.includes('html.theme-switching *::after'))
  assert.ok(/html\.theme-switching \*[\s\S]*?transition: none !important/.test(css))

  const sync = read('../components/ThemeSync.tsx')
  // A classe precisa entrar ANTES do atributo, senão o swap já anima.
  const addIndex = sync.indexOf("classList.add('theme-switching')")
  const attrIndex = sync.indexOf("setAttribute('data-theme'")
  assert.ok(addIndex > -1 && attrIndex > -1)
  assert.ok(addIndex < attrIndex, 'theme-switching deve ser adicionado antes de data-theme')

  // Duplo rAF garante um frame pintado antes de religar as transições.
  assert.equal(sync.match(/requestAnimationFrame/g)?.length, 2)
  assert.ok(sync.includes("classList.remove('theme-switching')"))
})

test('App não assina o tema (evita re-render da árvore inteira no toggle)', () => {
  const app = read('../App.tsx')
  assert.ok(!app.includes('s.theme'), 'App.tsx não deve ler theme do store')
  assert.ok(app.includes('<ThemeSync />'))
})

test('Sidebar não assina theme na lista de conversas', () => {
  const sidebar = read('../components/Sidebar.tsx')
  const sliceStart = sidebar.indexOf('useStore(useShallow(')
  const sliceEnd = sidebar.indexOf('})))', sliceStart)
  assert.ok(sliceStart > -1 && sliceEnd > sliceStart)
  assert.ok(!sidebar.slice(sliceStart, sliceEnd).includes('theme'))
  assert.ok(sidebar.includes('function SidebarThemeToggle()'))
})
