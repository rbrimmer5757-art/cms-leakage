"""
load_hcris.py
Downloads two CMS datasets and merges them into hospital_characteristics:

  1. HCRIS Form 2552-10 (FY2023)   - net patient revenue, beds, control type
     https://downloads.cms.gov/FILES/HCRIS/HOSP10FY2023.ZIP
     The raw HCRIS uses a worksheet/line/column code system; we extract
     a small set of well-documented codes.

  2. CMS Hospital General Information - hospital type, ownership text, quality
     (dataset xubh-q36u, resolved dynamically from the metadata API)

Both are joined on the CMS Certification Number (CCN / provider number).

Usage:
  python load_hcris.py              # full run
  python load_hcris.py --views-only # skip download/load; only recreate views
"""

import argparse
import os
import sys
import zipfile

import pandas as pd
import requests
from sqlalchemy import create_engine, text

# ── Config ────────────────────────────────────────────────────────────────────
DB_PASSWORD   = "RWB57"
ENGINE_URL    = f"postgresql://postgres:{DB_PASSWORD}@localhost:5432/cms_leakage"

HCRIS_URL     = "https://downloads.cms.gov/FILES/HCRIS/HOSP10FY2023.ZIP"
HCRIS_LOCAL   = "HOSP10FY2023.ZIP"

HOSP_META_URL = "https://data.cms.gov/provider-data/api/1/metastore/schemas/dataset/items/xubh-q36u"
HOSP_FALLBACK = "https://data.cms.gov/provider-data/sites/default/files/resources/893c372430d9d71a1c52737d01239d47_1770163599/Hospital_General_Information.csv"
HOSP_LOCAL    = "Hospital_General_Information.csv"

# HCRIS NMRC worksheet/line/column codes (Form 2552-10)
# NOTE: column numbers in the file are 5 digits (e.g. "00100", not "0100")
# For beds: S300001 col 00200 = beds available per cost center.
#   No single "total" line exists; we SUM across all line_nums per report.
BEDS_WS  = "S300001"
BEDS_COL = "00200"   # beds available at end of period, one row per cost center

# Point lookups: (variable_name, wksht_cd, line_num, clmn_num)
# Worksheet G-3 (G300000):
#   Line 00100 = Total gross patient charges (before contractual adjustments — DO NOT USE as revenue)
#   Line 00200 = Total deductions from revenue (contractual adjustments)
#   Line 00300 = Net assets / equity (Balance Sheet)
#   Line 00400 = Net patient service revenue (after all deductions) ← USE THIS
NMRC_CODES = [
    ("net_patient_revenue", "G300000", "00400", "00100"),  # Net patient service revenue
]

# ALPHA file: teaching hospital indicator
# Worksheet S-2 Part I, line 22 (02200), col 1 (00100): "Y" or "N"
ALPHA_TEACH_WS   = "S200001"
ALPHA_TEACH_LINE = "02200"
ALPHA_TEACH_COL  = "00100"

# PRVDR_CTRL_TYPE_CD -> human-readable ownership
CONTROL_TYPE_MAP = {
    "1":  "Voluntary Nonprofit - Church",
    "2":  "Voluntary Nonprofit - Other",
    "3":  "Proprietary - Individual",
    "4":  "Proprietary - Corporation",
    "5":  "Proprietary - Partnership",
    "6":  "Proprietary - Other",
    "7":  "Governmental - Federal",
    "8":  "Governmental - City/County",
    "9":  "Governmental - State",
    "10": "Governmental - Hospital District",
    "11": "Governmental - Other",
    "12": "Governmental - City",
}


def get_engine():
    return create_engine(ENGINE_URL, future=True)


# ── Download helpers ──────────────────────────────────────────────────────────

def _download(url, local_path, label):
    if os.path.exists(local_path):
        print(f"  Using existing file: {local_path}")
        return
    print(f"  Downloading {label}...")
    resp = requests.get(url, timeout=300, stream=True)
    resp.raise_for_status()
    downloaded = 0
    with open(local_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=1 << 20):
            f.write(chunk)
            downloaded += len(chunk)
            if downloaded % (50 << 20) == 0:
                print(f"    {downloaded >> 20} MB...")
    print(f"  Saved {local_path} ({downloaded >> 20} MB)")


