"""
validate_pipeline.py
End-to-end validation of the CMS leakage analysis pipeline.
Checks row counts, value sanity, join integrity, and cross-layer consistency.
"""

from sqlalchemy import create_engine, text

ENGINE_URL = "postgresql://postgres:RWB57@localhost:5432/cms_leakage"

PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"

results = []


def run(conn, label, sql, check_fn, warn_fn=None):
    try:
        row = conn.execute(text(sql)).fetchone()
        val = row[0] if row else None
        status = PASS if check_fn(val) else FAIL
        if status == PASS and warn_fn and not warn_fn(val):
            status = WARN
        results.append((status, label, val))
    except Exception as e:
        results.append((FAIL, label, str(e)[:100]))


def section(title):
    results.append((None, f"--- {title} ---", None))


engine = create_engine(ENGINE_URL, future=True)

with engine.connect() as conn:

    # ── LAYER 0: Base tables ─────────────────────────────────────────────────
    section("LAYER 0: Base Tables")

    run(conn, "covered_entities_340b rows",
        "SELECT COUNT(*) FROM covered_entities_340b",
        lambda n: n > 1000)

    run(conn, "hospital_affiliations rows",
        "SELECT COUNT(*) FROM hospital_affiliations",
        lambda n: n > 1_000_000)

    run(conn, "hospital_characteristics rows",
        "SELECT COUNT(*) FROM hospital_characteristics",
        lambda n: n > 5000)

    run(conn, "drug_classifications rows",
        "SELECT COUNT(*) FROM drug_classifications",
        lambda n: 500 < n < 5000)

    run(conn, "medicaid_state_rates rows (50 states + DC = 51)",
        "SELECT COUNT(*) FROM medicaid_state_rates",
        lambda n: n == 51)

    run(conn, "drug_atc_class rows",
        "SELECT COUNT(*) FROM drug_atc_class",
        lambda n: n > 0)

    # ── LAYER 1: 340B hospital profile view ──────────────────────────────────
    section("LAYER 1: v_340b_hospital_profile")

    run(conn, "profile: row count",
        "SELECT COUNT(*) FROM v_340b_hospital_profile",
        lambda n: n > 1000)

    run(conn, "profile: hospitals with net_patient_revenue",
        "SELECT COUNT(*) FROM v_340b_hospital_profile WHERE net_patient_revenue_m IS NOT NULL",
        lambda n: n > 500)

    run(conn, "profile: teaching hospitals (500-5000 expected)",
        "SELECT COUNT(*) FROM v_340b_hospital_profile WHERE is_teaching = TRUE",
        lambda n: 500 < n < 5000)

    run(conn, "profile: CAH count",
        "SELECT COUNT(*) FROM v_340b_hospital_profile WHERE is_cah = TRUE",
        lambda n: n > 500)

    run(conn, "profile: ownership_category coverage (% non-null)",
        "SELECT ROUND(100.0 * COUNT(ownership_category) / COUNT(*), 1) FROM v_340b_hospital_profile",
        lambda p: p > 40)

    run(conn, "profile: no negative revenue",
        "SELECT COUNT(*) FROM v_340b_hospital_profile WHERE net_patient_revenue_m < 0",
        lambda n: n == 0)

    # ── LAYER 2: Specialty Rx opportunity view ────────────────────────────────
    section("LAYER 2: v_specialty_rx_opportunity")

    run(conn, "opp: total row count",
        "SELECT COUNT(*) FROM v_specialty_rx_opportunity",
        lambda n: n > 10_000_000)

    run(conn, "opp: in_340b_system=TRUE rows",
        "SELECT COUNT(*) FROM v_specialty_rx_opportunity WHERE in_340b_system = TRUE",
        lambda n: n > 1_000_000)

    run(conn, "opp: distinct 340B-affiliated systems",
        """SELECT COUNT(DISTINCT affiliated_health_system)
           FROM v_specialty_rx_opportunity WHERE in_340b_system""",
        lambda n: n > 40_000)

    run(conn, "opp: no NULL total_drug_cost",
        "SELECT COUNT(*) FROM v_specialty_rx_opportunity WHERE total_drug_cost IS NULL",
        lambda n: n == 0)

    run(conn, "opp: no negative drug cost",
        "SELECT COUNT(*) FROM v_specialty_rx_opportunity WHERE total_drug_cost < 0",
        lambda n: n == 0)

    run(conn, "opp: median cost/claim between $200-$50K",
        """SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY avg_cost_per_claim)
           FROM v_specialty_rx_opportunity WHERE avg_cost_per_claim > 0""",
        lambda v: 200 < float(v) < 50_000)

    # ── LAYER 3: Specialty Rx by-system rollup ────────────────────────────────
    section("LAYER 3: v_specialty_rx_by_system")

    run(conn, "by_system: row count",
        "SELECT COUNT(*) FROM v_specialty_rx_by_system",
        lambda n: n > 40_000)

    run(conn, "by_system: max spend < $200B (no wild outlier)",
        "SELECT MAX(total_specialty_spend) FROM v_specialty_rx_by_system",
        lambda v: float(v) < 200_000_000_000)

    run(conn, "by_system: min prescribers >= 1",
        "SELECT MIN(prescribers) FROM v_specialty_rx_by_system",
        lambda n: n >= 1)

    run(conn, "by_system: spend sum matches opp view (within $1K)",
        """SELECT ABS(
               (SELECT SUM(total_specialty_spend) FROM v_specialty_rx_by_system)
             - (SELECT SUM(total_drug_cost) FROM v_specialty_rx_opportunity WHERE in_340b_system)
           ) < 1000""",
        lambda b: bool(b))

    # ── LAYER 4: Opportunity model ────────────────────────────────────────────
    section("LAYER 4: v_opportunity_by_system")

    run(conn, "opp_model: row count",
        "SELECT COUNT(*) FROM v_opportunity_by_system",
        lambda n: n > 40_000)

    run(conn, "opp_model: HCRIS match rate (% with revenue, warn <15%)",
        """SELECT ROUND(100.0 * COUNT(net_patient_revenue_m) / COUNT(*), 1)
           FROM v_opportunity_by_system""",
        lambda p: p > 5,
        lambda p: p > 15)

    run(conn, "opp_model: all contract values > 0",
        "SELECT COUNT(*) FROM v_opportunity_by_system WHERE est_contract_value_m <= 0",
        lambda n: n == 0)

    run(conn, "opp_model: priority score in [0, 100]",
        """SELECT COUNT(*) FROM v_opportunity_by_system
           WHERE priority_score < 0 OR priority_score > 100""",
        lambda n: n == 0)

    run(conn, "opp_model: Vanderbilt in top-5 by contract value",
        """SELECT COUNT(*) FROM (
               SELECT health_system FROM v_opportunity_by_system
               ORDER BY est_contract_value_m DESC LIMIT 5
           ) t WHERE health_system ILIKE '%vanderbilt%'""",
        lambda n: n >= 1)

    run(conn, "opp_model: conservative < base < aggressive (1 sample check)",
        """SELECT COUNT(*) FROM v_opportunity_by_system
           WHERE contract_value_conservative_m >= est_contract_value_m
              OR est_contract_value_m >= contract_value_aggressive_m""",
        lambda n: n == 0)

    # ── LAYER 5: Opportunity pipeline ─────────────────────────────────────────
    section("LAYER 5: v_opportunity_pipeline")

    run(conn, "pipeline: all 4 tiers present",
        "SELECT COUNT(DISTINCT pipeline_tier) FROM v_opportunity_pipeline",
        lambda n: n == 4)

    run(conn, "pipeline: Tier 1 count > 10",
        "SELECT COUNT(*) FROM v_opportunity_pipeline WHERE pipeline_tier ILIKE 'Tier 1%'",
        lambda n: n > 10)

    run(conn, "pipeline: ranks are unique (no ties in rank column)",
        """SELECT COUNT(*) FROM (
               SELECT rank, COUNT(*) c FROM v_opportunity_pipeline
               GROUP BY rank HAVING COUNT(*) > 1
           ) dups""",
        lambda n: n == 0)

    run(conn, "pipeline: row count = opp_model row count",
        """SELECT ABS(
               (SELECT COUNT(*) FROM v_opportunity_pipeline)
             - (SELECT COUNT(*) FROM v_opportunity_by_system)
           )""",
        lambda n: n == 0)

    # ── LAYER 6: Medicaid expansion ───────────────────────────────────────────
    section("LAYER 6: v_opportunity_medicaid")

    run(conn, "medicaid: row count = opp_model row count",
        """SELECT ABS(
               (SELECT COUNT(*) FROM v_opportunity_medicaid)
             - (SELECT COUNT(*) FROM v_opportunity_by_system)
           )""",
        lambda n: n == 0)

    run(conn, "medicaid: all multipliers in [0.5, 3.0]",
        """SELECT COUNT(*) FROM v_opportunity_medicaid
           WHERE medicaid_multiplier < 0.5 OR medicaid_multiplier > 3.0""",
        lambda n: n == 0)

    run(conn, "medicaid: expanded_spend > base_spend (always)",
        """SELECT COUNT(*) FROM v_opportunity_medicaid
           WHERE total_expanded_spend_m <= specialty_spend_m""",
        lambda n: n == 0)

    run(conn, "medicaid: expanded_contract > base_contract (always)",
        """SELECT COUNT(*) FROM v_opportunity_medicaid
           WHERE expanded_contract_value_m <= est_contract_value_m""",
        lambda n: n == 0)

    run(conn, "medicaid: total TAM in [$100M, $2B]",
        "SELECT ROUND(SUM(expanded_contract_value_m)::numeric, 0) FROM v_opportunity_medicaid",
        lambda v: 100 < float(v) < 2_000)

    # ── LAYER 7: Drug classifications ─────────────────────────────────────────
    section("LAYER 7: drug_classifications")

    run(conn, "drugs: Tier A count in [50, 500]",
        "SELECT COUNT(*) FROM drug_classifications WHERE specialty_tier ILIKE 'Tier A%'",
        lambda n: 50 < n < 500)

    run(conn, "drugs: all is_oral_onco are ANTINEOPLASTIC",
        """SELECT COUNT(*) FROM drug_classifications
           WHERE is_oral_onco = TRUE
             AND va_therapeutic_class NOT ILIKE '%ANTINEOPLASTIC%'""",
        lambda n: n == 0)

    run(conn, "drugs: high_value_drug implies ldd_proxy (cost logic)",
        """SELECT COUNT(*) FROM drug_classifications
           WHERE is_high_value_drug = TRUE AND is_ldd_proxy = FALSE""",
        lambda n: n == 0)

    run(conn, "drugs: no null specialty_tier",
        "SELECT COUNT(*) FROM drug_classifications WHERE specialty_tier IS NULL",
        lambda n: n == 0)

    run(conn, "drugs: Tier A oral_onco OR (ldd AND high_value) — no bad Tier A",
        """SELECT COUNT(*) FROM drug_classifications
           WHERE specialty_tier ILIKE 'Tier A%'
             AND is_oral_onco = FALSE
             AND NOT (is_ldd_proxy AND is_high_value_drug)""",
        lambda n: n == 0)

    # ── LAYER 8: Flagged specialty Rx view ────────────────────────────────────
    section("LAYER 8: v_specialty_rx_flagged")

    run(conn, "flagged: row count = opp view row count",
        """SELECT ABS(
               (SELECT COUNT(*) FROM v_specialty_rx_flagged)
             - (SELECT COUNT(*) FROM v_specialty_rx_opportunity)
           )""",
        lambda n: n == 0)

    run(conn, "flagged: LDD rows > 100K",
        "SELECT COUNT(*) FROM v_specialty_rx_flagged WHERE is_ldd_proxy = TRUE",
        lambda n: n > 100_000)

    run(conn, "flagged: oral_onco rows > 10K",
        "SELECT COUNT(*) FROM v_specialty_rx_flagged WHERE is_oral_onco = TRUE",
        lambda n: n > 10_000)

    run(conn, "flagged: flags consistent with drug_classifications",
        """SELECT COUNT(*) FROM v_specialty_rx_flagged f
           JOIN drug_classifications d
             ON f.generic_name = d.generic_name
            AND f.brand_name = d.brand_name
           WHERE f.is_oral_onco != d.is_oral_onco
              OR f.is_ldd_proxy != d.is_ldd_proxy""",
        lambda n: n == 0)

    # ── LAYER 9: LDD opportunity rollup ──────────────────────────────────────
    section("LAYER 9: v_ldd_opportunity")

    run(conn, "ldd_opp: system count",
        "SELECT COUNT(*) FROM v_ldd_opportunity",
        lambda n: n > 1000)

    run(conn, "ldd_opp: ldd_pct_of_specialty in [0, 100]",
        """SELECT COUNT(*) FROM v_ldd_opportunity
           WHERE ldd_pct_of_specialty < 0 OR ldd_pct_of_specialty > 100""",
        lambda n: n == 0)

    run(conn, "ldd_opp: total_ldd >= oral_onco (LDD is superset of oral onco)",
        """SELECT COUNT(*) FROM v_ldd_opportunity
           WHERE total_ldd_spend_m < oral_onco_spend_m""",
        lambda n: n == 0)

    run(conn, "ldd_opp: Yale in top-3 by LDD spend",
        """SELECT COUNT(*) FROM (
               SELECT affiliated_health_system FROM v_ldd_opportunity
               ORDER BY total_ldd_spend_m DESC LIMIT 3
           ) t WHERE affiliated_health_system ILIKE '%yale%'""",
        lambda n: n >= 1)

    run(conn, "ldd_opp: tier_a + tier_b spend <= total_ldd (no double count)",
        """SELECT COUNT(*) FROM v_ldd_opportunity
           WHERE COALESCE(tier_a_spend_m, 0) + COALESCE(tier_b_spend_m, 0)
                 > total_ldd_spend_m + 0.1""",
        lambda n: n == 0)

    # ── Cross-layer consistency ───────────────────────────────────────────────
    section("Cross-Layer Consistency")

    run(conn, "cross: opp_medicaid.specialty_spend == opp_model.specialty_spend",
        """SELECT ABS(
               (SELECT SUM(specialty_spend_m) FROM v_opportunity_medicaid)
             - (SELECT SUM(specialty_spend_m) FROM v_opportunity_by_system)
           ) < 0.01""",
        lambda b: bool(b))

    run(conn, "cross: ldd total spend <= by_system total spend",
        """SELECT (
               SELECT COALESCE(SUM(total_ldd_spend_m), 0) FROM v_ldd_opportunity
           ) <= (
               SELECT SUM(total_specialty_spend) / 1e6
               FROM v_specialty_rx_by_system
               WHERE affiliated_health_system IN (
                   SELECT affiliated_health_system FROM v_ldd_opportunity
               )
           )""",
        lambda b: bool(b))

    run(conn, "cross: pipeline total spend = opp_model total spend",
        """SELECT ABS(
               (SELECT SUM(specialty_spend_m) FROM v_opportunity_pipeline)
             - (SELECT SUM(specialty_spend_m) FROM v_opportunity_by_system)
           ) < 0.01""",
        lambda b: bool(b))


# ── Print results ─────────────────────────────────────────────────────────────
passes = sum(1 for s, _, _ in results if s == PASS)
warns  = sum(1 for s, _, _ in results if s == WARN)
fails  = sum(1 for s, _, _ in results if s == FAIL)
total  = passes + warns + fails

print()
for status, label, val in results:
    if status is None:
        print(f"\n{label}")
        continue
    icon = "OK" if status == PASS else ("!!" if status == WARN else "XX")
    if isinstance(val, int):
        val_str = f"{val:,}"
    elif isinstance(val, float):
        val_str = f"{val:,.4f}"
    elif val is True or val is False:
        val_str = str(val)
    else:
        val_str = str(val) if val is not None else ""
    print(f"  {icon} [{status}] {label:<57} {val_str}")

print()
print("=" * 75)
print(f"  {passes} PASS  |  {warns} WARN  |  {fails} FAIL  |  {total} total checks")
print("=" * 75)

if __name__ == "__main__":
    engine.dispose()
