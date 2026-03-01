"""
load_opportunity_model.py
Creates v_opportunity_by_system — the core consulting opportunity sizing view.

Model logic:
  Specialty Rx Pool         = total specialty drug spend by system-affiliated prescribers
  Capturable Pool           = Pool × capture_rate  (share that can move to system specialty Rx)
  340B Savings              = Capturable Pool × discount_rate  (drug cost savings via 340B)
  Estimated Contract Value  = 340B Savings × consulting_fee_pct

Conservative defaults (tunable):
  capture_rate      = 30%  (share of leakage that can realistically be internalized)
  discount_rate     = 25%  (blended 340B discount across specialty drug classes)
  consulting_fee    = 15%  (typical managed-services fee on incremental benefit)

Note: These are opportunity ESTIMATES based on public prescribing + affiliation data.
Actual fill-location data (ResDAC/CCW claims) would give exact leakage; this gives
the addressable pool (prescriptions written by system-affiliated physicians).

Usage:
  python load_opportunity_model.py              # create/refresh all views
  python load_opportunity_model.py --views-only # same (no data to download)
"""

import argparse
from sqlalchemy import create_engine, text

DB_PASSWORD = "RWB57"
ENGINE_URL  = f"postgresql://postgres:{DB_PASSWORD}@localhost:5432/cms_leakage"

# ── Model assumptions (adjustable) ────────────────────────────────────────────
CAPTURE_RATE    = 0.30   # 30% of specialty Rx spend can be captured in-system
DISCOUNT_RATE   = 0.25   # 25% average 340B discount on specialty drugs
CONSULTING_FEE  = 0.15   # 15% of annual 340B savings as consulting fee

# ── Priority scoring weights ───────────────────────────────────────────────────
# Used to rank systems by consulting opportunity attractiveness
WEIGHT_SPEND       = 0.50   # raw specialty Rx volume
WEIGHT_SIZE_TIER   = 0.20   # hospital financial scale
WEIGHT_TEACHING    = 0.15   # teaching = more complex specialty programs
WEIGHT_PRESCRIBERS = 0.15   # breadth of affiliated prescribers


def get_engine():
    return create_engine(ENGINE_URL, future=True)


