"""
load_physician_affiliations.py
Downloads CMS Doctors & Clinicians national file, extracts physician-to-hospital
affiliations, loads into hospital_affiliations, then creates v_specialty_rx_opportunity.

Source: CMS Doctors and Clinicians National Downloadable File (dataset mj5m-pzi6)
  - Contains NPI + up to 5 hospital affiliations per physician (name + CCN)
  - ~2-3 GB; only NPI and hospital affiliation columns are kept

Usage:
  python load_physician_affiliations.py              # full run
  python load_physician_affiliations.py --views-only # skip download/load
"""

import argparse
import os
import sys

import pandas as pd
import requests
from sqlalchemy import create_engine, text

# ── Config ──────────────────────────────────────────────────────────────────
DB_PASSWORD = "RWB57"
ENGINE_URL = f"postgresql://postgres:{DB_PASSWORD}@localhost:5432/cms_leakage"

# CMS metadata API returns the current download URL (hash changes on each update)
DAC_METADATA_URL = "https://data.cms.gov/provider-data/api/1/metastore/schemas/dataset/items/mj5m-pzi6"
DAC_FALLBACK_URL = "https://data.cms.gov/provider-data/sites/default/files/resources/52c3f098d7e56028a298fd297cb0b38d_1769796360/DAC_NationalDownloadableFile.csv"
LOCAL_DAC_FILE = "DAC_NationalDownloadableFile.csv"

# Specialty drug cost threshold (avg cost per 30-day supply)
SPECIALTY_COST_THRESHOLD = 500  # USD — drugs above this are flagged as specialty

# VA class names considered high-value specialty categories
SPECIALTY_VA_CLASSES = {
    "ANTINEOPLASTIC,OTHER",
    "ANTIVIRALS",
    "IMMUNE SUPPRESSANTS",
    "IMMUNOLOGICAL AGENTS,OTHER",
    "ANTIRHEUMATICS,OTHER",
    "BLOOD FORMATION PRODUCTS",
    "ANTIASTHMA,OTHER",
    "HORMONES/SYNTHETICS/MODIFIERS,OTHER",
    "CNS MEDICATIONS,OTHER",
    "ANTINEOPLASTIC,ALKYLATING AGENTS",
    "ANTINEOPLASTIC,ANTIMETABOLITES",
    "ANTINEOPLASTIC,HORMONAL",
    "ANTINEOPLASTIC,IMMUNOSTIMULANTS",
    "ANTICOAGULANTS",
    "HEMOSTATIC AGENTS",
    "MULTIPLE SCLEROSIS AGENTS",
}


def get_engine():
    return create_engine(ENGINE_URL, future=True)


# ── Download & Load ──────────────────────────────────────────────────────────

