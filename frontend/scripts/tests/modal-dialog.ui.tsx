import React from 'react'
import assert from 'node:assert/strict'
import { test } from 'node:test'
import Renderer, { act } from 'react-test-renderer'
import { ModalDialog } from '../../src/components/ui/ModalDialog'

interface MockDialogNode {
  open: boolean
  returnValue: string
  showModalCalls: number
  closeCalls: number
  listeners: Map<string, Set<(ev: Event) => void>>
  showModal: () => void
  close: () => void
  addEventListener: (type: string, fn: (ev: Event) => void) => void
  removeEventListener: (type: string, fn: (ev: Event) => void) => void
  getBoundingClientRect: () => DOMRect
  dispatch: (type: string, ev?: Partial<Event> & Record<string, unknown>) => Event
}

function createMockDialog(): MockDialogNode {
  const listeners = new Map<string, Set<(ev: Event) => void>>()
  const node: MockDialogNode = {
    open: false,
    returnValue: 'stale',
    showModalCalls: 0,
    closeCalls: 0,
    listeners,
    showModal() {
      this.open = true
      this.showModalCalls += 1
    },
    close() {
      if (!this.open) return
      this.open = false
      this.closeCalls += 1
      this.dispatch('close')
    },
    addEventListener(type, fn) {
      const set = listeners.get(type) ?? new Set()
      set.add(fn)
      listeners.set(type, set)
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn)
    },
    getBoundingClientRect() {
      return {
        left: 100,
        right: 500,
        top: 100,
        bottom: 400,
        width: 400,
        height: 300,
        x: 100,
        y: 100,
        toJSON() {
          return {}
        },
      } as DOMRect
    },
    dispatch(type, extra = {}) {
      let defaultPrevented = false
      const ev = {
        type,
        preventDefault() {
          defaultPrevented = true
        },
        get defaultPrevented() {
          return defaultPrevented
        },
        ...extra,
      } as unknown as Event
      for (const fn of listeners.get(type) ?? []) {
        fn(ev)
      }
      return ev
    },
  }
  return node
}

test('ModalDialog opens via showModal(), omits role="dialog"/aria-modal, and resets returnValue', () => {
  const mockDialog = createMockDialog()
  let closeCalled = 0
  let view: Renderer.ReactTestRenderer

  act(() => {
    view = Renderer.create(
      <ModalDialog open={true} onClose={() => { closeCalled += 1 }} ariaLabel="Teste modal">
        <p>Conteudo</p>
      </ModalDialog>,
      { createNodeMock: () => mockDialog },
    )
  })

  const dialogEl = view!.root.findByType('dialog')
  assert.equal(dialogEl.props.role, undefined)
  assert.equal(dialogEl.props['aria-modal'], undefined)
  assert.equal(dialogEl.props.open, undefined)
  assert.equal(dialogEl.props.closedby, 'any')
  assert.equal(dialogEl.props['aria-label'], 'Teste modal')
  assert.equal(mockDialog.showModalCalls, 1)
  assert.equal(mockDialog.open, true)

  // Native close event resets returnValue and calls onClose once
  act(() => {
    mockDialog.close()
  })
  assert.equal(mockDialog.returnValue, '')
  assert.equal(closeCalled, 1)

  // Updating open to false does not re-call onClose
  act(() => {
    view!.update(
      <ModalDialog open={false} onClose={() => { closeCalled += 1 }} ariaLabel="Teste modal">
        <p>Conteudo</p>
      </ModalDialog>,
    )
  })
  assert.equal(closeCalled, 1)
  assert.equal(view!.root.findByType('dialog').children.length, 0)

  act(() => {
    view!.unmount()
  })
})

test('ModalDialog honors canClose and closedBy="none" on cancel and Safari pointer fallback', () => {
  const mockDialog = createMockDialog()
  let allowed = false
  let closeCalled = 0
  let view: Renderer.ReactTestRenderer

  act(() => {
    view = Renderer.create(
      <ModalDialog
        open={true}
        onClose={() => { closeCalled += 1 }}
        canClose={() => allowed}
        closedBy="any"
      >
        <p>Protegido</p>
      </ModalDialog>,
      { createNodeMock: () => mockDialog },
    )
  })

  // Cancel prevented while canClose returns false
  let cancelEv: Event
  act(() => {
    cancelEv = mockDialog.dispatch('cancel')
  })
  assert.equal(cancelEv!.defaultPrevented, true)

  // Safari fallback: click outside does NOT close while canClose returns false
  act(() => {
    mockDialog.dispatch('pointerdown', { clientX: 20, clientY: 20 })
    mockDialog.dispatch('pointerup', { clientX: 20, clientY: 20 })
  })
  assert.equal(mockDialog.open, true)
  assert.equal(closeCalled, 0)

  // Text-selection drag from inside to outside must NOT close even when allowed = true
  allowed = true
  act(() => {
    mockDialog.dispatch('pointerdown', { clientX: 200, clientY: 200 })
    mockDialog.dispatch('pointerup', { clientX: 20, clientY: 20 })
  })
  assert.equal(mockDialog.open, true)
  assert.equal(closeCalled, 0)

  // Press and release outside when allowed = true closes via Safari fallback
  act(() => {
    mockDialog.dispatch('pointerdown', { clientX: 20, clientY: 20 })
    mockDialog.dispatch('pointerup', { clientX: 20, clientY: 20 })
  })
  assert.equal(mockDialog.open, false)
  assert.equal(closeCalled, 1)

  act(() => {
    view!.unmount()
  })
})

test('ModalDialog survives partial Node mocks without showModal/close', () => {
  let view: Renderer.ReactTestRenderer
  act(() => {
    view = Renderer.create(
      <ModalDialog open={false} onClose={() => {}}>
        <p>Safe</p>
      </ModalDialog>,
      { createNodeMock: () => ({ addEventListener() {}, removeEventListener() {} }) },
    )
  })
  assert.ok(view!.root.findByType('dialog'))
  act(() => {
    view!.unmount()
  })
})
