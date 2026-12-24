import { build } from 'esbuild'
import { mkdtemp, rm } from 'node:fs/promises'
import { resolve } from 'node:path'
import { spawnSync } from 'node:child_process'

// Bundle do teste do store REAL da pesquisa aprofundada (04B rev. 3):
// apenas `api/client` e `i18n`/`react-i18next` são simulados; o store entra inteiro.
const dir = await mkdtemp(resolve('node_modules/.dr-store-tests-'))
try {
  const outfile = resolve(dir, 'tests.mjs')
  await build({
    entryPoints: ['scripts/tests/deepResearchStore.test.ts'], outfile,
    bundle: true, platform: 'node', format: 'esm', jsx: 'automatic',
    external: ['react', 'react/jsx-runtime', 'react-test-renderer', 'lucide-react', 'node:*'],
    plugins: [{ name: 'dr-store-fakes', setup(build) {
      build.onResolve({ filter: /api\/client$/ }, () => ({ path: resolve('scripts/tests/deepResearchApiStub.ts') }))
      build.onResolve({ filter: /(^|\/)i18n$|^react-i18next$/ }, () => ({ path: resolve('scripts/tests/i18nStub.ts') }))
    } }],
  })
  const result = spawnSync(process.execPath, ['--test', outfile], { stdio: 'inherit' })
  process.exitCode = result.status ?? 1
} finally {
  await rm(dir, { recursive: true, force: true })
}
