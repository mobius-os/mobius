function labelForEffort(value) {
  return String(value)
    .replace(/[-_]+/g, ' ')
    .replace(/^./, (letter) => letter.toUpperCase())
}

/**
 * Resolves the effort scale for one registry model.
 *
 * Providers still supply the default scale, while an optional
 * `effort_levels` array on a model can narrow, reorder, or extend it. An
 * empty array means the model takes no effort setting, so pickers hide the
 * control. That keeps today's registry backwards-compatible and gives future
 * models a declarative capability surface instead of adding model-id
 * conditionals to every picker.
 */
export function modelEfforts(providerEfforts, model) {
  const defaults = Array.isArray(providerEfforts) ? providerEfforts : []
  const levels = model?.effort_levels
  if (!Array.isArray(levels)) return defaults
  if (levels.length === 0) return []

  const known = new Map(defaults.map((effort) => [effort.value, effort]))
  const resolved = []
  const seen = new Set()
  for (const entry of levels) {
    const value = typeof entry === 'string' ? entry : entry?.value
    if (!value || seen.has(value)) continue
    seen.add(value)
    resolved.push(
      known.get(value) || {
        value,
        label: typeof entry === 'object' && entry?.label
          ? entry.label
          : labelForEffort(value),
      },
    )
  }
  return resolved.length ? resolved : defaults
}

export function validEffort(efforts, preferred, modelDefault) {
  const rows = Array.isArray(efforts) ? efforts : []
  if (rows.some((effort) => effort.value === preferred)) return preferred
  if (rows.some((effort) => effort.value === modelDefault)) return modelDefault
  return rows.find((effort) => effort.value === 'medium')?.value
    || rows[0]?.value
    || null
}

export function rememberEffort(effortsByProvider, provider, effort) {
  const next = { ...effortsByProvider }
  if (effort == null) delete next[provider]
  else next[provider] = effort
  return next
}

export function modelSelectionSettings(model, effort, effortsByProvider) {
  return { model, effort, effort_by_provider: effortsByProvider }
}