def _resolve_url(meta_url, fallback):
    try:
        r = requests.get(meta_url, timeout=15)
        r.raise_for_status()
        for dist in r.json().get("distribution", []):
            url = dist.get("downloadURL") or dist.get("data", {}).get("downloadURL", "")
            if url.endswith(".csv"):
                return url
    except Exception as e:
        print(f"  Metadata API failed ({e}), using fallback")
    return fallback


# ── HCRIS parsing ─────────────────────────────────────────────────────────────

def parse_hcris(zip_path):
    """Return a DataFrame with one row per hospital: CCN + financial metrics."""

    print(f"Opening {zip_path}...")
    zf = zipfile.ZipFile(zip_path)
    names_lower = {n.lower(): n for n in zf.namelist()}
    print(f"  Files in zip: {zf.namelist()}")

    def find(pattern):
        for key, real in names_lower.items():
            if pattern in key:
                return real
        return None

    rpt_name  = find("_rpt")
    nmrc_name = find("_nmrc")
    if not rpt_name or not nmrc_name:
        print(f"  ERROR: Expected _RPT and _NMRC files. Found: {zf.namelist()}")
        sys.exit(1)

    print(f"  RPT:  {rpt_name}")
    print(f"  NMRC: {nmrc_name}")

    # ── Parse RPT file ────────────────────────────────────────────────────────
    print("  Parsing RPT file...")
    with zf.open(rpt_name) as f:
        peek = f.read(512).decode("utf-8", errors="replace")
    has_header = not peek.split(",")[0].strip().strip('"').isdigit()

    rpt_cols = ["rpt_rec_num", "prvdr_ctrl_type_cd", "prvdr_num", "npi_num",
                "rpt_stus_cd", "fy_bgn_dt", "fy_end_dt", "proc_dt",
                "initl_rpt_sw", "last_rpt_sw", "trnsmtl_num", "fi_num",
                "adr_vndr_cd", "fi_creat_dt", "util_cd", "npr_dt",
                "spec_ind", "initl_cost_rpt_ind", "subm_dt"]
    with zf.open(rpt_name) as f:
        rpt = pd.read_csv(f, dtype=str,
                          header=0 if has_header else None,
                          names=None if has_header else rpt_cols)
    rpt.columns = [c.strip().lower() for c in rpt.columns]
    print(f"  RPT rows: {len(rpt):,}  cols: {list(rpt.columns[:6])}")

    rpt = rpt.dropna(subset=["prvdr_num"])
    rpt["prvdr_num"] = rpt["prvdr_num"].str.strip().str.zfill(6)
    if "fy_end_dt" in rpt.columns:
        rpt = rpt.sort_values("fy_end_dt", ascending=False)
        rpt = rpt.drop_duplicates(subset=["prvdr_num"], keep="first")

    npi_col = "npi_num" if "npi_num" in rpt.columns else "prvdr_num"
    fy_col  = "fy_end_dt" if "fy_end_dt" in rpt.columns else "rpt_rec_num"
    rpt_small = rpt[["rpt_rec_num", "prvdr_num", "prvdr_ctrl_type_cd", npi_col, fy_col]].copy()
    rpt_small.columns = ["rpt_rec_num", "ccn", "control_type_cd", "npi", "fy_end_dt"]
    print(f"  Unique providers: {rpt_small['ccn'].nunique():,}")

    # ── Parse NMRC file ───────────────────────────────────────────────────────
    print("  Parsing NMRC file (vectorized, streaming)...")

    # Build composite-key lookup: "WKSHT|LINE|COL" -> variable_name
    code_index  = {f"{wk}|{ln}|{cl}": vname for vname, wk, ln, cl in NMRC_CODES}
    beds_ws_col = f"{BEDS_WS}|{BEDS_COL}"   # match on worksheet+col only (any line)

    nmrc_col_names = ["rpt_rec_num", "wksht_cd", "line_num", "clmn_num", "itm_val_num"]
    point_rows = []
    beds_rows  = []

    with zf.open(nmrc_name) as f:
        peek2 = f.read(512).decode("utf-8", errors="replace")
    nmrc_has_header = not peek2.split(",")[0].strip().strip('"').isdigit()

    chunk_num = 0
    with zf.open(nmrc_name) as f:
        for chunk in pd.read_csv(f, dtype=str, chunksize=500_000,
                                 header=0 if nmrc_has_header else None,
                                 names=None if nmrc_has_header else nmrc_col_names):
            chunk.columns = [c.strip().lower() for c in chunk.columns]
            wk = chunk["wksht_cd"].str.strip()
            ln = chunk["line_num"].str.strip()
            cl = chunk["clmn_num"].str.strip()

            # Point lookups: exact wksht+line+col
            keys  = wk + "|" + ln + "|" + cl
            pt_mask = keys.isin(code_index)
            if pt_mask.any():
                sub = chunk[pt_mask].copy()
                sub["variable"] = keys[pt_mask].map(code_index)
                point_rows.append(sub[["rpt_rec_num", "variable", "itm_val_num"]])

            # Beds: S300001, any line, col 00200 (sum all cost centers)
            ws_cl   = wk + "|" + cl
            bd_mask = ws_cl == beds_ws_col
            if bd_mask.any():
                beds_rows.append(chunk[bd_mask][["rpt_rec_num", "itm_val_num"]])

            chunk_num += 1
            if chunk_num % 20 == 0:
                print(f"    {chunk_num * 500_000:,} rows processed...")

    # Pivot point variables
    if point_rows:
        nmrc_long   = pd.concat(point_rows, ignore_index=True)
        print(f"  Point rows matched: {len(nmrc_long):,}")
        nmrc_pivot  = nmrc_long.pivot_table(
            index="rpt_rec_num", columns="variable",
            values="itm_val_num", aggfunc="first"
        ).reset_index()
        nmrc_pivot.columns.name = None
    else:
        print("  WARNING: No point NMRC codes matched.")
        nmrc_pivot = pd.DataFrame({"rpt_rec_num": rpt_small["rpt_rec_num"]})

    for vname, *_ in NMRC_CODES:
        if vname not in nmrc_pivot.columns:
            nmrc_pivot[vname] = None

    # Aggregate beds
    if beds_rows:
        beds_df  = pd.concat(beds_rows, ignore_index=True)
        beds_df["itm_val_num"] = pd.to_numeric(beds_df["itm_val_num"], errors="coerce")
        beds_agg = (beds_df.groupby("rpt_rec_num")["itm_val_num"]
                    .sum().reset_index()
                    .rename(columns={"itm_val_num": "total_beds"}))
        print(f"  Beds rows: {len(beds_df):,} -> {len(beds_agg):,} reports")
        nmrc_pivot = nmrc_pivot.merge(beds_agg, on="rpt_rec_num", how="outer")
    else:
        print("  WARNING: No beds data matched.")
        nmrc_pivot["total_beds"] = None

    # ── Parse ALPHA file for teaching indicator ───────────────────────────────
    alpha_name = find("_alpha")
    teaching_map = {}   # rpt_rec_num (str) -> bool
    if alpha_name:
        print(f"  ALPHA: {alpha_name}")
        alpha_col_names = ["rpt_rec_num", "wksht_cd", "line_num", "clmn_num", "itm_val"]
        with zf.open(alpha_name) as f:
            peek3 = f.read(512).decode("utf-8", errors="replace")
        alpha_has_header = not peek3.split(",")[0].strip().strip('"').isdigit()

        target_ws   = ALPHA_TEACH_WS
        target_line = ALPHA_TEACH_LINE
        target_col  = ALPHA_TEACH_COL

        with zf.open(alpha_name) as f:
            for chunk in pd.read_csv(f, dtype=str, chunksize=500_000,
                                     header=0 if alpha_has_header else None,
                                     names=None if alpha_has_header else alpha_col_names):
                chunk.columns = [c.strip().lower() for c in chunk.columns]
                val_col = chunk.columns[-1]   # last column = text value
                wk = chunk["wksht_cd"].str.strip()
                ln = chunk["line_num"].str.strip()
                cl = chunk["clmn_num"].str.strip()
                mask = (wk == target_ws) & (ln == target_line) & (cl == target_col)
                if mask.any():
                    sub = chunk[mask]
                    for _, row in sub.iterrows():
                        val = str(row[val_col]).strip().upper()
                        teaching_map[str(row["rpt_rec_num"]).strip()] = (val == "Y")
        print(f"  Teaching from ALPHA: {sum(teaching_map.values()):,} Y / "
              f"{sum(1 for v in teaching_map.values() if not v):,} N")
    else:
        print("  No ALPHA file found — is_teaching will fall back to hospital_type text")

    # ── Merge RPT + NMRC and finalize ─────────────────────────────────────────
    merged = rpt_small.merge(nmrc_pivot, on="rpt_rec_num", how="left")
    for col in ["total_beds", "net_patient_revenue", "total_revenue"]:
        if col in merged.columns:
            merged[col] = pd.to_numeric(merged[col], errors="coerce")
    merged["ownership_type"] = merged["control_type_cd"].map(CONTROL_TYPE_MAP)

    # Apply teaching flag from ALPHA (most reliable), fall back to NULL if missing
    if teaching_map:
        merged["is_teaching_alpha"] = merged["rpt_rec_num"].map(teaching_map)
    else:
        merged["is_teaching_alpha"] = None

    print(f"  Final rows: {len(merged):,}")
    sample = merged[["ccn", "ownership_type", "total_beds", "net_patient_revenue"]].head(3)
    print(f"  Sample:\n{sample}")
    return merged


