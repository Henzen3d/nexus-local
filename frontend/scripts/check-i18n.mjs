#!/usr/bin/env node
// check-i18n.mjs — compara as chaves de `pt-BR.json` (referência) com os outros
// locales e falha se faltar chave em algum deles (F5.5.4).
//
//   node scripts/check-i18n.mjs                  # todas as chaves dos locales
//   node scripts/check-i18n.mjs proactive        # só a subárvore `proactive.*`
//   node scripts/check-i18n.mjs --strict         # também falha com chaves extras / duplicadas
//   node scripts/check-i18n.mjs --check-usage    # também valida o uso literal no código
//   node scripts/check-i18n.mjs --check-usage --warn-only  # só avisa (não falha)
//
// Os JSONs têm chaves duplicadas herdadas (o último valor vence no JSON.parse);
// por padrão apenas avisamos — `--strict` transforma em erro.
//
// `--check-usage` percorre `src/**/*.ts(x)` e verifica se todo `t('chave.literal')`
// existe no `pt-BR.json`. Chamadas dinâmicas (`t(variavel)`, templates com `${}`)
// são ignoradas; linhas marcadas com `// i18n-ignore` também.

import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const localesDir = join(here, '..', 'src', 'i18n', 'locales')
const srcDir = join(here, '..', 'src')
const REFERENCE = 'pt-BR'

const args = process.argv.slice(2)
const strict = args.includes('--strict')
const checkUsage = args.includes('--check-usage')
const warnOnly = args.includes('--warn-only')
const prefix = args.find((a) => !a.startsWith('--')) || ''

function flatten(obj, base = '', out = new Map()) {
  for (const [k, v] of Object.entries(obj)) {
    const key = base ? `${base}.${k}` : k
    if (v && typeof v === 'object' && !Array.isArray(v)) flatten(v, key, out)
    else out.set(key, v)
  }
  return out
}

/** Conta chaves duplicadas no mesmo objeto (sem parser completo: varre pares "chave": por nível de indentação). */
function duplicateKeys(text) {
  const dups = []
  const stack = [new Map()]
  const lines = text.split('\n')
  for (const line of lines) {
    const m = line.match(/^(\s*)"([^"]+)"\s*:\s*(\{)?/)
    const closes = (line.match(/^\s*[}\]]/) || [])[0]
    if (closes) stack.pop()
    if (!m) continue
    const depth = m[1].length / 2
    while (stack.length > depth) stack.pop()
    while (stack.length < depth) stack.push(new Map())
    const scope = stack[stack.length - 1]
    scope.set(m[2], (scope.get(m[2]) || 0) + 1)
    if (scope.get(m[2]) === 2) dups.push(m[2])
    if (m[3]) stack.push(new Map())
  }
  return dups
}

/** Lista recursivamente os arquivos de código (`.ts` / `.tsx`) de `src/`. */
function walkSource(dir, out = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === 'node_modules' || entry.name.startsWith('.')) continue
    const full = join(dir, entry.name)
    if (entry.isDirectory()) walkSource(full, out)
    else if (/\.tsx?$/.test(entry.name)) out.push(full)
  }
  return out
}

// `t('chave.literal')` / `t("chave.literal")` / `t(\`chave.literal\`)`.
const USAGE_RE = /\bt\(\s*(['"`])([^'"`]*)\1/g

/** Extrai as chaves literais usadas por `t(...)` em um arquivo, com a linha. */
function usageKeys(text) {
  const lines = text.split('\n')
  const found = new Map()
  let m
  USAGE_RE.lastIndex = 0
  while ((m = USAGE_RE.exec(text))) {
    const key = m[2]
    // Sem ponto = provavelmente outro contexto; `${` = template dinâmico.
    if (!key.includes('.') || key.includes('${') || !/^[\w.-]+$/.test(key)) continue
    const line = text.slice(0, m.index).split('\n').length
    if (lines[line - 1]?.includes('i18n-ignore') || lines[line - 2]?.includes('i18n-ignore')) continue
    if (!found.has(key)) found.set(key, line)
  }
  return found
}

const files = readdirSync(localesDir).filter((f) => f.endsWith('.json'))
const load = (f) => JSON.parse(readFileSync(join(localesDir, f), 'utf8'))
const refKeys = [...flatten(load(`${REFERENCE}.json`)).keys()].filter((k) => k.startsWith(prefix))

let failed = false
console.log(`i18n check — referência ${REFERENCE} (${refKeys.length} chaves${prefix ? ` em "${prefix}"` : ''})`)
for (const file of files.sort()) {
  const locale = file.replace(/\.json$/, '')
  const text = readFileSync(join(localesDir, file), 'utf8')
  const keys = new Set([...flatten(JSON.parse(text)).keys()].filter((k) => k.startsWith(prefix)))
  const missing = refKeys.filter((k) => !keys.has(k))
  const extra = [...keys].filter((k) => !refKeys.includes(k))
  const dups = prefix ? [] : duplicateKeys(text)
  const status = missing.length ? 'FALTANDO' : 'ok'
  console.log(`  ${locale.padEnd(7)} ${status}  faltando=${missing.length} extras=${extra.length} duplicadas=${dups.length}`)
  for (const k of missing.slice(0, 50)) console.log(`      - ${k}`)
  if (missing.length > 50) console.log(`      … e mais ${missing.length - 50}`)
  if (missing.length) failed = true
  if (strict && (extra.length || dups.length)) {
    failed = true
    for (const k of extra.slice(0, 20)) console.log(`      + extra: ${k}`)
    for (const k of dups.slice(0, 20)) console.log(`      ! duplicada: ${k}`)
  }
}

if (checkUsage) {
  const refAll = flatten(load(`${REFERENCE}.json`))
  const sourceFiles = walkSource(srcDir)
  let usageMissing = 0
  console.log(`\ni18n uso — ${sourceFiles.length} arquivo(s) .ts/.tsx em src/`)
  for (const file of sourceFiles.sort()) {
    const used = usageKeys(readFileSync(file, 'utf8'))
    const missing = [...used].filter(([k]) => !refAll.has(k))
    if (!missing.length) continue
    const rel = relative(join(here, '..'), file).replace(/\\/g, '/')
    usageMissing += missing.length
    console.log(`  ${rel}`)
    for (const [k, line] of missing) console.log(`      - ${k}  (linha ${line})`)
  }
  if (usageMissing) {
    console.log(`\ni18n uso: ${usageMissing} chave(s) literal(is) no código sem correspondência em ${REFERENCE}.json`)
    if (!warnOnly) failed = true
  } else {
    console.log('i18n uso: OK — todas as chaves literais existem na referência')
  }
}

if (failed) {
  console.error('\ni18n check: FALHOU')
  process.exit(1)
}
console.log('\ni18n check: OK')
