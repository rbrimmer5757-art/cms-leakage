"""
RxNorm Drug Classification Loader
==================================
Two modes depending on which Part D data is loaded:

MODE A — by-Provider summary (current default, MUP_DPR_RY25_P04_V10_DY23_NPI.csv):
  No individual drug names. Creates v_prescribing_by_category using the
  pre-aggregated CMS disease columns (opioid, antibiotic, antipsychotic, etc.)

MODE B — by-Provider-and-Drug (MUP_DPR_RY25_P04_V10_DY23_NPIBN.csv):
  Has gnrc_name per row. Looks up every drug in NLM RxNorm API to get
  ATC + VA therapeutic class, then creates v_prescribing_by_disease.

To get full drug-level RxNorm classification (Mode B):
  1. Download: https://data.cms.gov/sites/default/files/2025-04/0d5915ce-002c-4d87-bde8-24ffb08bb6cc/MUP_DPR_RY25_P04_V10_DY23_NPIBN.csv
  2. Save as part_d_drug_download.csv in C:\\cms-leakage\\
  3. Run: python load_rxnorm_classes.py --load-drug-file

Usage:
    python load_rxnorm_classes.py                  # Mode A: category view from summary data
    python load_rxnorm_classes.py --load-drug-file # Mode B: load drug file + RxNorm lookup
    python load_rxnorm_classes.py --views-only     # Rebuild views only
"""

import pandas as pd
import requests
import time
import sys
import re
import os
import argparse
from sqlalchemy import create_engine, text

DB_PASSWORD = "RWB57"
DB_HOST     = "localhost"
DB_PORT     = "5432"
DB_NAME     = "cms_leakage"

RXNORM_BASE = "https://rxnav.nlm.nih.gov/REST"

# by-Provider-and-Drug download URL (DY2023, released April 2025)
DRUG_LEVEL_URL = (
    "https://data.cms.gov/sites/default/files/2025-04/"
    "0d5915ce-002c-4d87-bde8-24ffb08bb6cc/MUP_DPR_RY25_P04_V10_DY23_NPIBN.csv"
)

ATC_BODY_SYSTEM = {
    "A": "Alimentary & Metabolism",
    "B": "Blood & Blood Forming Organs",
    "C": "Cardiovascular",
    "D": "Dermatology",
    "G": "Genitourinary & Sex Hormones",
    "H": "Hormonal (non-sex)",
    "J": "Anti-infectives",
    "L": "Oncology & Immunology",
    "M": "Musculoskeletal",
    "N": "Nervous System",
    "P": "Antiparasitic",
    "R": "Respiratory",
    "S": "Sensory Organs",
    "V": "Various",
}

_SALT_SUFFIX = re.compile(
    r"\s+(hcl|hydrochloride|calcium|sodium|potassium|sulfate|sulphate|"
    r"besylate|maleate|fumarate|tartrate|succinate|acetate|phosphate|"
    r"bromide|chloride|citrate|gluconate|lactate|mesylate|malate|"
    r"propionate|valerate|nitrate|oxalate|decanoate|palmitate|"
    r"magnesium|zinc|aluminum|aluminium|tannate|pamoate|embonate|"
    r"stearate|oleate|salicylate|benzoate|carbonate|bicarbonate|"
    r"monohydrate|dihydrate|anhydrous|base|salt)$",
    re.IGNORECASE,
)


