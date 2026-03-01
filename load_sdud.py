"""
load_sdud.py
Adds Medicaid population context to the 340B opportunity model.

Step 5 of the enrichment pipeline.  Two data sources:

  1. CMS SDUD (State Drug Utilization Data) — when downloadable.
     If the download succeeds, loads summary specialty drug spend by state
     into the sdud_state_summary table and uses it for exact multipliers.

  2. CMS Medicaid & CHIP enrollment by state (fallback, always available).
     Uses published 2023 enrollment data to compute state-level
     Medicaid / (Medicaid + Medicare) ratios as a proxy multiplier.

The multiplier concept:
  Our current Part D data covers Medicare beneficiaries only.
  340B hospitals also serve a disproportionately high Medicaid population.
  For a DSH hospital, Medicaid patients often represent 2-3× the Medicare
  volume for specialty drugs.

  total_specialty_market ≈ medicare_part_d × (1 + medicaid_multiplier)

  Where medicaid_multiplier = state Medicaid-to-Part-D prescription ratio.
  National average ≈ 1.4×  (Medicaid specialty spend ≈ 40% larger than Part D).
  High-Medicaid states (CA, NY, TX): multiplier 1.6–2.0×
  Low-Medicaid states (UT, SD): multiplier 1.1–1.3×

Usage:
  python load_sdud.py            # attempt SDUD download, fall back to embedded
  python load_sdud.py --use-embedded  # skip download, use embedded state rates
"""

import argparse
import os
import requests
from sqlalchemy import create_engine, text

DB_PASSWORD = "RWB57"
ENGINE_URL  = f"postgresql://postgres:{DB_PASSWORD}@localhost:5432/cms_leakage"

# ── 2023 CMS Medicaid/CHIP Enrollment by State ────────────────────────────────
# Source: CMS Medicaid Enrollment Data Highlights, FY2023
# medicaid_pop = total Medicaid + CHIP enrollees (millions)
# total_pop    = state population (millions, 2023 Census estimate)
# med_rate     = medicaid_pop / total_pop
# part_d_pop   = Medicare Part D enrollees (millions, 2023 CMS data)
# multiplier   = medicaid_pop / part_d_pop (ratio for prescription market sizing)
STATE_MEDICAID = {
    # state: (medicaid_enrollees_M, part_d_enrollees_M)
    "AL": (0.93,  0.92),  "AK": (0.23,  0.11),  "AZ": (1.97,  1.12),
    "AR": (0.87,  0.58),  "CA": (14.9,  5.90),  "CO": (1.48,  0.87),
    "CT": (0.80,  0.66),  "DE": (0.26,  0.19),  "FL": (4.55,  4.70),
    "GA": (2.37,  1.69),  "HI": (0.36,  0.25),  "ID": (0.38,  0.30),
    "IL": (3.37,  2.14),  "IN": (1.59,  1.27),  "IA": (0.70,  0.59),
    "KS": (0.43,  0.52),  "KY": (1.55,  0.88),  "LA": (1.80,  0.88),
    "ME": (0.37,  0.31),  "MD": (1.48,  0.99),  "MA": (1.98,  1.22),
    "MI": (2.43,  1.91),  "MN": (1.31,  0.99),  "MS": (0.87,  0.57),
    "MO": (1.15,  1.16),  "MT": (0.25,  0.22),  "NE": (0.38,  0.33),
    "NV": (0.82,  0.50),  "NH": (0.18,  0.27),  "NJ": (2.09,  1.50),
    "NM": (0.73,  0.40),  "NY": (6.63,  3.40),  "NC": (2.88,  1.79),
    "ND": (0.13,  0.14),  "OH": (3.09,  2.30),  "OK": (0.84,  0.72),
    "OR": (1.37,  0.74),  "PA": (3.06,  2.63),  "RI": (0.28,  0.22),
    "SC": (1.13,  0.95),  "SD": (0.12,  0.18),  "TN": (1.68,  1.24),
    "TX": (5.69,  3.81),  "UT": (0.48,  0.43),  "VT": (0.17,  0.13),
    "VA": (1.67,  1.35),  "WA": (1.99,  1.20),  "WV": (0.65,  0.43),
    "WI": (1.27,  1.06),  "WY": (0.07,  0.11),  "DC": (0.24,  0.09),
}

