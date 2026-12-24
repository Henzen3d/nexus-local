import React, { useEffect, useRef, type RefObject } from 'react'
import { useStore } from '../store/useStore'
import { StreamingBubble } from './MessageBubble'
import { streamScrollBehavior, streamScrollStep } from '../lib/scrollPolicy'

const scrollBehavior = streamScrollBehavior(true)

export const StreamingTail = React.memo(function StreamingTail({
  sentinelRef,
  messagesAreaRef,
  stickToBottom,
}: {
  sentinelRef: RefObject<HTMLDivElement | null>
  messagesAreaRef: RefObject<HTMLDivElement | null>
  stickToBottom: boolean
}) {
  const streamingContent = useStore((s) => s.streamingContent)
  const isStreaming = useStore((s) => s.isStreaming)

  const bubbleRef = useRef<HTMLDivElement>(null)

  // O Markdown pode mudar de altura depois que o token chegou (useDeferredValue).
  useEffect(() => {
    const container = messagesAreaRef.current
    const bubble = bubbleRef.current
    if (!stickToBottom || !container || !bubble || typeof ResizeObserver === 'undefined') return
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)')
    let frame = 0
    let lastTime = 0
    let lastTop = container.scrollTop
    const follow = (now: number) => {
      frame = 0
      const top = container.scrollTop
      const gap = container.scrollHeight - top - container.clientHeight
      // Não disputar a rolagem com o leitor nem saltar para blocos distantes.
      if (top < lastTop - 1 || gap >= 180 || gap < 1) return
      const delta = reduced.matches ? gap : streamScrollStep(gap, now - lastTime)
      container.scrollTop = top + delta
      lastTime = now
      lastTop = container.scrollTop
      if (lastTop > top && delta < gap) frame = requestAnimationFrame(follow)
    }
    const observer = new ResizeObserver(() => {
      if (frame) return
      lastTime = performance.now()
      frame = requestAnimationFrame(follow)
    })
    observer.observe(bubble)
    return () => {
      observer.disconnect()
      cancelAnimationFrame(frame)
    }
  }, [stickToBottom, messagesAreaRef])

  useEffect(() => {
    if (typeof ResizeObserver !== 'undefined' || !streamingContent || !stickToBottom) return
    const container = messagesAreaRef.current
    if (!container) return
    const threshold = 180
    const isNearBottom = container.scrollHeight - container.scrollTop - container.clientHeight < threshold
    if (!isNearBottom) return
    const node = sentinelRef.current
    if (!node || typeof node.scrollIntoView !== 'function') return
    node.scrollIntoView({
      behavior: scrollBehavior,
      block: 'end',
    })
  }, [streamingContent, stickToBottom, sentinelRef, messagesAreaRef])

  if (!isStreaming) return null
  return <StreamingBubble bubbleRef={bubbleRef} content={streamingContent} />
})
