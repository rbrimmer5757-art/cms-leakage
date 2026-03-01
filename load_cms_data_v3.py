"""
CMS Prescription Leakage Database - Data Loader v3 (FINAL FIX)
===============================================================
Fixes: Drops the old part_d_prescribers table and lets pandas
create it fresh from the CSV columns. Uses smaller batch sizes.

BEFORE RUNNING: Update YOUR_PASSWORD below.

Usage:
    cd C:\cms-leakage
    .\venv\Scripts\Activate.ps1
    python load_cms_data_v3.py
"""

import pandas as pd
import requests
import time
import sys
import os
from sqlalchemy import create_engine, text

# ============================================================
# CONFIGURATION
# ============================================================
DB_PASSWORD = "RWB57"  # <-- CHANGE THIS
DB_HOST = "localhost"
DB_PORT = "5432"
DB_NAME = "cms_leakage"
NPI_LOOKUP_LIMIT = 2000


def get_engine():
    return create_engine(
        f"postgresql://postgres:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )


# ============================================================
# STEP 0: RESET - Drop old tables/views and start clean
# ============================================================
def reset_database():
    print("STEP 0: Resetting database tables...")
    engine = get_engine()
    with engine.connect() as conn:
        # Drop views first (they depend on the tables)
        conn.execute(text("DROP VIEW IF EXISTS v_prescriber_detail CASCADE"))
        conn.execute(text("DROP VIEW IF EXISTS v_org_prescribing_summary CASCADE"))
        conn.execute(text("DROP VIEW IF EXISTS v_top_drugs_by_prescriber CASCADE"))

        # Drop the old part_d table (schema doesn't match CSV)
        conn.execute(text("DROP TABLE IF EXISTS part_d_prescribers CASCADE"))

        # Keep npi_registry and hospital_affiliations if they exist
        # (we'll recreate npi_registry data anyway)
        conn.execute(text("DELETE FROM npi_registry"))

        conn.commit()
    engine.dispose()
    print("  Done - old tables/views cleared.\n")


# ============================================================
# STEP 1: DOWNLOAD & LOAD PART D DATA
# ============================================================
def load_part_d_data():
    print("=" * 60)
    print("STEP 1: Downloading Medicare Part D data...")
    print("=" * 60)

    # Current URLs from catalog.data.gov (verified Feb 2026)
    download_urls = [
        {
            "name": "Part D by Provider - Data Year 2023 (latest, RY25)",
            "url": "https://data.cms.gov/sites/default/files/2025-04/750769a3-bb0f-4f05-81dc-7dcb6e105cb0/MUP_DPR_RY25_P04_V10_DY23_NPI.csv",
        },
        {
            "name": "Part D by Provider - Data Year 2022 (RY25 v2)",
            "url": "https://data.cms.gov/sites/default/files/2025-11/429c776b-63ab-4976-8764-0b7f05db14bd/MUP_DPR_RY25_P04_V20_DY22_NPI.csv",
        },
    ]

    engine = get_engine()
    local_file = "part_d_download.csv"

    for source in download_urls:
        print(f"\n  Trying: {source['name']}")
        print(f"  URL: {source['url'][:80]}...")

        try:
            print("  Downloading... (2-5 min for ~150MB)")
            resp = requests.get(source["url"], stream=True, timeout=600)
            resp.raise_for_status()

            content_length = int(resp.headers.get("Content-Length", 0))
            if content_length < 10000:
                print(f"  File too small ({content_length} bytes). Trying next...")
                continue

            print(f"  File size: {content_length / (1024*1024):.1f} MB")

            # Download to local file
            downloaded = 0
            with open(local_file, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    f.write(chunk)
                    downloaded += len(chunk)
                    mb = downloaded / (1024 * 1024)
                    # Progress every ~25MB
                    if int(mb) % 25 == 0 and int(mb) > 0 and abs(downloaded % (25 * 1024 * 1024)) < 1024 * 1024:
                        pct = (downloaded / content_length * 100) if content_length else 0
                        print(f"    {mb:.0f} MB downloaded ({pct:.0f}%)")

            print(f"  Download complete! ({downloaded / (1024*1024):.1f} MB)")

            # Verify it's a valid CSV
            with open(local_file, "r", encoding="utf-8", errors="ignore") as f:
                header = f.readline().strip()
            if "npi" not in header.lower():
                print(f"  Not a valid Part D CSV. Trying next URL...")
                os.remove(local_file)
                continue

            # Load into PostgreSQL
            # Key change: let pandas CREATE the table with if_exists="replace"
            # on first chunk, then "append" for the rest
            print("\n  Loading into PostgreSQL...")
            print("  (This will take a few minutes for ~1.2M rows)")
            total_rows = 0
            first_chunk = True

            for chunk_df in pd.read_csv(local_file, chunksize=5000, low_memory=False):
                # Lowercase column names
                chunk_df.columns = [c.lower().strip() for c in chunk_df.columns]

                # Use "replace" on first chunk (creates the table), "append" after
                if_exists = "replace" if first_chunk else "append"

                chunk_df.to_sql(
                    "part_d_prescribers",
                    engine,
                    if_exists=if_exists,
                    index=False,
                )

                first_chunk = False
                total_rows += len(chunk_df)

                if total_rows % 50000 == 0:
                    print(f"    Loaded {total_rows:,} rows...")

            print(f"\n  SUCCESS! Loaded {total_rows:,} rows")

            # Add index on NPI for fast joins
            print("  Creating index on prscrbr_npi...")
            with engine.connect() as conn:
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS idx_part_d_npi ON part_d_prescribers (prscrbr_npi)"
                ))
                conn.commit()
            print("  Index created.")

            os.remove(local_file)
            engine.dispose()
            return True

        except requests.exceptions.RequestException as e:
            print(f"  Download failed: {e}")
            if os.path.exists(local_file):
                os.remove(local_file)
            continue
        except Exception as e:
            print(f"  Error: {e}")
            import traceback
            traceback.print_exc()
            if os.path.exists(local_file):
                os.remove(local_file)
            continue

    # If all downloads failed, check for manual file
    print("\n  All automatic downloads failed.")
    manual_files = [f for f in os.listdir(".") if f.endswith(".csv") and "part" in f.lower()]
    if manual_files:
        print(f"  Found local file: {manual_files[0]} — loading it...")
        try:
            total_rows = 0
            first_chunk = True
            for chunk_df in pd.read_csv(manual_files[0], chunksize=5000, low_memory=False):
                chunk_df.columns = [c.lower().strip() for c in chunk_df.columns]
                if_exists = "replace" if first_chunk else "append"
                chunk_df.to_sql("part_d_prescribers", engine, if_exists=if_exists, index=False)
                first_chunk = False
                total_rows += len(chunk_df)
                if total_rows % 50000 == 0:
                    print(f"    Loaded {total_rows:,} rows...")
            print(f"  Loaded {total_rows:,} rows from local file!")
            with engine.connect() as conn:
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_part_d_npi ON part_d_prescribers (prscrbr_npi)"))
                conn.commit()
            engine.dispose()
            return True
        except Exception as e:
            print(f"  Error: {e}")

    print("\n  MANUAL DOWNLOAD INSTRUCTIONS:")
    print("  1. Go to: https://catalog.data.gov/dataset/medicare-part-d-prescribers-by-provider-a2fc0")
    print("  2. Find 'MUP_DPR_RY25_P04_V10_DY23_NPI.csv' and click Download")
    print("  3. Save it to C:\\cms-leakage\\")
    print("  4. Rename it to: part_d_manual.csv")
    print("  5. Re-run this script")

    engine.dispose()
    return False


