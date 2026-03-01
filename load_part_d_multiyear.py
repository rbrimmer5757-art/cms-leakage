"""
load_part_d_multiyear.py
Step 8: Extend the pipeline to include 2022 and 2023 CMS Medicare Part D data.

Steps:
  1. Add data_year column to part_d_by_drug (if missing); tag existing rows as 2023
     NOTE: The original part_d_by_drug rows come from load_rxnorm_classes.py which
     uses the 2023 NPIBN file (MUP_DPR_RY25_P04_V10_DY23_NPIBN.csv). Do NOT tag
     them as 2021.
  2. Download and append 2021, 2022, and 2023 NPIBN files (skips years already loaded)
  3. Create composite index on (data_year, prscrbr_npi) for fast year-filtered joins
  4. Recreate all views with data_year support:
       v_specialty_rx_opportunity  — adds data_year passthrough column
       v_specialty_rx_by_system    — WHERE data_year = 2023 (pipeline default)
       v_specialty_rx_by_drug      — WHERE data_year = 2023
       v_specialty_rx_flagged      — unchanged structure; inherits data_year via o.*
       v_ldd_opportunity           — WHERE data_year = 2023
       v_opportunity_by_system     — unchanged; chains from 2023 system view
       v_opportunity_pipeline      — unchanged
       v_opportunity_medicaid      — unchanged
       v_specialty_rx_trend_by_system — NEW: all years, grouped by year + system
       v_trend_summary                — NEW: national KPIs per year

Usage:
  python load_part_d_multiyear.py              # full run (download + views)
  python load_part_d_multiyear.py --views-only # skip download; only rebuild views

Prerequisites:
  All pipeline steps 1-6 must be complete (load_340b_data, load_rxnorm_classes,
  load_physician_affiliations, load_hcris, load_sdud, load_drug_flags).
  v_340b_hospital_profile must exist (created by load_hcris.py).
"""

import argparse
import os
import pandas as pd
import requests
from sqlalchemy import create_engine, text

# ── Config ───────────────────────────────────────────────────────────────────
DB_PASSWORD = "RWB57"
ENGINE_URL  = f"postgresql://postgres:{DB_PASSWORD}@localhost:5432/cms_leakage"

PART_D_URLS = {
    2021: "https://data.cms.gov/sites/default/files/2024-05/43359391-e7fa-40b9-9bd4-5dc295e18712/MUP_DPR_RY24_P04_V10_DY21_NPIBN.csv",
    2022: "https://data.cms.gov/sites/default/files/2024-05/18f82097-61a6-4889-9941-9a0b6ad7523c/MUP_DPR_RY24_P04_V10_DY22_NPIBN.csv",
    2023: "https://data.cms.gov/sites/default/files/2025-04/0d5915ce-002c-4d87-bde8-24ffb08bb6cc/MUP_DPR_RY25_P04_V10_DY23_NPIBN.csv",
}

LOCAL_FILES = {
    2021: "MUP_DPR_DY21_NPIBN.csv",
    2022: "MUP_DPR_DY22_NPIBN.csv",
    2023: "MUP_DPR_DY23_NPIBN.csv",
}

# Constants copied from load_physician_affiliations.py
SPECIALTY_COST_THRESHOLD = 500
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

# Constants copied from load_opportunity_model.py
CAPTURE_RATE    = 0.30
DISCOUNT_RATE   = 0.25
CONSULTING_FEE  = 0.15
WEIGHT_SPEND       = 0.50
WEIGHT_SIZE_TIER   = 0.20
WEIGHT_TEACHING    = 0.15
WEIGHT_PRESCRIBERS = 0.15

# Constant copied from load_sdud.py
NATIONAL_AVG_MULTIPLIER = 1.40


def get_engine():
    return create_engine(ENGINE_URL, future=True)


# ── Step 1: Schema migration ──────────────────────────────────────────────────

