# demo_data/ — runtime files for the Render demonstration

Data folder of the public **demonstration** deployment (`DATA_DIR=demo_data` on Render). Everything here was built
from the **synthetic demo dataset** (generated members at `@chanakya.test`, public paper metadata), never from the
production database. See `docs/DEPLOYMENT.md`, section "Render demo".

| Path | What it is | Why it is committed |
|---|---|---|
| `index/lsa_model.joblib` | Learned LSA concept space for semantic search (TF-IDF + SVD) | Learning it needs more memory than Render's free 512 MB instance; with the model present the server only embeds documents and builds the keyword index (`fts.sqlite`) at start-up |
| `warehouse/*.parquet`, `warehouse_meta.json` | Star-schema warehouse read by the analytics dashboard through DuckDB | The admin dashboard works immediately; "Refresh warehouse" rebuilds it from the live database |

Not committed (git-ignored, rebuilt on the server): `index/fts.sqlite`, `warehouse/warehouse.duckdb`.
Render's free disk is temporary, so these are recreated after every restart or deploy. No file here contains
email addresses, passwords or password hashes.
