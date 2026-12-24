import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  isPointOutsideRect,
  notifyDialogOpened,
  onDialogOpened,
  shouldDismissOnBackdropClick,
  supportsDialogClosedBy,
} from './modalDialog.ts'

describe('modalDialog helpers', () => {
  const rect = { left: 100, right: 500, top: 80, bottom: 480 }

  it('detects points inside vs outside dialog bounding rect', () => {
    assert.equal(isPointOutsideRect({ clientX: 300, clientY: 200 }, rect), false)
    assert.equal(isPointOutsideRect({ clientX: 100, clientY: 80 }, rect), false)
    assert.equal(isPointOutsideRect({ clientX: 500, clientY: 480 }, rect), false)

    assert.equal(isPointOutsideRect({ clientX: 99, clientY: 200 }, rect), true)
    assert.equal(isPointOutsideRect({ clientX: 501, clientY: 200 }, rect), true)
    assert.equal(isPointOutsideRect({ clientX: 300, clientY: 79 }, rect), true)
    assert.equal(isPointOutsideRect({ clientX: 300, clientY: 481 }, rect), true)
  })

  it('requires both press and release outside and closedBy="any"', () => {
    assert.equal(shouldDismissOnBackdropClick(true, true, 'any'), true)
    // Text-selection drag starting inside and ending outside must NOT dismiss
    assert.equal(shouldDismissOnBackdropClick(false, true, 'any'), false)
    // Press outside and drag inside must NOT dismiss
    assert.equal(shouldDismissOnBackdropClick(true, false, 'any'), false)
    // Respects closedBy modes
    assert.equal(shouldDismissOnBackdropClick(true, true, 'closerequest'), false)
    assert.equal(shouldDismissOnBackdropClick(true, true, 'none'), false)
    // Respects canClose guard
    assert.equal(shouldDismissOnBackdropClick(true, true, 'any', () => false), false)
    assert.equal(shouldDismissOnBackdropClick(true, true, 'any', () => true), true)
  })

  it('safely detects closedBy support when HTMLDialogElement is absent or present', () => {
    const original = globalThis.HTMLDialogElement
    try {
      delete (globalThis as { HTMLDialogElement?: unknown }).HTMLDialogElement
      assert.equal(supportsDialogClosedBy(), false)

      ;(globalThis as { HTMLDialogElement?: unknown }).HTMLDialogElement = class {
        get closedBy() {
          return 'any'
        }
      }
      assert.equal(supportsDialogClosedBy(), true)

      ;(globalThis as { HTMLDialogElement?: unknown }).HTMLDialogElement = class {}
      assert.equal(supportsDialogClosedBy(), false)
    } finally {
      if (original === undefined) {
        delete (globalThis as { HTMLDialogElement?: unknown }).HTMLDialogElement
      } else {
        globalThis.HTMLDialogElement = original
      }
    }
  })

  it('notifies and unsubscribes dialog-open listeners safely', () => {
    let calls = 0
    const off = onDialogOpened(() => {
      calls += 1
    })
    const offThrowing = onDialogOpened(() => {
      throw new Error('boom')
    })

    notifyDialogOpened()
    assert.equal(calls, 1)

    off()
    offThrowing()
    notifyDialogOpened()
    assert.equal(calls, 1)
  })
})