# ============================================================
# STEP 2: LOAD NPI DATA
# ============================================================
def load_npi_data():
    print("\n" + "=" * 60)
    print("STEP 2: Looking up NPI Registry data...")
    print("=" * 60)

    engine = get_engine()

    with engine.connect() as conn:
        result = conn.execute(text(
            "SELECT DISTINCT prscrbr_npi FROM part_d_prescribers "
            "WHERE prscrbr_npi IS NOT NULL LIMIT :limit"
        ), {"limit": NPI_LOOKUP_LIMIT})
        npis = [str(row[0]) for row in result.fetchall()]

    if not npis:
        print("  No NPIs found. Skipping.")
        engine.dispose()
        return False

    print(f"  Found {len(npis):,} unique NPIs to look up")
    est_min = max(1, len(npis) // 60)
    print(f"  Estimated time: ~{est_min} minutes\n")

    # Clear old NPI data
    with engine.connect() as conn:
        conn.execute(text("DELETE FROM npi_registry"))
        conn.commit()

    npi_url = "https://npiregistry.cms.hhs.gov/api/"
    npi_records = []
    found = 0
    errors = 0

    for i, npi in enumerate(npis):
        try:
            resp = requests.get(npi_url, params={"version": "2.1", "number": npi}, timeout=15)
            data = resp.json()

            if data.get("result_count", 0) > 0:
                r = data["results"][0]
                basic = r.get("basic", {})
                addrs = r.get("addresses", [])
                taxes = r.get("taxonomies", [])

                pa = next((a for a in addrs if a.get("address_purpose") == "LOCATION"), addrs[0] if addrs else {})
                tc = ""
                for t in taxes:
                    if t.get("primary"):
                        tc = t.get("code", "")
                        break
                if not tc and taxes:
                    tc = taxes[0].get("code", "")

                npi_records.append({
                    "npi": str(r.get("number", "")),
                    "entity_type_code": str(r.get("enumeration_type", "")),
                    "provider_organization_name": basic.get("organization_name", ""),
                    "provider_last_name": basic.get("last_name", ""),
                    "provider_first_name": basic.get("first_name", ""),
                    "provider_credential_text": basic.get("credential", ""),
                    "provider_business_practice_location_address_city_name": pa.get("city", ""),
                    "provider_business_practice_location_address_state_name": pa.get("state", ""),
                    "provider_business_practice_location_address_postal_code": pa.get("postal_code", ""),
                    "healthcare_provider_taxonomy_code_1": tc,
                    "provider_enumeration_date": basic.get("enumeration_date", ""),
                    "last_update_date": basic.get("last_updated", ""),
                    "npi_deactivation_date": basic.get("deactivation_date", ""),
                    "npi_reactivation_date": basic.get("reactivation_date", ""),
                    "authorized_official_last_name": basic.get("authorized_official_last_name", ""),
                    "authorized_official_first_name": basic.get("authorized_official_first_name", ""),
                    "authorized_official_title_or_position": basic.get("authorized_official_title_or_position", ""),
                    "is_organization_subpart": basic.get("organizational_subpart", ""),
                    "parent_organization_lbn": basic.get("parent_organization_legal_business_name", ""),
                })
                found += 1

            # Progress
            if (i + 1) % 100 == 0:
                print(f"  {i+1:,}/{len(npis):,} looked up ({found:,} found, {errors} errors)")

            # Batch insert every 500
            if len(npi_records) >= 500:
                pd.DataFrame(npi_records).to_sql(
                    "npi_registry", engine, if_exists="append", index=False
                )
                npi_records = []

            # Rate limit
            if (i + 1) % 20 == 0:
                time.sleep(1)

        except Exception:
            errors += 1

    # Insert remaining
    if npi_records:
        pd.DataFrame(npi_records).to_sql(
            "npi_registry", engine, if_exists="append", index=False
        )

    with engine.connect() as conn:
        result = conn.execute(text("SELECT COUNT(*) FROM npi_registry"))
        total = result.fetchone()[0]

    print(f"\n  SUCCESS! {total:,} NPI records loaded ({errors} errors)")
    engine.dispose()
    return True


# ============================================================
# STEP 3: CREATE VIEWS & SUMMARY
# ============================================================
def create_views_and_summary():
    print("\n" + "=" * 60)
    print("STEP 3: Creating analysis views...")
    print("=" * 60)

    engine = get_engine()
    with engine.connect() as conn:

        # Get actual columns
        result = conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'part_d_prescribers' ORDER BY ordinal_position"
        ))
        cols = [r[0] for r in result.fetchall()]
        print(f"  Columns: {cols[:8]}... ({len(cols)} total)")

        # Detect key columns
        npi = next((c for c in cols if "npi" in c and "prscrbr" in c), None)
        name = next((c for c in cols if "last" in c and "org" in c), None)
        first = next((c for c in cols if "first" in c and "prscrbr" in c), None)
        city = next((c for c in cols if "city" in c), None)
        state = next((c for c in cols if "state" in c and "abrvtn" in c), None)
        ptype = next((c for c in cols if c == "prscrbr_type"), None)
        clms = next((c for c in cols if c == "tot_clms"), None)
        cost = next((c for c in cols if c == "tot_drug_cst"), None)
        benes = next((c for c in cols if c == "tot_benes"), None)

        if not npi:
            print("  ERROR: Could not find NPI column!")
            return

        # Build select list
        pcols = [f"p.{npi}"]
        for c in [name, first, city, state, ptype, clms, cost, benes]:
            if c:
                pcols.append(f"p.{c}")

        # View 1: Prescriber detail
        conn.execute(text("DROP VIEW IF EXISTS v_prescriber_detail CASCADE"))
        conn.execute(text(f"""
            CREATE VIEW v_prescriber_detail AS
            SELECT {', '.join(pcols)},
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.healthcare_provider_taxonomy_code_1,
                h.hospital_system_name
            FROM part_d_prescribers p
            LEFT JOIN npi_registry n ON CAST(p.{npi} AS TEXT) = n.npi
            LEFT JOIN hospital_affiliations h ON CAST(p.{npi} AS TEXT) = h.npi
        """))
        print("  Created: v_prescriber_detail")

        # View 2: Org summary
        cost_select = f"SUM(p.{cost}) AS total_drug_cost," if cost else ""
        clms_select = f"SUM(p.{clms}) AS total_claims," if clms else ""
        benes_select = f"SUM(p.{benes}) AS total_beneficiaries" if benes else "COUNT(*) AS row_count"
        order = f"ORDER BY total_drug_cost DESC" if cost else "ORDER BY prescriber_count DESC"

        conn.execute(text("DROP VIEW IF EXISTS v_org_prescribing_summary CASCADE"))
        conn.execute(text(f"""
            CREATE VIEW v_org_prescribing_summary AS
            SELECT
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.provider_business_practice_location_address_state_name AS state,
                COUNT(DISTINCT p.{npi}) AS prescriber_count,
                {clms_select}
                {cost_select}
                {benes_select}
            FROM part_d_prescribers p
            JOIN npi_registry n ON CAST(p.{npi} AS TEXT) = n.npi
            WHERE n.provider_organization_name IS NOT NULL
              AND n.provider_organization_name != ''
            GROUP BY n.provider_organization_name, n.parent_organization_lbn,
                     n.provider_business_practice_location_address_state_name
            {order}
        """))
        print("  Created: v_org_prescribing_summary")
        conn.commit()

        # Summary
        print("\n  --- DATABASE SUMMARY ---")
        for tbl in ["part_d_prescribers", "npi_registry", "hospital_affiliations"]:
            r = conn.execute(text(f"SELECT COUNT(*) FROM {tbl}"))
            print(f"  {tbl}: {r.fetchone()[0]:,} rows")

        # Sample
        if cost:
            print(f"\n  --- TOP 5 PRESCRIBERS BY DRUG COST ---")
            r = conn.execute(text(f"""
                SELECT {npi}, {name}, {state or "'N/A'"}, {clms or '0'}, {cost}
                FROM part_d_prescribers
                WHERE {cost} IS NOT NULL
                ORDER BY {cost} DESC LIMIT 5
            """))
            for row in r.fetchall():
                print(f"    NPI {row[0]} | {row[1]} | {row[2]} | Claims: {row[3]} | Cost: ${float(row[4] or 0):,.2f}")

        # NPI join sample
        r = conn.execute(text("SELECT COUNT(*) FROM npi_registry"))
        if r.fetchone()[0] > 0:
            print(f"\n  --- SAMPLE: PRESCRIBERS WITH ORG AFFILIATION ---")
            r = conn.execute(text(f"""
                SELECT p.{name}, p.{state or "'N/A'"},
                       n.provider_organization_name, n.parent_organization_lbn
                FROM part_d_prescribers p
                JOIN npi_registry n ON CAST(p.{npi} AS TEXT) = n.npi
                WHERE n.provider_organization_name IS NOT NULL
                  AND n.provider_organization_name != ''
                LIMIT 5
            """))
            for row in r.fetchall():
                print(f"    {row[0]} | {row[1]} | Org: {row[2]} | Parent: {row[3] or 'N/A'}")

    engine.dispose()
    print("\n" + "=" * 60)
    print("ALL DONE!")
    print("=" * 60)
    print("""
YOUR DATABASE IS READY! Try these queries in pgAdmin:

  SELECT * FROM v_org_prescribing_summary LIMIT 20;

  SELECT * FROM v_prescriber_detail
  WHERE provider_organization_name ILIKE '%community%';

  -- Indiana prescribers by cost
  SELECT prscrbr_last_org_name, tot_drug_cst, tot_clms
  FROM part_d_prescribers
  WHERE prscrbr_state_abrvtn = 'IN'
  ORDER BY tot_drug_cst DESC LIMIT 20;
""")


# ============================================================
if __name__ == "__main__":
    if DB_PASSWORD == "YOUR_PASSWORD":
        print("ERROR: Update DB_PASSWORD in this file first!")
        sys.exit(1)

    print("\nCMS Prescription Leakage - Data Loader v3")
    print("=" * 60)

    try:
        reset_database()
        ok = load_part_d_data()
        if ok:
            load_npi_data()
        create_views_and_summary()
    except Exception as e:
        print(f"\nFATAL ERROR: {e}")
        import traceback
        traceback.print_exc()
