# Video Dedup

- Scans and saved decisions must leave source media unchanged. **Move** changes a file immediately. **Apply** defaults to quarantine. A past cleanup or saved plan grants no permission to move, delete, purge or upload the user's files.
- Coverage is directional. A video can appear in multiple clip groups. Honor explicit keepers globally, count each removal once and verify every retained source before permanent deletion. Preserve file checks even with `--yes`.
- Audio review is optional, paid and advisory. Preserve explicit upload consent, the fixed endpoint and the credit ledger. Use mocked requests, temporary ledgers and synthetic media for tests.
- Keep private paths, transcripts, credentials, reports, caches, run history and quarantines out of commits. Never use a real library as a test fixture.

Run `python -m unittest discover -s tests -v` for Python changes. For UI changes,
run `pnpm -C review-ui test:unit`, `pnpm -C review-ui lint` and `pnpm -C review-ui bundle`.
Include the rebuilt `review-ui/bundle.html`, which Python serves directly.
Check browser workflows with `python tests/browser_smoke.py`.
See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and [docs/architecture.md](docs/architecture.md) for the file and audio safeguards.
