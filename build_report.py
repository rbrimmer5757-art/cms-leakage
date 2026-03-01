"""
build_report.py
Step 7: Build the 340B opportunity reporting layer.

Produces per year:
  output/340b_opportunity_report_{year}.xlsx  - Excel workbook (5 or 6 tabs)
  output/340b_opportunity_analysis.ipynb      - Jupyter notebook with charts

Excel tabs (all years):
  1. Pipeline              - Maturity-adjusted pipeline ranked by incremental capture opportunity
  2. Market Leaders        - Spend-ranked health-system pipeline (priority score, unchanged)
  3. LDD Opportunity       - Per-system LDD / oral-onco breakdown
  4. Top Drugs             - Tier A/B drugs by system (>= $0.5M spend)
  5. Medicaid-Expanded TAM - Medicare-only vs Medicaid-expanded
  6. Assumptions & Sources - Model parameters
  7. Data Dictionary       - Methodology and column definitions
  [2023 only] 7 (inserted before Data Dictionary):
     Year-over-Year Trend  - KPI trend table + embedded bar charts + top 10 systems

Usage:
  python build_report.py                 # 2023 report only (default)
  python build_report.py --year 2022     # single year
  python build_report.py --all-years     # generate 2021, 2022, 2023 reports
  python build_report.py --notebook-only # rebuild notebook only

Notes:
  - Year 2023 uses pre-built pipeline views (fast).
  - Years 2021/2022 use inline CTEs on v_specialty_rx_opportunity (slower but correct).
  - Run load_part_d_multiyear.py first to populate 2022/2023 data and add
    data_year column to views. Without it, only 2023 (= 2021 data) report works.
"""

import argparse
import os
from datetime import date
import pandas as pd
from sqlalchemy import create_engine, text
import openpyxl
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.chart import BarChart, Reference
import nbformat
from nbformat.v4 import new_notebook, new_markdown_cell, new_code_cell

DB_PASSWORD = "RWB57"
ENGINE_URL  = f"postgresql://postgres:{DB_PASSWORD}@localhost:5432/cms_leakage"
OUTPUT_DIR  = "output"
REPORT_DATE = date.today().strftime("%Y-%m-%d")

# ── Colour palette ────────────────────────────────────────────────────────────
NAVY    = "1F3864"
TEAL    = "2E75B6"
GOLD    = "C09000"
LIGHT   = "D9E1F2"
LIGHTER = "EEF2FA"
WHITE   = "FFFFFF"
GREEN   = "375623"
RED_H   = "C00000"
GREY    = "595959"

TIER_COLORS = {
    "Tier 1 - High Priority": "1F3864",
    "Tier 2 - Mid Priority":  "2E75B6",
    "Tier 3 - Monitor":       "8EA9C1",
    "Tier 4 - Low Priority":  "D9E1F2",
}

DRUG_TIER_COLORS = {
    "Tier A - Oral Onco / Ultra-High LDD": "C00000",
    "Tier B - LDD/Specialty":              "ED7D31",
    "Tier C - High-Cost Specialty":        "FFC000",
    "Tier D - Standard Specialty":         "70AD47",
}

MATURITY_COLORS = {
    "No Program":  ("C00000", "FFFFFF"),   # Red bg, white text
    "Early Stage": ("ED7D31", "FFFFFF"),   # Orange bg, white text
    "Developing":  ("FFD700", "000000"),   # Yellow bg, black text
    "Established": ("70AD47", "FFFFFF"),   # Green bg, white text
    "Mature":      ("808080", "FFFFFF"),   # Grey bg, white text
}


def get_engine():
    return create_engine(ENGINE_URL, future=True)


# ── Utility: check if data_year column exists on v_specialty_rx_opportunity ───