# ── Hospital General Information parsing ─────────────────────────────────────

def parse_hospital_general(csv_path):
    """Parse CMS Hospital General Information CSV."""
    print(f"Parsing {csv_path}...")
    df = pd.read_csv(csv_path, dtype=str)
    df.columns = [c.strip().lower().replace(" ", "_").replace("/", "_") for c in df.columns]
    print(f"  Rows: {len(df):,}")

    def pick(candidates):
        for c in candidates:
            if c in df.columns:
                return c
        return None

    ccn_col    = pick(["facility_id", "provider_id", "cms_certification_number_(ccn)",
                        "provider_number", "ccn"])
    name_col   = pick(["facility_name", "hospital_name", "name"])
    state_col  = pick(["state", "state_abrvtn"])
    city_col   = pick(["city", "city_town"])
    zip_col    = pick(["zip_code", "zip", "postal_code"])
    type_col   = pick(["hospital_type", "facility_type", "type"])
    own_col    = pick(["hospital_ownership", "ownership", "control_type"])
    er_col     = pick(["emergency_services", "er_services"])
    rating_col = pick(["hospital_overall_rating", "overall_rating", "star_rating"])

    if not ccn_col:
        print(f"  ERROR: Cannot find CCN column. Available: {list(df.columns[:15])}")
        sys.exit(1)

    out = pd.DataFrame({
        "ccn":               df[ccn_col].str.strip().str.zfill(6),
        "hospital_name":     df[name_col].str.strip()   if name_col   else None,
        "state":             df[state_col].str.strip()  if state_col  else None,
        "city":              df[city_col].str.strip()   if city_col   else None,
        "zip":               df[zip_col].str.strip()    if zip_col    else None,
        "hospital_type":     df[type_col].str.strip()   if type_col   else None,
        "hospital_ownership":df[own_col].str.strip()    if own_col    else None,
        "emergency_services":df[er_col].str.strip()     if er_col     else None,
        "overall_rating":    df[rating_col].str.strip() if rating_col else None,
    }).dropna(subset=["ccn"])
    print(f"  Hospitals parsed: {len(out):,}")
    return out