def step1_add_data_year(engine):
    """Add data_year column to part_d_by_drug and tag existing rows as 2023.
    The original rows come from load_rxnorm_classes.py which uses the DY23 NPIBN file."""
    print("Step 1: Adding data_year column to part_d_by_drug...")

    with engine.begin() as conn:
        exists = conn.execute(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'part_d_by_drug'
              AND column_name = 'data_year'
              AND table_schema = 'public'
        """)).fetchone()

        if not exists:
            print("  Adding data_year column...")
            conn.execute(text(
                "ALTER TABLE part_d_by_drug ADD COLUMN data_year INTEGER"
            ))
            print("  Column added.")
        else:
            print("  Column already exists.")

    with engine.begin() as conn:
        n_null = conn.execute(text(
            "SELECT COUNT(*) FROM part_d_by_drug WHERE data_year IS NULL"
        )).scalar()

        if n_null > 0:
            print(f"  Tagging {n_null:,} existing rows as data_year = 2023...")
            print("  (Original rows come from load_rxnorm_classes.py DY23 NPIBN file)")
            conn.execute(text(
                "UPDATE part_d_by_drug SET data_year = 2023 WHERE data_year IS NULL"
            ))
            print("  Done.")
        else:
            print("  All existing rows already tagged.")

    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT data_year, COUNT(*) FROM part_d_by_drug
            GROUP BY data_year ORDER BY data_year
        """))
        print("  Current row counts by year:")
        for row in r:
            print(f"    {row[0]}: {row[1]:,} rows")


# ── Step 2: Download and append data ─────────────────────────────────────────

def step2_load_year(engine, year):
    """Download and append one year of Part D NPIBN data (skips if already loaded)."""
    with engine.connect() as conn:
        count = conn.execute(text(
            "SELECT COUNT(*) FROM part_d_by_drug WHERE data_year = :year"
        ), {"year": year}).scalar()
        if count > 0:
            print(f"  {year}: {count:,} rows already loaded — skipping.")
            return

    # Retrieve target table columns for alignment
    with engine.connect() as conn:
        existing_cols = [row[0] for row in conn.execute(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'part_d_by_drug' AND table_schema = 'public'
            ORDER BY ordinal_position
        """))]

    url = PART_D_URLS[year]
    local_file = LOCAL_FILES[year]

    if not os.path.exists(local_file):
        print(f"  Downloading {year} Part D file (~500 MB)...")
        print(f"  URL: {url}")
        resp = requests.get(url, stream=True, timeout=600)
        resp.raise_for_status()
        downloaded = 0
        with open(local_file, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                f.write(chunk)
                downloaded += len(chunk)
                if downloaded % (50 << 20) == 0:
                    print(f"    {downloaded // (1 << 20)} MB downloaded...")
        print(f"  Saved {downloaded // (1 << 20)} MB to {local_file}")
    else:
        print(f"  Using cached file: {local_file}")

    print(f"  Loading {year} data into part_d_by_drug (appending)...")

    # Columns we want from the CSV (everything except data_year, which we add)
    target_cols = [c for c in existing_cols if c != "data_year"]

    chunk_num = 0
    total_rows = 0
    for chunk in pd.read_csv(local_file, dtype=str, chunksize=5000,
                              low_memory=False):
        chunk.columns = [c.lower().strip() for c in chunk.columns]
        # Align to existing table schema
        available = [c for c in target_cols if c in chunk.columns]
        chunk_aligned = chunk[available].copy()
        chunk_aligned["data_year"] = year

        chunk_aligned.to_sql(
            "part_d_by_drug", engine,
            if_exists="append", index=False,
            method="multi", chunksize=5000
        )
        chunk_num += 1
        total_rows += len(chunk_aligned)
        if chunk_num % 1000 == 0:
            print(f"    {total_rows:,} rows loaded...")

    print(f"  {year}: loaded {total_rows:,} rows.")


# ── Step 3: Index ──────────────────────────────────────────────────────────────

def step3_create_index(engine):
    print("Step 3: Creating composite index on (data_year, prscrbr_npi)...")
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_part_d_year_npi
            ON part_d_by_drug (data_year, prscrbr_npi)
        """))
    print("  Index created (or already existed).")


# ── Step 4: Recreate all views ────────────────────────────────────────────────

