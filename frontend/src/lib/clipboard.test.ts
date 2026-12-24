import assert from 'node:assert/strict'
import test from 'node:test'
import { copyToClipboard, legacyCopy, nextStatusAnnouncement } from './clipboard.ts'

function stubGlobals(opts: {
  navigator?: unknown
  document?: unknown
}) {
  const origNavDesc = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  const origDocDesc = Object.getOwnPropertyDescriptor(globalThis, 'document')

  if ('navigator' in opts) {
    Object.defineProperty(globalThis, 'navigator', {
      value: opts.navigator,
      configurable: true,
      writable: true,
    })
  }
  if ('document' in opts) {
    Object.defineProperty(globalThis, 'document', {
      value: opts.document,
      configurable: true,
      writable: true,
    })
  }

  return () => {
    if (origNavDesc) {
      Object.defineProperty(globalThis, 'navigator', origNavDesc)
    } else {
      delete (globalThis as { navigator?: unknown }).navigator
    }
    if (origDocDesc) {
      Object.defineProperty(globalThis, 'document', origDocDesc)
    } else {
      delete (globalThis as { document?: unknown }).document
    }
  }
}

function createFakeDocument(opts: {
  execResult?: boolean
  execThrows?: boolean
  activeElement?: { focus: (arg?: { preventScroll?: boolean }) => void } | null
}) {
  const appended: Array<Record<string, unknown>> = []
  const removed: Array<Record<string, unknown>> = []
  const execCalls: string[] = []
  const createdFields: Array<Record<string, unknown>> = []

  const doc = {
    activeElement: opts.activeElement ?? null,
    createElement(tag: string) {
      const attrs: Record<string, string> = {}
      let selected = false
      const field: Record<string, unknown> = {
        tagName: tag.toUpperCase(),
        value: '',
        readOnly: false,
        style: { cssText: '' },
        setAttribute(k: string, v: string) {
          attrs[k] = v
        },
        getAttribute(k: string) {
          return attrs[k]
        },
        select() {
          selected = true
          field.wasSelected = true
        },
        wasSelected: selected,
        remove() {
          removed.push(field)
        },
      }
      createdFields.push(field)
      return field
    },
    body: {
      append(node: Record<string, unknown>) {
        appended.push(node)
      },
      appendChild(node: Record<string, unknown>) {
        appended.push(node)
      },
      removeChild(node: Record<string, unknown>) {
        removed.push(node)
      },
    },
    execCommand(cmd: string) {
      execCalls.push(cmd)
      if (opts.execThrows) throw new Error('execCommand error')
      return opts.execResult ?? true
    },
  }

  return { doc, appended, removed, execCalls, createdFields }
}

test('copyToClipboard usa navigator.clipboard.writeText quando disponível e resolve true', async () => {
  const written: string[] = []
  const { doc, execCalls } = createFakeDocument({ execResult: true })
  const restore = stubGlobals({
    navigator: {
      clipboard: {
        writeText: async (text: string) => {
          written.push(text)
        },
      },
    },
    document: doc,
  })

  try {
    const ok = await copyToClipboard('const x = 42')
    assert.equal(ok, true)
    assert.deepEqual(written, ['const x = 42'])
    assert.deepEqual(execCalls, [])
  } finally {
    restore()
  }
})

test('copyToClipboard faz fallback para document.execCommand("copy") quando writeText rejeita', async () => {
  const focusCalls: Array<{ preventScroll?: boolean } | undefined> = []
  const { doc, appended, removed, execCalls, createdFields } = createFakeDocument({
    execResult: true,
    activeElement: {
      focus(arg) {
        focusCalls.push(arg)
      },
    },
  })
  const restore = stubGlobals({
    navigator: {
      clipboard: {
        writeText: async () => {
          throw new Error('NotAllowedError')
        },
      },
    },
    document: doc,
  })

  try {
    const ok = await copyToClipboard('texto fallback')
    assert.equal(ok, true)
    assert.deepEqual(execCalls, ['copy'])
    assert.equal(createdFields.length, 1)
    assert.equal(createdFields[0].value, 'texto fallback')
    assert.equal(createdFields[0].readOnly, true)
    assert.equal(createdFields[0].wasSelected, true)
    assert.equal(appended.length, 1)
    assert.equal(removed.length, 1)
    assert.deepEqual(focusCalls, [{ preventScroll: true }])
  } finally {
    restore()
  }
})

test('copyToClipboard faz fallback em contexto HTTP LAN sem navigator.clipboard e restaura foco', async () => {
  const focusCalls: Array<{ preventScroll?: boolean } | undefined> = []
  const { doc, execCalls, removed } = createFakeDocument({
    execResult: true,
    activeElement: {
      focus(arg) {
        focusCalls.push(arg)
      },
    },
  })
  const restore = stubGlobals({
    navigator: {},
    document: doc,
  })

  try {
    const ok = await copyToClipboard('http://192.168.1.10')
    assert.equal(ok, true)
    assert.deepEqual(execCalls, ['copy'])
    assert.equal(removed.length, 1)
    assert.deepEqual(focusCalls, [{ preventScroll: true }])
  } finally {
    restore()
  }
})

test('copyToClipboard retorna false quando primário e fallback falham, removendo textarea e restaurando foco', async () => {
  const focusCalls: Array<{ preventScroll?: boolean } | undefined> = []
  const { doc, removed, execCalls } = createFakeDocument({
    execResult: false,
    activeElement: {
      focus(arg) {
        focusCalls.push(arg)
      },
    },
  })
  const restore = stubGlobals({
    navigator: {
      clipboard: {
        writeText: async () => {
          throw new Error('Denied')
        },
      },
    },
    document: doc,
  })

  try {
    const ok = await copyToClipboard('falha total')
    assert.equal(ok, false)
    assert.deepEqual(execCalls, ['copy'])
    assert.equal(removed.length, 1)
    assert.deepEqual(focusCalls, [{ preventScroll: true }])
  } finally {
    restore()
  }
})

test('legacyCopy retorna false se execCommand lançar exceção e ainda limpa DOM e foco', () => {
  const focusCalls: Array<{ preventScroll?: boolean } | undefined> = []
  const { doc, removed } = createFakeDocument({
    execThrows: true,
    activeElement: {
      focus(arg) {
        focusCalls.push(arg)
      },
    },
  })
  const restore = stubGlobals({ document: doc })

  try {
    const ok = legacyCopy('erro execCommand')
    assert.equal(ok, false)
    assert.equal(removed.length, 1)
    assert.deepEqual(focusCalls, [{ preventScroll: true }])
  } finally {
    restore()
  }
})

test('copyToClipboard retorna false para string vazia sem acionar clipboard', async () => {
  let called = false
  const { doc, execCalls } = createFakeDocument({ execResult: true })
  const restore = stubGlobals({
    navigator: {
      clipboard: {
        writeText: async () => {
          called = true
        },
      },
    },
    document: doc,
  })

  try {
    assert.equal(await copyToClipboard(''), false)
    assert.equal(called, false)
    assert.deepEqual(execCalls, [])
  } finally {
    restore()
  }
})

test('nextStatusAnnouncement alterna sufixo \\u00A0 em mensagens repetidas para VoiceOver', () => {
  const first = nextStatusAnnouncement('', 'Copiado!')
  assert.equal(first, 'Copiado!')
  const second = nextStatusAnnouncement(first, 'Copiado!')
  assert.equal(second, 'Copiado!\u00A0')
  const third = nextStatusAnnouncement(second, 'Copiado!')
  assert.equal(third, 'Copiado!')
  assert.equal(nextStatusAnnouncement(third, ''), '')
})
