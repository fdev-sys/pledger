# Archived Flet Implementation

This directory preserves the original Flet application for historical reference.
It is no longer the active Pledger runtime and is not included in the root Django
dependency set or test workflow.

- `main.py`: original Flet application
- `tests/`: original Flet automated tests
- `build/`: generated Flutter/Flet platform projects and assets
- `.flet/`: archived local Flet development state, where present

Existing SQLite databases can be migrated into Django with:

```powershell
.venv\Scripts\python.exe manage.py import_legacy_sqlite "C:\path\to\accounts.db" username --clear
```

Do not use this archived application as the production service. The Django
implementation at the repository root is the maintained application.