# ── Database load ─────────────────────────────────────────────────────────────

def create_tables(engine):
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS hospital_characteristics (
                id                   SERIAL PRIMARY KEY,
                ccn                  TEXT UNIQUE,
                npi                  TEXT,
                hospital_name        TEXT,
                city                 TEXT,
                state                TEXT,
                zip                  TEXT,
                hospital_type        TEXT,
                hospital_ownership   TEXT,
                control_type_cd      TEXT,
                ownership_type       TEXT,
                emergency_services   TEXT,
                overall_rating       TEXT,
                total_beds           NUMERIC,
                net_patient_revenue  NUMERIC,
                is_teaching          BOOLEAN,
                fy_end_dt            TEXT,
                created_at           TIMESTAMP DEFAULT NOW()
            )
        """))


def load_to_db(engine, hcris_df, hosp_df):
    """Merge HCRIS and Hospital General Info, load into hospital_characteristics."""
    print("Merging HCRIS + Hospital General Information...")

    # Ensure hcris columns we need exist (NMRC may have not matched)
    for col in ["npi", "control_type_cd", "ownership_type", "is_teaching_alpha",
                "total_beds", "net_patient_revenue", "fy_end_dt"]:
        if col not in hcris_df.columns:
            hcris_df[col] = None

    merged = hosp_df.merge(
        hcris_df[["ccn", "npi", "control_type_cd", "ownership_type",
                  "total_beds", "net_patient_revenue",
                  "fy_end_dt", "is_teaching_alpha"]],
        on="ccn", how="left"
    )

    # Teaching: prefer ALPHA file indicator (definitive Y/N from cost report),
    # fall back to hospital_type text as a secondary check.
    merged["is_teaching"] = (
        merged["is_teaching_alpha"].fillna(
            merged["hospital_type"].str.contains("Teaching", case=False, na=False)
        ).astype(bool)
    )
    merged["hospital_ownership"] = merged["hospital_ownership"].fillna(merged["ownership_type"])

    print(f"  Merged rows: {len(merged):,}")
    print(f"  With revenue data: {merged['net_patient_revenue'].notna().sum():,}")
    print(f"  Teaching hospitals: {merged['is_teaching'].sum():,}")

    with engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE hospital_characteristics RESTART IDENTITY"))
        merged[[
            "ccn", "npi", "hospital_name", "city", "state", "zip",
            "hospital_type", "hospital_ownership", "control_type_cd",
            "ownership_type", "emergency_services", "overall_rating",
            "total_beds", "net_patient_revenue",
            "is_teaching", "fy_end_dt"
        ]].to_sql("hospital_characteristics", conn, if_exists="append",
                  index=False, method="multi", chunksize=2000)
    print(f"  Loaded {len(merged):,} rows into hospital_characteristics")


# ── Views ─────────────────────────────────────────────────────────────────────

def create_views(engine):
    """Create v_340b_hospital_profile linking 340B entities to HCRIS data via CCN."""
    print("Creating hospital enrichment views...")

    sql = """
    CREATE OR REPLACE VIEW v_340b_hospital_profile AS
    WITH entity_ccn AS (
        SELECT DISTINCT
            entity_name,
            entity_type,
            state                                   AS entity_state,
            id_340b,
            REGEXP_REPLACE(id_340b, '^[A-Z]+', '') AS derived_ccn
        FROM covered_entities_340b
        WHERE termination_dt IS NULL OR termination_dt > CURRENT_DATE
    )
    SELECT
        ec.entity_name,
        ec.entity_type,
        ec.entity_state,
        ec.id_340b,
        ec.derived_ccn                              AS ccn,
        hc.hospital_name,
        hc.city,
        hc.hospital_type,
        hc.hospital_ownership,
        hc.is_teaching,
        hc.overall_rating,
        hc.total_beds,
        ROUND(hc.net_patient_revenue / 1e6, 2)     AS net_patient_revenue_m,
        CASE
            WHEN hc.net_patient_revenue >= 2e9   THEN 'Large (>$2B)'
            WHEN hc.net_patient_revenue >= 500e6 THEN 'Mid ($500M-$2B)'
            WHEN hc.net_patient_revenue >= 100e6 THEN 'Community ($100M-$500M)'
            WHEN hc.net_patient_revenue IS NOT NULL THEN 'Small (<$100M)'
            ELSE 'Unknown'
        END                                         AS size_tier,
        -- Rural/CAH classification (Critical Access Hospitals are by definition rural)
        hc.hospital_type ILIKE '%critical access%'  AS is_cah,
        (hc.hospital_type ILIKE '%critical access%'
         OR hc.hospital_type ILIKE '%rural emergency%') AS is_rural,
        -- Ownership category for market segmentation
        -- Note: 340B eligibility requires nonprofit or government ownership,
        -- so CMS "Proprietary" tags on 340B entities are data errors.
        CASE
            WHEN hc.hospital_ownership ILIKE '%voluntary non-profit%'
              OR hc.hospital_ownership ILIKE '%nonprofit%'       THEN 'Nonprofit'
            WHEN hc.hospital_ownership ILIKE '%government%'
              OR hc.hospital_ownership ILIKE '%state%'
              OR hc.hospital_ownership ILIKE '%county%'
              OR hc.hospital_ownership ILIKE '%federal%'
              OR hc.hospital_ownership ILIKE '%municipal%'       THEN 'Government'
            WHEN hc.hospital_ownership ILIKE '%proprietary%'
              OR hc.hospital_ownership ILIKE '%for profit%'
              OR hc.hospital_ownership ILIKE '%investor%'        THEN 'Nonprofit'
            WHEN hc.hospital_ownership IS NOT NULL               THEN 'Other'
            -- No CMS hospital match: infer from 340B entity type
            WHEN ec.entity_type IN ('FQHCLA','FQHC638','STD','TB','BL','UI','NH')
              OR ec.entity_type LIKE 'RW%%'                      THEN 'Government'
            WHEN ec.entity_type IS NOT NULL                      THEN 'Nonprofit'
            ELSE NULL
        END                                         AS ownership_category
    FROM entity_ccn ec
    LEFT JOIN hospital_characteristics hc
           ON LPAD(ec.derived_ccn, 6, '0') = hc.ccn
    """

    with engine.begin() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_340b_hospital_profile CASCADE"))
        conn.execute(text(sql))
        print("  Created v_340b_hospital_profile")

    with engine.connect() as conn:
        r = conn.execute(text("""
            SELECT size_tier, COUNT(*) entities,
                   ROUND(AVG(net_patient_revenue_m)::numeric, 0) avg_rev_m
            FROM v_340b_hospital_profile
            WHERE net_patient_revenue_m IS NOT NULL
            GROUP BY size_tier ORDER BY avg_rev_m DESC
        """))
        print("\n  340B entities by size tier:")
        for row in r:
            print(f"    {row[0]}: {row[1]} entities, avg ${row[2]}M revenue")

        r = conn.execute(text("""
            SELECT COUNT(*) total,
                   SUM(CASE WHEN hospital_name IS NOT NULL THEN 1 ELSE 0 END) matched,
                   SUM(CASE WHEN is_cah THEN 1 ELSE 0 END) cah_entities,
                   SUM(CASE WHEN is_teaching THEN 1 ELSE 0 END) teaching_entities
            FROM v_340b_hospital_profile
        """))
        row = r.fetchone()
        print(f"\n  Total 340B entities: {row[0]:,} | HCRIS matched: {row[1]:,}")
        print(f"  Critical Access (CAH): {row[2]:,} | Teaching: {row[3]:,}")

        r = conn.execute(text("""
            SELECT COALESCE(ownership_category, 'Unclassified') as cat, COUNT(*) entities
            FROM v_340b_hospital_profile
            GROUP BY ownership_category ORDER BY entities DESC
        """))
        print("\n  340B entities by ownership:")
        for row in r:
            print(f"    {row[0]}: {row[1]:,}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--views-only", action="store_true",
                        help="Skip download/load; only recreate views")
    args = parser.parse_args()

    engine = get_engine()
    create_tables(engine)

    if not args.views_only:
        _download(HCRIS_URL, HCRIS_LOCAL, "HCRIS FY2023")
        hosp_url = _resolve_url(HOSP_META_URL, HOSP_FALLBACK)
        _download(hosp_url, HOSP_LOCAL, "Hospital General Information")

        hcris_df = parse_hcris(HCRIS_LOCAL)
        hosp_df  = parse_hospital_general(HOSP_LOCAL)
        load_to_db(engine, hcris_df, hosp_df)
    else:
        print("--views-only: skipping download/load")

    create_views(engine)

    print("\n" + "="*70)
    print("Tables loaded:")
    print("  hospital_characteristics - CCN, name, type, ownership,")
    print("                             beds, net patient revenue, teaching status")
    print()
    print("View created:")
    print("  v_340b_hospital_profile  - 340B entities enriched with hospital")
    print("                             financial and operational data")
    print()
    print("Example queries:")
    print()
    print("  -- Large teaching hospitals with 340B eligibility")
    print("  SELECT entity_name, entity_type, hospital_ownership,")
    print("         total_beds, net_patient_revenue_m, size_tier")
    print("  FROM v_340b_hospital_profile")
    print("  WHERE is_teaching = TRUE")
    print("    AND size_tier IN ('Large (>\\$2B)', 'Mid (\\$500M-\\$2B)')")
    print("  ORDER BY net_patient_revenue_m DESC;")
    print()
    print("  -- Join specialty Rx opportunity to hospital financials")
    print("  SELECT s.affiliated_health_system, h.size_tier, h.is_teaching,")
    print("         h.total_beds, s.total_specialty_spend, s.prescribers")
    print("  FROM v_specialty_rx_by_system s")
    print("  JOIN v_340b_hospital_profile h")
    print("    ON LOWER(TRIM(s.affiliated_health_system)) = LOWER(TRIM(h.entity_name))")
    print("  ORDER BY s.total_specialty_spend DESC;")
    print("="*70)

    engine.dispose()


if __name__ == "__main__":
    main()