def get_engine():
    return create_engine(
        f"postgresql://postgres:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )


def detect_cols(conn, table):
    result = conn.execute(text(
        "SELECT column_name FROM information_schema.columns "
        f"WHERE table_name = '{table}' ORDER BY ordinal_position"
    ))
    return [r[0] for r in result.fetchall()]


def find_col(cols, *candidates):
    for c in candidates:
        if c in cols:
            return c
    for c in candidates:
        m = next((x for x in cols if c in x), None)
        if m:
            return m
    return None


# ============================================================
# MODE A: category view from pre-aggregated summary columns
# ============================================================
def create_category_view():
    """
    Creates v_prescribing_by_category using the disease-category columns
    that CMS pre-aggregates in the by-Provider summary file:
      opioid_*, antbtc_*, antpsyct_ge65_*, brnd_*, gnrc_*
    Uses UNION ALL to reshape wide columns into a tidy category + metric format.
    """
    print("\nCreating v_prescribing_by_category (Mode A — summary data)...")
    engine = get_engine()

    with engine.connect() as conn:
        cols = detect_cols(conn, "part_d_prescribers")

    npi   = find_col(cols, "prscrbr_npi")
    name  = find_col(cols, "prscrbr_last_org_name")
    state = find_col(cols, "prscrbr_state_abrvtn")
    ptype = find_col(cols, "prscrbr_type")
    tot_clms = find_col(cols, "tot_clms")
    tot_cost = find_col(cols, "tot_drug_cst")
    tot_bene = find_col(cols, "tot_benes")

    # Map each CMS pre-aggregated category to (claims_col, cost_col, label)
    # Only include categories whose columns actually exist in this table
    categories = [
        ("opioid_tot_clms",         "opioid_tot_drug_cst",          "Opioids"),
        ("opioid_la_tot_clms",      "opioid_la_tot_drug_cst",       "Opioids — Long-Acting"),
        ("antbtc_tot_clms",         "antbtc_tot_drug_cst",          "Antibiotics"),
        ("antpsyct_ge65_tot_clms",  "antpsyct_ge65_tot_drug_cst",   "Antipsychotics (age 65+)"),
        ("brnd_tot_clms",           "brnd_tot_drug_cst",            "Brand Drugs (all)"),
        ("gnrc_tot_clms",           "gnrc_tot_drug_cst",            "Generic Drugs (all)"),
        ("mapd_tot_clms",           "mapd_tot_drug_cst",            "Medicare Advantage PD"),
        ("pdp_tot_clms",            "pdp_tot_drug_cst",             "Standalone Part D"),
        ("lis_tot_clms",            "lis_drug_cst",                 "Low Income Subsidy"),
        ("nonlis_tot_clms",         "nonlis_drug_cst",              "Non-LIS"),
    ]

    available = [(clm, cst, lbl) for clm, cst, lbl in categories if clm in cols and cst in cols]
    if not available:
        print("  ERROR: No category columns found. Is this really the Part D summary file?")
        engine.dispose()
        return

    print(f"  Found {len(available)} pre-aggregated disease categories")

    union_parts = []
    for clm_col, cst_col, label in available:
        union_parts.append(f"""
        SELECT
            '{label}'       AS drug_category,
            {npi}           AS prscrbr_npi,
            {name}          AS prscrbr_name,
            {state}         AS state,
            {ptype}         AS prescriber_type,
            {tot_clms}      AS total_claims_all,
            {tot_cost}      AS total_cost_all,
            {clm_col}       AS category_claims,
            {cst_col}       AS category_cost
        FROM part_d_prescribers
        WHERE {clm_col} IS NOT NULL AND {clm_col} > 0""")

    union_sql = "\n        UNION ALL".join(union_parts)

    with engine.connect() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_prescribing_by_category CASCADE"))
        conn.execute(text(f"""
            CREATE VIEW v_prescribing_by_category AS
            {union_sql}
        """))
        conn.commit()

    engine.dispose()
    print("  Created: v_prescribing_by_category")
    print("""
  Available categories:""")
    for _, _, lbl in available:
        print(f"    - {lbl}")


# ============================================================
# MODE B: load drug-level file + RxNorm lookup
# ============================================================
def load_drug_level_file():
    """Load the by-Provider-and-Drug CSV into part_d_by_drug table."""
    print("\nLoading by-Provider-and-Drug file...")

    local = "part_d_drug_download.csv"
    if not os.path.exists(local):
        print(f"  Downloading from CMS (~500MB, a few minutes)...")
        resp = requests.get(DRUG_LEVEL_URL, stream=True, timeout=600)
        resp.raise_for_status()
        with open(local, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
        print(f"  Downloaded.")

    engine = get_engine()
    with engine.connect() as conn:
        conn.execute(text("DROP TABLE IF EXISTS part_d_by_drug CASCADE"))
        conn.commit()

    print("  Loading into part_d_by_drug (this may take several minutes)...")
    total = 0
    first = True
    for chunk in pd.read_csv(local, chunksize=5000, dtype=str):
        chunk.columns = [c.lower().strip() for c in chunk.columns]
        chunk.to_sql("part_d_by_drug", engine, if_exists="replace" if first else "append", index=False)
        first = False
        total += len(chunk)
        if total % 100000 == 0:
            print(f"    {total:,} rows loaded...")

    with engine.connect() as conn:
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_part_d_drug_npi ON part_d_by_drug (prscrbr_npi)"
        ))
        conn.commit()

    engine.dispose()
    print(f"  Loaded {total:,} rows into part_d_by_drug")
    os.remove(local)


def clean_drug_name(name: str) -> list:
    name = name.strip().lower()
    candidates = [name]
    stripped = _SALT_SUFFIX.sub("", name).strip()
    if stripped != name:
        candidates.append(stripped)
    if "/" in name:
        for part in name.split("/"):
            part = part.strip()
            candidates.extend([part, _SALT_SUFFIX.sub("", part).strip()])
    seen, result = set(), []
    for c in candidates:
        if c and c not in seen:
            seen.add(c)
            result.append(c)
    return result


