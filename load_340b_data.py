"""
340B OPAIS Data Loader
======================
Downloads and loads HRSA 340B covered entity and contract pharmacy data
into the cms_leakage PostgreSQL database.

The 340B program data lets you answer:
  - Which hospital systems are 340B covered entities?
  - Which pharmacies are authorized to fill prescriptions for each system?
  - Which Part D prescribers work at 340B-covered facilities?

HOW TO DOWNLOAD THE DATA (one-time manual step):
  1. Go to https://340bopais.hrsa.gov/Reports
  2. Click "Covered Entity Daily Report" -> downloads an Excel file (.xlsx)
     (filename looks like: CoveredEntityReport_YYYY-MM-DD.xlsx)
  3. Save it to this directory: C:\\cms-leakage\\
  4. Run this script.

BEFORE RUNNING: Update DB_PASSWORD below if needed.

Usage:
    cd C:\\cms-leakage
    .\\venv\\Scripts\\Activate.ps1
    python load_340b_data.py
"""

import pandas as pd
import os
import sys
import glob
from sqlalchemy import create_engine, text

# ============================================================
# CONFIGURATION
# ============================================================
DB_PASSWORD = "RWB57"   # <-- change if needed
DB_HOST     = "localhost"
DB_PORT     = "5432"
DB_NAME     = "cms_leakage"