def create_views(engine):
    print("Creating 340B opportunity model views...")

    # ── v_opportunity_by_system ────────────────────────────────────────────────
    # One row per confirmed 340B-participating health system with:
    #   - specialty Rx spend (the addressable pool)
    #   - hospital financials (from HCRIS / Hospital General Info)
    #   - estimated contract value range
    #   - priority score for sales targeting
    opp_sql = f"""
    CREATE OR REPLACE VIEW v_opportunity_by_system AS
    WITH
    -- Deduplicated hospital profile: one row per normalized entity name.
    -- Strips " d/b/a ..." suffix so "Vanderbilt University Medical Center d/b/a
    -- Vanderbilt University Hospital and Clinic" matches DAC's
    -- "VANDERBILT UNIVERSITY MEDICAL CENTER".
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
            entity_name,
            match_key,
            entity_state,
            hospital_name,
            city,
            hospital_type,
            hospital_ownership,
            ownership_category,
            is_teaching,
            is_cah,
            is_rural,
            overall_rating,
            total_beds,
            net_patient_revenue_m,
            size_tier
        FROM hospital_base
        ORDER BY match_key, net_patient_revenue_m DESC NULLS LAST
    ),
    -- Specialty Rx summary per system
    rx AS (
        SELECT
            affiliated_health_system,
            total_specialty_spend,
            prescribers,
            distinct_specialty_drugs,
            total_specialty_claims
        FROM v_specialty_rx_by_system
    )
    SELECT
        rx.affiliated_health_system                                 AS health_system,
        hb.entity_state                                             AS state,
        hb.city,
        hb.hospital_type,
        hb.hospital_ownership,
        hb.ownership_category,
        hb.is_teaching,
        hb.is_cah,
        hb.is_rural,
        hb.overall_rating,
        hb.total_beds,
        hb.net_patient_revenue_m,
        hb.size_tier,
        rx.prescribers,
        rx.distinct_specialty_drugs,
        rx.total_specialty_claims,
        ROUND(rx.total_specialty_spend::numeric / 1e6, 2)          AS specialty_spend_m,

        -- ── 340B Opportunity Estimates ─────────────────────────────────────
        ROUND(
            rx.total_specialty_spend::numeric / 1e6
            * {CAPTURE_RATE} * {DISCOUNT_RATE},
            2)                                                      AS est_340b_savings_m,
        ROUND(
            rx.total_specialty_spend::numeric / 1e6
            * {CAPTURE_RATE} * {DISCOUNT_RATE} * {CONSULTING_FEE},
            3)                                                      AS est_contract_value_m,

        -- Conservative scenario (20% capture, 20% discount, 15% fee)
        ROUND(
            rx.total_specialty_spend::numeric / 1e6
            * 0.20 * 0.20 * {CONSULTING_FEE},
            3)                                                      AS contract_value_conservative_m,

        -- Aggressive scenario (50% capture, 35% discount, 15% fee)
        ROUND(
            rx.total_specialty_spend::numeric / 1e6
            * 0.50 * 0.35 * {CONSULTING_FEE},
            3)                                                      AS contract_value_aggressive_m,

        -- ── Priority Score (0-100) ─────────────────────────────────────────
        -- Higher = more attractive consulting target
        ROUND(
            LEAST(100,
                -- Spend component: log-scaled, ~50% weight
                ({WEIGHT_SPEND} * 100 *
                 LEAST(1.0, LN(rx.total_specialty_spend::numeric / 1e6 + 1) / LN(500)))
                -- Size tier: Large=4, Mid=3, Community=2, Small=1
                + ({WEIGHT_SIZE_TIER} * 100 *
                   CASE hb.size_tier
                       WHEN 'Large (>$2B)'          THEN 1.0
                       WHEN 'Mid ($500M-$2B)'       THEN 0.75
                       WHEN 'Community ($100M-$500M)' THEN 0.5
                       WHEN 'Small (<$100M)'        THEN 0.25
                       ELSE 0.1
                   END)
                -- Teaching: bonus for complex specialty programs
                + ({WEIGHT_TEACHING} * 100 * CASE WHEN hb.is_teaching THEN 1.0 ELSE 0.4 END)
                -- Prescriber breadth: log-scaled
                + ({WEIGHT_PRESCRIBERS} * 100 *
                   LEAST(1.0, LN(rx.prescribers + 1) / LN(1000)))
            )::numeric, 1)                                          AS priority_score,

        -- ── Model Assumptions (for transparency) ──────────────────────────
        {CAPTURE_RATE}                                              AS assumed_capture_rate,
        {DISCOUNT_RATE}                                             AS assumed_discount_rate,
        {CONSULTING_FEE}                                            AS assumed_fee_pct

    FROM rx
    LEFT JOIN hospital_best hb
           ON LOWER(TRIM(rx.affiliated_health_system)) = hb.match_key
    """

    # ── v_opportunity_pipeline ─────────────────────────────────────────────────
    # Ranked pipeline view with tier labels for sales targeting
    pipeline_sql = """
    CREATE OR REPLACE VIEW v_opportunity_pipeline AS
    SELECT
        RANK() OVER (ORDER BY priority_score DESC, specialty_spend_m DESC) AS rank,
        health_system,
        state,
        size_tier,
        is_teaching,
        is_cah,
        ownership_category,
        specialty_spend_m,
        prescribers,
        est_340b_savings_m,
        est_contract_value_m,
        contract_value_conservative_m,
        contract_value_aggressive_m,
        priority_score,
        CASE
            WHEN priority_score >= 75 THEN 'Tier 1 - High Priority'
            WHEN priority_score >= 50 THEN 'Tier 2 - Mid Priority'
            WHEN priority_score >= 25 THEN 'Tier 3 - Monitor'
            ELSE                           'Tier 4 - Low Priority'
        END                                                         AS pipeline_tier
    FROM v_opportunity_by_system
    ORDER BY priority_score DESC, specialty_spend_m DESC
    """

    # ── v_opportunity_pipeline_maturity ───────────────────────────────────────
    maturity_sql = """
    CREATE OR REPLACE VIEW v_opportunity_pipeline_maturity AS
    WITH pharmacy_counts AS (
        SELECT
            LOWER(TRIM(
                CASE WHEN ce.entity_name ~* '\\s+d/b/a\\s+'
                THEN REGEXP_REPLACE(ce.entity_name, '\\s+[dD]/[bB]/[aA]\\s+.*$', '')
                ELSE ce.entity_name END
            ))                                     AS entity_key,
            COUNT(DISTINCT cp.pharmacy_id)         AS active_pharmacy_count
        FROM covered_entities_340b ce
        LEFT JOIN contract_pharmacies_340b cp ON ce.id_340b = cp.id_340b
        WHERE (ce.termination_dt IS NULL OR ce.termination_dt > CURRENT_DATE)
        GROUP BY LOWER(TRIM(
            CASE WHEN ce.entity_name ~* '\\s+d/b/a\\s+'
            THEN REGEXP_REPLACE(ce.entity_name, '\\s+[dD]/[bB]/[aA]\\s+.*$', '')
            ELSE ce.entity_name END
        ))
    ),
    maturity AS (
        SELECT
            entity_key,
            active_pharmacy_count,
            CASE
                WHEN active_pharmacy_count = 0  THEN 'No Program'
                WHEN active_pharmacy_count <= 2 THEN 'Early Stage'
                WHEN active_pharmacy_count <= 7 THEN 'Developing'
                WHEN active_pharmacy_count <= 19 THEN 'Established'
                ELSE 'Mature'
            END AS maturity_tier,
            CASE
                WHEN active_pharmacy_count = 0  THEN 0.02
                WHEN active_pharmacy_count <= 2 THEN 0.08
                WHEN active_pharmacy_count <= 7 THEN 0.15
                WHEN active_pharmacy_count <= 19 THEN 0.22
                ELSE 0.32
            END AS est_current_capture
        FROM pharmacy_counts
    )
    SELECT
        p.affiliated_health_system,
        p.system_state,
        p.system_type,
        p.prescribers,
        p.total_specialty_spend,
        COALESCE(m.maturity_tier, 'No Program')                           AS maturity_tier,
        COALESCE(m.active_pharmacy_count, 0)                              AS active_pharmacy_count,
        COALESCE(m.est_current_capture, 0.02)                             AS est_current_capture,
        GREATEST(0, 0.30 - COALESCE(m.est_current_capture, 0.02))        AS incremental_capture_pct,
        ROUND(p.total_specialty_spend
              * GREATEST(0, 0.30 - COALESCE(m.est_current_capture, 0.02))
              * 0.25 * 0.15 / 1e6, 2)                                    AS pipeline_contract_value_m
    FROM v_opportunity_by_system p
    LEFT JOIN maturity m
           ON LOWER(TRIM(
                  CASE WHEN p.affiliated_health_system ~* '\\s+d/b/a\\s+'
                  THEN REGEXP_REPLACE(p.affiliated_health_system, '\\s+[dD]/[bB]/[aA]\\s+.*$', '')
                  ELSE p.affiliated_health_system END
              )) = m.entity_key
    ORDER BY pipeline_contract_value_m DESC
    """

    with engine.begin() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_opportunity_pipeline_maturity CASCADE"))
        conn.execute(text("DROP VIEW IF EXISTS v_opportunity_pipeline CASCADE"))
        conn.execute(text("DROP VIEW IF EXISTS v_opportunity_by_system CASCADE"))
        conn.execute(text(opp_sql))
        conn.execute(text(pipeline_sql))
        conn.execute(text(maturity_sql))
        print("  Created v_opportunity_by_system")
        print("  Created v_opportunity_pipeline")
        print("  Created v_opportunity_pipeline_maturity")

    # ── Quality check ──────────────────────────────────────────────────────────
    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT COUNT(*) total_systems,
                   SUM(CASE WHEN est_contract_value_m IS NOT NULL THEN 1 ELSE 0 END) enriched,
                   ROUND(SUM(specialty_spend_m)::numeric, 0) total_spend_m,
                   ROUND(SUM(est_340b_savings_m)::numeric, 0) total_savings_m,
                   ROUND(SUM(est_contract_value_m)::numeric, 0) total_contract_m
            FROM v_opportunity_by_system
        """))
        row = r.fetchone()
        print(f"\n  Total 340B systems:        {row[0]:,}")
        print(f"  Systems with HCRIS data:   {row[1]:,}")
        print(f"  Total specialty Rx pool:   ${row[2]:,.0f}M")
        print(f"  Est. total 340B savings:   ${row[3]:,.0f}M  "
              f"(at {CAPTURE_RATE:.0%} capture, {DISCOUNT_RATE:.0%} discount)")
        print(f"  Est. total contract pool:  ${row[4]:,.0f}M  "
              f"(at {CONSULTING_FEE:.0%} fee)")

        print("\n  Top 20 priority systems (Tier 1 pipeline):")
        r = conn.execute(text("""
            SELECT rank, health_system, state, size_tier,
                   is_teaching, specialty_spend_m,
                   est_contract_value_m, priority_score, pipeline_tier
            FROM v_opportunity_pipeline
            WHERE rank <= 20
            ORDER BY rank
        """))
        for row in r:
            teach = "T" if row[4] else " "
            print(f"    #{row[0]:3d} [{teach}] {str(row[1])[:40]:<40} "
                  f"{str(row[2]):<3} | ${row[5]:8.1f}M spend | "
                  f"${row[6]:6.3f}M contract | score={row[7]}")

        print("\n  Pipeline by tier:")
        r = conn.execute(text("""
            SELECT pipeline_tier, COUNT(*) systems,
                   ROUND(SUM(specialty_spend_m)::numeric,0) total_spend_m,
                   ROUND(SUM(est_contract_value_m)::numeric,1) total_contract_m,
                   ROUND(AVG(est_contract_value_m)::numeric,3) avg_contract_m
            FROM v_opportunity_pipeline
            GROUP BY pipeline_tier ORDER BY MIN(rank)
        """))
        for row in r:
            print(f"    {str(row[0]):<30} {row[1]:>5} systems | "
                  f"${row[2]:>8,.0f}M spend | "
                  f"${row[3]:>7.1f}M total contract | "
                  f"avg ${row[4]:.3f}M/system")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--views-only", action="store_true",
                        help="Recreate views (no data download needed)")
    args = parser.parse_args()

    engine = get_engine()
    create_views(engine)

    print("\n" + "="*70)
    print("Views created:")
    print("  v_opportunity_by_system   - one row per 340B system with")
    print("                             specialty Rx pool + contract estimates")
    print("  v_opportunity_pipeline    - ranked pipeline with tier labels")
    print()
    print("Example queries:")
    print()
    print("  -- Full pipeline sorted by priority:")
    print("  SELECT rank, health_system, state, pipeline_tier,")
    print("         specialty_spend_m, est_contract_value_m, priority_score")
    print("  FROM v_opportunity_pipeline LIMIT 50;")
    print()
    print("  -- Tier 1 targets in a specific state:")
    print("  SELECT health_system, size_tier, is_teaching,")
    print("         specialty_spend_m, est_contract_value_m")
    print("  FROM v_opportunity_pipeline")
    print("  WHERE pipeline_tier = 'Tier 1 - High Priority'")
    print("    AND state = 'TX'")
    print("  ORDER BY est_contract_value_m DESC;")
    print()
    print("  -- Large teaching hospitals with high specialty spend:")
    print("  SELECT health_system, state, total_beds, net_patient_revenue_m,")
    print("         specialty_spend_m, est_340b_savings_m, est_contract_value_m")
    print("  FROM v_opportunity_by_system")
    print("  WHERE is_teaching = TRUE AND size_tier = 'Large (>\\$2B)'")
    print("  ORDER BY est_contract_value_m DESC NULLS LAST;")
    print()
    print("  -- CAH (rural) opportunities by state:")
    print("  SELECT state, COUNT(*) systems,")
    print("         ROUND(SUM(specialty_spend_m)::numeric,1) total_spend_m,")
    print("         ROUND(SUM(est_contract_value_m)::numeric,3) total_contract_m")
    print("  FROM v_opportunity_by_system")
    print("  WHERE is_cah = TRUE")
    print("  GROUP BY state ORDER BY total_contract_m DESC;")
    print()
    print("Model assumptions (edit constants in script to adjust):")
    print(f"  capture_rate   = {CAPTURE_RATE:.0%}  (share of specialty Rx filled in-system)")
    print(f"  discount_rate  = {DISCOUNT_RATE:.0%}  (340B savings on drug cost)")
    print(f"  consulting_fee = {CONSULTING_FEE:.0%}  (fee on annual 340B savings)")
    print("="*70)

    engine.dispose()


if __name__ == "__main__":
    main()