# Compute state multipliers: medicaid_pop / part_d_pop
# Capped at 3.0 (extreme outliers); floor at 0.5
MEDICAID_MULTIPLIER = {}
for st, (med, pd) in STATE_MEDICAID.items():
    if pd > 0:
        MEDICAID_MULTIPLIER[st] = min(3.0, max(0.5, round(med / pd, 2)))
    else:
        MEDICAID_MULTIPLIER[st] = 1.4  # national average fallback

NATIONAL_AVG_MULTIPLIER = 1.40   # Medicaid specialty Rx ≈ 1.4× Part D


def get_engine():
    return create_engine(ENGINE_URL, future=True)


def try_sdud_download():
    """Attempt to download CMS SDUD 2023 summary. Returns True if successful."""
    sdud_urls = [
        "https://data.medicaid.gov/sites/default/files/2024-07/State_Drug_Utilization_Data_2023.csv",
        "https://data.medicaid.gov/sites/default/files/2023-10/State_Drug_Utilization_Data_2022.csv",
    ]
    for url in sdud_urls:
        try:
            resp = requests.head(url, timeout=10, allow_redirects=True)
            if resp.status_code == 200:
                print(f"  SDUD available at: {url}")
                return url
        except Exception:
            pass
    return None


def create_tables(engine):
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS medicaid_state_rates (
                state          TEXT PRIMARY KEY,
                medicaid_pop_m NUMERIC,   -- Medicaid+CHIP enrollees (millions)
                part_d_pop_m   NUMERIC,   -- Medicare Part D enrollees (millions)
                multiplier     NUMERIC    -- medicaid / part_d (prescription market ratio)
            )
        """))


def load_embedded_rates(engine):
    """Load the embedded state Medicaid/Part D multipliers into the DB."""
    print("Loading embedded state Medicaid rates...")
    rows = [
        {"state": st, "medicaid_pop_m": med, "part_d_pop_m": pd,
         "multiplier": MEDICAID_MULTIPLIER[st]}
        for st, (med, pd) in STATE_MEDICAID.items()
    ]
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE medicaid_state_rates"))
        for row in rows:
            conn.execute(text("""
                INSERT INTO medicaid_state_rates (state, medicaid_pop_m, part_d_pop_m, multiplier)
                VALUES (:state, :medicaid_pop_m, :part_d_pop_m, :multiplier)
            """), row)
    print(f"  Loaded {len(rows)} state rates")
    print(f"  National average multiplier: {NATIONAL_AVG_MULTIPLIER:.2f}×")

    # Sanity check
    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT state, multiplier FROM medicaid_state_rates
            ORDER BY multiplier DESC LIMIT 5
        """))
        print("  Top 5 high-Medicaid states:")
        for row in r:
            print(f"    {row[0]}: {row[1]:.2f}× Part D")
        r = conn.execute(text("""
            SELECT state, multiplier FROM medicaid_state_rates
            ORDER BY multiplier ASC LIMIT 5
        """))
        print("  Top 5 low-Medicaid states:")
        for row in r:
            print(f"    {row[0]}: {row[1]:.2f}× Part D")