def get_engine():
    return create_engine(
        f"postgresql://postgres:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )


# ============================================================
# STEP 1: FIND THE DOWNLOADED FILE
# ============================================================
def find_340b_file():
    """Look for the HRSA Excel download in the current directory."""
    # Try common filename patterns
    patterns = [
        "CoveredEntityReport*.xlsx",
        "covered_entity*.xlsx",
        "340b*.xlsx",
        "*340b*.xlsx",
        "*CoveredEntity*.xlsx",
    ]
    for pattern in patterns:
        matches = glob.glob(pattern, recursive=False)
        if matches:
            # Pick the most recently modified file if multiple
            matches.sort(key=os.path.getmtime, reverse=True)
            print(f"  Found file: {matches[0]}")
            return matches[0]

    return None


# ============================================================
# STEP 2: CREATE TABLES
# ============================================================
def create_340b_tables():
    print("\n" + "=" * 60)
    print("STEP 2: Creating 340B tables...")
    print("=" * 60)

    engine = get_engine()
    with engine.connect() as conn:

        # Drop and recreate for clean load
        conn.execute(text("DROP VIEW IF EXISTS v_340b_leakage_map CASCADE"))
        conn.execute(text("DROP VIEW IF EXISTS v_340b_covered_prescribers CASCADE"))
        conn.execute(text("DROP TABLE IF EXISTS contract_pharmacies_340b CASCADE"))
        conn.execute(text("DROP TABLE IF EXISTS covered_entities_340b CASCADE"))

        conn.execute(text("""
            CREATE TABLE covered_entities_340b (
                id                      SERIAL PRIMARY KEY,
                id_340b                 TEXT,
                ce_id                   TEXT,
                entity_type             TEXT,
                participating           TEXT,
                participating_start_dt  DATE,
                termination_dt          DATE,
                termination_reason      TEXT,
                entity_name             TEXT,
                entity_subdivision_name TEXT,
                medicare_provider_num   TEXT,
                npi                     TEXT,
                street_address_1        TEXT,
                street_address_2        TEXT,
                city                    TEXT,
                state                   TEXT,
                zip                     TEXT,
                rural_designation       TEXT,
                billing_organization    TEXT,
                certified_dt            DATE,
                decertified_dt          DATE,
                edit_dt                 DATE
            )
        """))
        print("  Created: covered_entities_340b")

        conn.execute(text("""
            CREATE TABLE contract_pharmacies_340b (
                id                      SERIAL PRIMARY KEY,
                id_340b                 TEXT,
                entity_name             TEXT,
                entity_subdivision_name TEXT,
                participating           TEXT,
                contract_id             TEXT,
                pharmacy_id             TEXT,
                contract_start_dt       DATE,
                contract_termination_dt DATE,
                pharmacy_name           TEXT,
                street_address_1        TEXT,
                street_address_2        TEXT,
                city                    TEXT,
                state                   TEXT,
                zip                     TEXT,
                phone                   TEXT
            )
        """))
        print("  Created: contract_pharmacies_340b")

        conn.execute(text(
            "CREATE INDEX idx_ce340b_npi ON covered_entities_340b (npi)"
        ))
        conn.execute(text(
            "CREATE INDEX idx_ce340b_id  ON covered_entities_340b (id_340b)"
        ))
        conn.execute(text(
            "CREATE INDEX idx_cp340b_id  ON contract_pharmacies_340b (id_340b)"
        ))
        conn.execute(text(
            "CREATE INDEX idx_ce340b_state ON covered_entities_340b (state)"
        ))
        conn.commit()

    engine.dispose()
    print("  Indexes created.")


# ============================================================
# STEP 3: LOAD THE EXCEL FILE
# ============================================================

# Keywords that should appear in the real header row of each sheet.
_CE_HEADER_KEYWORDS  = {"340b", "entity", "npi", "participating"}
_CP_HEADER_KEYWORDS  = {"340b", "pharmacy", "contract"}

def _read_sheet(filepath, sheet_name, header_keywords):
    """
    Read an Excel sheet that has a title row above the real headers.
    Scans row-by-row (up to 10 rows) for the row whose cells contain
    at least 2 of the expected keywords, then re-reads from that row.
    """
    raw = pd.read_excel(filepath, sheet_name=sheet_name, header=None, dtype=str)

    header_row = 0  # default: assume row 0 is the header
    for i, row in raw.iterrows():
        cell_text = " ".join(str(v).lower() for v in row if pd.notna(v))
        hits = sum(1 for kw in header_keywords if kw in cell_text)
        if hits >= 2:
            header_row = i
            break
        if i >= 10:
            break

    print(f"    Header detected at row {header_row}")
    df = pd.read_excel(filepath, sheet_name=sheet_name, header=header_row, dtype=str)
    df.columns = [str(c).strip().lower().replace(" ", "_") for c in df.columns]
    # Drop rows that are entirely NaN (sometimes appear after header-skip)
    df = df.dropna(how="all").reset_index(drop=True)
    return df


def load_340b_excel(filepath):
    print("\n" + "=" * 60)
    print("STEP 3: Loading 340B Excel data...")
    print("=" * 60)

    engine = get_engine()

    xl = pd.ExcelFile(filepath)
    print(f"  Sheets: {xl.sheet_names}")

    # Resolve sheet names flexibly
    def find_sheet(keywords):
        for s in xl.sheet_names:
            if all(kw in s.lower() for kw in keywords):
                return s
        for s in xl.sheet_names:
            if any(kw in s.lower() for kw in keywords):
                return s
        return xl.sheet_names[0]

    ce_sheet = find_sheet(["covered", "entit"])
    cp_sheet = find_sheet(["contract", "pharm"])

    # ---- Covered Entities sheet ----
    print(f"\n  Reading sheet: '{ce_sheet}'")
    ce_df = _read_sheet(filepath, ce_sheet, _CE_HEADER_KEYWORDS)
    print(f"  Columns ({len(ce_df.columns)}): {list(ce_df.columns)}")
    print(f"  Rows: {len(ce_df):,}")

    # Map known column variants to our schema
    def pick(df, *candidates):
        for c in candidates:
            if c in df.columns:
                return df[c]
        return pd.Series([""] * len(df))

    ce_mapped = pd.DataFrame({
        "id_340b":                  pick(ce_df, "340b_id", "340bid", "id_340b"),
        "ce_id":                    pick(ce_df, "ce_id", "ceid"),
        "entity_type":              pick(ce_df, "entity_type", "type"),
        "participating":            pick(ce_df, "participating", "status"),
        "participating_start_dt":   pick(ce_df, "participating_start_date", "start_date"),
        "termination_dt":           pick(ce_df, "termination_date", "term_date"),
        "termination_reason":       pick(ce_df, "termination_reason"),
        "entity_name":              pick(ce_df, "entity_name", "name"),
        "entity_subdivision_name":  pick(ce_df, "entity_sub-division_name", "entity_subdivision_name", "subdivision"),
        "medicare_provider_num":    pick(ce_df, "medicare_provider_number", "medicare_num"),
        "npi":                      pick(ce_df, "npi"),
        "street_address_1":         pick(ce_df, "street_address_1", "address_1", "street_address"),
        "street_address_2":         pick(ce_df, "street_address_2", "address_2"),
        "city":                     pick(ce_df, "street_city", "city"),
        "state":                    pick(ce_df, "street_state", "state"),
        "zip":                      pick(ce_df, "street_zip", "zip", "zip_code", "postal_code"),
        "rural_designation":        pick(ce_df, "rural", "rural_designation"),
        "billing_organization":     pick(ce_df, "billing_organization", "billing_org"),
        "certified_dt":             pick(ce_df, "certified/decertified_date", "certified_date", "certified_dt"),
        "decertified_dt":           pick(ce_df, "decertified_date", "decertified_dt"),
        "edit_dt":                  pick(ce_df, "edit_date", "edit_dt"),
    })

    # Convert date columns (coerce errors to NaT -> NULL in DB)
    for col in ["participating_start_dt", "termination_dt", "certified_dt", "decertified_dt", "edit_dt"]:
        ce_mapped[col] = pd.to_datetime(ce_mapped[col], errors="coerce").dt.date

    ce_mapped.to_sql("covered_entities_340b", engine, if_exists="append", index=False, chunksize=2000)
    print(f"  Loaded {len(ce_mapped):,} covered entities.")

    # ---- Contract Pharmacies sheet ----
    print(f"\n  Reading sheet: '{cp_sheet}'")
    if cp_sheet not in xl.sheet_names:
        print("  WARNING: No contract pharmacies sheet found. Skipping.")
        engine.dispose()
        return
    cp_df = _read_sheet(filepath, cp_sheet, _CP_HEADER_KEYWORDS)
    print(f"  Columns ({len(cp_df.columns)}): {list(cp_df.columns)}")
    print(f"  Rows: {len(cp_df):,}")

    cp_mapped = pd.DataFrame({
        "id_340b":                  pick(cp_df, "340b_id", "340bid"),
        "entity_name":              pick(cp_df, "entity_name", "covered_entity_name"),
        "entity_subdivision_name":  pick(cp_df, "entity_sub-division_name", "entity_subdivision_name"),
        "participating":            pick(cp_df, "participating"),
        "contract_id":              pick(cp_df, "contract_id"),
        "pharmacy_id":              pick(cp_df, "pharmacy_id", "ncpdp_id", "ncpdp"),
        "contract_start_dt":        pick(cp_df, "contract_start_date", "start_date"),
        "contract_termination_dt":  pick(cp_df, "contract_termination_date", "termination_date"),
        "pharmacy_name":            pick(cp_df, "pharmacy_name", "name"),
        "street_address_1":         pick(cp_df, "street_address_1", "address_1", "street_address"),
        "street_address_2":         pick(cp_df, "street_address_2", "address_2"),
        "city":                     pick(cp_df, "city"),
        "state":                    pick(cp_df, "state"),
        "zip":                      pick(cp_df, "zip", "zip_code"),
        "phone":                    pick(cp_df, "phone", "phone_number"),
    })

    for col in ["contract_start_dt", "contract_termination_dt"]:
        cp_mapped[col] = pd.to_datetime(cp_mapped[col], errors="coerce").dt.date

    cp_mapped.to_sql("contract_pharmacies_340b", engine, if_exists="append", index=False, chunksize=2000)
    print(f"  Loaded {len(cp_mapped):,} contract pharmacy records.")

    engine.dispose()


# ============================================================
# STEP 4: CREATE ANALYSIS VIEWS
# ============================================================
def create_views():
    print("\n" + "=" * 60)
    print("STEP 4: Creating analysis views...")
    print("=" * 60)

    engine = get_engine()
    with engine.connect() as conn:

        # Detect actual columns in part_d_prescribers (v3 creates it dynamically)
        result = conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'part_d_prescribers' ORDER BY ordinal_position"
        ))
        cols = [r[0] for r in result.fetchall()]
        print(f"  Detected part_d_prescribers columns: {cols[:8]}... ({len(cols)} total)")

        def detect(*candidates):
            """Return 'p.<col>' for the first candidate found, else NULL."""
            for c in candidates:
                if c in cols:
                    return f"p.{c}"
            # Try partial match as fallback
            for c in candidates:
                match = next((x for x in cols if c in x), None)
                if match:
                    return f"p.{match}"
            return "NULL"

        npi_col   = detect("prscrbr_npi")
        name_col  = detect("prscrbr_last_org_name")
        first_col = detect("prscrbr_first_name")
        state_col = detect("prscrbr_state_abrvtn")
        type_col  = detect("prscrbr_type")
        clms_col  = detect("tot_clms")
        cost_col  = detect("tot_drug_cst")
        benes_col = detect("tot_benes")
        gnrc_col  = detect("gnrc_name")
        brnd_col  = detect("brnd_name")

        print(f"  Column mapping: npi={npi_col}, cost={cost_col}, generic={gnrc_col}, brand={brnd_col}")

        # Check what the participating column actually contains
        result = conn.execute(text(
            "SELECT DISTINCT participating FROM covered_entities_340b LIMIT 10"
        ))
        part_vals = [r[0] for r in result.fetchall()]
        print(f"  Distinct 'participating' values: {part_vals}")

        # Build an active-entity filter robust to whatever value the Excel uses.
        # If the column is all empty (mapping failed), fall back to non-terminated.
        active_vals = [v for v in part_vals if v and v.strip().upper()
                       in ("YES", "Y", "TRUE", "1", "ACTIVE", "PARTICIPATING")]
        if active_vals:
            placeholders = ", ".join(f"'{v}'" for v in active_vals)
            active_filter = f"ce.participating IN ({placeholders})"
        else:
            # participating column didn't map — use termination date as proxy
            active_filter = "(ce.termination_dt IS NULL OR ce.termination_dt > CURRENT_DATE)"
        print(f"  Active-entity filter: {active_filter}")

        # View 1: Part D prescribers whose org name matches a 340B covered entity.
        # We cannot join on NPI because npi_registry holds individual prescriber NPIs
        # (Type-1) while covered_entities_340b holds facility/org NPIs (Type-2).
        # Instead we match on the org name stored in part_d_prescribers itself.
        conn.execute(text("DROP VIEW IF EXISTS v_340b_covered_prescribers CASCADE"))
        conn.execute(text(f"""
            CREATE VIEW v_340b_covered_prescribers AS
            SELECT
                {npi_col}   AS prscrbr_npi,
                {name_col}  AS prscrbr_last_org_name,
                {first_col} AS prscrbr_first_name,
                {state_col} AS prscrbr_state_abrvtn,
                {type_col}  AS prscrbr_type,
                {clms_col}  AS tot_clms,
                {cost_col}  AS tot_drug_cst,
                {benes_col} AS tot_benes,
                {gnrc_col}  AS gnrc_name,
                {brnd_col}  AS brnd_name,
                ce.id_340b,
                ce.entity_name  AS facility_340b_name,
                ce.entity_type  AS facility_340b_type,
                ce.state        AS facility_state
            FROM part_d_prescribers p
            JOIN covered_entities_340b ce
                ON LOWER(TRIM({name_col})) = LOWER(TRIM(ce.entity_name))
               AND {active_filter.replace("ce.", "ce.")}
        """))
        print("  Created: v_340b_covered_prescribers")

        # View 2: Per 340B entity — contract pharmacy footprint.
        # Prescriber volume joined via org-name match to Part D.
        cost_agg = f"SUM(p.{cost_col.replace('p.', '')})" if cost_col != "NULL" else "NULL::numeric"
        clms_agg = f"SUM(p.{clms_col.replace('p.', '')})" if clms_col != "NULL" else "NULL::numeric"
        order_by = "total_drug_cost" if cost_col != "NULL" else "contract_pharmacy_count"

        conn.execute(text("DROP VIEW IF EXISTS v_340b_leakage_map CASCADE"))
        conn.execute(text(f"""
            CREATE VIEW v_340b_leakage_map AS
            SELECT
                ce.id_340b,
                ce.entity_name,
                ce.entity_type,
                ce.state,
                COUNT(DISTINCT cp.pharmacy_id)   AS contract_pharmacy_count,
                COUNT(DISTINCT CASE
                    WHEN cp.contract_termination_dt IS NULL THEN cp.pharmacy_id
                END)                             AS active_contract_pharmacies,
                COUNT(DISTINCT p.{npi_col.replace('p.', '')}) AS part_d_prescribers,
                {clms_agg}                        AS total_claims,
                {cost_agg}                        AS total_drug_cost
            FROM covered_entities_340b ce
            LEFT JOIN contract_pharmacies_340b cp
                ON ce.id_340b = cp.id_340b
            LEFT JOIN part_d_prescribers p
                ON LOWER(TRIM(p.{name_col.replace('p.', '')})) = LOWER(TRIM(ce.entity_name))
            WHERE {active_filter}
            GROUP BY ce.id_340b, ce.entity_name, ce.entity_type, ce.state
            ORDER BY {order_by} DESC NULLS LAST
        """))
        print("  Created: v_340b_leakage_map")

        conn.commit()
    engine.dispose()