def _resolve_dac_url():
    """Fetch current download URL from CMS metadata API (hash changes on each update)."""
    try:
        resp = requests.get(DAC_METADATA_URL, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        for dist in data.get("distribution", []):
            url = dist.get("downloadURL") or dist.get("data", {}).get("downloadURL", "")
            if url.endswith(".csv"):
                return url
    except Exception as e:
        print(f"  Metadata API lookup failed ({e}), using fallback URL")
    return DAC_FALLBACK_URL


def download_affiliations(engine):
    """Download CMS DAC national file and extract physician-hospital affiliations."""

    filepath = LOCAL_DAC_FILE
    if not os.path.exists(filepath):
        url = _resolve_dac_url()
        print(f"Downloading CMS Doctors & Clinicians file (~2-3 GB)...")
        print(f"  URL: {url}")
        try:
            resp = requests.get(url, timeout=600, stream=True)
            resp.raise_for_status()
            downloaded = 0
            with open(filepath, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    f.write(chunk)
                    downloaded += len(chunk)
                    if downloaded % (50 << 20) == 0:
                        print(f"  {downloaded // (1 << 20)} MB downloaded...")
            print(f"  Saved to {filepath} ({downloaded // (1 << 20)} MB)")
        except Exception as e:
            print(f"  Download failed: {e}")
            print("  Please manually download the file from:")
            print("  https://data.cms.gov/provider-data/dataset/mj5m-pzi6")
            print(f"  Save it as: {filepath}")
            sys.exit(1)
    else:
        print(f"Using existing file: {filepath}")

    # The DAC file has: NPI, Facility Name (group practice org), org_pac_id
    # Strip tab-padded column names (CMS sometimes embeds trailing tabs)
    print("Reading affiliation columns from DAC file (streaming)...")

    peek = pd.read_csv(filepath, nrows=2, dtype=str)
    peek.columns = [c.strip() for c in peek.columns]
    print(f"  Total columns in file: {len(peek.columns)}")

    def pick(candidates):
        for c in candidates:
            if c in peek.columns:
                return c
        return None

    npi_col    = pick(["NPI", "npi"])
    org_col    = pick(["Facility Name", "facility_name", "org_nm", "Org_Nm"])
    org_id_col = pick(["org_pac_id", "Org_PAC_ID"])

    print(f"  NPI column:      {npi_col}")
    print(f"  Org name column: {org_col}")
    print(f"  Org PAC ID col:  {org_id_col}")

    if not npi_col or not org_col:
        print("  ERROR: Required columns missing. Available:", list(peek.columns))
        sys.exit(1)

    keep_cols = [c for c in [npi_col, org_col, org_id_col] if c]

    rows = []
    chunk_num = 0
    for chunk in pd.read_csv(filepath, usecols=keep_cols, dtype=str, chunksize=100_000):
        chunk_num += 1
        chunk.columns = [c.strip() for c in chunk.columns]
        npi_c = chunk.columns[0]
        org_c = chunk.columns[1]
        id_c  = chunk.columns[2] if len(chunk.columns) > 2 else None

        sub = chunk[[npi_c, org_c]].copy()
        sub.columns = ["npi", "hospital_system_name"]
        if id_c:
            sub["hospital_system_id"] = chunk[id_c]
        else:
            sub["hospital_system_id"] = None

        sub = sub.dropna(subset=["hospital_system_name"])
        sub = sub[sub["hospital_system_name"].str.strip() != ""]
        rows.append(sub)

        if chunk_num % 10 == 0:
            print(f"  Processed {chunk_num * 100_000:,} rows...")

    if not rows:
        print("  ERROR: No affiliation rows extracted.")
        sys.exit(1)

    out = pd.concat(rows, ignore_index=True)
    out["npi"] = out["npi"].str.strip()
    out["hospital_system_name"] = out["hospital_system_name"].str.strip()
    out["affiliation_source"] = "CMS_DAC"
    out = out.drop_duplicates(subset=["npi", "hospital_system_name"])
    print(f"  Unique NPI-org pairs extracted: {len(out):,}")

    with engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE hospital_affiliations RESTART IDENTITY"))
        out.to_sql("hospital_affiliations", conn, if_exists="append",
                   index=False, method="multi", chunksize=5000)
    print(f"  Loaded {len(out):,} rows into hospital_affiliations")


# ── Views ────────────────────────────────────────────────────────────────────

def create_views(engine):
    """Create v_specialty_rx_opportunity and refresh v_specialty_rx_by_system."""

    with engine.connect() as conn:
        # Detect actual column names in part_d_by_drug
        def get_col(candidates):
            r = conn.execute(text("""
                SELECT column_name FROM information_schema.columns
                WHERE table_name='part_d_by_drug' AND table_schema='public'
                  AND column_name = ANY(:cols)
                LIMIT 1
            """), {"cols": list(candidates)})
            row = r.fetchone()
            return row[0] if row else None

        npi_col = get_col(["prscrbr_npi", "npi"])
        org_col = get_col(["prscrbr_last_org_name", "last_org_name"])
        first_col = get_col(["prscrbr_first_name", "first_name"])
        state_col = get_col(["prscrbr_state_abrvtn", "state_abrvtn"])
        type_col = get_col(["prscrbr_type", "specialty"])
        city_col = get_col(["prscrbr_city", "city"])
        gnrc_col = get_col(["gnrc_name", "generic_name"])
        brnd_col = get_col(["brnd_name", "brand_name"])
        clms_col = get_col(["tot_clms", "total_claims"])
        cost_col = get_col(["tot_drug_cst", "total_drug_cost"])
        bene_col = get_col(["tot_benes", "total_beneficiaries"])

        if not all([npi_col, gnrc_col, clms_col, cost_col]):
            print("ERROR: Required columns missing from part_d_by_drug")
            return

        ha_rows = conn.execute(text("SELECT COUNT(*) FROM hospital_affiliations")).scalar()
        has_affiliations = ha_rows > 0
        print(f"  hospital_affiliations has {ha_rows:,} rows")

        # Build the specialty class filter
        va_class_list = "', '".join(SPECIALTY_VA_CLASSES)

        # ── View 1: row-level specialty Rx with affiliation ───────────────────
        # Affiliation strategy:
        #   1. (Best) Join via hospital_affiliations if populated
        #   2. (Fallback) Org-name match: prscrbr_last_org_name → covered_entities_340b
        #      (works for org-type prescribers / hospitals that are direct 340B entities)
        if has_affiliations:
            # Both joins use DISTINCT ON to prevent fan-out:
            #   hospital_affiliations: one row per NPI (physician may have multiple locations)
            #   covered_entities_340b: one row per entity_name (hospital has many locations/programs)
            affiliation_join = f"""
            LEFT JOIN (
                SELECT DISTINCT ON (npi) npi, hospital_system_name, hospital_system_id
                FROM hospital_affiliations
                ORDER BY npi, hospital_system_name
            ) ha ON ha.npi = p.{npi_col}
            LEFT JOIN (
                SELECT DISTINCT ON (LOWER(TRIM(entity_name)))
                       entity_name, entity_type, state
                FROM covered_entities_340b
                WHERE termination_dt IS NULL OR termination_dt > CURRENT_DATE
                ORDER BY LOWER(TRIM(entity_name))
            ) ce ON LOWER(TRIM(ha.hospital_system_name)) = LOWER(TRIM(ce.entity_name))"""
            system_name_expr = "COALESCE(ha.hospital_system_name, ce.entity_name)"
            in_system_expr = "ce.entity_name IS NOT NULL"
        else:
            # Org-name fallback only — deduplicate 340B side to prevent fan-out
            affiliation_join = f"""
            LEFT JOIN (
                SELECT DISTINCT ON (LOWER(TRIM(entity_name)))
                       entity_name, entity_type, state
                FROM covered_entities_340b
                WHERE termination_dt IS NULL OR termination_dt > CURRENT_DATE
                ORDER BY LOWER(TRIM(entity_name))
            ) ce ON LOWER(TRIM(p.{org_col})) = LOWER(TRIM(ce.entity_name))"""
            system_name_expr = "ce.entity_name"
            in_system_expr = "ce.entity_name IS NOT NULL"

        specialty_filter = f"""
            (
                -- Cost-based: avg cost/claim above specialty threshold
                (p.{cost_col}::numeric / NULLIF(p.{clms_col}::numeric, 0)) > {SPECIALTY_COST_THRESHOLD}
                OR
                -- Class-based: matches known specialty VA therapeutic classes
                d.va_class_name IN ('{va_class_list}')
            )"""

        sql_v1 = f"""
        CREATE OR REPLACE VIEW v_specialty_rx_opportunity AS
        SELECT
            p.{npi_col}                                              AS prescriber_npi,
            p.{org_col}                                              AS prescriber_last_org,
            {f"p.{first_col}" if first_col else "NULL::text"}        AS prescriber_first,
            p.{state_col}                                            AS state,
            {f"p.{city_col}" if city_col else "NULL::text"}          AS city,
            {f"p.{type_col}" if type_col else "NULL::text"}          AS specialty,
            p.{gnrc_col}                                             AS generic_name,
            {f"p.{brnd_col}" if brnd_col else "NULL::text"}          AS brand_name,
            d.va_class_name                                          AS va_therapeutic_class,
            d.atc_name_2                                             AS atc_class,
            d.atc_name_1                                             AS atc_body_system,
            p.{clms_col}::numeric                                    AS total_claims,
            p.{cost_col}::numeric                                    AS total_drug_cost,
            ROUND(p.{cost_col}::numeric / NULLIF(p.{clms_col}::numeric, 0), 2)
                                                                     AS avg_cost_per_claim,
            {f"p.{bene_col}::numeric" if bene_col else "NULL::numeric"}
                                                                     AS total_beneficiaries,
            {system_name_expr}                                       AS affiliated_health_system,
            {in_system_expr}                                         AS in_340b_system,
            ce.entity_type                                           AS system_type,
            ce.state                                                 AS system_state
        FROM part_d_by_drug p
        LEFT JOIN drug_atc_class d ON p.{gnrc_col} = d.gnrc_name
        {affiliation_join}
        WHERE p.{clms_col} NOT IN ('*', '#', '')
          AND p.{cost_col} NOT IN ('*', '#', '')
          AND {specialty_filter}
        """

        # ── View 2: rollup by health system ────────────────────────────────────
        sql_v2 = """
        CREATE OR REPLACE VIEW v_specialty_rx_by_system AS
        SELECT
            affiliated_health_system,
            system_state,
            system_type,
            COUNT(DISTINCT prescriber_npi)          AS prescribers,
            COUNT(DISTINCT generic_name)            AS distinct_specialty_drugs,
            SUM(total_claims)                       AS total_specialty_claims,
            ROUND(SUM(total_drug_cost), 0)          AS total_specialty_spend,
            ROUND(AVG(avg_cost_per_claim), 2)       AS avg_cost_per_claim,
            ROUND(SUM(total_drug_cost)
                  / NULLIF(SUM(total_claims), 0), 2) AS blended_cost_per_claim
        FROM v_specialty_rx_opportunity
        WHERE in_340b_system = TRUE
        GROUP BY affiliated_health_system, system_state, system_type
        ORDER BY total_specialty_spend DESC
        """

        # ── View 3: top drugs by system ────────────────────────────────────────
        sql_v3 = """
        CREATE OR REPLACE VIEW v_specialty_rx_by_drug AS
        SELECT
            affiliated_health_system,
            generic_name,
            brand_name,
            va_therapeutic_class,
            COUNT(DISTINCT prescriber_npi)  AS prescribers,
            SUM(total_claims)               AS total_claims,
            ROUND(SUM(total_drug_cost), 0)  AS total_cost,
            ROUND(AVG(avg_cost_per_claim), 2) AS avg_cost_per_claim
        FROM v_specialty_rx_opportunity
        WHERE in_340b_system = TRUE
          AND affiliated_health_system IS NOT NULL
        GROUP BY affiliated_health_system, generic_name, brand_name, va_therapeutic_class
        ORDER BY total_cost DESC
        """

        print("Creating v_specialty_rx_opportunity...")
        with engine.begin() as w:
            # Drop dependents first — CREATE OR REPLACE can't change column types
            w.execute(text("DROP VIEW IF EXISTS v_specialty_rx_by_drug CASCADE"))
            w.execute(text("DROP VIEW IF EXISTS v_specialty_rx_by_system CASCADE"))
            w.execute(text("DROP VIEW IF EXISTS v_specialty_rx_opportunity CASCADE"))
            w.execute(text(sql_v1))
            print("  Created v_specialty_rx_opportunity")
            w.execute(text(sql_v2))
            print("  Created v_specialty_rx_by_system")
            w.execute(text(sql_v3))
            print("  Created v_specialty_rx_by_drug")

    # Quick sanity check
    with engine.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM v_specialty_rx_opportunity")).scalar()
        n_sys = conn.execute(text("SELECT COUNT(*) FROM v_specialty_rx_by_system")).scalar()
        print(f"\n  v_specialty_rx_opportunity: {n:,} rows")
        print(f"  v_specialty_rx_by_system:   {n_sys:,} systems matched")

        if n > 0:
            print("\n  Sample — top 5 health systems by specialty spend:")
            r = conn.execute(text("""
                SELECT affiliated_health_system, total_specialty_spend, prescribers
                FROM v_specialty_rx_by_system LIMIT 5
            """))
            for row in r:
                print(f"    {row[0]}: ${row[1]:,.0f} ({row[2]} prescribers)")

            print("\n  Sample — top 10 specialty drugs in-system:")
            r = conn.execute(text("""
                SELECT generic_name, brand_name, va_therapeutic_class,
                       total_claims, total_cost, avg_cost_per_claim
                FROM v_specialty_rx_by_drug
                LIMIT 10
            """))
            for row in r:
                print(f"    {row[0]} ({row[1]}): ${row[4]:,.0f} total | "
                      f"${row[5]:,.2f}/claim | class={row[2]}")


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--views-only", action="store_true",
                        help="Skip download/load; only recreate views")
    args = parser.parse_args()

    engine = get_engine()

    if not args.views_only:
        download_affiliations(engine)
    else:
        print("--views-only: skipping affiliation download/load")

    create_views(engine)

    print("\n" + "="*70)
    print("Views created:")
    print("  v_specialty_rx_opportunity   - one row per prescriber x specialty drug")
    print("  v_specialty_rx_by_system     - rollup per 340B-participating health system")
    print("  v_specialty_rx_by_drug       - top specialty drugs per health system")
    print()
    print("Example queries:")
    print()
    print("  -- What is each health system's total specialty drug exposure?")
    print("  SELECT * FROM v_specialty_rx_by_system ORDER BY total_specialty_spend DESC;")
    print()
    print("  -- Top specialty drugs for a specific system:")
    print("  SELECT * FROM v_specialty_rx_by_drug")
    print("  WHERE affiliated_health_system ILIKE '%memorial%'")
    print("  ORDER BY total_cost DESC;")
    print()
    print("  -- Prescribers writing the most specialty Rx in a state:")
    print("  SELECT prescriber_npi, prescriber_last_org, specialty,")
    print("         SUM(total_drug_cost) AS spend")
    print("  FROM v_specialty_rx_opportunity")
    print("  WHERE state = 'TX' AND in_340b_system = TRUE")
    print("  GROUP BY prescriber_npi, prescriber_last_org, specialty")
    print("  ORDER BY spend DESC LIMIT 20;")
    print()
    print("  -- Drugs with highest avg cost per claim:")
    print("  SELECT generic_name, brand_name, va_therapeutic_class,")
    print("         SUM(total_claims) AS claims, ROUND(SUM(total_drug_cost),0) AS spend,")
    print("         ROUND(AVG(avg_cost_per_claim),2) AS avg_per_claim")
    print("  FROM v_specialty_rx_opportunity")
    print("  GROUP BY generic_name, brand_name, va_therapeutic_class")
    print("  ORDER BY avg_per_claim DESC LIMIT 20;")
    print()
    print("NOTE: This shows the *opportunity pool* - specialty Rx written by")
    print("prescribers affiliated with 340B health systems. To see actual leakage")
    print("(filled outside the system), CMS Part D claim-level data (ResDAC/CCW)")
    print("is required.")
    print("="*70)

    engine.dispose()


if __name__ == "__main__":
    main()
