# Video Dedup Review UI

React 18 + TypeScript frontend for the local `video-dedup web-review` server.
The browser loads duplicate sets from `/api/session`, streams browser-native
videos from `/api/video/:id`, and live-transcodes formats such as MPEG, AVI,
MKV, and legacy MPEG-4 to fragmented MP4 through `/api/preview/:id`. It also
requests recommendations and saves named snapshots through `/api/plan`.

**Apply reviewed** defaults to quarantine. Permanent deletion requires a separate
choice and typing `DELETE`. The server verifies coverage and file metadata, then
returns a session with completed sets removed. Each card also offers **Move**,
which changes the source location immediately and updates the working report.
Reload a stale tab if the server rejects an earlier review revision.

Run these commands from `review-ui` with Node 24 and pnpm.

```powershell
pnpm install --frozen-lockfile
pnpm lint
pnpm test:unit
pnpm bundle
```

`pnpm bundle` type-checks the source and builds the self-contained `bundle.html`
served by `video_dedup.py`. Include it with source changes. Run all five browser
checks against temporary synthetic media with Chrome or Playwright Chromium.

```powershell
python ../tests/browser_smoke.py
```

Set `PLAYWRIGHT_CHROME_PATH` if the browser is installed in a custom location.
Audio responses are mocked. No live credentials are needed.
