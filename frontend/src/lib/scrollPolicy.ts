// Converge em ~150 ms para uma linha, independentemente da taxa de quadros.
export function streamScrollStep(distance: number, elapsedMs: number): number {
  if (distance <= 1) return Math.max(0, distance)
  return Math.min(distance, Math.max(1, distance * (1 - Math.exp(-elapsedMs / 48))))
}

export function streamScrollBehavior(isStreaming: boolean): ScrollBehavior {
  return isStreaming ? "auto" : "smooth"
}
