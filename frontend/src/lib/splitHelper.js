// Pane ratio rules shared by the workspace divider and its pane model. A ratio is
// the first pane's share of the available axis (0–1).

export const ARROW_STEP_RATIO = 0.04       // 4% per arrow key step

// Clamp ratio to keep both panes usable.
// `minContentPx` and `minChatPx` in pixels; `totalPx` is the available axis.
// Returns a ratio in [0, 1].
export function clampRatio(ratio, totalPx, minContentPx, minChatPx) {
  if (totalPx <= 0) return ratio
  const lo = minContentPx / totalPx
  const hi = 1 - minChatPx / totalPx
  if (hi < lo) return 0.5          // mount too small to satisfy both minimums
  return Math.min(hi, Math.max(lo, ratio))
}
