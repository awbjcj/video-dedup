import type { DuplicateGroup } from '../types.ts'

export function updateGroupSelection(
  groups: DuplicateGroup[],
  current: ReadonlySet<number>,
  seedGroupIds: Iterable<number>,
  selected: boolean,
): Set<number> {
  const next = new Set(current)
  const knownGroupIds = new Set(groups.map((group) => group.id))
  for (const groupId of seedGroupIds) {
    if (!knownGroupIds.has(groupId)) continue
    if (selected) next.add(groupId)
    else next.delete(groupId)
  }
  return next
}