def step4_recreate_views(engine):
    """Drop and recreate all pipeline views with data_year support."""
    print("\nStep 4: Rebuilding all views...")

    # ── Detect column names in part_d_by_drug ─────────────────────────────────
    with engine.connect() as conn:
        def get_col(candidates):
            r = conn.execute(text("""
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'part_d_by_drug'
                  AND table_schema = 'public'
                  AND column_name = ANY(:cols)
                LIMIT 1
            """), {"cols": list(candidates)})
            row = r.fetchone()
            return row[0] if row else None

        npi_col   = get_col(["prscrbr_npi",            "npi"])
        org_col   = get_col(["prscrbr_last_org_name",  "last_org_name"])
        first_col = get_col(["prscrbr_first_name",     "first_name"])
        state_col = get_col(["prscrbr_state_abrvtn",   "state_abrvtn"])
        type_col  = get_col(["prscrbr_type",           "specialty"])
        city_col  = get_col(["prscrbr_city",           "city"])
        gnrc_col  = get_col(["gnrc_name",              "generic_name"])
        brnd_col  = get_col(["brnd_name",              "brand_name"])
        clms_col  = get_col(["tot_clms",               "total_claims"])
        cost_col  = get_col(["tot_drug_cst",           "total_drug_cost"])
        bene_col  = get_col(["tot_benes",              "total_beneficiaries"])

        if not all([npi_col, gnrc_col, clms_col, cost_col]):
            print("ERROR: Required columns missing from part_d_by_drug")
            return

        ha_rows = conn.execute(text(
            "SELECT COUNT(*) FROM hospital_affiliations"
        )).scalar()
        has_affiliations = ha_rows > 0
        print(f"  hospital_affiliations: {ha_rows:,} rows")

    # ── Build SQL components ───────────────────────────────────────────────────
    va_class_list = "', '".join(SPECIALTY_VA_CLASSES)

    if has_affiliations:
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
        in_system_expr   = "ce.entity_name IS NOT NULL"
    else:
        affiliation_join = f"""
            LEFT JOIN (
                SELECT DISTINCT ON (LOWER(TRIM(entity_name)))
                       entity_name, entity_type, state
                FROM covered_entities_340b
                WHERE termination_dt IS NULL OR termination_dt > CURRENT_DATE
                ORDER BY LOWER(TRIM(entity_name))
            ) ce ON LOWER(TRIM(p.{org_col})) = LOWER(TRIM(ce.entity_name))"""
        system_name_expr = "ce.entity_name"
        in_system_expr   = "ce.entity_name IS NOT NULL"

    specialty_filter = f"""(
                (p.{cost_col}::numeric / NULLIF(p.{clms_col}::numeric, 0)) > {SPECIALTY_COST_THRESHOLD}
                OR
                d.va_class_name IN ('{va_class_list}')
            )"""

    # ── Drop all dependent views (CASCADE handles the chain) ──────────────────
    with engine.begin() as conn:
        conn.execute(text(
            "DROP VIEW IF EXISTS v_specialty_rx_opportunity CASCADE"
        ))
        print("  Dropped all dependent views via CASCADE.")

    # ── v_specialty_rx_opportunity (all years; adds data_year) ────────────────
    sql_opp = f"""
    CREATE OR REPLACE VIEW v_specialty_rx_opportunity AS
    SELECT
        p.{npi_col}                                                  AS prescriber_npi,
        p.{org_col}                                                  AS prescriber_last_org,
        {f"p.{first_col}" if first_col else "NULL::text"}            AS prescriber_first,
        p.{state_col}                                                AS state,
        {f"p.{city_col}" if city_col else "NULL::text"}              AS city,
        {f"p.{type_col}" if type_col else "NULL::text"}              AS specialty,
        p.{gnrc_col}                                                 AS generic_name,
        {f"p.{brnd_col}" if brnd_col else "NULL::text"}              AS brand_name,
        d.va_class_name                                              AS va_therapeutic_class,
        d.atc_name_2                                                 AS atc_class,
        d.atc_name_1                                                 AS atc_body_system,
        p.{clms_col}::numeric                                        AS total_claims,
        p.{cost_col}::numeric                                        AS total_drug_cost,
        ROUND(p.{cost_col}::numeric / NULLIF(p.{clms_col}::numeric, 0), 2)
                                                                     AS avg_cost_per_claim,
        {f"p.{bene_col}::numeric" if bene_col else "NULL::numeric"}  AS total_beneficiaries,
        {system_name_expr}                                           AS affiliated_health_system,
        {in_system_expr}                                             AS in_340b_system,
        ce.entity_type                                               AS system_type,
        ce.state                                                     AS system_state,
        p.data_year                                                  AS data_year
    FROM part_d_by_drug p
    LEFT JOIN drug_atc_class d ON p.{gnrc_col} = d.gnrc_name
    {affiliation_join}
    WHERE p.{clms_col} NOT IN ('*', '#', '')
      AND p.{cost_col} NOT IN ('*', '#', '')
      AND {specialty_filter}
    """

    with engine.begin() as conn:
        conn.execute(text(sql_opp))
    print("  Created v_specialty_rx_opportunity (all years, with data_year)")

    # ── v_specialty_rx_by_system (2023 default — drives pipeline views) ────────
    sql_by_sys = """
    CREATE OR REPLACE VIEW v_specialty_rx_by_system AS
    SELECT
        affiliated_health_system,
        system_state,
        system_type,
        COUNT(DISTINCT prescriber_npi)            AS prescribers,
        COUNT(DISTINCT generic_name)              AS distinct_specialty_drugs,
        SUM(total_claims)                         AS total_specialty_claims,
        ROUND(SUM(total_drug_cost), 0)            AS total_specialty_spend,
        ROUND(AVG(avg_cost_per_claim), 2)         AS avg_cost_per_claim,
        ROUND(SUM(total_drug_cost)
              / NULLIF(SUM(total_claims), 0), 2)  AS blended_cost_per_claim
    FROM v_specialty_rx_opportunity
    WHERE in_340b_system = TRUE
      AND data_year = 2023
    GROUP BY affiliated_health_system, system_state, system_type
    ORDER BY total_specialty_spend DESC
    """

    with engine.begin() as conn:
        conn.execute(text(sql_by_sys))
    print("  Created v_specialty_rx_by_system (WHERE data_year = 2023)")

    # ── v_specialty_rx_by_drug (2023 default) ─────────────────────────────────
    sql_by_drug = """
    CREATE OR REPLACE VIEW v_specialty_rx_by_drug AS
    SELECT
        affiliated_health_system,
        generic_name,
        brand_name,
        va_therapeutic_class,
        COUNT(DISTINCT prescriber_npi)    AS prescribers,
        SUM(total_claims)                 AS total_claims,
        ROUND(SUM(total_drug_cost), 0)    AS total_cost,
        ROUND(AVG(avg_cost_per_claim), 2) AS avg_cost_per_claim
    FROM v_specialty_rx_opportunity
    WHERE in_340b_system = TRUE
      AND affiliated_health_system IS NOT NULL
      AND data_year = 2023
    GROUP BY affiliated_health_system, generic_name, brand_name, va_therapeutic_class
    ORDER BY total_cost DESC
    """

    with engine.begin() as conn:
        conn.execute(text(sql_by_drug))
    print("  Created v_specialty_rx_by_drug (WHERE data_year = 2023)")

    # ── v_specialty_rx_flagged (all years; inherits data_year via o.*) ─────────
    sql_flagged = """
    CREATE OR REPLACE VIEW v_specialty_rx_flagged AS
    SELECT
        o.*,
        d.specialty_tier,
        COALESCE(d.is_oral_onco,       FALSE) AS is_oral_onco,
        COALESCE(d.is_ldd_proxy,       FALSE) AS is_ldd_proxy,
        COALESCE(d.is_high_value_drug, FALSE) AS is_high_value_drug
    FROM v_specialty_rx_opportunity o
    LEFT JOIN drug_classifications d
           ON o.generic_name = d.generic_name
          AND o.brand_name   = d.brand_name
    """

    with engine.begin() as conn:
        conn.execute(text(sql_flagged))
    print("  Created v_specialty_rx_flagged (all years)")

    # ── v_ldd_opportunity (2023 default) ──────────────────────────────────────
    sql_ldd = """
    CREATE OR REPLACE VIEW v_ldd_opportunity AS
    SELECT
        affiliated_health_system,
        system_state,
        system_type,
        COUNT(DISTINCT prescriber_npi)                              AS prescribers,
        ROUND(SUM(CASE WHEN specialty_tier ILIKE 'Tier A%'
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS tier_a_spend_m,
        ROUND(SUM(CASE WHEN specialty_tier ILIKE 'Tier B%'
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS tier_b_spend_m,
        ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS total_ldd_spend_m,
        ROUND(SUM(CASE WHEN is_oral_onco
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS oral_onco_spend_m,
        ROUND(SUM(CASE WHEN is_high_value_drug
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS high_value_spend_m,
        ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                  THEN total_drug_cost::numeric ELSE 0 END) * 100.0
              / NULLIF(SUM(total_drug_cost::numeric), 0), 1)        AS ldd_pct_of_specialty,
        ROUND(SUM(total_drug_cost::numeric)/1e6, 2)                 AS total_specialty_spend_m
    FROM v_specialty_rx_flagged
    WHERE in_340b_system = TRUE
      AND data_year = 2023
    GROUP BY affiliated_health_system, system_state, system_type
    """

    with engine.begin() as conn:
        conn.execute(text(sql_ldd))
    print("  Created v_ldd_opportunity (WHERE data_year = 2023)")

    # ── v_opportunity_by_system (chains from v_specialty_rx_by_system = 2023) ──
    sql_opp_sys = f"""
    CREATE OR REPLACE VIEW v_opportunity_by_system AS
    WITH
    hospital_base AS (
        SELECT *,
               LOWER(TRIM(
                   CASE WHEN entity_name ~* '\\s+d/b/a\\s+'
                   THEN REGEXP_REPLACE(entity_name, '\\s+[dD]/[bB]/[aA]\\s+.*$', '')
                   ELSE entity_name
                   END
               )) AS match_key
        FROM v_340b_hospital_profile
        WHERE hospital_name IS NOT NULL
    ),
    hospital_best AS (
        SELECT DISTINCT ON (match_key)
            entity_name, match_key, entity_state, hospital_name, city,
            hospital_type, hospital_ownership, ownership_category,
            is_teaching, is_cah, is_rural, overall_rating,
            total_beds, net_patient_revenue_m, size_tier
        FROM hospital_base
        ORDER BY match_key, net_patient_revenue_m DESC NULLS LAST
    ),
    rx AS (
        SELECT affiliated_health_system, total_specialty_spend, prescribers,
               distinct_specialty_drugs, total_specialty_claims
        FROM v_specialty_rx_by_system
    )
    SELECT
        rx.affiliated_health_system                                 AS health_system,
        hb.entity_state                                             AS state,
        hb.city, hb.hospital_type, hb.hospital_ownership,
        hb.ownership_category, hb.is_teaching, hb.is_cah, hb.is_rural,
        hb.overall_rating, hb.total_beds, hb.net_patient_revenue_m, hb.size_tier,
        rx.prescribers, rx.distinct_specialty_drugs, rx.total_specialty_claims,
        ROUND(rx.total_specialty_spend::numeric / 1e6, 2)           AS specialty_spend_m,
        ROUND(rx.total_specialty_spend::numeric / 1e6
              * {CAPTURE_RATE} * {DISCOUNT_RATE}, 2)                AS est_340b_savings_m,
        ROUND(rx.total_specialty_spend::numeric / 1e6
              * {CAPTURE_RATE} * {DISCOUNT_RATE} * {CONSULTING_FEE}, 3)
                                                                     AS est_contract_value_m,
        ROUND(rx.total_specialty_spend::numeric / 1e6
              * 0.20 * 0.20 * {CONSULTING_FEE}, 3)                  AS contract_value_conservative_m,
        ROUND(rx.total_specialty_spend::numeric / 1e6
              * 0.50 * 0.35 * {CONSULTING_FEE}, 3)                  AS contract_value_aggressive_m,
        ROUND(LEAST(100,
            ({WEIGHT_SPEND} * 100 *
             LEAST(1.0, LN(rx.total_specialty_spend::numeric / 1e6 + 1) / LN(500)))
            + ({WEIGHT_SIZE_TIER} * 100 *
               CASE hb.size_tier
                   WHEN 'Large (>$2B)'            THEN 1.0
                   WHEN 'Mid ($500M-$2B)'         THEN 0.75
                   WHEN 'Community ($100M-$500M)' THEN 0.5
                   WHEN 'Small (<$100M)'          THEN 0.25
                   ELSE 0.1
               END)
            + ({WEIGHT_TEACHING} * 100 *
               CASE WHEN hb.is_teaching THEN 1.0 ELSE 0.4 END)
            + ({WEIGHT_PRESCRIBERS} * 100 *
               LEAST(1.0, LN(rx.prescribers + 1) / LN(1000)))
        )::numeric, 1)                                              AS priority_score,
        {CAPTURE_RATE}                                              AS assumed_capture_rate,
        {DISCOUNT_RATE}                                             AS assumed_discount_rate,
        {CONSULTING_FEE}                                            AS assumed_fee_pct
    FROM rx
    LEFT JOIN hospital_best hb
           ON LOWER(TRIM(rx.affiliated_health_system)) = hb.match_key
    """

    with engine.begin() as conn:
        conn.execute(text(sql_opp_sys))
    print("  Created v_opportunity_by_system")

    # ── v_opportunity_pipeline ─────────────────────────────────────────────────
    sql_pipeline = """
    CREATE OR REPLACE VIEW v_opportunity_pipeline AS
    SELECT
        RANK() OVER (ORDER BY priority_score DESC, specialty_spend_m DESC) AS rank,
        health_system, state, size_tier, is_teaching, is_cah, ownership_category,
        specialty_spend_m, prescribers, est_340b_savings_m, est_contract_value_m,
        contract_value_conservative_m, contract_value_aggressive_m, priority_score,
        CASE
            WHEN priority_score >= 75 THEN 'Tier 1 - High Priority'
            WHEN priority_score >= 50 THEN 'Tier 2 - Mid Priority'
            WHEN priority_score >= 25 THEN 'Tier 3 - Monitor'
            ELSE                           'Tier 4 - Low Priority'
        END AS pipeline_tier
    FROM v_opportunity_by_system
    ORDER BY priority_score DESC, specialty_spend_m DESC
    """

    with engine.begin() as conn:
        conn.execute(text(sql_pipeline))
    print("  Created v_opportunity_pipeline")

    # ── v_opportunity_medicaid ────────────────────────────────────────────────
    sql_medicaid = f"""
    CREATE OR REPLACE VIEW v_opportunity_medicaid AS
    SELECT
        o.*,
        COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER}) AS medicaid_multiplier,
        ROUND(o.specialty_spend_m::numeric
              * COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER}), 2)
                                                           AS medicaid_specialty_spend_m,
        ROUND(o.specialty_spend_m::numeric
              * (1 + COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER})), 2)
                                                           AS total_expanded_spend_m,
        ROUND(o.specialty_spend_m::numeric
              * (1 + COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER}))
              * o.assumed_capture_rate * o.assumed_discount_rate, 2)
                                                           AS expanded_340b_savings_m,
        ROUND(o.specialty_spend_m::numeric
              * (1 + COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER}))
              * o.assumed_capture_rate * o.assumed_discount_rate * o.assumed_fee_pct, 3)
                                                           AS expanded_contract_value_m
    FROM v_opportunity_by_system o
    LEFT JOIN medicaid_state_rates m ON o.state = m.state
    """

    with engine.begin() as conn:
        conn.execute(text(sql_medicaid))
    print("  Created v_opportunity_medicaid")

    # ── NEW: v_specialty_rx_trend_by_system (all years) ───────────────────────
    sql_trend_sys = """
    CREATE OR REPLACE VIEW v_specialty_rx_trend_by_system AS
    SELECT
        data_year,
        affiliated_health_system,
        system_state,
        system_type,
        COUNT(DISTINCT prescriber_npi)      AS prescribers,
        COUNT(DISTINCT generic_name)        AS distinct_specialty_drugs,
        ROUND(SUM(total_drug_cost), 0)      AS total_specialty_spend,
        ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                  THEN total_drug_cost ELSE 0 END), 0) AS ldd_spend
    FROM v_specialty_rx_flagged
    WHERE in_340b_system = TRUE
    GROUP BY data_year, affiliated_health_system, system_state, system_type
    ORDER BY data_year, total_specialty_spend DESC
    """

    with engine.begin() as conn:
        conn.execute(text(sql_trend_sys))
    print("  Created v_specialty_rx_trend_by_system (all years)")

    # ── NEW: v_trend_summary (national KPIs per year) ─────────────────────────
    sql_trend_sum = """
    CREATE OR REPLACE VIEW v_trend_summary AS
    SELECT
        data_year,
        COUNT(DISTINCT affiliated_health_system)                     AS systems,
        COUNT(DISTINCT prescriber_npi)                               AS prescribers,
        ROUND(SUM(total_drug_cost::numeric)/1e6, 1)                  AS specialty_spend_m,
        ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 1)  AS ldd_spend_m,
        ROUND(SUM(CASE WHEN is_oral_onco
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 1)  AS oral_onco_spend_m,
        ROUND(SUM(total_drug_cost::numeric)/1e6
              * 0.30 * 0.25 * 0.15, 1)                              AS est_contract_value_m
    FROM v_specialty_rx_flagged
    WHERE in_340b_system = TRUE
    GROUP BY data_year
    ORDER BY data_year
    """

    with engine.begin() as conn:
        conn.execute(text(sql_trend_sum))
    print("  Created v_trend_summary (all years)")

    # ── Sanity check ──────────────────────────────────────────────────────────
    print("\n  Sanity check:")
    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT data_year, COUNT(*) FROM part_d_by_drug
            GROUP BY data_year ORDER BY data_year
        """))
        print("  part_d_by_drug rows per year:")
        for row in r:
            print(f"    {row[0]}: {row[1]:,}")

        try:
            r = conn.execute(text("""
                SELECT data_year, COUNT(*) FROM v_specialty_rx_opportunity
                GROUP BY data_year ORDER BY data_year
            """))
            print("  v_specialty_rx_opportunity specialty rows per year:")
            for row in r:
                print(f"    {row[0]}: {row[1]:,}")
        except Exception as e:
            print(f"  Warning (v_specialty_rx_opportunity): {e}")

        try:
            r = conn.execute(text(
                "SELECT * FROM v_trend_summary ORDER BY data_year"
            ))
            print("  v_trend_summary national KPIs:")
            for row in r:
                print(f"    {row[0]}: {row[1]:,} systems  "
                      f"${row[3]}M specialty  ${row[7]}M est contract")
        except Exception as e:
            print(f"  Warning (v_trend_summary): {e}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--views-only", action="store_true",
        help="Skip download/load; only rebuild views (use after data is already loaded)"
    )
    args = parser.parse_args()

    engine = get_engine()

    if not args.views_only:
        step1_add_data_year(engine)
        print()
        print("Loading 2021 Part D data...")
        step2_load_year(engine, 2021)
        print()
        print("Loading 2022 Part D data...")
        step2_load_year(engine, 2022)
        print()
        print("Loading 2023 Part D data...")
        step2_load_year(engine, 2023)
        print()
        step3_create_index(engine)

    step4_recreate_views(engine)

    print()
    print("=" * 70)
    print("Multi-year Part D pipeline ready.")
    print()
    print("Verification queries:")
    print("  -- Row counts per year:")
    print("  SELECT data_year, COUNT(*) FROM part_d_by_drug")
    print("  GROUP BY data_year ORDER BY data_year;")
    print()
    print("  -- National KPI trend:")
    print("  SELECT * FROM v_trend_summary ORDER BY data_year;")
    print()
    print("  -- Top 5 systems per year:")
    print("  SELECT data_year, affiliated_health_system,")
    print("         total_specialty_spend / 1e6 AS spend_m")
    print("  FROM v_specialty_rx_trend_by_system")
    print("  WHERE data_year IN (2021, 2022, 2023)")
    print("  ORDER BY data_year, total_specialty_spend DESC")
    print("  LIMIT 15;")
    print()
    print("Next step:")
    print("  python build_report.py --all-years")
    print("=" * 70)

    engine.dispose()


if __name__ == "__main__":
    main()