# ============================================================
# STEP 5: PRINT SUMMARY + EXAMPLE QUERIES
# ============================================================
def print_summary():
    print("\n" + "=" * 60)
    print("STEP 5: Summary")
    print("=" * 60)

    engine = get_engine()
    with engine.connect() as conn:
        for tbl in ["covered_entities_340b", "contract_pharmacies_340b"]:
            r = conn.execute(text(f"SELECT COUNT(*) FROM {tbl}"))
            print(f"  {tbl}: {r.fetchone()[0]:,} rows")

        # Active 340B entities (termination_dt is NULL = still active)
        r = conn.execute(text(
            "SELECT COUNT(*) FROM covered_entities_340b "
            "WHERE termination_dt IS NULL OR termination_dt > CURRENT_DATE"
        ))
        print(f"  Active 340B covered entities: {r.fetchone()[0]:,}")

        # Active contract pharmacies
        r = conn.execute(text(
            "SELECT COUNT(*) FROM contract_pharmacies_340b "
            "WHERE contract_termination_dt IS NULL"
        ))
        print(f"  Active contract pharmacies: {r.fetchone()[0]:,}")

        # States represented
        r = conn.execute(text(
            "SELECT COUNT(DISTINCT state) FROM covered_entities_340b "
            "WHERE termination_dt IS NULL OR termination_dt > CURRENT_DATE"
        ))
        print(f"  States with active 340B entities: {r.fetchone()[0]:,}")

        # Part D prescribers matched to 340B entities
        try:
            r = conn.execute(text(
                "SELECT COUNT(DISTINCT prscrbr_npi) FROM v_340b_covered_prescribers"
            ))
            print(f"  Part D prescribers linked to 340B facilities: {r.fetchone()[0]:,}")
        except Exception:
            pass

    engine.dispose()

    print("""
EXAMPLE QUERIES
===============

-- 1. Which 340B hospital systems have the most Part D prescribing?
SELECT entity_name, entity_type, state,
       part_d_prescribers, total_claims, total_drug_cost,
       contract_pharmacy_count
FROM v_340b_leakage_map
WHERE state = 'IN'   -- change to your state
ORDER BY total_drug_cost DESC
LIMIT 20;

-- 2. Prescriptions written by providers AT a specific 340B hospital
SELECT facility_340b_name, prscrbr_last_org_name, prscrbr_first_name,
       gnrc_name, tot_clms, tot_drug_cst
FROM v_340b_covered_prescribers
WHERE facility_340b_name ILIKE '%your hospital name%'
ORDER BY tot_drug_cst DESC;

-- 3. Contract pharmacies for a specific 340B entity
SELECT ce.entity_name, cp.pharmacy_name, cp.city, cp.state,
       cp.contract_start_dt, cp.contract_termination_dt
FROM covered_entities_340b ce
JOIN contract_pharmacies_340b cp ON ce.id_340b = cp.id_340b
WHERE ce.entity_name ILIKE '%your hospital name%'
ORDER BY cp.contract_termination_dt NULLS FIRST;

-- 4. High-cost drugs prescribed by 340B-system providers
--    that could be filled in-house (leakage candidates)
SELECT facility_340b_name, gnrc_name, brnd_name,
       SUM(tot_clms) AS claims, SUM(tot_drug_cst) AS cost
FROM v_340b_covered_prescribers
WHERE active_contract_pharmacies > 0   -- system has pharmacies to fill in-house
GROUP BY facility_340b_name, gnrc_name, brnd_name
ORDER BY cost DESC
LIMIT 50;

-- 5. Compare prescribing volume vs contract pharmacy footprint
--    (systems with many prescriptions but few in-house pharmacies = high leakage risk)
SELECT entity_name, state, total_drug_cost,
       part_d_prescribers,
       active_contract_pharmacies,
       ROUND(total_drug_cost::numeric / NULLIF(active_contract_pharmacies, 0), 2)
           AS cost_per_contract_pharmacy
FROM v_340b_leakage_map
WHERE total_drug_cost IS NOT NULL
ORDER BY cost_per_contract_pharmacy DESC NULLS LAST
LIMIT 20;
""")


# ============================================================
if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--views-only", action="store_true",
                        help="Recreate views without re-downloading data")
    args = parser.parse_args()

    print("\n340B OPAIS Data Loader")
    print("=" * 60)

    if args.views_only:
        try:
            create_views()
            print_summary()
        except Exception as e:
            print(f"\nERROR: {e}")
            import traceback; traceback.print_exc()
            sys.exit(1)
        sys.exit(0)

    # Locate the downloaded Excel file
    print("\nSTEP 1: Looking for 340B Excel file...")
    filepath = find_340b_file()

    if not filepath:
        print("""
  No 340B Excel file found in C:\\cms-leakage\\

  HOW TO DOWNLOAD IT:
    1. Open https://340bopais.hrsa.gov/Reports in your browser
    2. Click "Covered Entity Daily Report"
       (it downloads automatically — no login required)
    3. The file is named like: CoveredEntityReport_YYYY-MM-DD.xlsx
    4. Move it to: C:\\cms-leakage\\
    5. Re-run this script.
""")
        sys.exit(1)

    try:
        create_340b_tables()
        load_340b_excel(filepath)
        create_views()
        print_summary()
    except Exception as e:
        print(f"\nERROR: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