def get_rxcui(drug_name):
    for search_mode in [0, 2]:
        try:
            r = requests.get(
                f"{RXNORM_BASE}/rxcui.json",
                params={"name": drug_name, "search": search_mode, "allsrc": 0},
                timeout=15,
            )
            ids = r.json().get("idGroup", {}).get("rxnormId")
            if ids:
                return ids[0], drug_name
        except Exception:
            pass
    return None, None


def get_classes(rxcui):
    result = {}
    for source in ["ATC", "VA"]:
        try:
            r = requests.get(
                f"{RXNORM_BASE}/rxclass/class/byRxcui.json",
                params={"rxcui": rxcui, "relaSource": source},
                timeout=15,
            )
            items = r.json().get("rxclassDrugInfoList", {}).get("rxclassDrugInfo", [])
            if source == "ATC":
                lvl = {"ATC1": "1", "ATC2": "2", "ATC3": "3", "ATC4": "4"}
                for item in items:
                    c = item.get("rxclassMinConceptItem", {})
                    lv = lvl.get(c.get("classType", ""))
                    if lv:
                        result[f"atc_code_{lv}"] = c.get("classId", "")
                        result[f"atc_name_{lv}"] = c.get("className", "")
            elif source == "VA" and items:
                c = items[0].get("rxclassMinConceptItem", {})
                result["va_class_code"] = c.get("classId", "")
                result["va_class_name"] = c.get("className", "")
        except Exception:
            pass
    return result


def create_drug_atc_table():
    engine = get_engine()
    with engine.connect() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_prescribing_by_disease CASCADE"))
        conn.execute(text("DROP TABLE IF EXISTS drug_atc_class CASCADE"))
        conn.execute(text("""
            CREATE TABLE drug_atc_class (
                id            SERIAL PRIMARY KEY,
                gnrc_name     TEXT UNIQUE,
                rxcui         TEXT,
                rxnorm_name   TEXT,
                atc_code_1    TEXT, atc_name_1 TEXT,
                atc_code_2    TEXT, atc_name_2 TEXT,
                atc_code_3    TEXT, atc_name_3 TEXT,
                atc_code_4    TEXT, atc_name_4 TEXT,
                body_system   TEXT,
                va_class_code TEXT,
                va_class_name TEXT,
                looked_up_dt  DATE DEFAULT CURRENT_DATE
            )
        """))
        conn.execute(text("CREATE INDEX idx_drug_atc_gnrc ON drug_atc_class (gnrc_name)"))
        conn.commit()
    engine.dispose()


def lookup_all_drugs():
    print("\nLooking up drug classifications from RxNorm API...")
    engine = get_engine()

    with engine.connect() as conn:
        cols = detect_cols(conn, "part_d_by_drug")
        gnrc_col = find_col(cols, "gnrc_name")
        if not gnrc_col:
            print(f"  ERROR: gnrc_name not found in part_d_by_drug. Columns: {cols[:10]}")
            engine.dispose()
            return
        result = conn.execute(text(
            f"SELECT DISTINCT {gnrc_col} FROM part_d_by_drug "
            f"WHERE {gnrc_col} IS NOT NULL AND {gnrc_col} != '' "
            f"ORDER BY {gnrc_col}"
        ))
        drug_names = [r[0] for r in result.fetchall()]

    total = len(drug_names)
    print(f"  {total:,} unique drug names. Estimated time: ~{max(1, total*3//60)} min")

    records, found, not_found, api_calls = [], 0, 0, 0

    for i, gnrc_name in enumerate(drug_names):
        rxcui, matched = None, None
        for candidate in clean_drug_name(gnrc_name):
            rxcui, matched = get_rxcui(candidate)
            api_calls += 1
            if rxcui:
                break
            if api_calls % 20 == 0:
                time.sleep(1)

        record = {"gnrc_name": gnrc_name, "rxcui": rxcui, "rxnorm_name": matched}
        if rxcui:
            classes = get_classes(rxcui)
            api_calls += 2
            record.update(classes)
            record["body_system"] = ATC_BODY_SYSTEM.get(classes.get("atc_code_1", ""))
            found += 1
        else:
            not_found += 1

        records.append(record)

        if (i + 1) % 50 == 0:
            print(f"  {i+1:,}/{total:,} — matched: {found:,}, unmatched: {not_found:,}")

        if len(records) >= 200:
            pd.DataFrame(records).to_sql("drug_atc_class", engine, if_exists="append", index=False)
            records = []

        if api_calls % 20 == 0:
            time.sleep(1)

    if records:
        pd.DataFrame(records).to_sql("drug_atc_class", engine, if_exists="append", index=False)

    print(f"  Done — matched: {found:,}, unmatched: {not_found:,}")
    engine.dispose()


