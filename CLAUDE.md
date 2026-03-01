# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

This is a Python ETL pipeline that downloads CMS Medicare Part D prescription data and NPPES NPI registry data, loads it into PostgreSQL, and enables analysis of **prescription leakage** — prescriptions written by providers affiliated with one hospital system but filled outside that system.

## Setup & Running

**Prerequisites:** Python 3.x, PostgreSQL running locally, virtual environment activated.

```bash
# Activate virtual environment (Windows)
.\venv\Scripts\Activate.ps1

# Or on bash/WSL
source venv/Scripts/activate

# Initial one-time database setup
python setup_cms_database.py

# Test PostgreSQL connection
python test_connection.py

# Load/reload data (use v3 - the stable, recommended version)
python load_cms_data_v3.py
```

## Database Configuration

All scripts have hardcoded database credentials near the top (around line 26–27) that must be set before running:

```python
DB_PASSWORD = "RWB57"   # Change this
DB_HOST = "localhost"
DB_PORT = "5432"
DB_NAME = "cms_leakage"
```

## Dependencies

The scripts use `openpyxl` to read Excel files. If it's not installed:
```bash
pip install openpyxl
```

## Script Versions

There are three versions of the data loader; **v3 is canonical**:

| Script | Status | Notes |
|---|---|---|
| `setup_cms_database.py` | One-time setup | Creates DB, schema, loads initial data |
| `load_cms_data.py` | v1 - outdated | Fixed URLs, limited error handling |
| `load_cms_data_v2.py` | v2 - improved | Multiple URL fallbacks, column auto-detection |
| `load_cms_data_v3.py` | **v3 - use this** | Drops/recreates schema, dynamic column detection, smaller batch sizes (5000 rows) |
| `test_connection.py` | Utility | Verifies PostgreSQL connectivity |
| `load_340b_data.py` | 340B enrichment | Loads HRSA contract pharmacy data (requires manual download first) |
| `load_rxnorm_classes.py` | Drug classification | Looks up ATC + VA therapeutic class for every drug via NLM RxNorm API |

## Architecture

### Data Flow

```
CMS Part D API (data.cms.gov)  →  part_d_prescribers table
NPPES NPI Registry API          →  npi_registry table
(manual enrichment)             →  hospital_affiliations table
                                    ↓
                            Analysis Views (v_*)
```

### Database Schema (PostgreSQL, database: `cms_leakage`)

- **`part_d_prescribers`** — Raw Medicare prescription records. Key fields: `prscrbr_npi`, `prscrbr_last_org_name`, `brnd_name`, `gnrc_name`, `tot_clms`, `tot_drug_cst`, `tot_benes`
- **`npi_registry`** — Provider organizational data from NPPES. Key fields: `npi`, `provider_organization_name`, `parent_organization_lbn`, taxonomies, addresses
- **`hospital_affiliations`** — Optional manual enrichment mapping NPI → hospital system
- **`covered_entities_340b`** — HRSA 340B program participants (hospitals/clinics). Key field: `npi` joins to `npi_registry`
- **`contract_pharmacies_340b`** — Authorized dispensing pharmacies for each 340B entity. Joined via `id_340b`. Key field: `pharmacy_id` is the NCPDP identifier

### Analysis Views

- `v_prescriber_detail` — Joins prescriber data with org info
- `v_org_prescribing_summary` — Aggregates prescribing by organization and parent organization
- `v_340b_covered_prescribers` — Part D prescribers whose facility NPI matches a 340B covered entity
- `v_340b_leakage_map` — Per 340B entity: prescribing volume + active contract pharmacy count (core leakage metric)
- `v_prescribing_by_disease` — Prescribing aggregated by ATC body system, therapeutic group, VA drug class, and drug name

### API Endpoints (Public, no auth required)

- CMS Data API: `https://data.cms.gov/data-api/v1/dataset/3f28a63f-b614-400e-89e6-1513e3f5e921/data`
- NPPES NPI lookup: `https://npiregistry.cms.hhs.gov/api/`

### Key Configurable Parameters (in each script)

- `PART_D_ROW_LIMIT` — Limits rows downloaded from CMS (default: 50,000 for setup, all for loaders)
- `NPI_LOOKUP_LIMIT` — Max NPI API lookups per run (default: 2,000; polite rate-limited with 1s delay per 20 requests)

### v3 Design Decisions

v3 drops and recreates all tables/views on each run (clean slate approach). It lets pandas infer and create the `part_d_prescribers` schema dynamically from CSV columns, making it resilient to upstream CMS schema changes. Views are built dynamically based on detected columns.
