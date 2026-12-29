// App rows can show a count the app reports (PUT /api/apps/{id}/badge) as a
// pill. The pill caps it so a large number never widens the row. An unread
// count (the default kind) supersedes the generic new-activity dot: a number
// already says that something is new, and how much. An updates count does not
// say that, so the dot keeps showing new activity beside it.
export const APP_BADGE_CAP = 99

export function appBadgeLabel(count) {
  const value = Number(count)
  if (!Number.isFinite(value) || value < 1) return null
  return value > APP_BADGE_CAP ? `${APP_BADGE_CAP}+` : String(Math.floor(value))
}

function badgeAnnouncement(label, kind) {
  if (kind !== 'updates') return `${label} unread`
  return `${label} ${label === '1' ? 'update' : 'updates'} available`
}

// What tapping the pill itself asks the app to open: the updates it counts.
// An unread count has no page of its own, so it opens the app like its row.
export function appBadgeIntent(item) {
  return item?.badge_kind === 'updates' ? 'updates' : undefined
}

// What a drawer row shows for its count and new activity: the pill label and
// its spoken form (app rows only), and whether the quieter activity dot
// applies.
export function drawerRowUnread(kind, item, attention) {
  const badgeLabel = kind === 'app' ? appBadgeLabel(item?.badge_count) : null
  if (!badgeLabel) return { badgeLabel, badgeAnnouncement: null, attentionDot: !!attention }
  const badgeKind = item.badge_kind
  return {
    badgeLabel,
    badgeAnnouncement: badgeAnnouncement(badgeLabel, badgeKind),
    attentionDot: !!attention && badgeKind === 'updates',
  }
}
