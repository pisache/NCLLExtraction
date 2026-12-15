# NCLL Extraction Tool

Download publicly available Canadian non-competitive local licensing (NCLL) records for the **3900–3980 MHz** band from Innovation, Science and Economic Development Canada (ISED).

The tool tries a nationwide search first. If ISED's 1,000-result limit blocks the export, it uses a validated 107-location search grid. When an individual area exceeds the limit, the tool tries smaller searches and checks that they cover the original area. Each export is reconciled against ISED's frequency-assigned results table. Checkpoints let interrupted runs resume from their saved search plan.

## Usage

Install the dependencies with Python 3.13, the version used for verification.

```shell
python -m pip install -r requirements-extraction.txt
```

| Command | What it does |
| --- | --- |
| `python main.py --test` | Runs three live checks covering populated, empty, and header-only results. |
| `python main.py --full` | Starts a new nationwide extraction. |
| `python main.py --resume --run-id RUN_ID` | Resumes an existing run with its original configuration. |
| `python main.py --consolidate --run-id RUN_ID` | Builds a nationwide master CSV offline from a completed full run. |
| `python main.py --compare --month YYYY-MM` | Validates an archived snapshot and compares it offline with the most recent earlier successful month. |

## Output

Each run saves the original CSV attachments, raw table responses, search manifest, summary, and execution log under `data/runs/<RUN_ID>/`. An incomplete run exits with a nonzero status. Exports can contain overlapping records across search areas and are ready for consolidation after all required searches resolve and all exports reconcile.

Consolidation writes `data/master/NCLL_Canada_Masterlist.csv` and an archive under `data/archive/YYYY-MM/`, using the extraction month in UTC. It keeps provenance and duplicate analysis under `data/audit/<RUN_ID>/`.

Comparison writes `monthly_changes.csv`, `monthly_summary.json`, and `monthly_summary.md` to the selected archive month. Use `--previous-month YYYY-MM` to select an earlier snapshot explicitly. With no earlier successful snapshot, the tool writes a baseline summary and a header-only changes CSV.

Reconciliation verifies agreement with the public browser results. Completeness against ISED's underlying licensing database remains unverified.
