"""
load_drug_flags.py
Step 6: Add LDD (Limited Distribution Drug) and oral oncology flags.

Creates:
  drug_classifications  - table of per-drug flags
  v_specialty_rx_flagged - extends v_specialty_rx_opportunity with flags
  v_ldd_opportunity     - top LDD/oral-onco opportunity by health system

Flag definitions
────────────────
is_oral_onco
  Part D covers ORAL drugs only (IV = Part B).  Any antineoplastic agent
  appearing in Part D prescribing is therefore an oral onco agent.
  Many states have oral oncology parity laws requiring commercial plans to
  cover oral chemo at the same cost-sharing as IV.  340B captures oral
  onco via specialty pharmacy, but only if the patient fills in-system.
  VA class: ANTINEOPLASTIC,OTHER

is_ldd_proxy
  "Limited Distribution Drug" — manufacturer restricts distribution to
  approved specialty pharmacies.  No public LDD list exists, so we proxy:
    • avg_cost_per_claim > $5,000  (most ultra-high-cost drugs are LDDs)
    • OR VA class = ANTINEOPLASTIC, IMMUNOLOGICAL AGENTS, ANTIVIRALS (high-
      cost HIV), IMMUNE SUPPRESSANTS for transplant/autoimmune

is_high_value_drug
  avg_cost_per_claim > $10,000 — orphan / rare disease agents where a
  single filled prescription represents maximum 340B savings opportunity.

specialty_tier
  For prioritizing outreach:
    Tier A: is_oral_onco OR (is_ldd_proxy AND is_high_value_drug)
    Tier B: is_ldd_proxy (but not Tier A)
    Tier C: avg_cost > $1,000 but not LDD proxy
    Tier D: everything else

Usage:
  python load_drug_flags.py
"""

import argparse
from sqlalchemy import create_engine, text

DB_PASSWORD = "RWB57"
ENGINE_URL  = f"postgresql://postgres:{DB_PASSWORD}@localhost:5432/cms_leakage"

# VA therapeutic class patterns that indicate LDD-eligible categories
LDD_VA_CLASSES = [
    "ANTINEOPLASTIC",    # oral oncology (also LDD)
    "IMMUNOLOGICAL",     # biologic immunologics
    "IMMUNE SUPPRESS",   # transplant/autoimmune
    "ANTIVIRALS",        # HIV antiretrovirals (Biktarvy etc.)
    "CARDIOVASCULAR AGENTS,OTHER",  # some ATTR amyloidosis drugs
]

ORAL_ONCO_VA_CLASSES = [
    "ANTINEOPLASTIC",
]

# Cost thresholds
LDD_COST_THRESHOLD        = 5_000   # $/claim to qualify as LDD proxy
HIGH_VALUE_COST_THRESHOLD = 10_000  # $/claim for "high value" category
SPECIALTY_COST_THRESHOLD  = 1_000   # $/claim for basic specialty flag


def get_engine():
    return create_engine(ENGINE_URL, future=True)


