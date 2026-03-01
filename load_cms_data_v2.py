"""
CMS Prescription Leakage Database - Data Loader (FIXED)
========================================================
This script:
1. Downloads the latest Part D Prescriber data (2023 data year)
2. Loads it into PostgreSQL
3. Looks up NPI registry data for prescribers
4. Creates analysis views

BEFORE RUNNING: Update YOUR_PASSWORD below with your PostgreSQL password.

Usage:
    python load_cms_data_v2.py
"""

import pandas as pd
import requests
import time
import sys
import os
from sqlalchemy import create_engine, text

# ============================================================
# CONFIGURATION - UPDATE THIS WITH YOUR POSTGRES PASSWORD
# ============================================================
DB_PASSWORD = "RWB57"  # <-- CHANGE THIS
DB_HOST = "localhost"
DB_PORT = "5432"
DB_NAME = "cms_leakage"

# How many NPI lookups to do via the NPPES API
NPI_LOOKUP_LIMIT = 2000


def get_engine():
    return create_engine(
        f"postgresql://postgres:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )


# ============================================================
# STEP 0: CLEAN UP OLD VIEWS (fixes the "cannot drop columns" error)
# ============================================================
def cleanup_old_views():
    print("STEP 0: Cleaning up old views...")
    engine = get_engine()
    with engine.connect() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_prescriber_detail CASCADE"))
        conn.execute(text("DROP VIEW IF EXISTS v_org_prescribing_summary CASCADE"))
        conn.execute(text("DROP VIEW IF EXISTS v_top_drugs_by_prescriber CASCADE"))
        conn.commit()
    engine.dispose()
    print("  Old views dropped.\n")


# ============================================================
# STEP 1: DOWNLOAD PART D DATA
# ============================================================
def load_part_d_data():
    print("=" * 60)
    print("STEP 1: Downloading Medicare Part D Prescriber data...")
    print("=" * 60)

    # Current download URLs from catalog.data.gov (verified Feb 2026)
    # These are the "by Provider" summary files - most recent release (RY25)
    download_urls = [
        {
            "name": "Part D by Provider - Data Year 2023 (latest)",
            "url": "https://data.cms.gov/sites/default/files/2025-04/750769a3-bb0f-4f05-81dc-7dcb6e105cb0/MUP_DPR_RY25_P04_V10_DY23_NPI.csv",
            "filename": "part_d_provider_dy23.csv",
        },
        {
            "name": "Part D by Provider - Data Year 2022",
            "url": "https://data.cms.gov/sites/default/files/2025-11/429c776b-63ab-4976-8764-0b7f05db14bd/MUP_DPR_RY25_P04_V20_DY22_NPI.csv",
            "filename": "part_d_provider_dy22.csv",
        },
    ]

    engine = get_engine()

    # Clear existing data
    with engine.connect() as conn:
        conn.execute(text("DELETE FROM part_d_prescribers"))
        conn.commit()
    print("  Cleared existing data from part_d_prescribers table.\n")

    # Try each URL until one works
    success = False
    for source in download_urls:
        print(f"  Trying: {source['name']}")
        print(f"  URL: {source['url']}")

        try:
            print("  Downloading... (this may take 2-5 minutes for ~150MB)")
            resp = requests.get(source["url"], stream=True, timeout=600)
            resp.raise_for_status()

            # Check if we actually got CSV data (not an error page)
            content_type = resp.headers.get("Content-Type", "")
            content_length = int(resp.headers.get("Content-Length", 0))

            if content_length < 1000:
                print(f"  File too small ({content_length} bytes) - URL may be expired. Trying next...")
                continue

            print(f"  Expected file size: {content_length / (1024*1024):.1f} MB")

            # Save to local file
            local_file = source["filename"]
            downloaded = 0
            with open(local_file, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    f.write(chunk)
                    downloaded += len(chunk)
                    mb = downloaded / (1024 * 1024)
                    if int(mb) % 20 == 0 and int(mb) > 0 and downloaded % (1024 * 1024) < 1024 * 1024:
                        print(f"    Downloaded {mb:.0f} MB...")

            print(f"  Download complete! ({downloaded / (1024*1024):.1f} MB)")

            # Verify we got actual CSV data
            with open(local_file, "r", encoding="utf-8", errors="ignore") as f:
                first_line = f.readline()

            if "Prscrbr_NPI" not in first_line and "prscrbr_npi" not in first_line.lower():
                print(f"  File doesn't look like Part D data. First line: {first_line[:100]}")
                os.remove(local_file)
                continue

            # Load into PostgreSQL in chunks
            print("  Loading into PostgreSQL in chunks of 10,000 rows...")
            total_rows = 0
            chunk_num = 0

            for chunk_df in pd.read_csv(local_file, chunksize=10000, low_memory=False):
                # Lowercase all column names
                chunk_df.columns = [col.lower().strip() for col in chunk_df.columns]

                chunk_df.to_sql(
                    "part_d_prescribers",
                    engine,
                    if_exists="append",
                    index=False,
                    method="multi",
                    chunksize=1000,
                )

                chunk_num += 1
                total_rows += len(chunk_df)
                if chunk_num % 20 == 0:
                    print(f"    Loaded {total_rows:,} rows...")

            print(f"\n  SUCCESS! Loaded {total_rows:,} rows into part_d_prescribers")
            os.remove(local_file)
            print("  Cleaned up temporary file.")
            success = True
            break

        except requests.exceptions.RequestException as e:
            print(f"  Download failed: {e}")
            print("  Trying next URL...\n")
            continue
        except Exception as e:
            print(f"  Error: {e}")
            if os.path.exists(source["filename"]):
                os.remove(source["filename"])
            continue

    if not success:
        print("\n  All download URLs failed.")
        print("  MANUAL DOWNLOAD INSTRUCTIONS:")
        print("  1. Open your browser and go to:")
        print("     https://catalog.data.gov/dataset/medicare-part-d-prescribers-by-provider-a2fc0")
        print("  2. Find the latest CSV file (e.g., MUP_DPR_RY25_P04_V10_DY23_NPI.csv)")
        print("  3. Click 'Download'")
        print("  4. Save the file to C:\\cms-leakage\\ as 'part_d_manual.csv'")
        print("  5. Then run: python load_manual_csv.py")
        print()

        # Check if user already has a manual file
        manual_files = [f for f in os.listdir(".") if f.endswith(".csv") and "part_d" in f.lower()]
        if manual_files:
            print(f"  Found local CSV file: {manual_files[0]}")
            print(f"  Attempting to load it...")
            try:
                total_rows = 0
                for chunk_df in pd.read_csv(manual_files[0], chunksize=10000, low_memory=False):
                    chunk_df.columns = [col.lower().strip() for col in chunk_df.columns]
                    chunk_df.to_sql("part_d_prescribers", engine, if_exists="append", index=False, method="multi", chunksize=1000)
                    total_rows += len(chunk_df)
                print(f"  Loaded {total_rows:,} rows from local file!")
                success = True
            except Exception as e:
                print(f"  Error loading local file: {e}")

    engine.dispose()
    return success


# ============================================================
# STEP 2: DOWNLOAD NPI DATA
# ============================================================
def load_npi_data():
    print("\n" + "=" * 60)
    print("STEP 2: Downloading NPI Registry data...")
    print("=" * 60)

    engine = get_engine()

    with engine.connect() as conn:
        result = conn.execute(text(
            "SELECT DISTINCT prscrbr_npi FROM part_d_prescribers WHERE prscrbr_npi IS NOT NULL LIMIT :limit"
        ), {"limit": NPI_LOOKUP_LIMIT})
        npis = [row[0] for row in result.fetchall()]

    if not npis:
        print("  No NPIs found. Skipping.")
        engine.dispose()
        return False

    print(f"  Found {len(npis):,} unique NPIs to look up")
    est_minutes = max(1, len(npis) // 60)
    print(f"  Estimated time: ~{est_minutes} minutes")

    # Clear old NPI data
    with engine.connect() as conn:
        conn.execute(text("DELETE FROM npi_registry"))
        conn.commit()

    npi_url = "https://npiregistry.cms.hhs.gov/api/"
    npi_records = []
    looked_up = 0
    found = 0
    errors = 0

    for i, npi in enumerate(npis):
        try:
            resp = requests.get(
                npi_url,
                params={"version": "2.1", "number": npi},
                timeout=15
            )
            data = resp.json()

            if data.get("result_count", 0) > 0:
                for result in data["results"]:
                    basic = result.get("basic", {})
                    addresses = result.get("addresses", [])
                    taxonomies = result.get("taxonomies", [])

                    practice_addr = {}
                    for addr in addresses:
                        if addr.get("address_purpose") == "LOCATION":
                            practice_addr = addr
                            break
                    if not practice_addr and addresses:
                        practice_addr = addresses[0]

                    taxonomy_code = ""
                    if taxonomies:
                        for tax in taxonomies:
                            if tax.get("primary"):
                                taxonomy_code = tax.get("code", "")
                                break
                        if not taxonomy_code:
                            taxonomy_code = taxonomies[0].get("code", "")

                    record = {
                        "npi": str(result.get("number", "")),
                        "entity_type_code": str(result.get("enumeration_type", "")),
                        "provider_organization_name": basic.get("organization_name", ""),
                        "provider_last_name": basic.get("last_name", ""),
                        "provider_first_name": basic.get("first_name", ""),
                        "provider_credential_text": basic.get("credential", ""),
                        "provider_business_practice_location_address_city_name": practice_addr.get("city", ""),
                        "provider_business_practice_location_address_state_name": practice_addr.get("state", ""),
                        "provider_business_practice_location_address_postal_code": practice_addr.get("postal_code", ""),
                        "healthcare_provider_taxonomy_code_1": taxonomy_code,
                        "provider_enumeration_date": basic.get("enumeration_date", ""),
                        "last_update_date": basic.get("last_updated", ""),
                        "npi_deactivation_date": basic.get("deactivation_date", ""),
                        "npi_reactivation_date": basic.get("reactivation_date", ""),
                        "authorized_official_last_name": basic.get("authorized_official_last_name", ""),
                        "authorized_official_first_name": basic.get("authorized_official_first_name", ""),
                        "authorized_official_title_or_position": basic.get("authorized_official_title_or_position", ""),
                        "is_organization_subpart": basic.get("organizational_subpart", ""),
                        "parent_organization_lbn": basic.get("parent_organization_legal_business_name", ""),
                    }
                    npi_records.append(record)
                    found += 1

            looked_up += 1

            # Progress every 100
            if looked_up % 100 == 0:
                print(f"  Looked up {looked_up:,} / {len(npis):,} ({found:,} found, {errors} errors)")

            # Batch insert every 500
            if len(npi_records) >= 500:
                df_batch = pd.DataFrame(npi_records)
                df_batch.to_sql("npi_registry", engine, if_exists="append", index=False, method="multi", chunksize=500)
                npi_records = []

            # Rate limit
            if looked_up % 20 == 0:
                time.sleep(1)

        except Exception:
            errors += 1
            continue

    # Insert remaining
    if npi_records:
        df_batch = pd.DataFrame(npi_records)
        df_batch.to_sql("npi_registry", engine, if_exists="append", index=False, method="multi", chunksize=500)

    with engine.connect() as conn:
        result = conn.execute(text("SELECT COUNT(*) FROM npi_registry"))
        total = result.fetchone()[0]

    print(f"\n  SUCCESS! Loaded {total:,} NPI records ({errors} errors skipped)")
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

        # First, get the actual column names from the table
        result = conn.execute(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'part_d_prescribers'
            ORDER BY ordinal_position
        """))
        columns = [row[0] for row in result.fetchall()]
        print(f"  Part D table columns: {columns[:10]}...")

        # Build views based on actual columns available
        # The "by Provider" file typically has these key columns:
        # prscrbr_npi, prscrbr_last_org_name, prscrbr_first_name,
        # prscrbr_city, prscrbr_state_abrvtn, prscrbr_type,
        # tot_clms, tot_30day_fill_cnt, tot_drug_cst, tot_benes, etc.

        # Detect column names (they may vary slightly between releases)
        npi_col = next((c for c in columns if "npi" in c.lower() and "prscrbr" in c.lower()), "prscrbr_npi")
        name_col = next((c for c in columns if "last" in c.lower() and "org" in c.lower()), "prscrbr_last_org_name")
        first_col = next((c for c in columns if "first" in c.lower() and "prscrbr" in c.lower()), None)
        city_col = next((c for c in columns if "city" in c.lower()), None)
        state_col = next((c for c in columns if "state" in c.lower() and "abrvtn" in c.lower()), None)
        type_col = next((c for c in columns if "type" in c.lower() and "prscrbr" in c.lower()), None)
        claims_col = next((c for c in columns if c.lower() == "tot_clms"), None)
        cost_col = next((c for c in columns if c.lower() == "tot_drug_cst"), None)
        benes_col = next((c for c in columns if c.lower() == "tot_benes"), None)

        # Build the prescriber detail view dynamically
        p_cols = [f"p.{npi_col}"]
        if name_col: p_cols.append(f"p.{name_col}")
        if first_col: p_cols.append(f"p.{first_col}")
        if city_col: p_cols.append(f"p.{city_col}")
        if state_col: p_cols.append(f"p.{state_col}")
        if type_col: p_cols.append(f"p.{type_col}")
        if claims_col: p_cols.append(f"p.{claims_col}")
        if cost_col: p_cols.append(f"p.{cost_col}")
        if benes_col: p_cols.append(f"p.{benes_col}")

        view_sql = f"""
            CREATE VIEW v_prescriber_detail AS
            SELECT
                {', '.join(p_cols)},
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.healthcare_provider_taxonomy_code_1,
                h.hospital_system_name
            FROM part_d_prescribers p
            LEFT JOIN npi_registry n ON p.{npi_col} = n.npi
            LEFT JOIN hospital_affiliations h ON p.{npi_col} = h.npi
        """
        conn.execute(text(view_sql))
        print("  Created view: v_prescriber_detail")

        # Org summary view
        org_view_sql = f"""
            CREATE VIEW v_org_prescribing_summary AS
            SELECT
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.provider_business_practice_location_address_state_name AS state,
                COUNT(DISTINCT p.{npi_col}) AS prescriber_count,
                {"SUM(p." + claims_col + ") AS total_claims," if claims_col else ""}
                {"SUM(p." + cost_col + ") AS total_drug_cost," if cost_col else ""}
                {"SUM(p." + benes_col + ") AS total_beneficiaries" if benes_col else "COUNT(*) AS row_count"}
            FROM part_d_prescribers p
            JOIN npi_registry n ON p.{npi_col} = n.npi
            WHERE n.provider_organization_name IS NOT NULL
              AND n.provider_organization_name != ''
            GROUP BY
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.provider_business_practice_location_address_state_name
            {"ORDER BY total_drug_cost DESC" if cost_col else "ORDER BY prescriber_count DESC"}
        """
        conn.execute(text(org_view_sql))
        print("  Created view: v_org_prescribing_summary")

        conn.commit()

        # ---- SUMMARY ----
        print("\n  --- DATABASE SUMMARY ---")
        for table in ["part_d_prescribers", "npi_registry", "hospital_affiliations"]:
            result = conn.execute(text(f"SELECT COUNT(*) FROM {table}"))
            count = result.fetchone()[0]
            print(f"  {table}: {count:,} rows")

        # Sample data
        if cost_col:
            print(f"\n  --- SAMPLE: Top 5 prescribers by drug cost ---")
            result = conn.execute(text(f"""
                SELECT {npi_col}, {name_col}, {state_col or "'N/A'"}, {claims_col or '0'}, {cost_col}
                FROM part_d_prescribers
                WHERE {cost_col} IS NOT NULL
                ORDER BY {cost_col} DESC
                LIMIT 5
            """))
            for row in result.fetchall():
                print(f"    NPI: {row[0]} | {row[1]} | {row[2]} | Claims: {row[3]} | Cost: ${float(row[4] or 0):,.2f}")

        # Check NPI join
        result = conn.execute(text("SELECT COUNT(*) FROM npi_registry"))
        npi_count = result.fetchone()[0]
        if npi_count > 0:
            print(f"\n  --- SAMPLE: Prescribers with org affiliation ---")
            result = conn.execute(text(f"""
                SELECT p.{name_col}, p.{state_col or "'N/A'"},
                       n.provider_organization_name, n.parent_organization_lbn
                FROM part_d_prescribers p
                JOIN npi_registry n ON p.{npi_col} = n.npi
                WHERE n.provider_organization_name IS NOT NULL
                  AND n.provider_organization_name != ''
                LIMIT 5
            """))
            for row in result.fetchall():
                print(f"    {row[0]} | {row[1]} | Org: {row[2]} | Parent: {row[3]}")

    engine.dispose()

    print("\n" + "=" * 60)
    print("ALL DONE!")
    print("=" * 60)
    print("""
NEXT STEPS:
  - Open pgAdmin and explore your data
  - Run: SELECT * FROM v_org_prescribing_summary LIMIT 20;
  - To look up a specific org: 
    SELECT * FROM v_prescriber_detail 
    WHERE provider_organization_name ILIKE '%community health%';
""")


# ============================================================
# MAIN
# ============================================================
if __name__ == "__main__":
    if DB_PASSWORD == "YOUR_PASSWORD":
        print("ERROR: Please edit this file and change DB_PASSWORD to your PostgreSQL password.")
        sys.exit(1)

    print("\nCMS Prescription Leakage - Data Loader v2")
    print("=" * 60)

    try:
        cleanup_old_views()
        part_d_ok = load_part_d_data()
        if part_d_ok:
            load_npi_data()
        create_views_and_summary()
    except Exception as e:
        print(f"\nERROR: {e}")
        raise
