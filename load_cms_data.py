"""
CMS Prescription Leakage Database - Data Loader
================================================
This script downloads CMS Part D data and NPI registry data,
then loads it into your existing cms_leakage PostgreSQL database.

The database and tables were already created by the first run.
This script just handles the data download and loading.

BEFORE RUNNING: Update YOUR_PASSWORD below with your PostgreSQL password.

Usage:
    python load_cms_data.py
"""

import pandas as pd
import requests
import time
import sys
import os
import io
from sqlalchemy import create_engine, text

# ============================================================
# CONFIGURATION - UPDATE THIS WITH YOUR POSTGRES PASSWORD
# ============================================================
DB_PASSWORD = "RWB57"  # <-- CHANGE THIS
DB_HOST = "localhost"
DB_PORT = "5432"
DB_NAME = "cms_leakage"

# How many NPI lookups to do (each is a separate API call)
# Start with 2000, increase later
NPI_LOOKUP_LIMIT = 2000


def get_engine():
    return create_engine(
        f"postgresql://postgres:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )


# ============================================================
# STEP 1: DOWNLOAD PART D DATA VIA DIRECT CSV
# ============================================================
def load_part_d_data():
    print("=" * 60)
    print("STEP 1: Downloading Medicare Part D Prescriber data...")
    print("=" * 60)
    print()

    # Direct CSV download URLs from data.cms.gov
    # These are the "by Provider and Drug" files - most useful for leakage analysis
    # The file naming pattern: MUP_DPR_RY{release year}_P04_V10_DY{data year}_NPIBN.csv
    csv_urls = {
        "2022": "https://data.cms.gov/sites/default/files/2024-05/e96d4731-f81e-4ad3-b013-2ad72ea09b2d/MUP_DPR_RY24_P04_V10_DY22_NPIBN.csv",
        "2021": "https://data.cms.gov/sites/default/files/2024-05/43359391-e7fa-40b9-9bd4-5dc295e18712/MUP_DPR_RY24_P04_V10_DY21_NPIBN.csv",
    }

    # Also try the "by Provider" summary file (smaller, easier to start with)
    provider_summary_url = "https://data.cms.gov/sites/default/files/2024-05/f5a0c2e6-5e63-47ee-82c0-e7f5b7a5c71c/MUP_DPR_RY24_P04_V10_DY22_NPI.csv"

    print("  IMPORTANT: The Part D 'by Provider and Drug' file is very large (~4-9 GB).")
    print("  We'll try to download and process it in chunks.")
    print()

    # Try the Provider-level summary first (much smaller, ~150MB)
    print("  Attempting to download Part D 'by Provider' summary file (2022)...")
    print("  URL:", provider_summary_url)
    print()

    engine = get_engine()

    # First, let's clear any old data
    with engine.connect() as conn:
        conn.execute(text("DELETE FROM part_d_prescribers"))
        conn.commit()
    print("  Cleared existing data from part_d_prescribers table.")

    try:
        # Download in streaming mode to handle large files
        print("  Downloading... (this may take a few minutes)")
        resp = requests.get(provider_summary_url, stream=True, timeout=300)
        resp.raise_for_status()

        # Save to local file first
        local_file = "part_d_provider_2022.csv"
        total_size = 0
        with open(local_file, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):  # 1MB chunks
                f.write(chunk)
                total_size += len(chunk)
                # Print progress every 10MB
                if total_size % (10 * 1024 * 1024) < 1024 * 1024:
                    print(f"    Downloaded {total_size / (1024*1024):.0f} MB...")

        print(f"  Download complete! File size: {total_size / (1024*1024):.1f} MB")
        print()

        # Read and load in chunks
        print("  Reading CSV and loading into PostgreSQL in chunks...")
        chunk_num = 0
        total_rows = 0

        for chunk_df in pd.read_csv(local_file, chunksize=10000, low_memory=False):
            # Standardize column names to match our schema
            chunk_df.columns = [col.lower().strip() for col in chunk_df.columns]

            # Map columns to our table schema
            # The Provider-level file has columns like:
            # Prscrbr_NPI, Prscrbr_Last_Org_Name, Prscrbr_First_Name,
            # Prscrbr_City, Prscrbr_State_Abrvtn, Prscrbr_Type, etc.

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
            if chunk_num % 10 == 0:
                print(f"    Loaded {total_rows:,} rows...")

        print(f"\n  SUCCESS! Loaded {total_rows:,} rows into part_d_prescribers")

        # Clean up local file
        os.remove(local_file)
        print(f"  Cleaned up temporary file.")

    except requests.exceptions.RequestException as e:
        print(f"\n  Download failed: {e}")
        print()
        print("  MANUAL DOWNLOAD OPTION:")
        print("  The direct download URL may have changed. Here's what to do:")
        print()
        print("  1. Go to: https://data.cms.gov/provider-summary-by-type-of-service/medicare-part-d-prescribers/medicare-part-d-prescribers-by-provider")
        print("  2. Click the 'Download' button")
        print("  3. Choose the most recent year CSV")
        print("  4. Save the file as 'part_d_provider_2022.csv' in C:\\cms-leakage\\")
        print("  5. Then run: python load_csv_manual.py")
        print()
        print("  Alternatively, try the API method:")
        print("  1. On the same page, click the 'API' button")
        print("  2. Copy the API endpoint URL")
        print("  3. I can update the script with the new URL")
        return False

    except Exception as e:
        print(f"\n  Error processing CSV: {e}")
        # Clean up
        if os.path.exists(local_file):
            os.remove(local_file)
        return False

    engine.dispose()
    return True


# ============================================================
# STEP 2: DOWNLOAD NPI DATA FOR MATCHED PRESCRIBERS
# ============================================================
def load_npi_data():
    print("\n" + "=" * 60)
    print("STEP 2: Downloading NPI Registry data...")
    print("=" * 60)

    engine = get_engine()

    # Get unique NPIs from Part D data
    with engine.connect() as conn:
        result = conn.execute(text(
            "SELECT DISTINCT prscrbr_npi FROM part_d_prescribers WHERE prscrbr_npi IS NOT NULL LIMIT :limit"
        ), {"limit": NPI_LOOKUP_LIMIT})
        npis = [row[0] for row in result.fetchall()]

    if not npis:
        print("  No NPIs found in part_d_prescribers table. Skipping NPI lookup.")
        return False

    print(f"  Found {len(npis):,} unique NPIs to look up")
    print(f"  Will query NPPES API for each (limit: {NPI_LOOKUP_LIMIT})")
    print(f"  Estimated time: ~{len(npis) // 20} minutes")
    print()

    # Clear old NPI data
    with engine.connect() as conn:
        conn.execute(text("DELETE FROM npi_registry"))
        conn.commit()

    npi_url = "https://npiregistry.cms.hhs.gov/api/"
    npi_records = []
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

                    # Get practice location
                    practice_addr = {}
                    for addr in addresses:
                        if addr.get("address_purpose") == "LOCATION":
                            practice_addr = addr
                            break
                    if not practice_addr and addresses:
                        practice_addr = addresses[0]

                    # Get primary taxonomy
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

            # Progress every 100
            if (i + 1) % 100 == 0:
                print(f"  Looked up {i + 1:,} / {len(npis):,} NPIs ({len(npi_records):,} found, {errors} errors)")

            # Batch insert every 500 records to avoid memory issues
            if len(npi_records) >= 500:
                df_batch = pd.DataFrame(npi_records)
                df_batch.to_sql("npi_registry", engine, if_exists="append", index=False, method="multi", chunksize=500)
                npi_records = []

            # Rate limit: ~20 requests per second
            if (i + 1) % 20 == 0:
                time.sleep(1)

        except Exception as e:
            errors += 1
            continue

    # Insert remaining records
    if npi_records:
        df_batch = pd.DataFrame(npi_records)
        df_batch.to_sql("npi_registry", engine, if_exists="append", index=False, method="multi", chunksize=500)

    # Count total loaded
    with engine.connect() as conn:
        result = conn.execute(text("SELECT COUNT(*) FROM npi_registry"))
        total = result.fetchone()[0]

    print(f"\n  SUCCESS! Loaded {total:,} NPI records")
    print(f"  ({errors} lookup errors skipped)")

    engine.dispose()
    return True


# ============================================================
# STEP 3: RECREATE VIEWS AND PRINT SUMMARY
# ============================================================
def create_views_and_summary():
    print("\n" + "=" * 60)
    print("STEP 3: Creating analysis views & summary...")
    print("=" * 60)

    engine = get_engine()
    with engine.connect() as conn:

        # View: Prescriber with org info
        conn.execute(text("""
            CREATE OR REPLACE VIEW v_prescriber_detail AS
            SELECT
                p.prscrbr_npi,
                p.prscrbr_last_org_name,
                p.prscrbr_first_name,
                p.prscrbr_city,
                p.prscrbr_state_abrvtn,
                p.prscrbr_type,
                p.tot_clms,
                p.tot_drug_cst,
                p.tot_benes,
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.healthcare_provider_taxonomy_code_1,
                h.hospital_system_name
            FROM part_d_prescribers p
            LEFT JOIN npi_registry n ON p.prscrbr_npi = n.npi
            LEFT JOIN hospital_affiliations h ON p.prscrbr_npi = h.npi;
        """))
        print("  Created view: v_prescriber_detail")

        # View: Org-level summary
        conn.execute(text("""
            CREATE OR REPLACE VIEW v_org_prescribing_summary AS
            SELECT
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.provider_business_practice_location_address_state_name AS state,
                COUNT(DISTINCT p.prscrbr_npi) AS prescriber_count,
                SUM(p.tot_clms) AS total_claims,
                SUM(p.tot_drug_cst) AS total_drug_cost,
                SUM(p.tot_benes) AS total_beneficiaries
            FROM part_d_prescribers p
            JOIN npi_registry n ON p.prscrbr_npi = n.npi
            WHERE n.provider_organization_name IS NOT NULL
              AND n.provider_organization_name != ''
            GROUP BY
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.provider_business_practice_location_address_state_name
            ORDER BY total_drug_cost DESC;
        """))
        print("  Created view: v_org_prescribing_summary")

        conn.commit()

        # Print summary
        print("\n  --- DATABASE SUMMARY ---")
        for table in ["part_d_prescribers", "npi_registry", "hospital_affiliations"]:
            result = conn.execute(text(f"SELECT COUNT(*) FROM {table}"))
            count = result.fetchone()[0]
            print(f"  {table}: {count:,} rows")

        # Sample data
        print("\n  --- SAMPLE: Top prescribers by cost ---")
        result = conn.execute(text("""
            SELECT
                prscrbr_npi,
                prscrbr_last_org_name,
                prscrbr_state_abrvtn,
                tot_clms,
                tot_drug_cst
            FROM part_d_prescribers
            WHERE tot_drug_cst IS NOT NULL
            ORDER BY tot_drug_cst DESC
            LIMIT 5
        """))
        for row in result.fetchall():
            cost = float(row[4]) if row[4] else 0
            claims = row[3] if row[3] else 0
            print(f"    NPI: {row[0]} | {row[1]} | {row[2]} | Claims: {claims} | Cost: ${cost:,.2f}")

        # Sample joined data if NPI data exists
        result = conn.execute(text("SELECT COUNT(*) FROM npi_registry"))
        if result.fetchone()[0] > 0:
            print("\n  --- SAMPLE: Prescribers with org affiliation ---")
            result = conn.execute(text("""
                SELECT
                    p.prscrbr_last_org_name,
                    p.prscrbr_state_abrvtn,
                    n.provider_organization_name,
                    n.parent_organization_lbn,
                    p.tot_drug_cst
                FROM part_d_prescribers p
                JOIN npi_registry n ON p.prscrbr_npi = n.npi
                WHERE n.provider_organization_name IS NOT NULL
                  AND n.provider_organization_name != ''
                ORDER BY p.tot_drug_cst DESC
                LIMIT 5
            """))
            for row in result.fetchall():
                cost = float(row[4]) if row[4] else 0
                print(f"    {row[0]} | {row[1]} | Org: {row[2]} | Parent: {row[3]} | Cost: ${cost:,.2f}")

    engine.dispose()

    print("\n" + "=" * 60)
    print("ALL DONE!")
    print("=" * 60)
    print("""
Your database is loaded! You can now query it via pgAdmin or Python.

EXAMPLE QUERIES TO TRY (in pgAdmin or Python):

-- Top organizations by total prescribing cost
SELECT * FROM v_org_prescribing_summary LIMIT 20;

-- Find all prescribers for a specific hospital system
SELECT * FROM v_prescriber_detail
WHERE provider_organization_name ILIKE '%mayo%';

-- Compare prescribing patterns across orgs in a state
SELECT provider_organization_name, total_claims, total_drug_cost
FROM v_org_prescribing_summary
WHERE state = 'IN'
ORDER BY total_drug_cost DESC;
""")


# ============================================================
# MAIN
# ============================================================
if __name__ == "__main__":
    if DB_PASSWORD == "YOUR_PASSWORD":
        print("ERROR: Please edit this file and change DB_PASSWORD to your PostgreSQL password.")
        sys.exit(1)

    print()
    print("CMS Prescription Leakage - Data Loader")
    print("=" * 60)
    print()

    try:
        part_d_ok = load_part_d_data()

        if part_d_ok:
            load_npi_data()

        create_views_and_summary()

    except Exception as e:
        print(f"\nERROR: {e}")
        print("\nTroubleshooting:")
        print("  1. Is PostgreSQL running?")
        print("  2. Is the password correct?")
        print("  3. Did you run setup_cms_database.py first?")
        print("  4. Do you have internet access?")
        raise