def create_tables(engine):
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS drug_classifications (
                id                     SERIAL PRIMARY KEY,
                generic_name           TEXT,
                brand_name             TEXT,
                va_therapeutic_class   TEXT,
                atc_class              TEXT,
                typical_cost_per_claim NUMERIC,
                total_spend            NUMERIC,
                total_claims           BIGINT,
                is_oral_onco           BOOLEAN,
                is_ldd_proxy           BOOLEAN,
                is_high_value_drug     BOOLEAN,
                specialty_tier         TEXT,
                UNIQUE (generic_name, brand_name)
            )
        """))


def load_drug_classifications(engine):
    """Aggregate drug stats and flags from v_specialty_rx_opportunity."""
    print("Computing drug classifications from specialty Rx data...")

    ldd_class_conditions = " OR ".join(
        f"va_therapeutic_class ILIKE '%{c}%'" for c in LDD_VA_CLASSES
    )
    oral_onco_conditions = " OR ".join(
        f"va_therapeutic_class ILIKE '%{c}%'" for c in ORAL_ONCO_VA_CLASSES
    )

    sql = f"""
    WITH drug_stats AS (
        SELECT
            generic_name,
            brand_name,
            MAX(va_therapeutic_class)          AS va_therapeutic_class,
            MAX(atc_class)                     AS atc_class,
            ROUND(AVG(avg_cost_per_claim)::numeric, 2)  AS typical_cost_per_claim,
            SUM(total_drug_cost::numeric)      AS total_spend,
            SUM(total_claims::bigint)          AS total_claims
        FROM v_specialty_rx_opportunity
        WHERE generic_name IS NOT NULL
        GROUP BY generic_name, brand_name
    )
    INSERT INTO drug_classifications
        (generic_name, brand_name, va_therapeutic_class, atc_class,
         typical_cost_per_claim, total_spend, total_claims,
         is_oral_onco, is_ldd_proxy, is_high_value_drug, specialty_tier)
    SELECT
        generic_name, brand_name, va_therapeutic_class, atc_class,
        typical_cost_per_claim, total_spend, total_claims,
        -- Oral oncology: antineoplastic in Part D = oral route
        ({oral_onco_conditions}) AS is_oral_onco,
        -- LDD proxy: class-based OR high cost
        (({ldd_class_conditions})
         OR typical_cost_per_claim > {LDD_COST_THRESHOLD})  AS is_ldd_proxy,
        -- High value (orphan/rare disease)
        typical_cost_per_claim > {HIGH_VALUE_COST_THRESHOLD} AS is_high_value_drug,
        -- Specialty tier
        CASE
            WHEN ({oral_onco_conditions})
              OR (({ldd_class_conditions})
                  AND typical_cost_per_claim > {HIGH_VALUE_COST_THRESHOLD}) THEN 'Tier A - Oral Onco / Ultra-High LDD'
            WHEN ({ldd_class_conditions})
              OR typical_cost_per_claim > {LDD_COST_THRESHOLD}             THEN 'Tier B - LDD/Specialty'
            WHEN typical_cost_per_claim > {SPECIALTY_COST_THRESHOLD}       THEN 'Tier C - High-Cost Specialty'
            ELSE                                                                 'Tier D - Standard Specialty'
        END AS specialty_tier
    FROM drug_stats
    ON CONFLICT (generic_name, brand_name) DO UPDATE SET
        va_therapeutic_class   = EXCLUDED.va_therapeutic_class,
        atc_class              = EXCLUDED.atc_class,
        typical_cost_per_claim = EXCLUDED.typical_cost_per_claim,
        total_spend            = EXCLUDED.total_spend,
        total_claims           = EXCLUDED.total_claims,
        is_oral_onco           = EXCLUDED.is_oral_onco,
        is_ldd_proxy           = EXCLUDED.is_ldd_proxy,
        is_high_value_drug     = EXCLUDED.is_high_value_drug,
        specialty_tier         = EXCLUDED.specialty_tier
    """

    with engine.begin() as conn:
        conn.execute(text(sql))

    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT specialty_tier,
                   COUNT(*) drugs,
                   ROUND(SUM(total_spend::numeric)/1e9, 2) spend_b
            FROM drug_classifications
            GROUP BY specialty_tier ORDER BY spend_b DESC
        """))
        print("  Drug tier breakdown:")
        for row in r:
            print(f"    {str(row[0]):<40}  {row[1]:>5} drugs  ${row[2]}B spend")

        r = conn.execute(text("""
            SELECT COUNT(*) FROM drug_classifications
            WHERE is_oral_onco
        """))
        print(f"  Oral oncology drugs: {r.fetchone()[0]}")

        r = conn.execute(text("""
            SELECT COUNT(*) FROM drug_classifications WHERE is_ldd_proxy
        """))
        print(f"  LDD proxy drugs: {r.fetchone()[0]}")

        r = conn.execute(text("""
            SELECT COUNT(*) FROM drug_classifications WHERE is_high_value_drug
        """))
        print(f"  High-value drugs (>$10K/claim): {r.fetchone()[0]}")


