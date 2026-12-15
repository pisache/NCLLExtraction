## NCLL Canada Tracker 1.0.0

The first Windows x64 release supports manual refresh and comparison of publicly available Canadian NCLL records in the 3900–3980 MHz band.

- Start, cancel, and resume an extraction from the desktop. The workflow validates and reconciles ISED exports before publishing the latest master CSV.
- Review timestamped snapshots and filter changes to licensees and authorizations, including comparisons between runs in the same month.
- Import existing history by copying the complete `data` folder from a previous installation. The app validates the saved extraction and preserves legacy archive files during migration.

Extract the portable ZIP to a writable Windows folder and launch `NCLL_Tracker.exe`. Keep the packaged `config` folder beside it. The package bundles the runtime and starts with an empty dataset. The executable is unsigned, so Windows may display a security warning.

The build passed 57 automated tests and was launched offline on the development Windows workstation. A live extraction from the packaged executable and acceptance on a separate clean Windows machine remain unverified.
