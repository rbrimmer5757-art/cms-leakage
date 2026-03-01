# 340B Specialty Pharmacy Leakage Analysis

A Python ETL pipeline that sizes the **340B specialty pharmacy leakage opportunity** for U.S. health systems — identifying prescriptions written by affiliated physicians that are filled outside the system's specialty pharmacy, forgoing the 340B discount.

Built for consulting opportunity sizing in the Shields/Trellus-type managed specialty pharmacy services market.

---

## What It Does

1. Downloads **CMS Medicare Part D** prescribing data (2021–2023) and **HRSA 340B OPAIS** entity/contract pharmacy data
2. Maps prescribers to health systems via **CMS DAC physician affiliations**
3. Enriches systems with **hospital financials** (HCRIS), **drug classifications** (RxNorm/VA), and **Medicaid multipliers**
4. Produces a ranked **Excel opportunity report** per year with maturity-adjusted pipeline scoring

### Key Output Numbers (2023 Medicare Part D)
| Metric | Value |
|--------|-------|
| 340B health systems with specialty Rx | 1,411 |
| Total specialty spend pool | $12.2B |
| LDD proxy spend | $4.5B (37%) |
| Oral oncology spend | $752M |
| Medicare-only contract TAM | $137.7M/yr |
| Medicaid-expanded contract TAM | $338.5M/yr |

---

## Prerequisites

- Python 3.x
- PostgreSQL running locally
- ~4GB disk for raw CMS data files

---

## Setup

```bash
# 1. Clone
git clone https://github.com/rbrimmer5757-art/cms-leakage.git
cd cms-leakage

# 2. Create and activate virtual environment
python -m venv venv
source venv/Scripts/activate       # bash/WSL
# .\venv\Scripts\Activate.ps1      # PowerShell

# 3. Install dependencies
pip install pandas sqlalchemy psycopg2-binary openpyxl requests nbformat

# 4. Configure database credentials
# Edit the DB_PASSWORD / DB_HOST / DB_PORT / DB_NAME near the top of each script
# Default: postgresql://postgres:YOUR_PASSWORD@localhost:5432/cms_leakage

# 5. Create the database
python setup_cms_database.py

# 6. Verify connection
python test_connection.py
```

---

## Pipeline — Run in Order

| Step | Script | Description |
|------|--------|-------------|
| 1 | `load_cms_data_v3.py` | Downloads CMS Part D prescribing data into `part_d_by_drug` |
| 2 | `load_part_d_multiyear.py` | Adds 2021/2022/2023 year support; rebuilds views |
| 3 | `load_340b_data.py` | Loads HRSA 340B covered entities + contract pharmacies* |
| 4 | `load_physician_affiliations.py` | CMS DAC NPI → health system mapping |
| 5 | `load_rxnorm_classes.py` | VA therapeutic class + ATC codes per drug via NLM API |
| 6 | `load_drug_flags.py` | LDD proxy, oral-onco, high-value flags per drug |
| 7 | `load_hcris.py` | Hospital financials: teaching status, net patient revenue, beds |
| 8 | `load_sdud.py` | State Medicaid enrollment multipliers |
| 9 | `load_opportunity_model.py` | Creates opportunity sizing views (`v_opportunity_*`) |

*Step 3 requires manually downloading the HRSA 340B OPAIS daily file from [hrsa.gov](https://340bopais.hrsa.gov) first.

```bash
# After running all load steps, generate the Excel reports
python build_report.py --all-years    # 2021, 2022, 2023
python build_report.py                # 2023 only (default)
python build_report.py --year 2022    # single year
```

Reports are saved to `output/340b_opportunity_report_{year}.xlsx`.

---

## Report Tabs

| Tab | Description |
|-----|-------------|
| **Pipeline** | Systems ranked by incremental capture opportunity, color-coded by maturity tier |
| **Market Leaders** | Systems ranked by specialty spend + priority score |
| **LDD Opportunity** | Per-system Limited Distribution Drug / oral oncology spend breakdown |
| **Top Drugs** | Tier A/B specialty drugs by system (≥ $0.5M spend) |
| **Medicaid-Expanded TAM** | Medicare + Medicaid combined addressable market |
| **Assumptions & Sources** | Model parameters, KPIs, data sources |
| **Year-over-Year Trend** | 2021→2022→2023 KPI trend + charts (2023 report only) |
| **Data Dictionary** | Methodology, column definitions, known limitations |

### Maturity Tiers (Pipeline Tab)
Program maturity is proxied by active 340B contract pharmacy count from HRSA OPAIS.

| Tier | Contract Pharmacies | Est. Current Capture | Color |
|------|--------------------|--------------------|-------|
| No Program | 0 | 2% | Red |
| Early Stage | 1–2 | 8% | Orange |
| Developing | 3–7 | 15% | Yellow |
| Established | 8–19 | 22% | Green |
| Mature | 20+ | 32% | Grey |

> **Note:** Systems running wholly in-house specialty pharmacy programs (e.g. Mayo Clinic) may show 0–1 contract pharmacies but have fully mature programs. Verify before outreach.

---

## Database Schema

```
part_d_by_drug              -- Raw CMS Part D prescribing (prescriber x drug x year)
covered_entities_340b       -- HRSA 340B participating entities
contract_pharmacies_340b    -- Authorized dispensing pharmacies per entity
hospital_affiliations       -- CMS DAC: NPI -> health system name
drug_classifications        -- Drug flags: is_ldd_proxy, is_oral_onco, specialty_tier
drug_atc_class              -- RxNorm/VA therapeutic class per generic name
hospital_characteristics    -- CMS Hospital General Information
hcris_financials            -- HCRIS FY2023: net patient revenue, beds, teaching
medicaid_state_rates        -- State Medicaid/Part D enrollment multipliers
```

Key views: `v_specialty_rx_opportunity`, `v_opportunity_by_system`, `v_opportunity_pipeline`, `v_opportunity_pipeline_maturity`, `v_ldd_opportunity`, `v_opportunity_medicaid`

---

## Opportunity Model

```
Specialty Rx Pool     = total specialty drug spend by affiliated prescribers
Capturable Pool       = Pool x capture_rate           (default: 30%)
340B Savings          = Capturable Pool x discount     (default: 25% blended)
Contract Value        = 340B Savings x consulting fee  (default: 15%)
```

For the maturity-adjusted Pipeline tab, `capture_rate` is replaced by `GREATEST(0, 0.30 - est_current_capture)` — the incremental gap above each system's estimated current capture.

---

## Data Sources

| Source | Description |
|--------|-------------|
| [CMS Part D Prescribing](https://data.cms.gov) | Medicare Part D by Drug files (2021–2023) |
| [HRSA 340B OPAIS](https://340bopais.hrsa.gov) | Covered entities + contract pharmacies |
| [CMS DAC](https://data.cms.gov) | Doctors and Clinicians affiliation data |
| [CMS HCRIS](https://cms.gov/Research-Statistics-Data-and-Systems/Downloadable-Public-Use-Files/Cost-Reports) | Hospital cost reports FY2023 |
| [NLM RxNorm API](https://rxnav.nlm.nih.gov) | Drug ATC + VA therapeutic class |
| [CMS Hospital General Information](https://data.cms.gov) | Hospital type, ownership, ratings |

All sources are public with no authentication required except HRSA OPAIS (manual download).