def create_views(engine):
    print("Creating drug-flagged specialty Rx views...")

    # ── v_specialty_rx_flagged ─────────────────────────────────────────────────
    flagged_sql = """
    CREATE OR REPLACE VIEW v_specialty_rx_flagged AS
    SELECT
        o.*,
        d.specialty_tier,
        COALESCE(d.is_oral_onco,     FALSE) AS is_oral_onco,
        COALESCE(d.is_ldd_proxy,     FALSE) AS is_ldd_proxy,
        COALESCE(d.is_high_value_drug, FALSE) AS is_high_value_drug
    FROM v_specialty_rx_opportunity o
    LEFT JOIN drug_classifications d
           ON o.generic_name = d.generic_name
          AND o.brand_name = d.brand_name
    """

    # ── v_ldd_opportunity ──────────────────────────────────────────────────────
    # Rollup: per health system, what is the LDD/oral-onco opportunity?
    ldd_opp_sql = """
    CREATE OR REPLACE VIEW v_ldd_opportunity AS
    SELECT
        affiliated_health_system,
        system_state,
        system_type,
        COUNT(DISTINCT prescriber_npi)                             AS prescribers,
        -- Tier A: oral onco + ultra-high LDD
        ROUND(SUM(CASE WHEN specialty_tier ILIKE 'Tier A%'
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS tier_a_spend_m,
        -- Tier B: LDD/specialty
        ROUND(SUM(CASE WHEN specialty_tier ILIKE 'Tier B%'
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS tier_b_spend_m,
        -- All LDD (A + B)
        ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS total_ldd_spend_m,
        -- Oral onco specifically
        ROUND(SUM(CASE WHEN is_oral_onco
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS oral_onco_spend_m,
        -- High value (>$10K/claim) orphan drugs
        ROUND(SUM(CASE WHEN is_high_value_drug
                  THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2) AS high_value_spend_m,
        -- LDD as share of total specialty
        ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                  THEN total_drug_cost::numeric ELSE 0 END) * 100.0
              / NULLIF(SUM(total_drug_cost::numeric), 0), 1)        AS ldd_pct_of_specialty,
        ROUND(SUM(total_drug_cost::numeric)/1e6, 2)                 AS total_specialty_spend_m
    FROM v_specialty_rx_flagged
    WHERE in_340b_system = TRUE
    GROUP BY affiliated_health_system, system_state, system_type
    """

    with engine.begin() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_ldd_opportunity CASCADE"))
        conn.execute(text("DROP VIEW IF EXISTS v_specialty_rx_flagged CASCADE"))
        conn.execute(text(flagged_sql))
        conn.execute(text(ldd_opp_sql))
        print("  Created v_specialty_rx_flagged")
        print("  Created v_ldd_opportunity")

    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT COUNT(DISTINCT affiliated_health_system) systems,
                   ROUND(SUM(total_ldd_spend_m)::numeric, 0) ldd_spend_m,
                   ROUND(SUM(oral_onco_spend_m)::numeric, 0) oral_onco_m,
                   ROUND(SUM(high_value_spend_m)::numeric, 0) hv_m,
                   ROUND(SUM(total_specialty_spend_m)::numeric, 0) total_m
            FROM v_ldd_opportunity
        """))
        row = r.fetchone()
        ldd_pct = float(row[1]) / float(row[4]) * 100 if row[4] else 0
        print(f"\n  340B systems in view:   {row[0]:,}")
        print(f"  Total specialty spend:  ${row[4]:,.0f}M")
        print(f"  LDD proxy spend:        ${row[1]:,.0f}M  ({ldd_pct:.0f}% of specialty)")
        print(f"  Oral oncology spend:    ${row[2]:,.0f}M")
        print(f"  High-value (>$10K):     ${row[3]:,.0f}M")

        print("\n  Top 10 systems by LDD opportunity:")
        r = conn.execute(text("""
            SELECT affiliated_health_system, system_state,
                   total_ldd_spend_m, oral_onco_spend_m,
                   ldd_pct_of_specialty, total_specialty_spend_m
            FROM v_ldd_opportunity
            ORDER BY total_ldd_spend_m DESC NULLS LAST LIMIT 10
        """))
        for row in r:
            print(f"    {str(row[0])[:40]:<40} {str(row[1]):<3}  "
                  f"LDD=${float(row[2]):7.1f}M  OralOnco=${float(row[3]):6.1f}M  "
                  f"({float(row[4]):.0f}% of ${float(row[5]):.0f}M total)")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    args = parser.parse_args()

    engine = get_engine()
    create_tables(engine)
    load_drug_classifications(engine)
    create_views(engine)

    print("\n" + "="*70)
    print("Tables loaded:")
    print("  drug_classifications    - per-drug flags: oral_onco, ldd_proxy,")
    print("                           high_value, specialty_tier")
    print()
    print("Views created:")
    print("  v_specialty_rx_flagged - extends v_specialty_rx_opportunity")
    print("                           with per-row drug flags")
    print("  v_ldd_opportunity      - per-system LDD/oral-onco rollup")
    print()
    print("Example queries:")
    print()
    print("  -- Systems with highest oral oncology opportunity:")
    print("  SELECT affiliated_health_system, system_state,")
    print("         oral_onco_spend_m, total_ldd_spend_m, ldd_pct_of_specialty")
    print("  FROM v_ldd_opportunity")
    print("  ORDER BY oral_onco_spend_m DESC LIMIT 20;")
    print()
    print("  -- Top LDD drugs by system:")
    print("  SELECT affiliated_health_system, generic_name, brand_name,")
    print("         specialty_tier, SUM(total_drug_cost)/1e6 AS spend_m")
    print("  FROM v_specialty_rx_flagged")
    print("  WHERE is_ldd_proxy = TRUE AND in_340b_system = TRUE")
    print("  GROUP BY affiliated_health_system, generic_name, brand_name, specialty_tier")
    print("  ORDER BY spend_m DESC LIMIT 20;")
    print()
    print("  -- Tier A drugs (oral onco + ultra-LDD) by class:")
    print("  SELECT va_therapeutic_class, generic_name, brand_name,")
    print("         ROUND(typical_cost_per_claim,0) AS cost_per_claim,")
    print("         ROUND(total_spend/1e6,1) AS total_spend_m, is_oral_onco")
    print("  FROM drug_classifications")
    print("  WHERE specialty_tier ILIKE 'Tier A%'")
    print("  ORDER BY typical_cost_per_claim DESC LIMIT 30;")
    print("="*70)

    engine.dispose()


if __name__ == "__main__":
    main()
