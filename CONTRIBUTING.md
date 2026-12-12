# Contributing to Video Dedup

Scanning and saving decisions must leave source videos unchanged. Applying a
plan moves files to quarantine by default. Permanent deletion requires an
explicit choice. The browser also has a separate **Move** action that changes
the selected file's location immediately. Preserve these boundaries.

## Before you start

- Search existing issues before opening a new one.
- For substantial changes, open an issue first so the problem and safety impact
  can be discussed before implementation.
- Never include personal videos, unredacted library paths, scan reports, plans,
  caches, or quarantine folders in an issue, commit, or pull request.
- Report a suspected vulnerability through the private process in
  [SECURITY.md](SECURITY.md), not through a public issue.

## Development setup

The CLI needs Python 3.10 or newer plus ffmpeg and ffprobe on PATH. It has no
third-party Python runtime dependencies.

~~~powershell
python .\video_dedup.py doctor
python -m unittest discover -s tests -v
~~~

The React review interface lives in review-ui. Install its locked development
dependencies when working on that interface. The checks below use Node 24 and pnpm.

~~~powershell
pnpm -C review-ui install --frozen-lockfile
~~~

## Required validation

Run the checks that cover the files you changed:

~~~powershell
python -m unittest discover -s tests -v
pnpm -C review-ui test:unit
pnpm -C review-ui lint
git diff --check
~~~

If you modify review-ui source, also regenerate the checked-in bundle:

~~~powershell
pnpm -C review-ui bundle
~~~

The bundle command runs the type check and production build. Video Dedup serves
`review-ui/bundle.html` directly. Commit it with UI changes. Run the browser
checks from the repository root using Chrome or Playwright Chromium.

~~~powershell
python tests/browser_smoke.py
~~~

## Tests and fixtures

The browser checks create temporary clips and local servers, exercise both
removal modes on fixtures, and mock audio requests. Use synthetic media and
temporary ledgers for tests. Add a regression test whenever a change affects duplicate matching,
plan persistence, path validation, or the scan/review/apply safety contract.

## Pull requests

Keep each pull request focused and explain:

1. the user-visible problem it solves;
2. any effect on scan output, plan compatibility, cache reuse, or deletion
   safety; and
3. the validation you ran.

Do not commit generated local artifacts such as the cache, reports, plans,
quarantine directories, node_modules, or screenshots. The exception is
review-ui/bundle.html, which is a deliberate checked-in release artifact.

Use a clear, imperative commit subject, for example: fix: preserve plan
decisions after a rescan. Maintainers may ask for a smaller follow-up when a
pull request mixes unrelated changes.

## Documentation

Update [README.md](README.md) when a user workflow changes and
[docs/architecture.md](docs/architecture.md) when a design boundary changes.
Documentation should describe observable behavior and trade-offs, not promise
unmeasured performance or compatibility.
