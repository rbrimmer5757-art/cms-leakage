"""
CMS Prescription Leakage Database Setup
========================================
This script will:
1. Create a PostgreSQL database called 'cms_leakage'
2. Create the schema (tables)
3. Download CMS Part D Prescriber data via API
4. Download NPI Registry data via API
5. Load everything into PostgreSQL

BEFORE RUNNING: Update YOUR_PASSWORD below with your PostgreSQL password.

Usage:
    python setup_cms_database.py
"""

import pandas as pd
import requests
import time
import sys
from sqlalchemy import create_engine, text

# ============================================================
# CONFIGURATION - UPDATE THIS WITH YOUR POSTGRES PASSWORD
# ============================================================
DB_PASSWORD = "RWB57"  # <-- CHANGE THIS
DB_HOST = "localhost"
DB_PORT = "5432"
DB_NAME = "cms_leakage"

# How many rows to pull from the Part D API (the full dataset is 25M+ rows)
# Start with 50,000 to test, increase later once everything works
PART_D_ROW_LIMIT = 50000

# Optional: filter Part D data to a specific state (e.g., "IN" for Indiana)
# Set to None to pull all states
STATE_FILTER = None  # Change to "IN", "CA", etc. to filter


# ============================================================
# STEP 1: CREATE THE DATABASE
# ============================================================
def create_database():
    print("=" * 60)
    print("STEP 1: Creating database 'cms_leakage'...")
    print("=" * 60)

    # Connect to the default 'postgres' database first
    engine = create_engine(
        f"postgresql://postgres:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/postgres",
        isolation_level="AUTOCOMMIT"
    )

    with engine.connect() as conn:
        # Check if database already exists
        result = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = 'cms_leakage'")
        )
        if result.fetchone():
            print("  Database 'cms_leakage' already exists. Skipping creation.")
        else:
            conn.execute(text("CREATE DATABASE cms_leakage"))
            print("  Database 'cms_leakage' created successfully!")

    engine.dispose()