def check_data_year_exists(conn):
    """Return True if data_year column exists in part_d_by_drug."""
    try:
        result = conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.columns
            WHERE table_name  = 'part_d_by_drug'
              AND column_name = 'data_year'
              AND table_schema = 'public'
        """))
        return result.scalar() > 0
    except Exception:
        return False


# ── SQL helpers for non-2023 years ────────────────────────────────────────────

def _hospital_best_cte():
    """CTE that normalises 340B entity names and picks best hospital record."""
    return """
    hospital_base AS (
        SELECT *,
               LOWER(TRIM(
                   CASE WHEN entity_name ~* '\\s+d/b/a\\s+'
                   THEN REGEXP_REPLACE(entity_name, '\\s+[dD]/[bB]/[aA]\\s+.*$', '')
                   ELSE entity_name END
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
    )"""


def _rx_cte(year):
    """Inline CTE computing Rx rollup per system for a given year."""
    return f"""
    rx AS (
        SELECT
            affiliated_health_system,
            system_state,
            system_type,
            COUNT(DISTINCT prescriber_npi)  AS prescribers,
            COUNT(DISTINCT generic_name)    AS distinct_specialty_drugs,
            SUM(total_claims)               AS total_specialty_claims,
            ROUND(SUM(total_drug_cost), 0)  AS total_specialty_spend
        FROM v_specialty_rx_opportunity
        WHERE in_340b_system = TRUE
          AND data_year = {year}
        GROUP BY affiliated_health_system, system_state, system_type
    )"""


def _pharmacy_maturity_cte():
    """CTEs computing per-system contract pharmacy count and maturity tier.

    Join path: covered_entities_340b (entity_name) -> contract_pharmacies_340b (id_340b).

    Key normalisation: strip ' d/b/a ...' suffix before grouping.
    Many 340B entities are registered as "Name d/b/a Trade Name" but the DAC-derived
    affiliated_health_system uses just "Name". Stripping both sides makes them match.
    The join in maturity_adjusted also strips d/b/a from affiliated_health_system.
    """
    return """
    pharmacy_counts AS (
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
    )"""


def _opp_select():
    """Inline opportunity model SELECT (references rx and hospital_best CTEs)."""
    return """
    opp AS (
        SELECT
            rx.affiliated_health_system AS health_system,
            hb.entity_state             AS state,
            hb.city, hb.hospital_type, hb.hospital_ownership,
            hb.ownership_category, hb.is_teaching, hb.is_cah, hb.is_rural,
            hb.overall_rating, hb.total_beds, hb.net_patient_revenue_m, hb.size_tier,
            rx.prescribers, rx.distinct_specialty_drugs, rx.total_specialty_claims,
            ROUND(rx.total_specialty_spend::numeric / 1e6, 2)          AS specialty_spend_m,
            ROUND(rx.total_specialty_spend::numeric / 1e6 * 0.30 * 0.25, 2)
                                                                        AS est_340b_savings_m,
            ROUND(rx.total_specialty_spend::numeric / 1e6 * 0.30 * 0.25 * 0.15, 3)
                                                                        AS est_contract_value_m,
            ROUND(rx.total_specialty_spend::numeric / 1e6 * 0.20 * 0.20 * 0.15, 3)
                                                                        AS contract_value_conservative_m,
            ROUND(rx.total_specialty_spend::numeric / 1e6 * 0.50 * 0.35 * 0.15, 3)
                                                                        AS contract_value_aggressive_m,
            ROUND(LEAST(100,
                (0.50 * 100 * LEAST(1.0, LN(rx.total_specialty_spend::numeric / 1e6 + 1) / LN(500)))
                + (0.20 * 100 * CASE hb.size_tier
                    WHEN 'Large (>$2B)'            THEN 1.0
                    WHEN 'Mid ($500M-$2B)'         THEN 0.75
                    WHEN 'Community ($100M-$500M)' THEN 0.5
                    WHEN 'Small (<$100M)'          THEN 0.25
                    ELSE 0.1 END)
                + (0.15 * 100 * CASE WHEN hb.is_teaching THEN 1.0 ELSE 0.4 END)
                + (0.15 * 100 * LEAST(1.0, LN(rx.prescribers + 1) / LN(1000)))
            )::numeric, 1)                                              AS priority_score
        FROM rx
        LEFT JOIN hospital_best hb
               ON LOWER(TRIM(rx.affiliated_health_system)) = hb.match_key
    ),
    ranked AS (
        SELECT *,
               RANK() OVER (ORDER BY priority_score DESC, specialty_spend_m DESC) AS rank,
               CASE
                   WHEN priority_score >= 75 THEN 'Tier 1 - High Priority'
                   WHEN priority_score >= 50 THEN 'Tier 2 - Mid Priority'
                   WHEN priority_score >= 25 THEN 'Tier 3 - Monitor'
                   ELSE                           'Tier 4 - Low Priority'
               END AS pipeline_tier
        FROM opp
    )"""


# ── Query helpers ──────────────────────────────────────────────────────────────

def q_pipeline(conn, year=2023):
    if year == 2023:
        return pd.read_sql(text("""
            SELECT
                p.rank                                                    AS "Rank",
                p.health_system                                           AS "Health System",
                p.state                                                   AS "State",
                COALESCE(p.size_tier, 'Unknown')                          AS "Size Tier",
                CASE WHEN p.is_teaching THEN 'Yes' ELSE 'No' END          AS "Teaching",
                CASE WHEN p.is_cah     THEN 'Yes' ELSE 'No' END           AS "CAH",
                p.ownership_category                                       AS "Ownership",
                p.prescribers                                              AS "Prescribers",
                o.distinct_specialty_drugs                                 AS "Specialty Drugs",
                p.specialty_spend_m                                        AS "Specialty Spend ($M)",
                p.est_340b_savings_m                                       AS "Est 340B Savings ($M)",
                p.contract_value_conservative_m                            AS "Contract Conservative ($M)",
                p.est_contract_value_m                                     AS "Contract Base ($M)",
                p.contract_value_aggressive_m                              AS "Contract Aggressive ($M)",
                p.priority_score                                           AS "Priority Score",
                p.pipeline_tier                                            AS "Pipeline Tier"
            FROM v_opportunity_pipeline p
            LEFT JOIN v_opportunity_by_system o ON p.health_system = o.health_system
            ORDER BY p.rank
        """), conn)
    else:
        return pd.read_sql(text(f"""
            WITH
            {_rx_cte(year)},
            {_hospital_best_cte()},
            {_opp_select()}
            SELECT
                rank AS "Rank",
                health_system AS "Health System",
                state AS "State",
                COALESCE(size_tier, 'Unknown') AS "Size Tier",
                CASE WHEN is_teaching THEN 'Yes' ELSE 'No' END AS "Teaching",
                CASE WHEN is_cah     THEN 'Yes' ELSE 'No' END AS "CAH",
                ownership_category AS "Ownership",
                prescribers AS "Prescribers",
                distinct_specialty_drugs AS "Specialty Drugs",
                specialty_spend_m AS "Specialty Spend ($M)",
                est_340b_savings_m AS "Est 340B Savings ($M)",
                contract_value_conservative_m AS "Contract Conservative ($M)",
                est_contract_value_m AS "Contract Base ($M)",
                contract_value_aggressive_m AS "Contract Aggressive ($M)",
                priority_score AS "Priority Score",
                pipeline_tier AS "Pipeline Tier"
            FROM ranked
            ORDER BY rank
        """), conn)


def q_pipeline_maturity(conn, year=2023):
    """Maturity-adjusted pipeline: incremental capture opportunity per system (all years inline)."""
    return pd.read_sql(text(f"""
        WITH
        {_rx_cte(year)},
        {_pharmacy_maturity_cte()},
        maturity_adjusted AS (
            SELECT
                rx.affiliated_health_system                                        AS "Health System",
                rx.system_state                                                    AS "State",
                rx.system_type                                                     AS "System Type",
                rx.prescribers                                                     AS "Prescribers",
                rx.distinct_specialty_drugs                                        AS "Specialty Drugs",
                ROUND(rx.total_specialty_spend::numeric / 1e6, 2)                 AS "Specialty Spend ($M)",
                COALESCE(m.maturity_tier, 'No Program')                           AS "Maturity Tier",
                COALESCE(m.active_pharmacy_count, 0)                              AS "Contract Pharmacies",
                ROUND(COALESCE(m.est_current_capture, 0.02) * 100, 0)            AS "Est. Current Capture %",
                ROUND(GREATEST(0, 0.30 - COALESCE(m.est_current_capture, 0.02))
                      * 100, 0)                                                   AS "Incremental Capture %",
                ROUND(rx.total_specialty_spend::numeric / 1e6
                      * GREATEST(0, 0.30 - COALESCE(m.est_current_capture, 0.02))
                      * 0.25 * 0.15, 2)                                          AS "Pipeline Contract Value ($M)",
                ROUND(rx.total_specialty_spend::numeric / 1e6
                      * 0.30 * 0.25 * 0.15, 2)                                  AS "Full Capture Contract Value ($M)"
            FROM rx
            LEFT JOIN maturity m
                   ON LOWER(TRIM(
                          CASE WHEN rx.affiliated_health_system ~* '\\s+d/b/a\\s+'
                          THEN REGEXP_REPLACE(rx.affiliated_health_system, '\\s+[dD]/[bB]/[aA]\\s+.*$', '')
                          ELSE rx.affiliated_health_system END
                      )) = m.entity_key
            WHERE rx.total_specialty_spend > 0
        )
        SELECT * FROM maturity_adjusted
        ORDER BY "Pipeline Contract Value ($M)" DESC, "Specialty Spend ($M)" DESC
    """), conn)


def q_ldd(conn, year=2023):
    if year == 2023:
        return pd.read_sql(text("""
            SELECT
                affiliated_health_system  AS "Health System",
                system_state              AS "State",
                system_type               AS "System Type",
                prescribers               AS "Prescribers",
                COALESCE(tier_a_spend_m, 0)              AS "Tier A Spend ($M)",
                COALESCE(tier_b_spend_m, 0)              AS "Tier B Spend ($M)",
                COALESCE(total_ldd_spend_m, 0)           AS "Total LDD Spend ($M)",
                COALESCE(oral_onco_spend_m, 0)           AS "Oral Onco Spend ($M)",
                COALESCE(high_value_spend_m, 0)          AS "High Value Spend ($M)",
                COALESCE(ldd_pct_of_specialty, 0)        AS "LDD % of Specialty",
                COALESCE(total_specialty_spend_m, 0)     AS "Total Specialty Spend ($M)"
            FROM v_ldd_opportunity
            ORDER BY total_ldd_spend_m DESC NULLS LAST
        """), conn)
    else:
        return pd.read_sql(text(f"""
            WITH flagged AS (
                SELECT
                    affiliated_health_system,
                    system_state,
                    system_type,
                    prescriber_npi,
                    total_drug_cost,
                    specialty_tier,
                    is_oral_onco,
                    is_ldd_proxy,
                    is_high_value_drug
                FROM v_specialty_rx_flagged
                WHERE in_340b_system = TRUE AND data_year = {year}
            )
            SELECT
                affiliated_health_system                                   AS "Health System",
                system_state                                               AS "State",
                system_type                                                AS "System Type",
                COUNT(DISTINCT prescriber_npi)                             AS "Prescribers",
                COALESCE(ROUND(SUM(CASE WHEN specialty_tier ILIKE 'Tier A%'
                          THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2), 0)
                                                                           AS "Tier A Spend ($M)",
                COALESCE(ROUND(SUM(CASE WHEN specialty_tier ILIKE 'Tier B%'
                          THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2), 0)
                                                                           AS "Tier B Spend ($M)",
                COALESCE(ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                          THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2), 0)
                                                                           AS "Total LDD Spend ($M)",
                COALESCE(ROUND(SUM(CASE WHEN is_oral_onco
                          THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2), 0)
                                                                           AS "Oral Onco Spend ($M)",
                COALESCE(ROUND(SUM(CASE WHEN is_high_value_drug
                          THEN total_drug_cost::numeric ELSE 0 END)/1e6, 2), 0)
                                                                           AS "High Value Spend ($M)",
                COALESCE(ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                          THEN total_drug_cost::numeric ELSE 0 END) * 100.0
                          / NULLIF(SUM(total_drug_cost::numeric), 0), 1), 0)
                                                                           AS "LDD % of Specialty",
                COALESCE(ROUND(SUM(total_drug_cost::numeric)/1e6, 2), 0)  AS "Total Specialty Spend ($M)"
            FROM flagged
            GROUP BY affiliated_health_system, system_state, system_type
            ORDER BY "Total LDD Spend ($M)" DESC NULLS LAST
        """), conn)


def q_top_drugs(conn, year=2023):
    year_filter = f"AND f.data_year = {year}" if year else ""
    return pd.read_sql(text(f"""
        SELECT
            f.affiliated_health_system                                  AS "Health System",
            f.system_state                                              AS "State",
            d.specialty_tier                                            AS "Drug Tier",
            f.generic_name                                              AS "Generic Name",
            f.brand_name                                                AS "Brand Name",
            f.va_therapeutic_class                                      AS "VA Class",
            d.typical_cost_per_claim                                    AS "Avg Cost/Claim ($)",
            ROUND(SUM(f.total_drug_cost::numeric) / 1e6, 3)            AS "Total Spend ($M)",
            SUM(f.total_claims::bigint)                                 AS "Total Claims",
            COUNT(DISTINCT f.prescriber_npi)                            AS "Prescribers"
        FROM v_specialty_rx_flagged f
        JOIN drug_classifications d
          ON f.generic_name = d.generic_name
         AND f.brand_name   = d.brand_name
        WHERE f.in_340b_system = TRUE
          {year_filter}
          AND d.specialty_tier IN (
              'Tier A - Oral Onco / Ultra-High LDD',
              'Tier B - LDD/Specialty'
          )
        GROUP BY
            f.affiliated_health_system, f.system_state, d.specialty_tier,
            f.generic_name, f.brand_name, f.va_therapeutic_class,
            d.typical_cost_per_claim
        HAVING ROUND(SUM(f.total_drug_cost::numeric) / 1e6, 3) >= 0.500
        ORDER BY "Total Spend ($M)" DESC
        LIMIT 500
    """), conn)


def q_medicaid(conn, year=2023):
    if year == 2023:
        return pd.read_sql(text("""
            SELECT
                health_system                                               AS "Health System",
                state                                                       AS "State",
                size_tier                                                   AS "Size Tier",
                CASE WHEN is_teaching THEN 'Yes' ELSE 'No' END             AS "Teaching",
                specialty_spend_m                                           AS "Medicare Specialty ($M)",
                ROUND(medicaid_multiplier::numeric, 2)                      AS "Medicaid Multiplier",
                medicaid_specialty_spend_m                                  AS "Medicaid Specialty ($M)",
                total_expanded_spend_m                                      AS "Total Expanded Spend ($M)",
                est_contract_value_m                                        AS "Medicare-Only Contract ($M)",
                expanded_contract_value_m                                   AS "Expanded Contract ($M)",
                priority_score                                              AS "Priority Score"
            FROM v_opportunity_medicaid
            ORDER BY expanded_contract_value_m DESC NULLS LAST
        """), conn)
    else:
        return pd.read_sql(text(f"""
            WITH
            {_rx_cte(year)},
            {_hospital_best_cte()},
            {_opp_select()}
            SELECT
                health_system                                               AS "Health System",
                r.state                                                     AS "State",
                COALESCE(size_tier, 'Unknown')                              AS "Size Tier",
                CASE WHEN is_teaching THEN 'Yes' ELSE 'No' END             AS "Teaching",
                specialty_spend_m                                           AS "Medicare Specialty ($M)",
                ROUND(COALESCE(m.multiplier, 1.40)::numeric, 2)            AS "Medicaid Multiplier",
                ROUND(specialty_spend_m::numeric
                      * COALESCE(m.multiplier, 1.40), 2)                   AS "Medicaid Specialty ($M)",
                ROUND(specialty_spend_m::numeric
                      * (1 + COALESCE(m.multiplier, 1.40)), 2)             AS "Total Expanded Spend ($M)",
                est_contract_value_m                                        AS "Medicare-Only Contract ($M)",
                ROUND(specialty_spend_m::numeric
                      * (1 + COALESCE(m.multiplier, 1.40))
                      * 0.30 * 0.25 * 0.15, 3)                            AS "Expanded Contract ($M)",
                priority_score                                              AS "Priority Score"
            FROM ranked r
            LEFT JOIN medicaid_state_rates m ON r.state = m.state
            ORDER BY "Expanded Contract ($M)" DESC NULLS LAST
        """), conn)


def q_summary(conn, year=2023):
    """Scalar KPIs for the Assumptions tab."""
    kpis = {}

    if year == 2023:
        r = conn.execute(text("""
            SELECT
                COUNT(*)                                    AS systems,
                ROUND(SUM(specialty_spend_m)::numeric, 0)  AS part_d_spend_m,
                ROUND(SUM(est_340b_savings_m)::numeric, 0) AS savings_m,
                ROUND(SUM(est_contract_value_m)::numeric, 1) AS contract_m,
                COUNT(CASE WHEN pipeline_tier ILIKE 'Tier 1%' THEN 1 END) AS tier1
            FROM v_opportunity_pipeline
        """)).fetchone()
        kpis["total_systems"]  = int(r[0])
        kpis["part_d_spend_m"] = float(r[1])
        kpis["savings_m"]      = float(r[2])
        kpis["contract_m"]     = float(r[3])
        kpis["tier1_systems"]  = int(r[4])

        r = conn.execute(text("""
            SELECT ROUND(SUM(expanded_contract_value_m)::numeric, 1)
            FROM v_opportunity_medicaid
        """)).fetchone()
        kpis["expanded_contract_m"] = float(r[0]) if r[0] else 0.0

        r = conn.execute(text("""
            SELECT ROUND(SUM(total_ldd_spend_m)::numeric, 0),
                   ROUND(SUM(oral_onco_spend_m)::numeric, 0)
            FROM v_ldd_opportunity
        """)).fetchone()
        kpis["ldd_spend_m"]       = float(r[0]) if r[0] else 0.0
        kpis["oral_onco_spend_m"] = float(r[1]) if r[1] else 0.0

    else:
        # Inline computation for non-2023 years
        r = conn.execute(text(f"""
            WITH base AS (
                SELECT
                    affiliated_health_system,
                    system_state,
                    SUM(total_drug_cost) AS spend,
                    COUNT(DISTINCT prescriber_npi) AS prescribers
                FROM v_specialty_rx_opportunity
                WHERE in_340b_system = TRUE AND data_year = {year}
                GROUP BY affiliated_health_system, system_state
            ),
            scored AS (
                SELECT *,
                    ROUND(LEAST(100,
                        (0.50 * 100 * LEAST(1.0, LN(spend/1e6 + 1) / LN(500)))
                        + (0.15 * 100 * 0.4)
                        + (0.15 * 100 * LEAST(1.0, LN(prescribers + 1) / LN(1000)))
                    )::numeric, 1) AS priority_score
                FROM base
            )
            SELECT
                COUNT(*)                                              AS systems,
                ROUND(SUM(spend)/1e6, 0)                             AS part_d_spend_m,
                ROUND(SUM(spend)/1e6 * 0.30 * 0.25, 0)              AS savings_m,
                ROUND(SUM(spend)/1e6 * 0.30 * 0.25 * 0.15, 1)       AS contract_m,
                COUNT(CASE WHEN priority_score >= 75 THEN 1 END)     AS tier1
            FROM scored
        """)).fetchone()
        kpis["total_systems"]  = int(r[0])
        kpis["part_d_spend_m"] = float(r[1])
        kpis["savings_m"]      = float(r[2])
        kpis["contract_m"]     = float(r[3])
        kpis["tier1_systems"]  = int(r[4])

        r = conn.execute(text(f"""
            WITH base AS (
                SELECT system_state AS state,
                       SUM(total_drug_cost) AS spend
                FROM v_specialty_rx_opportunity
                WHERE in_340b_system = TRUE AND data_year = {year}
                GROUP BY system_state
            )
            SELECT ROUND(SUM(
                spend/1e6 * (1 + COALESCE(m.multiplier, 1.40)) * 0.30 * 0.25 * 0.15
            )::numeric, 1)
            FROM base
            LEFT JOIN medicaid_state_rates m ON base.state = m.state
        """)).fetchone()
        kpis["expanded_contract_m"] = float(r[0]) if r[0] else 0.0

        r = conn.execute(text(f"""
            SELECT
                ROUND(SUM(CASE WHEN is_ldd_proxy OR is_oral_onco
                          THEN total_drug_cost::numeric ELSE 0 END)/1e6, 0),
                ROUND(SUM(CASE WHEN is_oral_onco
                          THEN total_drug_cost::numeric ELSE 0 END)/1e6, 0)
            FROM v_specialty_rx_flagged
            WHERE in_340b_system = TRUE AND data_year = {year}
        """)).fetchone()
        kpis["ldd_spend_m"]       = float(r[0]) if r[0] else 0.0
        kpis["oral_onco_spend_m"] = float(r[1]) if r[1] else 0.0

    return kpis


def q_trend_summary(conn):
    """National KPIs by year from v_trend_summary."""
    try:
        return pd.read_sql(text(
            "SELECT * FROM v_trend_summary ORDER BY data_year"
        ), conn)
    except Exception:
        return pd.DataFrame()


def q_trend_top_systems(conn):
    """Top 10 systems by 2023 spend, with all-year spend for comparison."""
    try:
        return pd.read_sql(text("""
            WITH top10 AS (
                SELECT affiliated_health_system
                FROM v_specialty_rx_trend_by_system
                WHERE data_year = 2023
                ORDER BY total_specialty_spend DESC
                LIMIT 10
            )
            SELECT
                t.data_year,
                t.affiliated_health_system,
                ROUND(t.total_specialty_spend::numeric / 1e6, 2) AS specialty_spend_m,
                ROUND(t.ldd_spend::numeric / 1e6, 2)             AS ldd_spend_m
            FROM v_specialty_rx_trend_by_system t
            WHERE t.affiliated_health_system IN (SELECT affiliated_health_system FROM top10)
            ORDER BY t.affiliated_health_system, t.data_year
        """), conn)
    except Exception:
        return pd.DataFrame()


# ── Excel helpers ─────────────────────────────────────────────────────────────

def make_fill(hex_color):
    return PatternFill("solid", fgColor=hex_color)

def make_font(bold=False, color=WHITE, size=11):
    return Font(bold=bold, color=color, name="Calibri", size=size)

def make_border():
    side = Side(style="thin", color="C0C0C0")
    return Border(left=side, right=side, top=side, bottom=side)

def header_style(ws, row, col, value, bg=NAVY, fg=WHITE, bold=True, size=11):
    cell = ws.cell(row=row, column=col, value=value)
    cell.fill   = make_fill(bg)
    cell.font   = Font(bold=bold, color=fg, name="Calibri", size=size)
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    cell.border = make_border()
    return cell

def data_style(ws, row, col, value, bg=WHITE, fmt=None, bold=False, align="left"):
    cell = ws.cell(row=row, column=col, value=value)
    cell.fill   = make_fill(bg)
    cell.font   = Font(bold=bold, color="000000", name="Calibri", size=10)
    cell.alignment = Alignment(horizontal=align, vertical="center")
    cell.border = make_border()
    if fmt:
        cell.number_format = fmt
    return cell

def freeze_and_filter(ws, freeze_row=2, freeze_col=3):
    ws.freeze_panes = ws.cell(row=freeze_row, column=freeze_col)
    ws.auto_filter.ref = ws.dimensions

def set_col_widths(ws, widths: dict):
    for col_letter, width in widths.items():
        ws.column_dimensions[col_letter].width = width


# ── Tab 1: Pipeline (maturity-adjusted) ──────────────────────────────────────

def write_pipeline_tab(wb, df, year):
    """Maturity-adjusted pipeline: systems ranked by incremental capture opportunity."""
    ws = wb.create_sheet("Pipeline")
    ws.sheet_view.showGridLines = False

    ws.row_dimensions[1].height = 28
    tc = ws.cell(row=1, column=1,
                 value=f"340B Specialty Rx Maturity-Adjusted Pipeline  |  {year} CMS Part D Data  |  {REPORT_DATE}")
    tc.font = Font(bold=True, color=NAVY, size=14, name="Calibri")
    tc.fill = make_fill(LIGHTER)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(df.columns))

    # ── Methodology note ──────────────────────────────────────────────────────
    NOTE_TEXT = (
        "Maturity proxy caveat:  Contract pharmacy count (from HRSA 340B OPAIS) measures "
        "external contract pharmacies and is a reasonable proxy for most health systems. "
        "Systems that operate wholly in-house specialty pharmacy programs (e.g. Mayo Clinic, "
        "large academic medical centers) may register 0-1 contract pharmacies yet have a fully "
        "mature program. For those systems, treat the Pipeline Contract Value as overstated and "
        "verify program status before outreach."
    )
    ws.row_dimensions[2].height = 42
    note_cell = ws.cell(row=2, column=1, value=NOTE_TEXT)
    note_cell.font  = Font(italic=True, color="595959", size=9, name="Calibri")
    note_cell.fill  = make_fill("FFF2CC")   # light amber
    note_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(df.columns))

    ws.row_dimensions[3].height = 36
    header_bg = {
        "Health System": NAVY, "State": NAVY, "System Type": NAVY,
        "Prescribers": GOLD, "Specialty Drugs": GOLD, "Specialty Spend ($M)": GOLD,
        "Maturity Tier": NAVY,
        "Contract Pharmacies": TEAL,
        "Est. Current Capture %": TEAL,
        "Incremental Capture %": GREEN,
        "Pipeline Contract Value ($M)": GREEN,
        "Full Capture Contract Value ($M)": GREY,
    }
    for col_idx, col_name in enumerate(df.columns, start=1):
        bg = header_bg.get(col_name, NAVY)
        header_style(ws, 3, col_idx, col_name, bg=bg)

    num_fmt = {
        "Specialty Spend ($M)":               '#,##0.00',
        "Contract Pharmacies":                '#,##0',
        "Est. Current Capture %":             '0"%"',
        "Incremental Capture %":              '0"%"',
        "Pipeline Contract Value ($M)":       '#,##0.00',
        "Full Capture Contract Value ($M)":   '#,##0.00',
        "Prescribers":                        '#,##0',
        "Specialty Drugs":                    '#,##0',
    }
    maturity_fills = {t: make_fill(bg) for t, (bg, _) in MATURITY_COLORS.items()}
    maturity_fonts = {t: Font(bold=True, color=fg, name="Calibri", size=10)
                      for t, (_, fg) in MATURITY_COLORS.items()}

    for row_idx, (_, row_data) in enumerate(df.iterrows(), start=4):
        bg = LIGHTER if row_idx % 2 == 0 else WHITE
        ws.row_dimensions[row_idx].height = 16
        tier = str(row_data.get("Maturity Tier", ""))
        for col_idx, col_name in enumerate(df.columns, start=1):
            val  = row_data[col_name]
            fmt  = num_fmt.get(col_name)
            algn = "right" if fmt else "center" if col_name in ("State",) else "left"
            cell = data_style(ws, row_idx, col_idx, val, bg=bg, fmt=fmt, align=algn)
            if col_name in ("Maturity Tier", "Pipeline Contract Value ($M)") and tier in maturity_fills:
                cell.fill = maturity_fills[tier]
                cell.font = maturity_fonts[tier]
                if col_name == "Maturity Tier":
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                else:
                    cell.alignment = Alignment(horizontal="right", vertical="center")

    col_letters = {df.columns[i]: get_column_letter(i+1) for i in range(len(df.columns))}
    widths = {
        col_letters["Health System"]: 42,
        col_letters["State"]: 7,
        col_letters["System Type"]: 18,
        col_letters["Prescribers"]: 13,
        col_letters["Specialty Drugs"]: 15,
        col_letters["Specialty Spend ($M)"]: 20,
        col_letters["Maturity Tier"]: 16,
        col_letters["Contract Pharmacies"]: 18,
        col_letters["Est. Current Capture %"]: 20,
        col_letters["Incremental Capture %"]: 20,
        col_letters["Pipeline Contract Value ($M)"]: 24,
        col_letters["Full Capture Contract Value ($M)"]: 26,
    }
    set_col_widths(ws, widths)
    freeze_and_filter(ws, freeze_row=4, freeze_col=3)

    # ── Maturity legend (2 rows below data) ───────────────────────────────────
    legend_start = len(df) + 4 + 2  # data rows start at row 4, skip 2
    legend_data = [
        ("No Program",   "0",     "2%",  "28%"),
        ("Early Stage",  "1–2",   "8%",  "22%"),
        ("Developing",   "3–7",   "15%", "15%"),
        ("Established",  "8–19",  "22%", "8%"),
        ("Mature",       "20+",   "32%", "0%"),
    ]
    # Legend header
    leg_hdr_labels = ["Maturity Tier", "Contract Pharmacies", "Est. Current Capture", "Incremental Capture"]
    for ci, lbl in enumerate(leg_hdr_labels, start=1):
        header_style(ws, legend_start, ci, lbl, bg=NAVY)
    ws.row_dimensions[legend_start].height = 20
    for leg_idx, (tier_name, pharm, cur_cap, incr_cap) in enumerate(legend_data, start=legend_start + 1):
        bg_hex, fg_hex = MATURITY_COLORS[tier_name]
        for ci, val in enumerate([tier_name, pharm, cur_cap, incr_cap], start=1):
            cell = ws.cell(row=leg_idx, column=ci, value=val)
            cell.fill = make_fill(bg_hex)
            cell.font = Font(bold=(ci == 1), color=fg_hex, name="Calibri", size=10)
            cell.alignment = Alignment(horizontal="center" if ci > 1 else "left", vertical="center")
            cell.border = make_border()
        ws.row_dimensions[leg_idx].height = 16

    return ws


# ── Tab 2: Market Leaders ─────────────────────────────────────────────────────

def write_market_leaders_tab(wb, df, year):
    ws = wb.create_sheet("Market Leaders")
    ws.sheet_view.showGridLines = False

    ws.row_dimensions[1].height = 28
    tc = ws.cell(row=1, column=1,
                 value=f"340B Specialty Rx Market Leaders  |  {year} CMS Part D Data  |  {REPORT_DATE}")
    tc.font = Font(bold=True, color=NAVY, size=14, name="Calibri")
    tc.fill = make_fill(LIGHTER)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(df.columns))

    ws.row_dimensions[2].height = 36
    header_bg = {
        "Rank": NAVY, "Health System": NAVY, "State": NAVY,
        "Size Tier": TEAL, "Teaching": TEAL, "CAH": TEAL, "Ownership": TEAL,
        "Prescribers": GOLD, "Specialty Drugs": GOLD,
        "Specialty Spend ($M)": GOLD,
        "Est 340B Savings ($M)": GREEN,
        "Contract Conservative ($M)": GREEN,
        "Contract Base ($M)": GREEN,
        "Contract Aggressive ($M)": GREEN,
        "Priority Score": NAVY,
        "Pipeline Tier": NAVY,
    }
    for col_idx, col_name in enumerate(df.columns, start=1):
        bg = header_bg.get(col_name, NAVY)
        header_style(ws, 2, col_idx, col_name, bg=bg)

    num_fmt = {
        "Specialty Spend ($M)":       '#,##0.00',
        "Est 340B Savings ($M)":      '#,##0.00',
        "Contract Conservative ($M)": '#,##0.000',
        "Contract Base ($M)":         '#,##0.000',
        "Contract Aggressive ($M)":   '#,##0.000',
        "Priority Score":             '0.0',
        "Prescribers":                '#,##0',
        "Specialty Drugs":            '#,##0',
    }
    tier_fills = {t: make_fill(c) for t, c in TIER_COLORS.items()}

    for row_idx, (_, row_data) in enumerate(df.iterrows(), start=3):
        bg = LIGHTER if row_idx % 2 == 0 else WHITE
        ws.row_dimensions[row_idx].height = 16
        tier = row_data.get("Pipeline Tier", "")
        for col_idx, col_name in enumerate(df.columns, start=1):
            val  = row_data[col_name]
            fmt  = num_fmt.get(col_name)
            algn = "right" if fmt else "center" if col_name in ("Rank", "State", "Teaching", "CAH") else "left"
            cell = data_style(ws, row_idx, col_idx, val, bg=bg, fmt=fmt, align=algn)
            if col_name == "Pipeline Tier" and tier in tier_fills:
                cell.fill = tier_fills[tier]
                cell.font = Font(bold=True, color=WHITE, name="Calibri", size=10)
                cell.alignment = Alignment(horizontal="center", vertical="center")

    col_letters = {df.columns[i]: get_column_letter(i+1) for i in range(len(df.columns))}
    widths = {
        col_letters["Rank"]: 6,
        col_letters["Health System"]: 42,
        col_letters["State"]: 7,
        col_letters["Size Tier"]: 22,
        col_letters["Teaching"]: 9,
        col_letters["CAH"]: 7,
        col_letters["Ownership"]: 14,
        col_letters["Prescribers"]: 13,
        col_letters["Specialty Drugs"]: 15,
        col_letters["Specialty Spend ($M)"]: 18,
        col_letters["Est 340B Savings ($M)"]: 18,
        col_letters["Contract Conservative ($M)"]: 20,
        col_letters["Contract Base ($M)"]: 18,
        col_letters["Contract Aggressive ($M)"]: 20,
        col_letters["Priority Score"]: 14,
        col_letters["Pipeline Tier"]: 24,
    }
    set_col_widths(ws, widths)
    freeze_and_filter(ws, freeze_row=3, freeze_col=3)
    return ws


# ── Tab 2: LDD Opportunity ────────────────────────────────────────────────────

def write_ldd_tab(wb, df, year):
    ws = wb.create_sheet("LDD Opportunity")
    ws.sheet_view.showGridLines = False

    ws.row_dimensions[1].height = 28
    tc = ws.cell(row=1, column=1,
                 value=f"LDD / Oral Oncology Opportunity by Health System  |  {year} CMS Part D Data  |  {REPORT_DATE}")
    tc.font = Font(bold=True, color=NAVY, size=14, name="Calibri")
    tc.fill = make_fill(LIGHTER)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(df.columns))

    ws.row_dimensions[2].height = 36
    header_bgs = {
        "Health System": NAVY, "State": NAVY, "System Type": NAVY,
        "Prescribers": TEAL,
        "Tier A Spend ($M)": RED_H,
        "Tier B Spend ($M)": "ED7D31",
        "Total LDD Spend ($M)": NAVY,
        "Oral Onco Spend ($M)": RED_H,
        "High Value Spend ($M)": "7030A0",
        "LDD % of Specialty": GOLD,
        "Total Specialty Spend ($M)": TEAL,
    }
    for col_idx, col_name in enumerate(df.columns, start=1):
        bg = header_bgs.get(col_name, NAVY)
        header_style(ws, 2, col_idx, col_name, bg=bg)

    num_fmt = {
        "Tier A Spend ($M)":         '#,##0.00',
        "Tier B Spend ($M)":         '#,##0.00',
        "Total LDD Spend ($M)":      '#,##0.00',
        "Oral Onco Spend ($M)":      '#,##0.00',
        "High Value Spend ($M)":     '#,##0.00',
        "LDD % of Specialty":        '0.0"%"',
        "Total Specialty Spend ($M)":'#,##0.00',
        "Prescribers":               '#,##0',
    }

    for row_idx, (_, row_data) in enumerate(df.iterrows(), start=3):
        bg = LIGHTER if row_idx % 2 == 0 else WHITE
        ws.row_dimensions[row_idx].height = 16
        for col_idx, col_name in enumerate(df.columns, start=1):
            val  = row_data[col_name]
            fmt  = num_fmt.get(col_name)
            algn = "right" if fmt else "center" if col_name in ("State",) else "left"
            data_style(ws, row_idx, col_idx, val, bg=bg, fmt=fmt, align=algn)

    col_letters = {df.columns[i]: get_column_letter(i+1) for i in range(len(df.columns))}
    widths = {
        col_letters["Health System"]: 42,
        col_letters["State"]: 7,
        col_letters["System Type"]: 18,
        col_letters["Prescribers"]: 13,
        col_letters["Tier A Spend ($M)"]: 16,
        col_letters["Tier B Spend ($M)"]: 16,
        col_letters["Total LDD Spend ($M)"]: 18,
        col_letters["Oral Onco Spend ($M)"]: 18,
        col_letters["High Value Spend ($M)"]: 18,
        col_letters["LDD % of Specialty"]: 16,
        col_letters["Total Specialty Spend ($M)"]: 22,
    }
    set_col_widths(ws, widths)
    freeze_and_filter(ws, freeze_row=3, freeze_col=3)
    return ws


# ── Tab 3: Top Drugs ──────────────────────────────────────────────────────────

def write_drugs_tab(wb, df, year):
    ws = wb.create_sheet("Top Drugs")
    ws.sheet_view.showGridLines = False

    ws.row_dimensions[1].height = 28
    tc = ws.cell(row=1, column=1,
                 value=f"Tier A/B Specialty Drugs by Health System (>= $0.5M spend)  |  {year} CMS Part D Data  |  {REPORT_DATE}")
    tc.font = Font(bold=True, color=NAVY, size=14, name="Calibri")
    tc.fill = make_fill(LIGHTER)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(df.columns))

    ws.row_dimensions[2].height = 36
    for col_idx, col_name in enumerate(df.columns, start=1):
        header_style(ws, 2, col_idx, col_name, bg=NAVY)

    num_fmt = {
        "Avg Cost/Claim ($)": '#,##0',
        "Total Spend ($M)":   '#,##0.000',
        "Total Claims":       '#,##0',
        "Prescribers":        '#,##0',
    }
    drug_tier_fills = {t: make_fill(c) for t, c in DRUG_TIER_COLORS.items()}

    for row_idx, (_, row_data) in enumerate(df.iterrows(), start=3):
        bg = LIGHTER if row_idx % 2 == 0 else WHITE
        ws.row_dimensions[row_idx].height = 16
        drug_tier = str(row_data.get("Drug Tier", ""))
        for col_idx, col_name in enumerate(df.columns, start=1):
            val  = row_data[col_name]
            fmt  = num_fmt.get(col_name)
            algn = "right" if fmt else "center" if col_name in ("State",) else "left"
            cell = data_style(ws, row_idx, col_idx, val, bg=bg, fmt=fmt, align=algn)
            if col_name == "Drug Tier" and drug_tier in drug_tier_fills:
                cell.fill = drug_tier_fills[drug_tier]
                cell.font = Font(bold=True, color=WHITE, name="Calibri", size=10)
                cell.alignment = Alignment(horizontal="center", vertical="center")

    col_letters = {df.columns[i]: get_column_letter(i+1) for i in range(len(df.columns))}
    widths = {
        col_letters["Health System"]: 42,
        col_letters["State"]: 7,
        col_letters["Drug Tier"]: 32,
        col_letters["Generic Name"]: 28,
        col_letters["Brand Name"]: 18,
        col_letters["VA Class"]: 30,
        col_letters["Avg Cost/Claim ($)"]: 16,
        col_letters["Total Spend ($M)"]: 16,
        col_letters["Total Claims"]: 14,
        col_letters["Prescribers"]: 13,
    }
    set_col_widths(ws, widths)
    freeze_and_filter(ws, freeze_row=3, freeze_col=4)
    return ws


# ── Tab 4: Medicaid TAM ───────────────────────────────────────────────────────

def write_medicaid_tab(wb, df, year):
    ws = wb.create_sheet("Medicaid-Expanded TAM")
    ws.sheet_view.showGridLines = False

    ws.row_dimensions[1].height = 28
    tc = ws.cell(row=1, column=1,
                 value=f"Medicare + Medicaid Expanded TAM by Health System  |  {year} CMS Part D Data  |  {REPORT_DATE}")
    tc.font = Font(bold=True, color=NAVY, size=14, name="Calibri")
    tc.fill = make_fill(LIGHTER)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(df.columns))

    ws.row_dimensions[2].height = 36
    header_bgs = {
        "Health System": NAVY, "State": NAVY, "Size Tier": NAVY, "Teaching": NAVY,
        "Medicare Specialty ($M)":    TEAL,
        "Medicaid Multiplier":        GOLD,
        "Medicaid Specialty ($M)":    GOLD,
        "Total Expanded Spend ($M)":  "375623",
        "Medicare-Only Contract ($M)": TEAL,
        "Expanded Contract ($M)":     "375623",
        "Priority Score":             NAVY,
    }
    for col_idx, col_name in enumerate(df.columns, start=1):
        bg = header_bgs.get(col_name, NAVY)
        header_style(ws, 2, col_idx, col_name, bg=bg)

    num_fmt = {
        "Medicare Specialty ($M)":    '#,##0.00',
        "Medicaid Multiplier":        '0.00"x"',
        "Medicaid Specialty ($M)":    '#,##0.00',
        "Total Expanded Spend ($M)":  '#,##0.00',
        "Medicare-Only Contract ($M)":'#,##0.000',
        "Expanded Contract ($M)":     '#,##0.000',
        "Priority Score":             '0.0',
    }

    for row_idx, (_, row_data) in enumerate(df.iterrows(), start=3):
        bg = LIGHTER if row_idx % 2 == 0 else WHITE
        ws.row_dimensions[row_idx].height = 16
        for col_idx, col_name in enumerate(df.columns, start=1):
            val  = row_data[col_name]
            fmt  = num_fmt.get(col_name)
            algn = "right" if fmt else "center" if col_name in ("State", "Teaching") else "left"
            data_style(ws, row_idx, col_idx, val, bg=bg, fmt=fmt, align=algn)

    col_letters = {df.columns[i]: get_column_letter(i+1) for i in range(len(df.columns))}
    widths = {
        col_letters["Health System"]: 42,
        col_letters["State"]: 7,
        col_letters["Size Tier"]: 22,
        col_letters["Teaching"]: 10,
        col_letters["Medicare Specialty ($M)"]: 22,
        col_letters["Medicaid Multiplier"]: 18,
        col_letters["Medicaid Specialty ($M)"]: 22,
        col_letters["Total Expanded Spend ($M)"]: 24,
        col_letters["Medicare-Only Contract ($M)"]: 24,
        col_letters["Expanded Contract ($M)"]: 22,
        col_letters["Priority Score"]: 14,
    }
    set_col_widths(ws, widths)
    freeze_and_filter(ws, freeze_row=3, freeze_col=3)
    return ws


# ── Tab 5: Assumptions ────────────────────────────────────────────────────────

def write_assumptions_tab(wb, kpis, year):
    ws = wb.create_sheet("Assumptions & Sources")
    ws.sheet_view.showGridLines = False

    ws.column_dimensions["A"].width = 36
    ws.column_dimensions["B"].width = 22
    ws.column_dimensions["C"].width = 54

    def section_header(row, title):
        cell = ws.cell(row=row, column=1, value=title)
        cell.font = Font(bold=True, color=WHITE, size=12, name="Calibri")
        cell.fill = make_fill(NAVY)
        cell.alignment = Alignment(vertical="center")
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
        ws.row_dimensions[row].height = 22

    def kv(row, key, val, note=""):
        bg = LIGHTER if row % 2 == 0 else WHITE
        c1 = ws.cell(row=row, column=1, value=key)
        c1.fill = make_fill(bg)
        c1.font = Font(bold=True, color="000000", name="Calibri", size=10)
        c1.alignment = Alignment(vertical="center")
        c2 = ws.cell(row=row, column=2, value=val)
        c2.fill = make_fill(bg)
        c2.font = Font(color="000000", name="Calibri", size=10)
        c2.alignment = Alignment(horizontal="center", vertical="center")
        c3 = ws.cell(row=row, column=3, value=note)
        c3.fill = make_fill(bg)
        c3.font = Font(color="595959", name="Calibri", size=10, italic=True)
        c3.alignment = Alignment(vertical="center", wrap_text=True)
        ws.row_dimensions[row].height = 18

    r = 1
    tc = ws.cell(row=r, column=1,
                 value="340B Specialty Rx Opportunity Model — Assumptions & Data Sources")
    tc.font = Font(bold=True, color=NAVY, size=14, name="Calibri")
    tc.fill = make_fill(LIGHTER)
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
    ws.row_dimensions[r].height = 30
    r += 1

    dr = ws.cell(row=r, column=1, value=f"Report generated: {REPORT_DATE}  |  Data year: {year}")
    dr.font = Font(italic=True, color="595959", name="Calibri", size=10)
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
    r += 2

    section_header(r, f"Model Summary (Medicare Part D {year} Only)")
    r += 1
    kv(r, "340B Health Systems",     f"{kpis['total_systems']:,}",
       "Systems with specialty Rx prescribers matched to 340B entities"); r += 1
    kv(r, "Total Specialty Rx Pool", f"${kpis['part_d_spend_m']:,.0f}M",
       f"Part D specialty drug spend by 340B-affiliated prescribers ({year})"); r += 1
    kv(r, "Est. 340B Savings",       f"${kpis['savings_m']:,.0f}M",
       "At 30% capture rate x 25% blended discount"); r += 1
    kv(r, "Est. Contract Value",     f"${kpis['contract_m']:,.1f}M/yr",
       "At 15% consulting fee on annual 340B savings"); r += 1
    kv(r, "Tier 1 Systems",          f"{kpis['tier1_systems']:,}",
       "Priority score >= 75; highest-value targets"); r += 1
    r += 1

    section_header(r, "Model Summary (Medicaid-Expanded)")
    r += 1
    kv(r, "Expanded Contract Value",  f"${kpis['expanded_contract_m']:,.1f}M/yr",
       "Includes Medicaid specialty Rx estimated via state enrollment ratios"); r += 1
    kv(r, "LDD Proxy Spend",          f"${kpis['ldd_spend_m']:,.0f}M",
       "Limited Distribution Drug spend (class-based or >$5K/claim)"); r += 1
    kv(r, "Oral Oncology Spend",      f"${kpis['oral_onco_spend_m']:,.0f}M",
       "Antineoplastic agents in Part D (oral route by definition)"); r += 1
    r += 1

    section_header(r, "Opportunity Model Parameters")
    r += 1
    kv(r, "Capture Rate (Base)",    "30%",  "Share of specialty Rx that can realistically be internalized"); r += 1
    kv(r, "340B Discount Rate",     "25%",  "Blended 340B savings across specialty drug classes"); r += 1
    kv(r, "Consulting Fee",         "15%",  "Managed-services fee on incremental 340B benefit"); r += 1
    kv(r, "Conservative Scenario",  "20% capture, 20% discount", "Lower-bound estimate"); r += 1
    kv(r, "Aggressive Scenario",    "50% capture, 35% discount", "Upper-bound estimate"); r += 1
    r += 1

    section_header(r, "Drug Flag Thresholds")
    r += 1
    kv(r, "LDD Proxy",          ">$5,000/claim OR specialty VA class",
       "ANTINEOPLASTIC, IMMUNOLOGICAL, IMMUNE SUPPRESSANTS, ANTIVIRALS, CV AGENTS OTHER"); r += 1
    kv(r, "Oral Oncology",      "VA class = ANTINEOPLASTIC",
       "Part D covers oral drugs only — any antineoplastic = oral chemo"); r += 1
    kv(r, "High-Value Drug",    ">$10,000/claim",
       "Orphan/rare disease agents with maximum 340B savings per fill"); r += 1
    kv(r, "Tier A",             "Oral onco OR (LDD AND >$10K/claim)", "Highest-priority capture target"); r += 1
    kv(r, "Tier B",             "LDD proxy (not Tier A)",             "High-value LDD opportunity"); r += 1
    kv(r, "Tier C",             ">$1,000/claim (not LDD)",            "Specialty cost threshold"); r += 1
    r += 1

    section_header(r, "Data Sources")
    r += 1
    kv(r, "CMS Part D Prescribing", f"{year} (Part D by Drug file)",
       "part_d_by_drug table; prescriber x drug level"); r += 1
    kv(r, "340B OPAIS",             "Current active entities",    "covered_entities_340b (HRSA public file)"); r += 1
    kv(r, "CMS DAC Affiliations",   "2023 Q4 release",            "hospital_affiliations; NPI -> health system mapping"); r += 1
    kv(r, "CMS HCRIS",              "FY2023 Form 2552-10",        "Net patient revenue, beds, teaching status (ALPHA file)"); r += 1
    kv(r, "CMS Hospital Info",      "2023 release",               "hospital_characteristics; type, ownership, ratings"); r += 1
    kv(r, "Medicaid Enrollment",    "CMS FY2023 highlights",      "State Medicaid+CHIP / Part D enrollment ratios"); r += 1
    kv(r, "RxNorm / VA Drug Class", "NLM drug_atc_class mapping", "VA therapeutic class and ATC codes per generic name"); r += 1

    return ws


# ── Tab 6 (2023 only): Year-over-Year Trend ───────────────────────────────────

def write_trend_tab(wb, df_kpis, df_systems):
    """Year-over-Year Trend tab — KPI table, bar charts, top 10 system comparison."""
    ws = wb.create_sheet("Year-over-Year Trend")
    ws.sheet_view.showGridLines = False

    # Column widths
    ws.column_dimensions["A"].width = 42   # Health system / Year
    ws.column_dimensions["B"].width = 16   # 340B Systems
    ws.column_dimensions["C"].width = 20   # Specialty Spend ($M)
    ws.column_dimensions["D"].width = 16   # LDD Spend ($M)
    ws.column_dimensions["E"].width = 16   # Oral Onco ($M)
    ws.column_dimensions["F"].width = 16   # Contract ($M)
    ws.column_dimensions["G"].width = 4    # spacer
    ws.column_dimensions["H"].width = 40   # charts region
    ws.column_dimensions["I"].width = 40

    # ── Title ─────────────────────────────────────────────────────────────────
    r = 1
    ws.row_dimensions[r].height = 28
    tc = ws.cell(row=r, column=1,
                 value=f"Year-over-Year Specialty Rx Trend  |  2021 → 2022 → 2023  |  {REPORT_DATE}")
    tc.font = Font(bold=True, color=NAVY, size=14, name="Calibri")
    tc.fill = make_fill(LIGHTER)
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
    r += 1

    ws.row_dimensions[r].height = 8  # spacer
    r += 1

    # ── Section 1: National KPI summary ──────────────────────────────────────
    sec_r = r
    sec_cell = ws.cell(row=r, column=1, value="National KPI Summary by Year")
    sec_cell.font = Font(bold=True, color=WHITE, size=12, name="Calibri")
    sec_cell.fill = make_fill(NAVY)
    sec_cell.alignment = Alignment(vertical="center")
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
    ws.row_dimensions[r].height = 22
    r += 1

    # Header row
    kpi_headers = [
        ("Year", NAVY), ("340B Systems", TEAL),
        ("Specialty Spend ($M)", GOLD), ("LDD Spend ($M)", RED_H),
        ("Oral Onco ($M)", RED_H), ("Est. Contract ($M)", GREEN),
    ]
    ws.row_dimensions[r].height = 30
    for ci, (label, bg) in enumerate(kpi_headers, start=1):
        header_style(ws, r, ci, label, bg=bg)
    kpi_hdr_row = r
    r += 1

    # KPI data rows
    kpi_data_start = r
    kpi_num_fmt = {
        2: '#,##0', 3: '#,##0.0', 4: '#,##0.0', 5: '#,##0.0', 6: '#,##0.0'
    }

    years_in_data = []
    if not df_kpis.empty:
        for _, row_data in df_kpis.iterrows():
            yr = int(row_data.get("data_year", 0))
            years_in_data.append(yr)
            bg = LIGHTER if r % 2 == 0 else WHITE
            ws.row_dimensions[r].height = 18
            vals = [
                yr,
                row_data.get("systems", ""),
                row_data.get("specialty_spend_m", ""),
                row_data.get("ldd_spend_m", ""),
                row_data.get("oral_onco_spend_m", ""),
                row_data.get("est_contract_value_m", ""),
            ]
            for ci, val in enumerate(vals, start=1):
                cell = data_style(ws, r, ci, val, bg=bg,
                                  fmt=kpi_num_fmt.get(ci), align="right" if ci > 1 else "center")
            r += 1
    kpi_data_end = r - 1

    r += 1  # spacer

    # ── Bar charts (placed to the right of KPI table, columns H-I) ───────────
    if kpi_data_start <= kpi_data_end and len(years_in_data) > 0:
        # Chart 1: Specialty Spend ($M) by year
        chart1 = BarChart()
        chart1.type  = "col"
        chart1.title = "National Specialty Spend ($M) by Year"
        chart1.y_axis.title = "Spend ($M)"
        chart1.x_axis.title = "Data Year"
        chart1.grouping = "clustered"
        chart1.width  = 14
        chart1.height = 10

        data_ref1  = Reference(ws, min_col=3, max_col=3,
                               min_row=kpi_hdr_row, max_row=kpi_data_end)
        cats_ref   = Reference(ws, min_col=1, max_col=1,
                               min_row=kpi_data_start, max_row=kpi_data_end)
        chart1.add_data(data_ref1, titles_from_data=True)
        chart1.set_categories(cats_ref)
        ws.add_chart(chart1, "H3")

        # Chart 2: LDD Spend ($M) by year
        chart2 = BarChart()
        chart2.type  = "col"
        chart2.title = "LDD / Oral Onco Spend ($M) by Year"
        chart2.y_axis.title = "Spend ($M)"
        chart2.x_axis.title = "Data Year"
        chart2.grouping = "clustered"
        chart2.width  = 14
        chart2.height = 10

        data_ref2a = Reference(ws, min_col=4, max_col=4,
                               min_row=kpi_hdr_row, max_row=kpi_data_end)
        data_ref2b = Reference(ws, min_col=5, max_col=5,
                               min_row=kpi_hdr_row, max_row=kpi_data_end)
        chart2.add_data(data_ref2a, titles_from_data=True)
        chart2.add_data(data_ref2b, titles_from_data=True)
        chart2.set_categories(cats_ref)
        ws.add_chart(chart2, "H20")

    # ── Section 2: Top 10 systems pivot ───────────────────────────────────────
    r = max(r, 37)  # ensure we're below charts

    sec2_cell = ws.cell(row=r, column=1,
                        value="Top 10 Systems by 2023 Specialty Spend — Year-over-Year")
    sec2_cell.font = Font(bold=True, color=WHITE, size=12, name="Calibri")
    sec2_cell.fill = make_fill(NAVY)
    sec2_cell.alignment = Alignment(vertical="center")
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
    ws.row_dimensions[r].height = 22
    r += 1

    if not df_systems.empty:
        # Pivot: system → year columns
        pivot = df_systems.pivot_table(
            index="affiliated_health_system",
            columns="data_year",
            values="specialty_spend_m",
            aggfunc="sum"
        ).reset_index()
        # Sort by most-recent available year
        avail_years = sorted([c for c in pivot.columns if isinstance(c, int)])
        if avail_years:
            pivot = pivot.sort_values(avail_years[-1], ascending=False).head(10)

        # Compute YoY change columns
        if 2021 in pivot.columns and 2022 in pivot.columns:
            pivot["21→22 Δ ($M)"] = (pivot[2022] - pivot[2021]).round(2)
        if 2022 in pivot.columns and 2023 in pivot.columns:
            pivot["22→23 Δ ($M)"] = (pivot[2023] - pivot[2022]).round(2)

        # Header row
        col_map = {"affiliated_health_system": "Health System"}
        for y in avail_years:
            col_map[y] = f"{y} ($M)"
        for extra in ["21→22 Δ ($M)", "22→23 Δ ($M)"]:
            if extra in pivot.columns:
                col_map[extra] = extra

        ws.row_dimensions[r].height = 30
        display_cols = (["affiliated_health_system"]
                        + avail_years
                        + [c for c in ["21→22 Δ ($M)", "22→23 Δ ($M)"] if c in pivot.columns])
        for ci, col in enumerate(display_cols, start=1):
            lbl = col_map.get(col, str(col))
            header_style(ws, r, ci, lbl, bg=NAVY if ci == 1 else TEAL)
        r += 1

        # Data rows
        for _, row_data in pivot.iterrows():
            bg = LIGHTER if r % 2 == 0 else WHITE
            ws.row_dimensions[r].height = 16
            for ci, col in enumerate(display_cols, start=1):
                val = row_data[col]
                if ci == 1:
                    data_style(ws, r, ci, val, bg=bg, align="left")
                else:
                    # Colour positive/negative delta
                    if isinstance(val, float) and col in ["21→22 Δ ($M)", "22→23 Δ ($M)"]:
                        delta_bg = "E2EFDA" if val >= 0 else "FFE0E0"
                        cell = data_style(ws, r, ci, val, bg=delta_bg,
                                          fmt='+#,##0.00;-#,##0.00;0.00', align="right")
                    else:
                        data_style(ws, r, ci, val, bg=bg, fmt='#,##0.00', align="right")
            r += 1

    return ws


# ── Tab 6 / 7: Data Dictionary & Methodology ─────────────────────────────────

def write_data_dictionary_tab(wb, kpis, year):
    ws = wb.create_sheet("Data Dictionary & Methodology")
    ws.sheet_view.showGridLines = False

    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 28
    ws.column_dimensions["C"].width = 52
    ws.column_dimensions["D"].width = 42

    row_bg = [WHITE, LIGHTER]

    def title_row(r, text_val):
        cell = ws.cell(row=r, column=1, value=text_val)
        cell.font = Font(bold=True, color=WHITE, size=15, name="Calibri")
        cell.fill = make_fill(NAVY)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
        ws.row_dimensions[r].height = 30

    def section_hdr(r, text_val, bg=TEAL):
        for c in range(1, 5):
            cell = ws.cell(row=r, column=c)
            cell.fill = make_fill(bg)
            cell.border = make_border()
        cell = ws.cell(row=r, column=1, value=text_val)
        cell.font = Font(bold=True, color=WHITE, size=11, name="Calibri")
        cell.alignment = Alignment(vertical="center")
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
        ws.row_dimensions[r].height = 22

    def col_hdr(r, labels):
        for c, label in enumerate(labels, start=1):
            cell = ws.cell(row=r, column=c, value=label)
            cell.fill = make_fill(NAVY)
            cell.font = Font(bold=True, color=WHITE, size=10, name="Calibri")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = make_border()
        ws.row_dimensions[r].height = 20

    def row4(r, a, b, c, d, bold_a=False):
        bg = row_bg[r % 2]
        vals = [a, b, c, d]
        for ci, val in enumerate(vals, start=1):
            cell = ws.cell(row=r, column=ci, value=val)
            cell.fill = make_fill(bg)
            cell.font = Font(bold=(bold_a and ci == 1), color="000000", name="Calibri", size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=True,
                                       horizontal="left" if ci != 2 else "center")
            cell.border = make_border()
        ws.row_dimensions[r].height = max(15, min(60, 15 * max(1, len(str(c)) // 50 + 1)))

    def blank(r):
        ws.row_dimensions[r].height = 8

    r = 1
    title_row(r, "340B Specialty Pharmacy Opportunity Model — Data Dictionary & Methodology")
    r += 1
    subtitle = ws.cell(row=r, column=1,
        value=f"Generated {REPORT_DATE}  |  Data vintage: CMS {year} Part D, HCRIS FY2023, DAC 2023 Q4, HRSA OPAIS current")
    subtitle.font = Font(italic=True, color="595959", size=10, name="Calibri")
    subtitle.fill = make_fill(LIGHTER)
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
    ws.row_dimensions[r].height = 16
    r += 1; blank(r); r += 1

    section_hdr(r, "1. MODEL OVERVIEW"); r += 1
    col_hdr(r, ["Topic", "Summary", "Detail", "Implication"]); r += 1
    overview_rows = [
        ("What this model measures",
         "Prescribing leakage opportunity",
         "Identifies specialty Rx written by physicians affiliated with 340B-participating health systems. "
         "When those prescriptions are filled outside the system's specialty pharmacy, the system forgoes "
         "the 340B discount — the 'leakage' we are sizing.",
         "The model shows addressable pool size, not confirmed leakage. Actual fill-location data (ResDAC/CCW) "
         "would show exact leakage; this is the maximum opportunity if all affiliated Rx were internalized."),
        ("Primary data source",
         f"CMS Medicare Part D ({year})",
         f"Prescriber-level specialty drug spend for all Medicare Part D beneficiaries. One row per prescriber "
         "× drug combination per year. Only specialty drugs included (avg cost >$500/claim or specialty VA class).",
         "Part D covers Medicare beneficiaries only (65+, disabled). Medicaid and commercial populations are "
         "estimated via state enrollment multipliers on the Medicaid TAM tab."),
        ("Affiliation mapping",
         "CMS DAC (2023 Q4)",
         "The CMS Doctors and Clinicians (DAC) dataset maps physician NPIs to their group practice and hospital "
         "system. We match DAC hospital system names to HRSA 340B OPAIS entity names to flag 'in-system' prescribers.",
         "Match rate depends on name normalization. Entities with 'd/b/a' suffixes are cleaned before matching."),
        ("Unit of analysis",
         "Health system",
         "One row per unique 340B-participating health system. Systems are defined by HRSA OPAIS entity name.",
         "A single 'system' in this model may represent a large integrated delivery network (e.g., Vanderbilt) "
         "or a single critical access hospital."),
    ]
    for ovr in overview_rows:
        row4(r, *ovr, bold_a=True); r += 1
    blank(r); r += 1

    section_hdr(r, "2. OPPORTUNITY MODEL ASSUMPTIONS & RATIONALE"); r += 1
    col_hdr(r, ["Assumption", "Value (Base)", "Definition & Rationale", "Sensitivity"]); r += 1
    assumptions = [
        ("Capture Rate", "30% (base)\n20% conservative\n50% aggressive",
         "The share of affiliated specialty Rx spend redirectable to the system's specialty pharmacy. "
         "Industry benchmark: Shields Health Solutions reports 25–40% for mature programs.",
         "The single most sensitive assumption. A 10-point change in capture rate moves contract value by ~33%."),
        ("340B Discount Rate", "25% (blended)",
         "Average drug-cost savings when a 340B claim is dispensed via the covered entity's specialty pharmacy. "
         "True 340B discounts vary: HIV antiretrovirals ~50–60%, oncologics ~30–45%, biologics ~20–35%.",
         "Actual discount is drug-specific. Higher-tier LDD drugs tend to carry larger discounts."),
        ("Consulting Fee", "15% of annual 340B savings",
         "Managed-services fee for program design, pharmacy contracting, payer credentialing, compliance. "
         "Industry standard: 12–18% of incremental 340B benefit.",
         "Fee applies to net-new savings above the system's current baseline."),
        ("Medicaid Multiplier", "State-specific (0.5x–2.7x)",
         "Ratio of (Medicaid+CHIP enrollees) / (Part D enrollees) per state from CMS 2023 enrollment data. "
         "Scales the Medicare spend estimate to approximate total Medicare + Medicaid market.",
         "Multiplier applied uniformly to all drugs. Treat expanded TAM as directional."),
        ("Priority Score", "0–100 composite",
         "Weighted composite: 50% specialty spend (log), 20% size tier, 15% teaching status, 15% prescriber breadth.",
         "Tier 1 = score ≥75, Tier 2 = 50–74, Tier 3 = 25–49, Tier 4 = <25."),
    ]
    for a in assumptions:
        row4(r, *a, bold_a=True); r += 1
    blank(r); r += 1

    section_hdr(r, "3. DRUG FLAG DEFINITIONS & TIER LOGIC"); r += 1
    col_hdr(r, ["Flag / Tier", "Criteria", "Clinical Rationale", "340B Relevance"]); r += 1
    drug_flags = [
        ("is_oral_onco (Oral Oncology)", "VA class ILIKE '%ANTINEOPLASTIC%'",
         "Medicare Part D covers ORAL drugs only. Any antineoplastic in Part D = oral chemotherapy.",
         "Oral onco parity laws + 340B capture via specialty pharmacy."),
        ("is_ldd_proxy (Limited Distribution Drug)", ">$5,000/claim OR specialty VA class",
         "LDDs restricted by manufacturers to approved specialty pharmacies. No public list — cost/class proxy.",
         "Highest-value capture: high cost + manufacturer restrictions require specialty pharmacy accreditation."),
        ("is_high_value_drug", ">$10,000/claim",
         "Ultra-high-cost drugs (gene therapies, orphan disease). Each fill generates $2,500–$5,000+ in savings.",
         "Prioritise even if overall volume is low."),
        ("Tier A", "is_oral_onco OR (LDD AND >$10K)", "Oral chemo + ultra-high-cost LDDs.", "Primary capture target."),
        ("Tier B", "LDD proxy (not Tier A)", "HIV antiretrovirals, biologics, transplant agents.", "Second priority."),
        ("Tier C", ">$1,000/claim (not LDD)", "GLP-1 agonists, DOACs, cardiometabolic agents.", "Lower savings per claim but high volume."),
        ("Tier D", "All other specialty Rx", "Below cost/class threshold.", "Aggregate volume may be material."),
    ]
    for df_row in drug_flags:
        row4(r, *df_row, bold_a=True); r += 1
    blank(r); r += 1

    section_hdr(r, "4. COLUMN DICTIONARY — PIPELINE TAB (MATURITY-ADJUSTED)"); r += 1
    col_hdr(r, ["Column Name", "Data Type", "Definition", "Source / Calculation"]); r += 1
    pipeline_maturity_cols = [
        ("Health System", "Text", "340B health system name from CMS DAC affiliation data.",
         "hospital_affiliations.affiliated_health_system"),
        ("Specialty Spend ($M)", "Numeric",
         f"Total Medicare Part D {year} drug cost for specialty drugs by affiliated prescribers.",
         f"SUM(total_drug_cost) / 1e6 from v_specialty_rx_opportunity, data_year={year}"),
        ("Maturity Tier", "Category",
         "Program maturity proxy based on active 340B contract pharmacy count. "
         "No Program=0, Early Stage=1-2, Developing=3-7, Established=8-19, Mature=20+.",
         "CASE on COUNT(DISTINCT cp.pharmacy_id) via covered_entities_340b -> contract_pharmacies_340b"),
        ("Contract Pharmacies", "Integer",
         "Count of active contract pharmacies registered under covered entities affiliated with the system.",
         "COUNT(DISTINCT cp.pharmacy_id) via covered_entities_340b -> contract_pharmacies_340b, grouped by entity_name"),
        ("Est. Current Capture %", "Numeric",
         "Estimated % of specialty spend currently captured by the system's specialty pharmacy. "
         "Derived from maturity tier: No Program=2%, Early Stage=8%, Developing=15%, Established=22%, Mature=32%.",
         "COALESCE(m.est_current_capture, 0.02) * 100"),
        ("Incremental Capture %", "Numeric",
         "Gap between the 30% target capture rate and estimated current capture. Floored at 0% for Mature systems.",
         "GREATEST(0, 0.30 - est_current_capture) * 100"),
        ("Pipeline Contract Value ($M)", "Numeric",
         "Incremental annual contract value = Specialty Spend x Incremental Capture% x 25% discount x 15% fee. "
         "Mature systems show $0 (at or above target capture). Tab sorted by this column descending.",
         "Specialty Spend x GREATEST(0, 0.30 - est_current_capture) x 0.25 x 0.15"),
        ("Full Capture Contract Value ($M)", "Numeric",
         "Theoretical contract value assuming flat 30% capture regardless of current program status (reference only).",
         "Specialty Spend x 0.30 x 0.25 x 0.15"),
    ]
    for pc in pipeline_maturity_cols:
        row4(r, *pc, bold_a=True); r += 1
    blank(r); r += 1

    section_hdr(r, "4b. COLUMN DICTIONARY — MARKET LEADERS TAB"); r += 1
    col_hdr(r, ["Column Name", "Data Type", "Definition", "Source / Calculation"]); r += 1
    pipeline_cols = [
        ("Rank", "Integer", "System rank ordered by priority score then specialty spend.",
         "RANK() OVER (ORDER BY priority_score DESC, specialty_spend_m DESC)"),
        ("Health System", "Text", "340B covered entity name from HRSA OPAIS.",
         "covered_entities_340b.entity_name (normalized)"),
        ("Specialty Spend ($M)", "Numeric",
         f"Total Medicare Part D {year} drug cost for specialty drugs by affiliated prescribers.",
         f"SUM(tot_drug_cst) / 1e6 from CMS Part D {year}, specialty drugs only"),
        ("Contract Base ($M)", "Numeric",
         "Base-case annual contract value = Spend x 30% capture x 25% discount x 15% fee.",
         "specialty_spend_m x 0.30 x 0.25 x 0.15"),
        ("Priority Score", "Numeric 0-100",
         "Composite: 50% spend (log), 20% size tier, 15% teaching, 15% prescriber breadth.",
         "LEAST(100, weighted_sum)"),
        ("Pipeline Tier", "Category",
         "Tier 1 >=75, Tier 2 50-74, Tier 3 25-49, Tier 4 <25.",
         "CASE WHEN priority_score >= 75 THEN 'Tier 1' ..."),
    ]
    for pc in pipeline_cols:
        row4(r, *pc, bold_a=True); r += 1
    blank(r); r += 1

    section_hdr(r, "5. KNOWN LIMITATIONS", bg=GOLD); r += 1
    col_hdr(r, ["Limitation", "Direction of Bias", "Impact", "How to Address"]); r += 1
    limitations = [
        (f"Part D {year} vintage", "Understates opportunity" if year < 2023 else "Current",
         "Drug prices/volumes have grown 20–30% since 2021. GLP-1 agonists not at current volumes.",
         "Apply ~20% growth adjustment for 2021 data; use 2023 data for current estimates."),
        ("Medicare beneficiaries only", "Understates opportunity",
         "Medicaid, commercial, and uninsured excluded. Medicaid tab provides directional expansion.",
         "Medicaid Multiplier tab + state SDUD for precision."),
        ("Name-match affiliation", "Understates opportunity",
         "Only prescribers matchable from CMS DAC to 340B entity names counted as in-system.",
         "Supplement with NPI rosters from health system credentialing."),
        ("No confirmed fill location", "May overstate opportunity",
         "Measures prescriptions WRITTEN, not where FILLED. Some may already fill in-system.",
         "ResDAC/CCW claim-level data or specialty pharmacy dispense records."),
        ("LDD proxy (not exact list)", "Directionally correct",
         "No public LDD list. Cost threshold + VA class proxy captures most LDDs.",
         "Cross-reference with manufacturer specialty pharmacy locator tools."),
    ]
    for lim in limitations:
        row4(r, *lim, bold_a=True); r += 1

    return ws


# ── Build Excel workbook ──────────────────────────────────────────────────────

def build_excel(engine, out_path, year=2023):
    """Build Excel report for the specified data year."""
    print(f"Querying {year} data...")
    with engine.connect() as conn:
        has_dy = check_data_year_exists(conn)
        if year != 2023 and not has_dy:
            print(f"  WARNING: data_year column not found. Run load_part_d_multiyear.py first.")
            print(f"  Falling back to 2023 views.")
            year = 2023

        df_pipeline          = q_pipeline(conn, year)
        df_pipeline_maturity = q_pipeline_maturity(conn, year)
        df_ldd      = q_ldd(conn, year)
        df_drugs    = q_top_drugs(conn, year)
        df_medicaid = q_medicaid(conn, year)
        kpis        = q_summary(conn, year)

        # Trend data (2023 report only; requires trend views)
        df_trend_kpis    = pd.DataFrame()
        df_trend_systems = pd.DataFrame()
        if year == 2023:
            df_trend_kpis    = q_trend_summary(conn)
            df_trend_systems = q_trend_top_systems(conn)

    print(f"  Pipeline (maturity): {len(df_pipeline_maturity):,} systems")
    print(f"  Pipeline (leaders):  {len(df_pipeline):,} systems")
    print(f"  LDD:                 {len(df_ldd):,} systems")
    print(f"  Top Drugs:           {len(df_drugs):,} drug-system rows")
    print(f"  Medicaid:            {len(df_medicaid):,} systems")
    if year == 2023 and not df_trend_kpis.empty:
        print(f"  Trend KPIs:          {len(df_trend_kpis)} years")

    print(f"Building Excel workbook for {year}...")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    # Tab order: Pipeline (maturity), Market Leaders, LDD, Top Drugs, Medicaid, Assumptions
    #            [2023: Trend], Data Dictionary
    write_pipeline_tab(wb, df_pipeline_maturity, year)       # tab 1 - maturity-adjusted
    write_market_leaders_tab(wb, df_pipeline, year)          # tab 2 - spend-ranked (was Pipeline)
    write_ldd_tab(wb, df_ldd, year)
    write_drugs_tab(wb, df_drugs, year)
    write_medicaid_tab(wb, df_medicaid, year)
    write_assumptions_tab(wb, kpis, year)

    # Trend tab — 2023 only, inserted before Data Dictionary
    if year == 2023 and not df_trend_kpis.empty:
        write_trend_tab(wb, df_trend_kpis, df_trend_systems)

    write_data_dictionary_tab(wb, kpis, year)

    # Tab colours
    TAB_COLORS = {
        "Pipeline":                      "1F3864",
        "Market Leaders":                "2E75B6",
        "LDD Opportunity":               "C00000",
        "Top Drugs":                     "ED7D31",
        "Medicaid-Expanded TAM":         "375623",
        "Assumptions & Sources":         "595959",
        "Year-over-Year Trend":          "595959",
        "Data Dictionary & Methodology": "595959",
    }
    for ws in wb.worksheets:
        if ws.title in TAB_COLORS:
            ws.sheet_properties.tabColor = TAB_COLORS[ws.title]

    wb.save(out_path)
    print(f"  Saved: {out_path}")
    return kpis, df_pipeline, df_ldd, df_drugs, df_medicaid


# ── Jupyter notebook ──────────────────────────────────────────────────────────

def build_notebook(engine, out_path, kpis):
    print("Building Jupyter notebook...")
    cells = []

    cells.append(new_markdown_cell(f"""# 340B Specialty Pharmacy Opportunity Analysis
**Generated:** {REPORT_DATE}

Key metrics (2023 CMS Part D data):
- **{kpis['total_systems']:,}** 340B health systems with matched specialty Rx prescribers
- **${kpis['part_d_spend_m']:,.0f}M** Medicare Part D specialty spend pool
- **${kpis['contract_m']:.1f}M/yr** estimated Medicare-only consulting TAM
- **${kpis['expanded_contract_m']:.1f}M/yr** estimated Medicaid-expanded consulting TAM
"""))

    cells.append(new_code_cell("""
import os, matplotlib
matplotlib.use("Agg")  # headless rendering
import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import matplotlib.patches as mpatches
import numpy as np
from sqlalchemy import create_engine, text

ENGINE_URL = "postgresql://postgres:RWB57@localhost:5432/cms_leakage"
engine = create_engine(ENGINE_URL, future=True)
CHART_DIR = os.path.dirname(os.path.abspath("340b_opportunity_analysis.ipynb"))

NAVY  = "#1F3864"; TEAL  = "#2E75B6"; GOLD  = "#C09000"
RED   = "#C00000"; ORANGE= "#ED7D31"; GREEN = "#375623"

plt.rcParams.update({
    "figure.facecolor": "white", "axes.spines.top": False,
    "axes.spines.right": False, "font.family": "sans-serif",
    "axes.titlesize": 13, "axes.labelsize": 11,
})
print(f"Setup complete. Charts will save to: {CHART_DIR}")
"""))

    cells.append(new_markdown_cell("## 1. Total Addressable Market (TAM) Waterfall"))
    cells.append(new_code_cell(f"""
labels = ["Medicare\\nSpecialty Pool", "Est. 340B\\nSavings", "Medicare-Only\\nContract",
          "Medicaid\\nExpansion", "Expanded\\nContract"]
values = [{kpis['part_d_spend_m']:.0f}, {kpis['savings_m']:.0f},
          {kpis['contract_m']:.1f}, {kpis['expanded_contract_m'] - kpis['contract_m']:.1f},
          {kpis['expanded_contract_m']:.1f}]
colors = [TEAL, NAVY, GREEN, GOLD, "#375623"]

fig, ax = plt.subplots(figsize=(11, 5))
bars = ax.bar(labels, values, color=colors, width=0.55, edgecolor="white", linewidth=1.5)
for bar, val in zip(bars, values):
    ax.text(bar.get_x() + bar.get_width()/2, bar.get_height() + 25,
            f"${{val:,.0f}}M", ha="center", va="bottom", fontsize=11, fontweight="bold")
ax.set_ylabel("$M / year", fontsize=11)
ax.set_title("340B Opportunity TAM — Medicare Part D Base + Medicaid Expansion", fontweight="bold", pad=14)
ax.set_ylim(0, max(values) * 1.18)
ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda x, _: f"${{x:,.0f}}M"))
plt.tight_layout()
plt.savefig(os.path.join(CHART_DIR, "chart_tam_waterfall.png"), dpi=150, bbox_inches="tight")
plt.show()
"""))

    cells.append(new_markdown_cell("## 2. Pipeline Tier Distribution"))
    cells.append(new_code_cell("""
