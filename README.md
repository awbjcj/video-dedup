# Video Dedup

`video_dedup.py` finds byte-identical videos, re-encoded copies, clips embedded
inside longer videos, and compilations made from several other videos. It is
designed for libraries around 10,000 files where videos are under 30 minutes.

The tool never removes a file during scanning. A separate interactive review
creates a JSON plan, and applying that plan moves files to a quarantine folder
by default.

## Install and verify

Video Dedup uses only the Python standard library. FFmpeg and FFprobe provide
video probing and frame extraction; Node.js is needed only when changing the
review UI. The examples below use PowerShell, but the Python commands work on
other platforms after adjusting path syntax.

### Requirements

- Python 3.10+
- `ffmpeg` and `ffprobe` on `PATH`

### Install from source

```powershell
git clone https://github.com/awbjcj/video-dedup.git
cd video-dedup
```

### Check the setup

```powershell
python .\video_dedup.py doctor
```

## Open source community

- [Architecture](docs/architecture.md) explains the scan, review, and apply
  boundaries and the local browser server.
- [Contributing guide](CONTRIBUTING.md) covers setup, validation, and the
  checked-in UI bundle.
- [Security policy](SECURITY.md) explains how to report vulnerabilities
  privately.
- [Support guide](SUPPORT.md) routes questions, bugs, and feature requests.
- [Code of Conduct](CODE_OF_CONDUCT.md) sets expectations for collaboration.

Reports and plans can contain absolute paths, filenames, durations, and other
details about a personal media library. Do not attach private videos, raw scan
reports, or plans to a public issue; use a minimized, sanitized reproduction.

Video Dedup is released under the [MIT License](LICENSE).

## Optional official audio review

The browser's **Optional audio difference review** panel adds speech evidence to
visually matched intervals. It is off by default and scanning remains local.
Expand the panel and click **Send matched audio for review** to consent to that
set's audio upload. Only extracted audio clips go to the fixed official OpenAI
transcription endpoint; videos, file paths and visual frames are not uploaded.

Copy `.env.example` to `.env` if needed and set `OPENAI_API_KEY` in that file.
The `.env` file is ignored by Git. The key in this project-local file takes
precedence over `OPENAI_API_KEY` in the process environment; the previous
`OPENAI_OFFICIAL_API_KEY` environment variable remains a fallback. No other
values are loaded from `.env`.

Enable the feature and configure the credit period in the environment used to
launch `web-review` (PowerShell example):

```powershell
$env:VIDEO_DEDUP_AUDIO_REVIEW_ENABLED = "true"
$env:OPENAI_OFFICIAL_BUDGET_ENABLED = "true"
$env:OPENAI_CREDIT_CYCLE_START = "<actual credit-cycle start, ISO 8601 with timezone>"
$env:OPENAI_CREDIT_CYCLE_END = "<actual credit-cycle end, ISO 8601 with timezone>"
$env:OPENAI_CREDIT_LEDGER_PATH = "C:\persistent-state\openai-credits.sqlite3"
python .\video_dedup.py web-review .\video-dedup-report.json
```

Use the actual credit period; there is no automatic calendar-month reset. Keep
the ledger on durable disk. The default allocations are VSDA $30, Deal $25,
Resume $15 and **Video Dedup $30**, with an aggregate $100 limit. Processes sharing
a filesystem can use the same absolute ledger path for atomic aggregate
admission. Independent deployments must retain their allocated project caps;
separate database files cannot see each other's transactions. Each project must
have one authoritative durable ledger, including across replicas. Optional
`OPENAI_CREDIT_TOTAL_USD` / `OPENAI_CREDIT_PROJECT_USD` values can lower these caps,
but cannot raise them. A cap lowered within a cycle stays lowered on restart.

Before every upload, the server reserves a rounded duration-based maximum. It
settles reported duration after completion. Missing billing data, interruptions
and unknown outcomes retain the reservation; the content cache prevents an
automatic resubmission. At 80% committed spend the UI warns; at 95% this optional
feature stops admitting new uploads. Cached and local evidence remains usable.
An API error does not silently release credit or trigger a paid retry. This
ledger controls this application's admissions, not unrelated traffic billed to
the same OpenAI account. The provider's invoice remains authoritative.