# ============================================================
# STEP 2: CREATE THE SCHEMA (TABLES)
# ============================================================
def create_schema():
    print("\n" + "=" * 60)
    print("STEP 2: Creating tables...")
    print("=" * 60)

    engine = get_engine()

    with engine.connect() as conn:
        # Part D Prescriber by Provider and Drug table
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS part_d_prescribers (
                id SERIAL PRIMARY KEY,
                prscrbr_npi VARCHAR(20),
                prscrbr_last_org_name VARCHAR(200),
                prscrbr_first_name VARCHAR(100),
                prscrbr_city VARCHAR(100),
                prscrbr_state_abrvtn VARCHAR(5),
                prscrbr_state_fips VARCHAR(5),
                prscrbr_type VARCHAR(200),
                prscrbr_type_src VARCHAR(10),
                brnd_name VARCHAR(200),
                gnrc_name VARCHAR(200),
                tot_clms NUMERIC,
                tot_30day_fill_cnt NUMERIC,
                tot_day_suply NUMERIC,
                tot_drug_cst NUMERIC,
                tot_benes NUMERIC,
                ge65_sprsn_flag VARCHAR(5),
                ge65_tot_clms NUMERIC,
                ge65_tot_30day_fill_cnt NUMERIC,
                ge65_tot_drug_cst NUMERIC,
                ge65_tot_day_suply NUMERIC,
                ge65_bene_sprsn_flag VARCHAR(5),
                ge65_tot_benes NUMERIC
            );
        """))
        print("  Created table: part_d_prescribers")

        # NPI Registry table (simplified - key fields for mapping)
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS npi_registry (
                id SERIAL PRIMARY KEY,
                npi VARCHAR(20),
                entity_type_code VARCHAR(5),
                provider_organization_name VARCHAR(300),
                provider_last_name VARCHAR(200),
                provider_first_name VARCHAR(100),
                provider_credential_text VARCHAR(100),
                provider_business_practice_location_address_city_name VARCHAR(100),
                provider_business_practice_location_address_state_name VARCHAR(50),
                provider_business_practice_location_address_postal_code VARCHAR(20),
                healthcare_provider_taxonomy_code_1 VARCHAR(20),
                provider_enumeration_date VARCHAR(20),
                last_update_date VARCHAR(20),
                npi_deactivation_date VARCHAR(20),
                npi_reactivation_date VARCHAR(20),
                authorized_official_last_name VARCHAR(200),
                authorized_official_first_name VARCHAR(100),
                authorized_official_title_or_position VARCHAR(200),
                is_organization_subpart VARCHAR(5),
                parent_organization_lbn VARCHAR(300)
            );
        """))
        print("  Created table: npi_registry")

        # Hospital system affiliation mapping table (for manual or enriched mapping)
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS hospital_affiliations (
                id SERIAL PRIMARY KEY,
                npi VARCHAR(20),
                hospital_system_name VARCHAR(300),
                hospital_system_id VARCHAR(50),
                affiliation_source VARCHAR(50),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))
        print("  Created table: hospital_affiliations")

        # Create indexes for faster joins
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_part_d_npi ON part_d_prescribers(prscrbr_npi);
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_npi_registry_npi ON npi_registry(npi);
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_hospital_npi ON hospital_affiliations(npi);
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_part_d_state ON part_d_prescribers(prscrbr_state_abrvtn);
        """))
        print("  Created indexes on NPI columns")

        conn.commit()

    engine.dispose()
    print("  Schema creation complete!")


# ============================================================
# STEP 3: DOWNLOAD & LOAD PART D PRESCRIBER DATA
# ============================================================
def load_part_d_data():
    print("\n" + "=" * 60)
    print("STEP 3: Downloading Medicare Part D Prescriber data...")
    print("=" * 60)
    print(f"  Pulling {PART_D_ROW_LIMIT:,} rows via CMS API...")
    if STATE_FILTER:
        print(f"  Filtering to state: {STATE_FILTER}")

    # CMS data.cms.gov API endpoint for Part D by Provider and Drug
    # We use the data API with pagination
    base_url = "https://data.cms.gov/data-api/v1/dataset/3f28a63f-b614-400e-89e6-1513e3f5e921/data"

    all_rows = []
    offset = 0
    batch_size = 5000  # CMS API max per request

    while offset < PART_D_ROW_LIMIT:
        size = min(batch_size, PART_D_ROW_LIMIT - offset)
        params = {"size": size, "offset": offset}

        if STATE_FILTER:
            params["filter[Prscrbr_State_Abrvtn]"] = STATE_FILTER

        print(f"  Fetching rows {offset:,} to {offset + size:,}...", end=" ")

        try:
            resp = requests.get(base_url, params=params, timeout=60)
            resp.raise_for_status()
            data = resp.json()

            if not data:
                print("No more data.")
                break

            all_rows.extend(data)
            print(f"Got {len(data):,} rows")

            if len(data) < size:
                print("  Reached end of dataset.")
                break

            offset += size
            time.sleep(1)  # Be polite to the API

        except requests.exceptions.RequestException as e:
            print(f"\n  API Error: {e}")
            print("  The CMS API dataset ID may have changed.")
            print("  Visit: https://data.cms.gov/provider-summary-by-type-of-service/medicare-part-d-prescribers")
            print("  Click 'API' to get the current endpoint, then update this script.")
            if all_rows:
                print(f"  Proceeding with {len(all_rows):,} rows already downloaded.")
            break

    if not all_rows:
        print("\n  WARNING: No Part D data was downloaded.")
        print("  This may be due to an API change. See troubleshooting steps above.")
        return

    # Convert to DataFrame and clean up column names
    df = pd.DataFrame(all_rows)

    # Standardize column names to lowercase
    df.columns = [col.lower() for col in df.columns]

    print(f"\n  Downloaded {len(df):,} total rows")
    print(f"  Columns: {list(df.columns)}")

    # Load into PostgreSQL
    engine = get_engine()
    print("  Loading into PostgreSQL...")
    df.to_sql(
        "part_d_prescribers",
        engine,
        if_exists="append",
        index=False,
        method="multi",
        chunksize=1000
    )
    engine.dispose()
    print(f"  Loaded {len(df):,} rows into part_d_prescribers table!")


# ============================================================
# STEP 4: DOWNLOAD & LOAD NPI REGISTRY DATA
# ============================================================
def load_npi_data():
    print("\n" + "=" * 60)
    print("STEP 4: Downloading NPI Registry data...")
    print("=" * 60)

    engine = get_engine()

    # Get unique NPIs from the Part D data we already loaded
    with engine.connect() as conn:
        result = conn.execute(text(
            "SELECT DISTINCT prscrbr_npi FROM part_d_prescribers WHERE prscrbr_npi IS NOT NULL"
        ))
        npis = [row[0] for row in result.fetchall()]

    print(f"  Found {len(npis):,} unique NPIs in Part D data")
    print("  Looking up each NPI in the NPPES API...")

    # NPPES API - we'll look up NPIs in batches
    npi_url = "https://npiregistry.cms.hhs.gov/api/"
    npi_records = []
    batch_count = 0
    total_batches = (len(npis) + 199) // 200  # estimate

    # Process in batches (API supports single NPI lookup, so we batch requests)
    for i in range(0, min(len(npis), 5000), 1):  # Limit to 5000 lookups to start
        npi = npis[i]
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

                    # Get practice location (location type = DOM usually)
                    practice_addr = {}
                    for addr in addresses:
                        if addr.get("address_purpose") == "LOCATION":
                            practice_addr = addr
                            break
                    if not practice_addr and addresses:
                        practice_addr = addresses[0]

                    taxonomy_code = ""
                    if taxonomies:
                        # Get primary taxonomy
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

            # Progress update every 100 NPIs
            if (i + 1) % 100 == 0:
                print(f"  Looked up {i + 1:,} / {min(len(npis), 5000):,} NPIs... ({len(npi_records):,} found)")

            # Rate limiting - be polite to the API
            if (i + 1) % 20 == 0:
                time.sleep(1)

        except Exception as e:
            # Skip individual failures, continue with next NPI
            continue

    if not npi_records:
        print("  WARNING: No NPI data was downloaded.")
        return

    df_npi = pd.DataFrame(npi_records)
    print(f"\n  Downloaded {len(df_npi):,} NPI records")

    # Load into PostgreSQL
    print("  Loading into PostgreSQL...")
    df_npi.to_sql(
        "npi_registry",
        engine,
        if_exists="append",
        index=False,
        method="multi",
        chunksize=1000
    )
    engine.dispose()
    print(f"  Loaded {len(df_npi):,} rows into npi_registry table!")


# ============================================================
# STEP 5: CREATE USEFUL VIEWS FOR LEAKAGE ANALYSIS
# ============================================================
def create_views():
    print("\n" + "=" * 60)
    print("STEP 5: Creating analysis views...")
    print("=" * 60)

    engine = get_engine()
    with engine.connect() as conn:

        # View 1: Prescriber detail with organization info
        conn.execute(text("""
            CREATE OR REPLACE VIEW v_prescriber_detail AS
            SELECT
                p.prscrbr_npi,
                p.prscrbr_last_org_name,
                p.prscrbr_first_name,
                p.prscrbr_city,
                p.prscrbr_state_abrvtn,
                p.prscrbr_type,
                p.brnd_name,
                p.gnrc_name,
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

        # View 2: Summary by organization - useful for identifying leakage
        conn.execute(text("""
            CREATE OR REPLACE VIEW v_org_prescribing_summary AS
            SELECT
                n.provider_organization_name,
                n.parent_organization_lbn,
                n.provider_business_practice_location_address_state_name AS state,
                COUNT(DISTINCT p.prscrbr_npi) AS prescriber_count,
                SUM(p.tot_clms) AS total_claims,
                SUM(p.tot_drug_cst) AS total_drug_cost,
                SUM(p.tot_benes) AS total_beneficiaries,
                COUNT(DISTINCT p.gnrc_name) AS unique_drugs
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

        # View 3: Top drugs by prescriber - for identifying patterns
        conn.execute(text("""
            CREATE OR REPLACE VIEW v_top_drugs_by_prescriber AS
            SELECT
                p.prscrbr_npi,
                p.prscrbr_last_org_name,
                p.prscrbr_first_name,
                p.prscrbr_type,
                p.gnrc_name,
                p.brnd_name,
                p.tot_clms,
                p.tot_drug_cst,
                n.provider_organization_name,
                n.parent_organization_lbn
            FROM part_d_prescribers p
            LEFT JOIN npi_registry n ON p.prscrbr_npi = n.npi
            ORDER BY p.tot_drug_cst DESC;
        """))
        print("  Created view: v_top_drugs_by_prescriber")

        conn.commit()

    engine.dispose()
    print("  Views created successfully!")


# ============================================================
# STEP 6: VERIFY & PRINT SUMMARY
# ============================================================
def print_summary():
    print("\n" + "=" * 60)
    print("STEP 6: Database summary")
    print("=" * 60)

    engine = get_engine()
    with engine.connect() as conn:
        # Count rows in each table
        for table in ["part_d_prescribers", "npi_registry", "hospital_affiliations"]:
            result = conn.execute(text(f"SELECT COUNT(*) FROM {table}"))
            count = result.fetchone()[0]
            print(f"  {table}: {count:,} rows")

        # Sample from the joined view
        print("\n  Sample from v_prescriber_detail (top 5 by drug cost):")
        print("  " + "-" * 50)
        result = conn.execute(text("""
            SELECT
                prscrbr_last_org_name,
                prscrbr_state_abrvtn,
                gnrc_name,
                tot_clms,
                tot_drug_cst,
                provider_organization_name
            FROM v_prescriber_detail
            WHERE tot_drug_cst IS NOT NULL
            ORDER BY tot_drug_cst DESC
            LIMIT 5
        """))
        for row in result.fetchall():
            print(f"    {row[0]} | {row[1]} | {row[2]} | Claims: {row[3]} | Cost: ${row[4]:,.2f} | Org: {row[5]}")

    engine.dispose()

    print("\n" + "=" * 60)
    print("SETUP COMPLETE!")
    print("=" * 60)
    print("""
You can now query your database! Open pgAdmin or use Python:

    from sqlalchemy import create_engine, text
    engine = create_engine("postgresql://postgres:YOUR_PASSWORD@localhost:5432/cms_leakage")

    # Example: Find prescribers affiliated with a hospital system
    with engine.connect() as conn:
        result = conn.execute(text(\"\"\"
            SELECT * FROM v_org_prescribing_summary LIMIT 20
        \"\"\"))
        for row in result.fetchall():
            print(row)

NEXT STEPS FOR LEAKAGE ANALYSIS:
1. Populate hospital_affiliations table with your hospital system mappings
2. Compare prescribers within a system vs. prescriptions going outside
3. Use v_prescriber_detail view to see org affiliations alongside prescribing data
""")


# ============================================================
# HELPER FUNCTION
# ============================================================
def get_engine():
    return create_engine(
        f"postgresql://postgres:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )


# ============================================================
# MAIN
# ============================================================
if __name__ == "__main__":
    if DB_PASSWORD == "YOUR_PASSWORD":
        print("ERROR: Please edit this file and change DB_PASSWORD to your PostgreSQL password.")
        print("Open setup_cms_database.py in VS Code and update line 24.")
        sys.exit(1)

    print("CMS Prescription Leakage Database Setup")
    print("=" * 60)
    print()

    try:
        create_database()
        create_schema()
        load_part_d_data()
        load_npi_data()
        create_views()
        print_summary()
    except Exception as e:
        print(f"\nERROR: {e}")
        print("\nTroubleshooting:")
        print("  1. Is PostgreSQL running? Check pgAdmin or Services")
        print("  2. Is the password correct in this script?")
        print("  3. Do you have internet access for the API calls?")
        raise
