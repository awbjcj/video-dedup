# Video Dedup maintenance audit

Reviewed December 12, 2026, starting at `470ecc4`.
The [contributor guide](../CONTRIBUTING.md)
and [architecture notes](architecture.md) cover ongoing development.

## Confirmed problems and fixes

| Area | What could go wrong | Change |
| --- | --- | --- |
| Permanent deletion | The CLI could delete a source after a covering file disappeared or changed. The browser already checked covering files. | Share those checks across both paths. Save each retained file's size and nanosecond modification time. Refuse permanent deletion from plans without these records. Re-review and save an older plan to add them. |
| Source protection | Selecting a report, cache or plan path that was also a source could put media at risk. A file could change while the Move dialog was open. | Check discovered inputs before opening the cache. Keep review output paths distinct from reported media and reports. Recheck the source after destination selection and reject occupied destinations, including dangling links. |
| Review identity | A filter could move a decision to a different numbered set. After a rescan or plan load, an older tab could reuse a file ID and a cached preview. | Remap decisions by exact membership. The bundled UI sends the session revision with decisions and file requests. Reject stale revisions under the operation lock. Give previews revision-specific URLs and disable media caching. |
| Scanning and persistence | Nested quarantines could be selected as keepers. Following a directory cycle could repeat work. Scan success could be reported before the export completed. Invalid metadata in one snapshot could prevent listing good snapshots. | Skip standard quarantine subdirectories, track visited directories when following links, write reports atomically, print the requested export path after completion and skip malformed catalog entries. Keep direct quarantine selection available. |
| Input and output | Zero hash distance was lost on startup, non-finite numeric values could pass checks and an empty apply produced inconsistent output. | Preserve zero, reject non-finite settings and return JSON for empty plans. |
| Performance | Planning rebuilt exact-match relationships and traversed unrelated matches per removal. Bulk edits revisited every decision for every change. | Index exact components and direct matches once per workload. Resolve shared-file edits in order, then update each affected decision once. Remove a redundant full report write and reread and avoid enumerating every pair of exact aliases. |
| Browser release | Two build systems, 35 unused UI modules and an unused toast hook kept unnecessary dependencies installed. Some UI checks were disconnected. | Remove unreachable modules, use a single Vite build, verify the page has inline scripts and styles, and run the shipped page against temporary test servers. |
| Contributor context | The security policy referenced 1.5.x while the CLI reported 1.6.0. The UI guide said permanent deletion was CLI-only. Several files omitted immediate moves. | Describe current master and all file-changing paths. Mark older measurements and the project dossier as historical. Keep project guidance in one [instruction file](../AGENTS.md) imported by Claude. |

## Checks and limits

The Python suite grew from 113 to 123 passing tests. Eight UI unit tests, the
production build, lint, and five browser workflows passed. The workflows cover
responsive review, mocked audio, saved plans, rescan and file operations, and
shared-file removal in both modes. The frozen install reproduced the bundle
byte for byte. The dependency audit went from 405 packages and 13 advisories
to 196 packages and zero advisories at the time of the check.

On this Windows host, building actions for 1,000 synthetic, independent exact
pairs took a median of 0.898 seconds before and 0.010 seconds after, across five
runs per revision. Existing action fields matched. Another 900 synthetic
comparisons matched the original coverage percentages and covering file IDs.
This measures planning only. It says nothing about scan speed on a real library.

Tests used temporary media, mocked provider responses and local ledgers.
There was no live transcription, provider billing check, real library cleanup
or cross-platform acceptance run.

## Decisions left for review

1. **Legacy clients.** The UI sends a revision. Independent API clients that
   omit it retain older behavior. Requiring it would break those clients.
2. **Recovery guarantees.** Size and time checks cannot detect every replacement
   with identical metadata. Individual JSON files are atomic, but media actions
   and their receipts are separate writes. Consider a pre-operation journal,
   optional content verification, or stronger checks for quarantine if the
   recovery benefit justifies extra I/O.
3. **History size.** Listing plans still reads complete snapshots. Measure
   startup and catalog latency with many large snapshots before adding an
   index or introducing a retention policy. No history was purged.
4. **Major upgrades.** React 19, Tailwind 4 and TypeScript 7 need separate
   migration and UI compatibility checks. Installed dependencies use the newest
   versions within their declared ranges at the time of review. Node type
   definitions follow the tested Node 24 runtime.
5. **Validation coverage.** The local checks are reproducible. There is no
   checked-in CI workflow. A Windows and Linux test matrix would catch path,
   media-tool and browser differences if CI is desired.