with engine.connect() as conn:
    df_tiers = pd.read_sql(text(\"\"\"
        SELECT pipeline_tier,
               COUNT(*) AS systems,
               ROUND(SUM(est_contract_value_m)::numeric, 1) AS contract_m
        FROM v_opportunity_pipeline
        GROUP BY pipeline_tier ORDER BY MIN(rank)
    \"\"\"), conn)

tier_colors = ["#1F3864","#2E75B6","#8EA9C1","#D9E1F2"]
fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 5))
wedges, texts, autotexts = ax1.pie(
    df_tiers["systems"], labels=None, colors=tier_colors, autopct="%1.0f%%",
    startangle=90, pctdistance=0.78, wedgeprops={"linewidth": 2, "edgecolor": "white"})
for at in autotexts:
    at.set_fontsize(10); at.set_color("white"); at.set_fontweight("bold")
circle = plt.Circle((0, 0), 0.55, color="white"); ax1.add_patch(circle)
ax1.set_title("Systems by Pipeline Tier", fontweight="bold")
ax1.legend(df_tiers["pipeline_tier"].str.replace(" - ", "\\n", 1),
           loc="lower center", bbox_to_anchor=(0.5, -0.22), fontsize=8, ncol=2, frameon=False)
bars = ax2.barh(df_tiers["pipeline_tier"].str.split(" - ").str[0],
                df_tiers["contract_m"], color=tier_colors, edgecolor="white", height=0.55)
