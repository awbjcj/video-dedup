import type { Decision, DuplicateGroup, VideoFile } from '../types.ts'

export function updateDecisions(
  groups: DuplicateGroup[],
  current: ReadonlyMap<number, Decision>,
  updates: Decision[],
): Map<number, Decision> {
  const next = new Map(current)
  const groupById = new Map(groups.map((group) => [group.id, group]))
  // Only the last edit of each file matters, including within a bulk action.
  const edited = new Map<number, boolean>()
  for (const update of updates) {
    const group = groupById.get(update.groupId)
    if (!group) continue
    const keepers = new Set(update.keeperIds)
    for (const file of group.files) edited.set(file.id, keepers.has(file.id))
    next.set(update.groupId, update)
  }
  for (const [groupId, decision] of next) {
    const group = groupById.get(groupId)
    if (!group?.files.some((file) => edited.has(file.id))) continue
    const previousKeepers = new Set(decision.keeperIds)
    const keeperIds = group.files
      .filter((file) => edited.get(file.id) ?? previousKeepers.has(file.id))
      .map((file) => file.id)
    next.set(groupId, { ...decision, keeperIds })
  }
  return next
}

export function removalFiles(
  groups: DuplicateGroup[],
  decisions: ReadonlyMap<number, Decision>,
): Map<number, VideoFile> {
  const keepers = new Set([...decisions.values()].flatMap((decision) => decision.keeperIds))
  const files = new Map<number, VideoFile>()
  for (const group of groups) {
    if (!decisions.has(group.id)) continue
    for (const file of group.files) {
      if (!keepers.has(file.id)) files.set(file.id, file)
    }
  }
  return files
}
