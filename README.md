# NCLL Canada Tracker

NCLL Canada Tracker is a Star Solutions desktop app for retrieving, validating, and comparing publicly available Canadian non-competitive local licensing records in the **3900–3980 MHz** band. You start each refresh manually from the app.

![NCLL Canada Tracker on Windows showing the validated baseline, refresh controls, and Activity tab](docs/images/packaged-baseline.png)

*The Windows app showing a saved baseline with 671 records. A fresh installation starts with an empty dataset.*

## Install and launch

1. Download and extract the Windows x64 ZIP to a writable local directory. [v1.0.1 release](https://github.com/pisache/NCLLExtraction/releases/tag/v1.0.1)
2. Open the extracted `NCLL_Tracker` folder and double-click `NCLL_Tracker.exe`. Keep `config` beside it. The package includes Python, Tcl/Tk, geospatial libraries, and HTTPS trust certificates.
3. A fresh installation starts with an empty dataset. To import existing history, copy the complete `data` folder from your previous installation beside the executable before launching. The app validates and registers legacy snapshots from their saved extraction runs, retaining the original files.

The release includes a SHA-256 checksum for the ZIP. You can check it in PowerShell with `Get-FileHash .\NCLL_Tracker-v1.0.1-windows-x64.zip -Algorithm SHA256`.

The executable is unsigned. Windows may display a security warning. Follow your organization's software approval process.

## How a refresh works

1. **Search nationwide first.** The app searches the public licensing browser from Innovation, Science and Economic Development Canada (ISED) for the 3900–3980 MHz band. If ISED reports that the search exceeds its 1,000-result limit, the app switches to 107 geographic searches with 300 km radii. It subdivides any overflowing area into smaller searches and checks that they cover the original area.
2. **Verify each export.** Search totals can include other services. The app downloads only the NCLL CSV and checks its records against the NCLL entries in the complete frequency-assigned results table. It saves reconciled exports and checkpoints so an interrupted run can resume where it left off.
3. **Combine overlapping results.** A licence can appear in more than one search. The app removes repeated occurrences when all 13 source fields match and the archived table confirms the same station ID. It preserves and flags records where the match is uncertain.
4. **Compare and publish.** After all required searches are resolved, the app compares the validated results with the immediately preceding successful snapshot, even within the same month. It archives the snapshot and its change report before replacing the master CSV. An interrupted or failed refresh leaves the previous valid master available.

![Map of Canada's 3900 MHz fallback search grid, showing 107 search centres, overlapping coverage circles, and the target boundary](docs/images/coverage_3900.png)

*The map shows the fallback grid. Geographic validation found no gaps within the combined Statistics Canada and ISED Tier 5 planning footprint, including Arctic islands. The completeness of ISED's public listings remains unverified.* [Search grid CSV](config/search_grid_3900.csv)

## Refresh and review

- Select **Start New Extraction** and confirm the live request. The first full run took about 22 minutes of active extraction time. The progress bar uses the current search plan and can change as locations are added.
- Select **Cancel Extraction** to stop at a safe boundary after the current bounded request. **Resume Extraction** lets you select that run, or a completed run awaiting consolidation or publication. Closing the active window prompts for cancellation and waits for checkpoints before exiting.
- **Open Master CSV** opens `data/master/NCLL_Canada_Masterlist.csv` in your default CSV app.
- **View Changes** shows the latest snapshot's comparison, with filters for classification and licensee name. **View History** opens an archived CSV or change report. Each successful run has its own `data/archive/YYYY-MM/RUN_ID/` folder.
- **Open Data Folder** opens persistent data. **Activity** includes a button for the detailed extraction log. Run checkpoints and raw CSV/table evidence are under `data/runs/`, and provenance is under `data/audit/`.

Stability of authorization numbers and station IDs across extractions remains unverified. Changes requiring identity review are marked as ambiguous. A newly observed name can reflect a name change, and an absent listing alone does not establish revocation.

## Backup, updates, and settings

While the application is idle, copy the entire `data` and `config` folders together. Keep the raw runs because archive validation uses their checksums and table evidence. To update, close the application and replace `NCLL_Tracker.exe` with the new executable. Retain the existing folders and compare distribution notes if a future update calls for a configuration change.

Edit `config/settings.json` while the application is closed to set the request delay, connect and read timeouts, or retry attempts. Defaults are 3 seconds between requests, 12 seconds to connect, 75 seconds to read, and 3 attempts. The validated grid is checked against its expected SHA-256.

## Rebuild from source

Use Windows x64 CPython 3.13.9 with Tcl/Tk. Run `build.bat` at the repository root. To use a particular Python installation, set `NCLL_BUILD_PYTHON` to its executable path first. The build uses `requirements-build.txt` and `NCLL_Tracker.spec`. It writes the portable distribution to `dist/NCLL_Tracker/` and preserves any existing settings and data in that folder.

To run from source, install `requirements-extraction.txt` and launch `python -m ncll_tracker` from the repository root. Use `python main.py` for command-line operations.

| Command | Purpose |
| --- | --- |
| `python main.py --refresh` | Manually run extraction, consolidation, comparison, and publication. |
| `python main.py --refresh --run-id RUN_ID` | Continue the integrated workflow with a saved extraction run. |
| `python main.py --test` or `python main.py --full` | Run live extraction checks or create a raw full extraction. |
| `python main.py --resume --run-id RUN_ID` | Resume the extraction stage using a saved plan. |
| `python main.py --consolidate --run-id RUN_ID` | Validate and publish a completed full run offline. |
| `python main.py --migrate` | Validate and register legacy archives offline. |
| `python main.py --compare --month YYYY-MM` | View the latest snapshot comparison for that month. Use `--previous-month YYYY-MM` for an explicit historical comparison. |

The `ncll_tracker/` package contains the desktop app, extraction, and snapshot workflow. The `tools/` package contains the Vancouver proof of concept and grid utilities. From the repository root, run `python -m tools.extract_vancouver --help`, `python -m tools.generate_search_grid --help`, or `python -m tools.validate_search_grid --help` for their arguments.

## Troubleshooting

- For storage errors, move the portable folder to a writable local directory. Keep `config` and `data` beside the executable and preserve their relative paths.
- For grid or settings errors, restore the validated grid from the distribution or correct the settings file and relaunch.
- If rate limited, wait until the cooldown shown in Activity expires, then resume the saved run. Live ISED requests require internet access. Archive viewing and completed-run publication work offline.
- If publication fails because the master CSV is open in another program, close that file and resume the same run. A fully staged archive can be reused to publish the master.
- If a snapshot fails validation, recover its archive and matching run files from backup. The application displays the failure in Activity and protects the existing master during validation failures.
