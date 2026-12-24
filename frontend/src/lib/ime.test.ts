import assert from 'node:assert/strict'
import test from 'node:test'
import { isImeComposing } from './ime.ts'

test('isImeComposing retorna true quando nativeEvent.isComposing é true', () => {
  assert.equal(isImeComposing({ key: 'Enter', keyCode: 13, nativeEvent: { isComposing: true } }), true)
})

test('isImeComposing retorna true quando isComposing direto no evento é true', () => {
  assert.equal(isImeComposing({ key: 'Enter', keyCode: 13, isComposing: true }), true)
})

test('isImeComposing retorna true quando keyCode === 229 (Safari WebKit bug 165004)', () => {
  assert.equal(isImeComposing({ key: 'Enter', keyCode: 229, nativeEvent: { isComposing: false } }), true)
})

test('isImeComposing retorna true quando nativeEvent.keyCode === 229', () => {
  assert.equal(
    isImeComposing({ key: 'Enter', keyCode: 13, nativeEvent: { isComposing: false, keyCode: 229 } }),
    true,
  )
})

test('isImeComposing retorna false para Enter normal sem composição IME', () => {
  assert.equal(
    isImeComposing({ key: 'Enter', isComposing: false, keyCode: 13, nativeEvent: { isComposing: false, keyCode: 13 } }),
    false,
  )
  assert.equal(isImeComposing({ key: 'Enter' }), false)
})