def create_disease_view():
    print("\nCreating v_prescribing_by_disease (Mode B — drug-level data)...")
    engine = get_engine()

    with engine.connect() as conn:
        cols = detect_cols(conn, "part_d_by_drug")

    def p(c, default="NULL"):
        col = find_col(cols, c)
        return f"p.{col}" if col else default

    gnrc_col = find_col(cols, "gnrc_name")
    npi_col  = find_col(cols, "prscrbr_npi")

    with engine.connect() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_prescribing_by_disease CASCADE"))
        conn.execute(text(f"""
            CREATE VIEW v_prescribing_by_disease AS
            SELECT
                d.body_system,
                d.atc_code_2        AS atc_therapeutic_code,
                d.atc_name_2        AS atc_therapeutic_group,
                d.atc_code_3        AS atc_pharmacologic_code,
                d.atc_name_3        AS atc_pharmacologic_class,
                d.va_class_name     AS va_drug_class,
                p.{gnrc_col}        AS gnrc_name,
                {p("prscrbr_state_abrvtn")} AS state,
                {p("prscrbr_type")}         AS prescriber_type,
                {p("prscrbr_last_org_name")} AS prescriber_org,
                COUNT(DISTINCT p.{npi_col})                      AS prescribers,
                SUM({p("tot_clms","NULL")}::numeric)             AS total_claims,
                SUM({p("tot_drug_cst","NULL")}::numeric)         AS total_drug_cost,
                SUM({p("tot_benes","NULL")}::numeric)            AS total_beneficiaries
            FROM part_d_by_drug p
            JOIN drug_atc_class d ON p.{gnrc_col} = d.gnrc_name
            GROUP BY
                d.body_system, d.atc_code_2, d.atc_name_2,
                d.atc_code_3, d.atc_name_3, d.va_class_name,
                p.{gnrc_col}, {p("prscrbr_state_abrvtn")},
                {p("prscrbr_type")}, {p("prscrbr_last_org_name")}
        """))
        conn.commit()
    engine.dispose()
    print("  Created: v_prescribing_by_disease")


# ============================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--load-drug-file", action="store_true",
                        help="Download by-Provider-and-Drug file and run full RxNorm lookup")
    parser.add_argument("--views-only", action="store_true",
                        help="Rebuild views only")
    args = parser.parse_args()

    print("\nRxNorm Drug Classification Loader")
    print("=" * 60)

    try:
        if args.load_drug_file:
            # Mode B: full drug-level pipeline
            load_drug_level_file()
            create_drug_atc_table()
            lookup_all_drugs()
            create_disease_view()
            create_category_view()   # also build category view from summary table
        elif args.views_only:
            engine = get_engine()
            with engine.connect() as conn:
                drug_table_exists = "part_d_by_drug" in detect_cols(conn, "part_d_by_drug") if False else \
                    bool(conn.execute(text(
                        "SELECT 1 FROM information_schema.tables "
                        "WHERE table_name='part_d_by_drug'"
                    )).fetchone())
            engine.dispose()
            if drug_table_exists:
                create_disease_view()
            create_category_view()
        else:
            # Mode A: category view from summary data (default)
            create_category_view()

    except Exception as e:
        print(f"\nERROR: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    print("""
EXAMPLE QUERIES
===============

-- Mode A: Opioid prescribing by state
SELECT state, prescriber_type, SUM(category_cost) AS opioid_cost
FROM v_prescribing_by_category
WHERE drug_category = 'Opioids'
GROUP BY state, prescriber_type
ORDER BY opioid_cost DESC LIMIT 20;

-- Mode A: Compare disease category spend for a specific prescriber org
SELECT drug_category, SUM(category_claims) AS claims, SUM(category_cost) AS cost
FROM v_prescribing_by_category
WHERE prscrbr_name ILIKE '%your hospital name%'
GROUP BY drug_category ORDER BY cost DESC;

-- Mode B (after --load-drug-file): Prescribing by disease area
SELECT body_system, SUM(total_drug_cost) AS cost
FROM v_prescribing_by_disease
GROUP BY body_system ORDER BY cost DESC;

-- To load full drug-level data and get RxNorm classification:
--   python load_rxnorm_classes.py --load-drug-file
""")
