# NCLL Canada Tracker

Star Solutions desktop tool for retrieving, validating, and comparing publicly available Canadian non-competitive local licensing records in the **3900–3980 MHz** band. Each manual refresh attempts a nationwide search, uses the validated geographic grid when required, and reconciles each export against ISED's assigned results table before publication.

## Install and launch

1. Download and extract the Windows x64 ZIP to a writable local directory. [v1.0.0 release](https://github.com/pisache/NCLLExtraction/releases/tag/v1.0.0)
2. Open the extracted `NCLL_Tracker` folder and double-click `NCLL_Tracker.exe`. Keep `config` beside it. The package includes Python, Tcl/Tk, geospatial libraries, and HTTPS trust certificates.
3. A fresh installation starts with an empty dataset. To import existing history, copy the complete `data` folder from your previous installation beside the executable before launching. The app validates and registers legacy snapshots from their saved extraction runs, retaining the original files.

The release includes a SHA-256 checksum for the ZIP. You can check it in PowerShell with `Get-FileHash .\NCLL_Tracker-v1.0.0-windows-x64.zip -Algorithm SHA256`.

The executable is unsigned. Windows may display a security warning. Follow your organization's software approval process.

## Refresh and review

- Select **Start New Extraction** and confirm the live request. The first full run took about 22 minutes of active extraction time. The progress bar uses the current search plan and can change as locations are added.
- Select **Cancel Extraction** to stop at a safe boundary after the current bounded request. **Resume Extraction** lets you select that run, or a completed run awaiting consolidation or publication. Closing the active window prompts for cancellation and waits for checkpoints before exiting.
- **Open Master CSV** opens `data/master/NCLL_Canada_Masterlist.csv`. A completed refresh stages and validates comparison outputs and archives the snapshot before atomically replacing the latest CSV.
- **View Changes** shows the latest snapshot's comparison, with filters for classification and licensee name. **View History** opens an archived CSV or change report. Each successful run has its own `data/archive/YYYY-MM/RUN_ID/` folder. The immediate predecessor is selected using extraction timestamps, including for two runs in one month.
- **Open Data Folder** opens persistent data. **Activity** includes a button for the detailed extraction log. Run checkpoints and raw CSV/table evidence are under `data/runs/`, and provenance is under `data/audit/`.

Stability of authorization numbers and station IDs across extractions remains unverified. Changes requiring identity review are marked as ambiguous. A newly observed name can reflect a name change, and an absent listing alone does not establish revocation.

## Backup, updates, and settings

While the application is idle, copy the entire `data` and `config` folders together. Keep the raw runs because archive validation uses their checksums and table evidence. To update, close the application and replace `NCLL_Tracker.exe` with the new executable. Retain the existing folders and compare distribution notes if a future update calls for a configuration change.

Edit `config/settings.json` while the application is closed to set the request delay, connect and read timeouts, or retry attempts. Defaults are 3 seconds between requests, 12 seconds to connect, 75 seconds to read, and 3 attempts. The validated grid is checked against its expected SHA-256.

## Rebuild from source

Use Windows x64 CPython 3.13.9 with Tcl/Tk. Run `build.bat` at the repository root. To use a particular Python installation, set `NCLL_BUILD_PYTHON` to its executable path first. The build uses `requirements-build.txt` and `NCLL_Tracker.spec`. It writes the portable distribution to `dist/NCLL_Tracker/` and preserves any existing settings and data in that folder.

To run from source, install `requirements-extraction.txt` and launch `python ncll_desktop.py`. Existing CLI operations remain available.

| Command | Purpose |
| --- | --- |
| `python main.py --refresh` | Manually run extraction, consolidation, comparison, and publication. |
| `python main.py --refresh --run-id RUN_ID` | Continue the integrated workflow with a saved extraction run. |
| `python main.py --test` or `python main.py --full` | Run live extraction checks or create a raw full extraction. |
| `python main.py --resume --run-id RUN_ID` | Resume the extraction stage using a saved plan. |
| `python main.py --consolidate --run-id RUN_ID` | Validate and publish a completed full run offline. |
| `python main.py --migrate` | Validate and register legacy archives offline. |
| `python main.py --compare --month YYYY-MM` | View the latest snapshot comparison for that month. Use `--previous-month YYYY-MM` for an explicit historical comparison. |

## Troubleshooting

- For storage errors, move the portable folder to a writable local directory. Keep `config` and `data` beside the executable and preserve their relative paths.
- For grid or settings errors, restore the validated grid from the distribution or correct the settings file and relaunch.
- If rate limited, wait until the cooldown shown in Activity expires, then resume the saved run. Live ISED requests require internet access. Archive viewing and completed-run publication work offline.
- If publication fails because the master CSV is open in another program, close that file and resume the same run. A fully staged archive can be reused to publish the master.
- If a snapshot fails validation, recover its archive and matching run files from backup. The application displays the failure in Activity and protects the existing master during validation failures.
