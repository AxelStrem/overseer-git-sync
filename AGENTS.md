# overseer-git-sync, for agents

A workload beside an Overseer server: a container that keeps the server's documents folder in
step with a Git remote. README.md says what it does and how it is set up; this is what to keep in
mind when changing it.

- `overseer_git_sync/sync.py` is one pass: pack, commit, pull and merge, push. Its rules are in
  the module's docstring, and each is held by a test in `tests/test_sync.py`.
- `overseer_git_sync/__main__.py` reads the settings from the environment and loops.
- `overseer_git_sync/health.py` is the record the loop keeps of its passes, and how the image's
  health check judges it.
- `docker/` is the image's entrypoint and the Unraid template; `.github/workflows/image.yml`
  builds, tries and pushes the image on a tag.

Its work is tracked in the Overseer project's tracker, as part of Overseer, but it is not part of
the Overseer repository: Overseer ships no workload, only the contract one attaches by
(`DEPLOYING.md` there, "Running things beside Overseer").

## Rules

- Nothing in the documents folder is ever deleted or overwritten by a pass except by a merge that
  settles. A change that could lose a document needs a test showing it cannot.
- The token is never written to a file, a command line or a log. Git gets it from the credential
  helper in `credential_arguments`; everything git says passes `redacted` before it is logged.
- Never run it against a live documents folder or a real remote for a test: the tests use folders
  and bare repositories in temporary directories.
- Tests are named as plain statements of what holds.

## Checking your work

```bash
python -m pytest
```