for bar, val in zip(bars, df_tiers["contract_m"]):
    ax2.text(bar.get_width() + 0.5, bar.get_y() + bar.get_height()/2,
             f"${val:.1f}M", va="center", fontsize=10, fontweight="bold")
ax2.set_xlabel("Est. Contract Value ($M/yr)")
ax2.set_title("Contract Value by Pipeline Tier", fontweight="bold")
ax2.set_xlim(0, df_tiers["contract_m"].max() * 1.25)
plt.tight_layout()
plt.savefig(os.path.join(CHART_DIR, "chart_pipeline_tiers.png"), dpi=150, bbox_inches="tight")
plt.show()
print(df_tiers.to_string(index=False))
"""))

    cells.append(new_markdown_cell("## 3. Top 20 Systems by Expanded Contract Value"))
    cells.append(new_code_cell("""
with engine.connect() as conn:
    df_top = pd.read_sql(text(\"\"\"
        SELECT health_system, state, specialty_spend_m,
               est_contract_value_m, expanded_contract_value_m,
               COALESCE(size_tier, 'Unknown') AS size_tier,
               CASE WHEN is_teaching THEN 'Teaching' ELSE 'Non-teaching' END AS teach
        FROM v_opportunity_medicaid
        ORDER BY expanded_contract_value_m DESC NULLS LAST LIMIT 20
    \"\"\"), conn)

df_top["label"] = df_top.apply(lambda r: f"{r['health_system'][:32]}  ({r['state']})", axis=1)
fig, ax = plt.subplots(figsize=(12, 8))
y = range(len(df_top))
ax.barh(list(y), df_top["specialty_spend_m"], color=TEAL, alpha=0.35, height=0.6, label="Medicare Specialty Spend")
ax.barh(list(y), df_top["expanded_contract_value_m"], color=GREEN, height=0.6, label="Expanded Contract Value")
for i, (_, row) in enumerate(df_top.iterrows()):
    ax.text(row["expanded_contract_value_m"] + 0.2, i,
            f"${row['expanded_contract_value_m']:.3f}M", va="center", fontsize=8.5, fontweight="bold")
ax.set_yticks(list(y)); ax.set_yticklabels(df_top["label"], fontsize=9); ax.invert_yaxis()
ax.set_xlabel("$M / year")
ax.set_title("Top 20 Systems — Expanded Contract Value vs Specialty Spend", fontweight="bold", pad=14)
ax.legend(loc="lower right", frameon=False)
plt.tight_layout()
plt.savefig(os.path.join(CHART_DIR, "chart_top20_systems.png"), dpi=150, bbox_inches="tight")
plt.show()
"""))

    cells.append(new_markdown_cell("## 4. LDD Opportunity by State"))
    cells.append(new_code_cell("""
with engine.connect() as conn:
    df_state = pd.read_sql(text(\"\"\"
        SELECT system_state AS state,
               COUNT(*) AS systems,
               ROUND(SUM(total_ldd_spend_m)::numeric, 1) AS ldd_spend_m,
               ROUND(SUM(oral_onco_spend_m)::numeric, 1) AS oral_onco_m,
               ROUND(SUM(total_specialty_spend_m)::numeric, 1) AS total_specialty_m
        FROM v_ldd_opportunity
        WHERE system_state IS NOT NULL
        GROUP BY system_state ORDER BY ldd_spend_m DESC LIMIT 20
    \"\"\"), conn)

fig, ax = plt.subplots(figsize=(13, 6))
x = range(len(df_state)); width = 0.38
ax.bar([i - width/2 for i in x], df_state["ldd_spend_m"], width=width, color=RED, label="LDD Proxy Spend")
ax.bar([i + width/2 for i in x], df_state["oral_onco_m"], width=width, color=ORANGE, label="Oral Oncology Spend")
ax.set_xticks(list(x)); ax.set_xticklabels(df_state["state"], fontsize=10)
ax.set_ylabel("Spend ($M)")
ax.set_title("Top 20 States — LDD Proxy vs Oral Oncology Spend", fontweight="bold", pad=14)
ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"${v:,.0f}M"))
ax.legend(frameon=False)
plt.tight_layout()
plt.savefig(os.path.join(CHART_DIR, "chart_ldd_by_state.png"), dpi=150, bbox_inches="tight")
plt.show()
"""))

    cells.append(new_markdown_cell("## 5. Drug Tier Spend Breakdown"))
    cells.append(new_code_cell("""
with engine.connect() as conn:
    df_dtiers = pd.read_sql(text(\"\"\"
        SELECT specialty_tier, COUNT(*) AS drugs,
               ROUND(SUM(total_spend::numeric)/1e9, 2) AS spend_b,
               ROUND(AVG(typical_cost_per_claim::numeric), 0) AS avg_cost
        FROM drug_classifications
        GROUP BY specialty_tier ORDER BY spend_b DESC
    \"\"\"), conn)

dtc = {"Tier A - Oral Onco / Ultra-High LDD": "#C00000", "Tier B - LDD/Specialty": "#ED7D31",
       "Tier C - High-Cost Specialty": "#FFC000", "Tier D - Standard Specialty": "#70AD47"}
colors = [dtc.get(t, "#AAAAAA") for t in df_dtiers["specialty_tier"]]
fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5))
ax1.bar(range(len(df_dtiers)), df_dtiers["spend_b"], color=colors, edgecolor="white")
ax1.set_xticks(range(len(df_dtiers)))
ax1.set_xticklabels([t.split(" - ")[0] for t in df_dtiers["specialty_tier"]], fontsize=10)
ax1.set_ylabel("Total Spend ($B)")
ax1.set_title("Drug Tier Spend (All Part D)", fontweight="bold")
for i, (_, r) in enumerate(df_dtiers.iterrows()):
    ax1.text(i, r["spend_b"] + 0.5, f"${r['spend_b']:.1f}B\\n{int(r['drugs'])} drugs",
             ha="center", fontsize=9, fontweight="bold")
ax2.bar(range(len(df_dtiers)), df_dtiers["avg_cost"]/1000, color=colors, edgecolor="white")
ax2.set_xticks(range(len(df_dtiers)))
ax2.set_xticklabels([t.split(" - ")[0] for t in df_dtiers["specialty_tier"]], fontsize=10)
ax2.set_ylabel("Avg Cost per Claim ($K)")
ax2.set_title("Avg Cost per Claim by Tier", fontweight="bold")
for i, (_, r) in enumerate(df_dtiers.iterrows()):
    ax2.text(i, r["avg_cost"]/1000 + 0.5, f"${r['avg_cost']/1000:.0f}K",
             ha="center", fontsize=10, fontweight="bold")
plt.tight_layout()
plt.savefig(os.path.join(CHART_DIR, "chart_drug_tiers.png"), dpi=150, bbox_inches="tight")
plt.show()
print(df_dtiers.to_string(index=False))
"""))

    cells.append(new_markdown_cell("## 6. Top Prescriber Specialties"))
    cells.append(new_code_cell("""
with engine.connect() as conn:
    df_spec = pd.read_sql(text(\"\"\"
        SELECT specialty, COUNT(DISTINCT prescriber_npi) AS prescribers,
               ROUND(SUM(total_drug_cost::numeric)/1e6, 1) AS spend_m,
               ROUND(AVG(avg_cost_per_claim::numeric), 0) AS avg_cost
        FROM v_specialty_rx_opportunity
        WHERE in_340b_system = TRUE AND specialty IS NOT NULL AND data_year = 2023
        GROUP BY specialty ORDER BY spend_m DESC LIMIT 15
    \"\"\"), conn)

fig, ax = plt.subplots(figsize=(13, 5))
ax.barh(df_spec["specialty"][::-1], df_spec["spend_m"][::-1], color=TEAL, height=0.6)
for i, (_, r) in enumerate(df_spec[::-1].iterrows()):
    ax.text(r["spend_m"] + 2, i,
            f"${r['spend_m']:.0f}M  ({int(r['prescribers']):,} prescribers)", va="center", fontsize=9)
ax.set_xlabel("Specialty Rx Spend ($M) — 340B Systems Only")
ax.set_title("Top 15 Prescriber Specialties by Specialty Rx Spend (2023)", fontweight="bold", pad=14)
ax.set_xlim(0, df_spec["spend_m"].max() * 1.4)
plt.tight_layout()
plt.savefig(os.path.join(CHART_DIR, "chart_specialty_breakdown.png"), dpi=150, bbox_inches="tight")
plt.show()
"""))

    cells.append(new_markdown_cell("## 7. Year-over-Year National Specialty Spend Trend"))
    cells.append(new_code_cell("""
try:
    with engine.connect() as conn:
        df_trend = pd.read_sql(text("SELECT * FROM v_trend_summary ORDER BY data_year"), conn)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5))

    ax1.plot(df_trend["data_year"], df_trend["specialty_spend_m"],
             marker="o", color=TEAL, linewidth=2.5, markersize=8, label="Specialty Spend")
    ax1.plot(df_trend["data_year"], df_trend["ldd_spend_m"],
             marker="s", color=RED, linewidth=2.5, markersize=8, label="LDD Spend")
    ax1.plot(df_trend["data_year"], df_trend["oral_onco_spend_m"],
             marker="^", color=ORANGE, linewidth=2.5, markersize=8, label="Oral Onco Spend")
    for _, row in df_trend.iterrows():
        ax1.annotate(f"${row['specialty_spend_m']:,.0f}M",
                     (row["data_year"], row["specialty_spend_m"]),
                     textcoords="offset points", xytext=(0, 10), ha="center", fontsize=9)
    ax1.set_xlabel("Year"); ax1.set_ylabel("Spend ($M)")
    ax1.set_title("National Specialty Rx Trend 2021–2023", fontweight="bold")
    ax1.legend(frameon=False); ax1.set_xticks([2021, 2022, 2023])
    ax1.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"${v:,.0f}M"))

    ax2.bar(df_trend["data_year"] - 0.3, df_trend["ldd_spend_m"], width=0.3, color=RED, label="LDD")
    ax2.bar(df_trend["data_year"],        df_trend["oral_onco_spend_m"], width=0.3, color=ORANGE, label="Oral Onco")
    ax2.bar(df_trend["data_year"] + 0.3,
            df_trend["specialty_spend_m"] - df_trend["ldd_spend_m"], width=0.3, color=TEAL, alpha=0.5, label="Other Specialty")
    ax2.set_xlabel("Year"); ax2.set_ylabel("Spend ($M)")
    ax2.set_title("Spend Breakdown by Tier 2021–2023", fontweight="bold")
    ax2.legend(frameon=False); ax2.set_xticks([2021, 2022, 2023])
    ax2.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"${v:,.0f}M"))

    plt.tight_layout()
    plt.savefig(os.path.join(CHART_DIR, "chart_trend.png"), dpi=150, bbox_inches="tight")
    plt.show()
    print(df_trend.to_string(index=False))