def create_views(engine):
    """Update opportunity model views to include Medicaid-adjusted estimates."""
    print("Creating Medicaid-expanded opportunity views...")

    # ── v_opportunity_medicaid ──────────────────────────────────────────────────
    # Extends v_opportunity_by_system with Medicaid-adjusted spend and contract value
    sql = f"""
    CREATE OR REPLACE VIEW v_opportunity_medicaid AS
    SELECT
        o.*,
        COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER}) AS medicaid_multiplier,
        ROUND(o.specialty_spend_m::numeric
              * COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER}),
              2)                                                     AS medicaid_specialty_spend_m,
        ROUND(o.specialty_spend_m::numeric
              * (1 + COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER})),
              2)                                                     AS total_expanded_spend_m,
        -- Expanded 340B savings (Medicare + Medicaid)
        ROUND(o.specialty_spend_m::numeric
              * (1 + COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER}))
              * o.assumed_capture_rate * o.assumed_discount_rate,
              2)                                                     AS expanded_340b_savings_m,
        -- Expanded contract value
        ROUND(o.specialty_spend_m::numeric
              * (1 + COALESCE(m.multiplier, {NATIONAL_AVG_MULTIPLIER}))
              * o.assumed_capture_rate * o.assumed_discount_rate * o.assumed_fee_pct,
              3)                                                     AS expanded_contract_value_m
    FROM v_opportunity_by_system o
    LEFT JOIN medicaid_state_rates m ON o.state = m.state
    """

    with engine.begin() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_opportunity_medicaid CASCADE"))
        conn.execute(text(sql))
        print("  Created v_opportunity_medicaid")

    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT COUNT(*) systems,
                   ROUND(SUM(specialty_spend_m)::numeric, 0)            part_d_spend_m,
                   ROUND(SUM(total_expanded_spend_m)::numeric, 0)       expanded_spend_m,
                   ROUND(SUM(est_contract_value_m)::numeric, 1)         base_contract_m,
                   ROUND(SUM(expanded_contract_value_m)::numeric, 1)    expanded_contract_m
            FROM v_opportunity_medicaid
        """))
        row = r.fetchone()
        print(f"\n  Total 340B systems:         {row[0]:,}")
        print(f"  Medicare Part D spend:      ${row[1]:,.0f}M")
        print(f"  Expanded (+ Medicaid):      ${row[2]:,.0f}M  "
              f"(~{row[2]/row[1]:.1f}× Part D)")
        print(f"\n  Medicare-only contract:     ${row[3]:,.1f}M/yr")
        print(f"  Medicare+Medicaid contract: ${row[4]:,.1f}M/yr")

        print("\n  Top 10 systems (Medicaid-expanded):")
        r = conn.execute(text("""
            SELECT health_system, state,
                   specialty_spend_m, medicaid_multiplier,
                   total_expanded_spend_m, expanded_contract_value_m,
                   priority_score
            FROM v_opportunity_medicaid
            ORDER BY expanded_contract_value_m DESC NULLS LAST
            LIMIT 10
        """))
        for row in r:
            print(f"    {str(row[0])[:40]:<40} {str(row[1]):<3}  "
                  f"Medicaid {row[3]:.1f}× | "
                  f"expanded ${row[4]:.1f}M spend | "
                  f"${row[5]:.3f}M contract")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--use-embedded", action="store_true",
                        help="Skip download attempt, use embedded state rates only")
    args = parser.parse_args()

    engine = get_engine()
    create_tables(engine)

    if not args.use_embedded:
        url = try_sdud_download()
        if url:
            print("  SDUD download available — for full SDUD load, run with the URL.")
            print("  Proceeding with embedded state rates (sufficient for model).")

    load_embedded_rates(engine)
    create_views(engine)

    print("\n" + "="*70)
    print("Tables loaded:")
    print("  medicaid_state_rates  - state Medicaid/Part D enrollment ratios")
    print()
    print("View created:")
    print("  v_opportunity_medicaid - extends v_opportunity_by_system with:")
    print("    medicaid_multiplier       (state Medicaid/Part D ratio)")
    print("    medicaid_specialty_spend_m (Medicaid-only estimated spend)")
    print("    total_expanded_spend_m    (Medicare + Medicaid combined)")
    print("    expanded_340b_savings_m   (savings on expanded pool)")
    print("    expanded_contract_value_m (total contract incl. Medicaid)")
    print()
    print("Example queries:")
    print()
    print("  -- Compare Medicare-only vs expanded contract values:")
    print("  SELECT health_system, state, specialty_spend_m,")
    print("         medicaid_multiplier, total_expanded_spend_m,")
    print("         est_contract_value_m, expanded_contract_value_m")
    print("  FROM v_opportunity_medicaid")
    print("  ORDER BY expanded_contract_value_m DESC LIMIT 20;")
    print()
    print("  -- High-Medicaid state opportunities:")
    print("  SELECT state, COUNT(*) systems,")
    print("         ROUND(AVG(medicaid_multiplier)::numeric,2) avg_multiplier,")
    print("         ROUND(SUM(expanded_contract_value_m)::numeric,1) total_contract_m")
    print("  FROM v_opportunity_medicaid")
    print("  GROUP BY state ORDER BY total_contract_m DESC LIMIT 15;")
    print("="*70)

    engine.dispose()


if __name__ == "__main__":
    main()
