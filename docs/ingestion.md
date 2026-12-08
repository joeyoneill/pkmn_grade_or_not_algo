# CSV Ingestion & Normalization (`src/pkmn/ingest.py`)

Inventory CSVs are loaded and cleaned using **Polars** in [`src/pkmn/ingest.py`](../src/pkmn/ingest.py), then synced into SQLite ([`docs/database.md`](./database.md)).

---

## 1. Required CSV Columns

Matching [`src/notebooks/data_loading.ipynb`](../src/notebooks/data_loading.ipynb), ingestion selects these **9 required columns** and ignores any extra columns (such as `UG Cost (11/15/26)`):

| Column | Required Type | Cleaning Applied |
| :--- | :--- | :--- |
| `No.` | `str` | Stripped, trailing `/` removed, parsed into `local_number` + nullable `printed_total`. |
| `Name` | `str` | Leading/trailing whitespace trimmed, duplicate internal spaces collapsed. |
| `Set` | `str` | Trimmed (e.g., `" Pokemon Obsidian Flames "` → `"Pokemon Obsidian Flames"`). |
| `Variant` | `str` | Trimmed (e.g., `"Full Art "` → `"Full Art"`). |
| `Language` | `str` | Trimmed and uppercased (`"EN"`, `"JP"`). |
| `Quantity` | `int` | Defaults to `1` if blank; must be `>= 1`. |
| `Slabbed` | `bool` | Case-insensitive `Yes`/`No` (`true`/`false`/`1`/`0`). |
| `Grade` | `float \| None` | Nullable float supporting half-grades (`5.0`, `6.5`, `9.0`, `9.5`). |
| `Condition` | `Condition` | Single label or slash-separated multi-condition string (`Excellent`, `Good`, `Mid`, `Poor`, `Damaged`). |

---

## 2. Card Number (`No.`) Parsing

| Raw CSV `No.` | Cleaned `card_number` | `local_number` | `printed_total` |
| :--- | :--- | :--- | :---: |
| `103/110` | `103/110` | `103` | `110` |
| `H7/H32 ` | `H7/H32` | `H7` | `H32` |
| `15/` *(Promo)* | `15` | `15` | `None` |
| `157/` *(Vintage JP)* | `157` | `157` | `None` |
| `SWSH144` / `XY173` | `SWSH144` / `XY173` | `SWSH144` / `XY173` | `None` |

---

## 3. Multi-Condition Rows & Ambiguity Gate

When `Quantity > 1`, the default multi-condition format is one slash-separated label per copy:

| CSV `Quantity` | CSV `Condition` | Result |
| :---: | :--- | :--- |
| `2` | `Excellent` | 1 normalized row: `Excellent × 2` |
| `2` | `Mid/Good` | 2 normalized rows: `Mid × 1`, `Good × 1` |
| `3` | `Mid/Good/Good` | 2 normalized rows (grouped): `Mid × 1`, `Good × 2` |
| `3` | `Mid/Good` *(ambiguous)* | **Stops before DB write** — returned in `IngestResult.ambiguous_rows` so the UI/CLI prompts the user to assign exact counts summing to `3`. |

### Resolving Ambiguous Rows in Code

```python
from pkmn.db import Database
from pkmn.ingest import ingest_csv_to_db
from pkmn.models import Condition

db = Database("data/pkmn.db")
db.init_db()

result, stats = ingest_csv_to_db("my_sheet.csv", db)
if result.has_ambiguities:
    # Prompt user for each row in result.ambiguous_rows, then re-run with resolutions:
    resolutions = {
        row.source_row_id: {Condition.MID: 1, Condition.GOOD: 2}
        for row in result.ambiguous_rows
    }
    result, stats = ingest_csv_to_db("my_sheet.csv", db, resolutions=resolutions)
```