Audio review uses `gpt-transcribe` at the published $0.0045 per audio minute
(verified 2026-12-12). The rate is centralized in `audio_semantics.py`. Verify it
before enabling the feature after a provider price change. See the official
[model documentation](https://developers.openai.com/api/docs/models/gpt-transcribe)
and [transcription API](https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions/methods/create).
The API key is sent only to the official endpoint; a generic `OPENAI_BASE_URL`
cannot redirect these uploads.

### What the evidence means

- A new scan stores paired time intervals, including offsets in compilations.
  Older reports need a rescan; separate visual coverage unions are not sufficient
  to align audio safely.
- FFmpeg first checks for absent audio, silence, or identical decoded mono
  samples. These cases use no API credit. File size and modification time must
  still match the scan before and after extraction.
- Other intervals are split into clips of at most 60 seconds. A review checks
  at most 12 clip pairs. Longer sets are explicitly marked partial; listen to
  unchecked intervals separately. Repeating the action reuses transcripts by
  decoded audio content, model and extraction version, even after a rename.
- Speech wording and detected languages are comparison hints. Similar words can
  accompany different voices, music or effects. Short/absent speech is
  inconclusive. Mono downmixing cannot establish stereo soundtrack equivalence.
  This implementation does not claim to classify music or prove semantic
  equivalence between translations.
- Audio evidence never changes keeper choices, coverage calculations, saved
  plans, quarantine or permanent deletion. Review these decisions yourself.

The local `runs/audio-evidence/` directory contains transcript cache entries and
per-set evidence JSON. Treat transcripts as private media data. Keep the durable
credit ledger when clearing evidence; deleting it would erase admission history.

To reconcile an interrupted request or a transcript with missing usage, first
stop every review process using the evidence cache, and verify the actual charge
with the provider. Keep the same ledger path and credit-period environment used
for that request. From the project directory, inspect the affected cache entries:

```powershell
@'
import sqlite3
from pathlib import Path
root = Path("runs/audio-evidence")  # use the evidence directory for your report
with sqlite3.connect(root / "transcripts.sqlite3") as db:
    for key, state, reservation in db.execute("SELECT id, state, reservation FROM transcripts"):
        print(key, state, reservation)
'@ | python -
```

Choose the cache key and the provider-verified charge, then run the following
with the placeholders replaced. A charge of zero is appropriate only when the
provider confirms no charge. `confirm_stopped=True` is required to recover a
`pending` entry, since an active request could otherwise be submitted twice.

```powershell
@'
from pathlib import Path
from audio_semantics import AudioReviewer
from openai_credit_meter import usd_micros
reviewer = AudioReviewer.from_env(Path("runs/audio-evidence"))
reviewer.reconcile_transcription("<cache key>", usd_micros("<verified USD charge>"), confirm_stopped=True)
'@ | python -
```

Reconciliation records the charge and preserves its ledger history. An
uncertain entry is then eligible for a new upload only after another explicit
review click. A cached transcript whose billing was held remains cached; review
the set again to refresh its displayed accounting. If the charge is still
unknown, leave the entry and hold in place. There is no automatic paid retry.

For a browser smoke test against a running local review, use
`pnpm -C review-ui test:audio -- http://127.0.0.1:8765/`. Its audio endpoints
are mocked and it makes no paid requests.

## Typical workflow

For one-command startup with the default `video-dedup-report.json` and
`video-dedup-plan.json` paths:

```powershell
make start
```

Override any startup path or port when needed:

```powershell
make start REPORT=duplicates.json PLAN=decisions.json PORT=0
```

Scan two roots, including three subfolder levels:

```powershell
python .\video_dedup.py scan "D:\Videos" "E:\Phone videos" --depth 3 --report .\duplicates.json
```

`--depth 0` scans only the named folders. `--depth -1` is unlimited. The first
run can take substantial time; `.video-dedup-cache.sqlite3` makes later scans
incremental. Lower `--workers` when scanning a slow hard disk; raise it carefully
on an SSD.

Review duplicate sets visually in the local browser (recommended):

```powershell
python .\video_dedup.py web-review .\duplicates.json --plan .\decisions.json
```

The browser opens automatically and provides video previews, duplicate-range
timelines, search and sorting, keeper checkboxes, bulk set selection, reusable
recommendations, undo, review progress, and a save summary. Every video card can
reveal the selected file in the system file manager or move it with a native
folder browser. **Move** changes the source location immediately and updates
the working report. Select a striped
timeline segment to jump to the matching footage. Large sets are paged so only
twelve video players are loaded at once. If the named plan already exists, its
decisions are resumed.

Each set represents one coherent duplicated clip. If a compilation contains
different clips that match different source videos, it appears in a separate
set for each clip instead of merging those unrelated videos into one transitive
set. Because that compilation can appear more than once, a removal is scheduled
only when no reviewed set explicitly keeps it. Coverage from retained files
is combined and each removal is listed only once in the plan.

Use **Settings** in the review header to configure the minimum duplicated
timeline, minimum video duration, deletion safety coverage, watermark/re-encode
tolerance, frame sample interval, and minimum matching segment. Review filters
apply immediately. Accuracy changes can start a safe rescan from the same dialog;
the existing fingerprint cache is reused and no video file is modified.

The server listens only on `127.0.0.1` by default. It can read only video IDs
listed in the report. **Save plan** writes decisions without changing videos.
By default, **Apply reviewed** moves coverage-safe removals from reviewed sets into a
timestamped quarantine beside the plan. Successfully applied sets are removed
from the active plan and review queue; refused sets remain available to retry.
An unreviewed set does not block removal of a shared file selected in a reviewed
set. Coverage-safe removals disappear from every set that contains them, and the
updated working report keeps them out of the queue after a server restart.
Keep and quarantine selections for a shared file update immediately in every set.
The latest edit updates previously reviewed choices too; unreviewed sets remain
unreviewed. Undo restores the previous shared selections. Counts and estimated
space include each file once. Removal still requires coverage by retained files.
Bulk actions review only the sets you explicitly select. Updating shared files
does not select linked sets or mark those sets reviewed.
Files that no longer exist are recorded as skipped, and apply continues with
the remaining files. This also applies to CLI plans.
Press `Ctrl+C` in the terminal to stop it.
If port 8765 is occupied, let the operating system choose a free port:

```powershell
python .\video_dedup.py web-review .\duplicates.json --plan .\decisions.json --port 0
```

For terminal-only use, review one set at a time:

```powershell
python .\video_dedup.py review .\duplicates.json --plan .\decisions.json
```

Or open the batch review shell:

```powershell
python .\video_dedup.py review .\duplicates.json --batch --plan .\decisions.json
```

Batch commands accept individual set numbers, comma-separated values, and
ranges. A typical session can apply a safe starting strategy to hundreds of
sets and then override exceptions:

```text
batch> strategy 1-300 delete-shallower
batch> list 301-320
batch> show 307
batch> keep 307 1,3
batch> skip 308-315
batch> undo
batch> status
batch> done
```

`keep SETS FILES` uses the displayed file numbers within each selected set, so
`keep 1-100 1` keeps the first listed file in each of those sets. `skip` keeps
every file. `unset` clears earlier decisions, and `undo` reverses the most recent
batch edit. Saving with unresolved sets requires confirmation and safely keeps
all files in those sets. `save` is an alias for `done`.

Plans now retain the full keeper decisions as well as the removal actions. Reopen
a plan to change any earlier decisions; unless `--plan` names a new output, the
edited plan is written back to the same path:

```powershell
python .\video_dedup.py review .\duplicates.json --edit-plan .\decisions.json
```

Or generate a non-interactive plan with an optional removal strategy:

```powershell
python .\video_dedup.py review .\duplicates.json --plan .\decisions.json --strategy delete-shallower
```

Available strategies are:

- `manual`: prompt for keepers in every set (default).
- `delete-shallower`: remove files in shallower folders first; depth is measured
  relative to the scanned roots.
- `delete-shorter-name`: remove shorter filenames first.
- `delete-numbered-name`: remove filenames containing both letters and digits
  first, such as `clip2.mp4`.
- `delete-fully-covered` ("Prefer covering videos" in the browser): prefer keeping
  compilations that contain other clips. Videos containing more clips are tried
  for removal later, even if the individual clips together cover the compilation
  or have higher resolution. Containment requires the configured minimum coverage
  of the clip, without the clip also covering that much of the containing video.
  Otherwise, remove the most completely covered files first, recalculating
  coverage after each choice.

Automatic strategies only add an action when the remaining keepers cover at
least `--minimum-delete-coverage` percent of that file (95% by default). They
never plan removal of the final file in a duplicate set. Ties prefer removing
the lower-resolution, smaller file. The resulting JSON is still only a plan;
`apply` remains a separate step.

Apply the reviewed plan. This moves selected files into a new timestamped
quarantine directory and records every move:

```powershell
python .\video_dedup.py apply .\decisions.json
```

Permanent deletion is deliberately explicit:

```powershell
python .\video_dedup.py apply .\decisions.json --permanent
```

Permanent deletion also checks the retained videos that supply coverage.
If any is missing, changed, or also marked for removal, the affected action is
refused. For a plan created before retained-file metadata was recorded,
reopen the report, review the keepers, and save a new plan first. Older plans
can still be used for quarantine. `--yes` skips the CLI prompt only.

## Understanding percentages

Coverage is directional. If `clip-a.mp4` is one half of `compilation.mp4`, the
report can show:

- `clip-a.mp4`: 100% duplicated by the compilation
- `compilation.mp4`: 50% duplicated by `clip-a.mp4`

During review, coverage from multiple selected keepers is combined. Keeping
both source clips can therefore cover 100% of a compilation, while keeping the
compilation can cover 100% of each source clip.

The report includes `confidence`, matched sample ranges, failures, and the scan
settings. Perceptual matching examines video frames, not audio tracks. Review
videos with alternate audio, commentary, or dubbing before removing them.

## Accuracy and scale controls

- `--min-duration 10`: ignore video files shorter than ten seconds during scans
  and review. Set it to `0` to include every duration.
- `--sample-interval 3`: confirmation frame spacing; smaller is more accurate
  but slower and creates larger reports.
- `--min-segment 9`: shortest overlap to report.
- `--min-duplicate-percent 95`: only report a pair when either video's matched
  timeline reaches the requested percentage. The default `0` preserves all
  sufficiently long matches.
- `--hash-distance 20`: visual tolerance for re-encoding and static/floating
  watermarks; lower reduces false positives. The browser exposes the same
  control as **Watermark and re-encode tolerance**.
- `--candidate-tokens 512`: memory/recall tradeoff for the 10k-file index.
- `--max-candidates-per-video 50`: bounds worst-case confirmation work.
- `--workers 4`: simultaneous FFmpeg processes.

The scanner first indexes perceptual hashes of key frames, ignores overly common
visual tokens and flat frames, and only fully decodes likely candidates. The fast
pass probes metadata once and emits at most `--max-fast-frames` time-spaced key
frames, avoiding a second key-frame decode.

Watermark handling is automatic: each sampled frame includes a whole-frame
fingerprint and a 3-by-3 grid of independently normalized regional fingerprints.
Regional matching discounts the two most different regions and requires agreement
across most of the picture. The discounted regions can change from frame to frame,
so fixed corner/center logos and moving watermarks can be matched, including
copies with different watermarks. A shared logo alone is insufficient for the
regional check; blank regions do not count as matching content. Matches still
require a consistent timeline segment. Regional fingerprints increase extraction,
comparison, and cache costs; the candidate token and pair limits remain bounded.

Results are probabilistic: large or full-screen overlays, low-detail footage,
heavy cropping, speed changes, mirrored video, or a library dominated by nearly
identical static footage may require tuning and manual review.

Successful fast/detailed fingerprints and exact SHA-256 hashes are cached by
path, size, and nanosecond modification time. Decode failures are cached too, so
unchanged corrupt files do not slow every later scan. Changed files retry
automatically; use `--retry-failures` after changing the FFmpeg installation or
when a transient failure has cleared. Cache writes are committed in small
batches; an interruption can lose only the current batch, and completed prior
batches remain reusable.

After upgrading from a version before 1.6, rerun your scan to detect watermark
variants in existing libraries. Old reports do not change automatically. The
first rescan rebuilds visual fingerprints under a new cache version; cached
exact SHA-256 hashes are retained. Later scans reuse the regional fingerprints.

## JSON policy and safety

`doctor`, `scan`, and `apply` print a stable JSON result to stdout; progress goes
to stderr. The full scan report and decision plan use `schema_version: 1`.

Before applying a plan, the tool verifies each file's byte size and nanosecond
modification time. Changed files are refused. Quarantined filenames receive a
numeric prefix to avoid collisions, and an adjacent `.result.json` records the
outcome. Scanning a parent directory skips nested `video-dedup-quarantine-*`
folders. You can still scan a quarantine folder by selecting it directly.
Keep your report, plan, result and cache paths separate from source videos.

## Frontend development

The checked-in `review-ui/bundle.html` is self-contained, so users do not need
Node.js. To change the React 18 and TypeScript source, run these checks from
the project root with Node 24 and pnpm.

```powershell
pnpm -C review-ui install --frozen-lockfile
pnpm -C review-ui lint
pnpm -C review-ui test:unit
pnpm -C review-ui bundle
python tests/browser_smoke.py
```

The bundle command runs the production build. Browser checks use temporary
media and local servers with mocked audio. See the [UI guide](review-ui/README.md)
for browser setup.

### Browser scan and removal controls

In **Settings**, use **Browse for folder…** to add folders from the server computer, or enter one full folder path per line. **Rescan with all settings** scans these folders even when detection settings have not changed. Save or undo pending review edits first. Scan progress remains visible above the review workspace and reconnects after a page reload; counts refer to the current stage, not an estimated overall percentage.

**Apply reviewed** defaults to quarantine. Choose **Permanently delete** and type `DELETE` to bypass quarantine and the Recycle Bin. Both modes use coverage and file-change checks. The dialog and workspace show file progress and the final counts of completed, refused, and missing files. Quarantine on the same drive does not free disk space. Scans and file operations cannot run concurrently.

## Scan history and named review plans

Every scan now creates a separate folder under `runs/` beside the requested report.
Use `scan --runs-dir PATH` to choose a different history folder. Browser rescans
reuse the same history folder and create a new run rather than replacing the
previous run. The `--report` path remains a compatibility export of the latest scan.

```text
runs/
  20261002T063000.123456Z-a1b2c3d4/
    run.json          # schema/tool versions, UTC times, status, folders, options, summary/error
    scan-report.json  # original completed scan; retained as history
    report.json       # working report used by review/file operations
    review-plan.json  # current working plan when reviewing this run
    plans/
      <timestamp-id>.json  # named decision snapshot with its report data and review settings
```

Failed or interrupted scans retain a manifest with their error and finish time;
the last successful compatibility export is retained. A forcibly terminated
process may leave its manifest marked `running`. Fingerprint caches remain shared
at the configured cache path. Run history is local and ignored by Git.

In the browser, **Save plan** accepts a name and creates a new snapshot on every
save. **Saved plans** lists snapshots across runs with their time, source folders,
and reviewed-set count. Use **Rename** to change a display name (1–120 characters)
or **Load** to restore the saved decisions, report data, and filters together.
Save unsaved decisions before loading another plan. Loading and renaming never
apply removal actions. Older reports are copied into run history on their first
browser save; existing `--plan` files still load on startup.

For a report linked to a scan run, the default browser plan is that run's
`review-plan.json`. A rescan, a plan load or a change to the review groups
can reuse file and set numbers. Reload an older tab if the server rejects its
revision. API clients should send the `revision` from `GET /api/session` when
submitting decisions, updating settings or referring to file IDs. Older clients
that omit it do not get the stale-tab check.

The additive local API uses the existing review request header and error format:

| Endpoint | Request | Response |
| --- | --- | --- |
| `GET /api/plans?page=1&pageSize=25` | Page size 1–100 | `items`, `page`, `pageSize`, `total` |
| `POST /api/plan` | `decisions`, optional `name` | Existing save result; also writes a named snapshot |
| `POST /api/plans/load` | `runId`, `id` | Restored session |
| `POST /api/plans/rename` | `runId`, `id`, `name` | `{"ok": true}` |

Catalog entries contain `id`, `runId`, `name`, `createdAt`, `updatedAt`,
`decisionCount`, and `roots`. IDs are stable across renames. Loading uses the
snapshot's exact group IDs and settings; saved removal actions are recalculated
and file checks still apply before any removal. Invalid requests return 400,
missing plans return 404, and storage failures return 500 with `{"error": "..."}`.
