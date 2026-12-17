# CHANGELOG

# Version 0.13.0 - 2026-12-17

- Fix: default `RomiTask.scan_id` to the globally configured scan.
- Fix: pass an open file handle to `tomlkit.load` in the CLI.
- Fix: keep only the newest fileset of each preserved task in `clean`.
- Fix: preserve the task config for unknown tasks.
- Fix: serialize list/dict task parameters to JSON and filter `None` in the compatibility config.
- Feat: default to lazy scan loading and no-auth in the CLI.
- Feat: allow `clean --keep-task` to preserve a list of tasks.
- Build: adopt PEP 639 SPDX license and require setuptools >=77.
- Build(doc): fix the docs build on GitHub Actions (Python 3.12, pinned doc deps, `inventories` key).
- Docs: replace the markdown-exec block in the API modules page with a static tasks table (removes the `plantdb` import).
- Ci: bump actions to Node-24 releases and Python to 3.12 in all workflows.