except Exception as e:
    print(f"Trend views not available yet. Run load_part_d_multiyear.py first. ({e})")
"""))

    cells.append(new_markdown_cell("""## 8. Ad-Hoc Query Templates

Use these as starting points for custom analysis:"""))
    cells.append(new_code_cell("""
# --- Tier 1 targets in a specific state ---
STATE = "TX"
with engine.connect() as conn:
    df = pd.read_sql(text(f\"\"\"
        SELECT p.health_system, p.size_tier, p.is_teaching,
               p.specialty_spend_m, p.est_contract_value_m,
               m.expanded_contract_value_m, p.priority_score, p.pipeline_tier
        FROM v_opportunity_pipeline p
        JOIN v_opportunity_medicaid m ON p.health_system = m.health_system
        WHERE p.pipeline_tier = 'Tier 1 - High Priority'
          AND p.state = '{STATE}'
        ORDER BY m.expanded_contract_value_m DESC
    \"\"\"), conn)
print(f"Tier 1 targets in {STATE}:")
print(df.to_string(index=False))
"""))
    cells.append(new_code_cell("""
# --- LDD drugs at a specific system ---
SYSTEM = "VANDERBILT UNIVERSITY MEDICAL CENTER"
with engine.connect() as conn:
    df = pd.read_sql(text(f\"\"\"
        SELECT generic_name, brand_name, specialty_tier,
               ROUND(SUM(total_drug_cost::numeric)/1e6, 3) AS spend_m,
               SUM(total_claims::bigint) AS claims,
               ROUND(AVG(avg_cost_per_claim::numeric), 0) AS avg_cost
        FROM v_specialty_rx_flagged
        WHERE affiliated_health_system ILIKE '%{SYSTEM}%'
          AND is_ldd_proxy = TRUE AND in_340b_system = TRUE
          AND data_year = 2023
        GROUP BY generic_name, brand_name, specialty_tier
        ORDER BY spend_m DESC LIMIT 20
    \"\"\"), conn)
print(f"LDD drugs at {SYSTEM}:")
print(df.to_string(index=False))
"""))

    nb = new_notebook(cells=cells)
    nb.metadata["kernelspec"] = {"display_name": "Python 3", "language": "python", "name": "python3"}
    nb.metadata["language_info"] = {"name": "python", "version": "3.10"}

    with open(out_path, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)
    print(f"  Saved: {out_path}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--year", type=int, default=2023,
        help="Build report for one data year (default: 2023)"
    )
    parser.add_argument(
        "--all-years", action="store_true",
        help="Build reports for all available years: 2021, 2022, 2023"
    )
    parser.add_argument(
        "--notebook-only", action="store_true",
        help="Rebuild notebook only (skip Excel — useful if file is open)"
    )
    args = parser.parse_args()

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    engine = get_engine()

    years = [2021, 2022, 2023] if args.all_years else [args.year]
    nb_path = os.path.join(OUTPUT_DIR, "340b_opportunity_analysis.ipynb")

    if args.notebook_only:
        with engine.connect() as conn:
            kpis = q_summary(conn, 2023)
        build_notebook(engine, nb_path, kpis)
        engine.dispose()
        return

    last_kpis = {}
    for year in years:
        xlsx_path = os.path.join(OUTPUT_DIR, f"340b_opportunity_report_{year}.xlsx")
        print()
        print(f"{'='*60}")
        print(f"Building {year} report -> {xlsx_path}")
        print(f"{'='*60}")
        kpis, *_ = build_excel(engine, xlsx_path, year)
        last_kpis = kpis

        tab_count = 7 if year == 2023 else 6
        print()
        print(f"  {xlsx_path}")
        print(f"    Tab 1: Pipeline         — {kpis['total_systems']:,} ranked systems")
        print(f"    Tab 2: LDD Opportunity  — LDD/oral-onco per system")
        print(f"    Tab 3: Top Drugs        — Tier A/B drugs >= $0.5M spend")
        print(f"    Tab 4: Medicaid TAM     — Medicare + Medicaid expanded")
        print(f"    Tab 5: Assumptions      — Model parameters and data sources")
        if year == 2023:
            print(f"    Tab 6: Year-over-Year Trend — KPI trend + charts + top 10 systems")
        print(f"    Tab {tab_count}: Data Dictionary — Methodology and column definitions")
        print()
        print(f"  Key metrics ({year}):")
        print(f"    Medicare-only TAM:     ${kpis['contract_m']:.1f}M/yr")
        print(f"    Medicaid-expanded TAM: ${kpis['expanded_contract_m']:.1f}M/yr")
        print(f"    LDD proxy spend:       ${kpis['ldd_spend_m']:,.0f}M")
        print(f"    Oral oncology spend:   ${kpis['oral_onco_spend_m']:,.0f}M")

    # Build notebook with 2023 KPIs
    build_notebook(engine, nb_path, last_kpis if last_kpis else q_summary(engine.connect(), 2023))

    engine.dispose()

    print()
    print("=" * 70)
    print(f"Notebook: {nb_path}")
    print("  Run: jupyter notebook output/340b_opportunity_analysis.ipynb")
    print()
    print("All reports complete.")
    print("=" * 70)


if __name__ == "__main__":
    main()
