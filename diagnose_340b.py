"""Quick diagnostic — run this to understand why 340B views are empty."""
import glob, os
import pandas as pd
from sqlalchemy import create_engine, text

DB_PASSWORD = "RWB57"
engine = create_engine(f"postgresql://postgres:{DB_PASSWORD}@localhost:5432/cms_leakage")

# ---- If the Excel file is still here, show its actual column names ----
patterns = ["CoveredEntityReport*.xlsx", "*340b*.xlsx", "*CoveredEntity*.xlsx", "covered_entity*.xlsx"]
for pat in patterns:
    matches = glob.glob(pat)
    if matches:
        xl = pd.ExcelFile(matches[0])
        print(f"\n--- Excel file found: {matches[0]} ---")
        for sheet in xl.sheet_names:
            df = pd.read_excel(matches[0], sheet_name=sheet, nrows=0)
            normalized = [c.strip().lower().replace(" ", "_") for c in df.columns]
            print(f"  Sheet '{sheet}' columns (normalized): {normalized}")
        break
else:
    print("\n--- Excel file not found in current directory ---")

with engine.connect() as c:
    def q(label, sql, params=None):
        r = c.execute(text(sql), params or {})
        rows = r.fetchall()
        print(f"\n--- {label} ---")
        for row in rows:
            print(" ", row)

    q("Row counts",
      """SELECT 'covered_entities_340b' t, COUNT(*) n FROM covered_entities_340b
         UNION ALL SELECT 'contract_pharmacies_340b', COUNT(*) FROM contract_pharmacies_340b
         UNION ALL SELECT 'npi_registry', COUNT(*) FROM npi_registry
         UNION ALL SELECT 'part_d_prescribers', COUNT(*) FROM part_d_prescribers""")

    q("Distinct values in covered_entities_340b.participating",
      "SELECT participating, COUNT(*) FROM covered_entities_340b GROUP BY participating ORDER BY 2 DESC")

    q("Sample NPI values from covered_entities_340b",
      "SELECT id_340b, entity_name, npi FROM covered_entities_340b WHERE npi IS NOT NULL AND npi != '' LIMIT 5")

    q("Sample NPI values from npi_registry",
      "SELECT npi, provider_organization_name, parent_organization_lbn FROM npi_registry LIMIT 5")

    q("NPI overlap: covered_entities_340b ∩ npi_registry",
      """SELECT COUNT(*) AS overlapping_npis
         FROM covered_entities_340b ce
         JOIN npi_registry n ON ce.npi = n.npi""")

    q("NPI overlap: covered_entities_340b ∩ part_d_prescribers (direct)",
      """SELECT COUNT(*) AS overlapping_npis
         FROM covered_entities_340b ce
         JOIN part_d_prescribers p ON CAST(p.prscrbr_npi AS TEXT) = ce.npi""")

    q("Org name overlap (ce entity_name vs npi_registry provider_organization_name) — sample matches",
      """SELECT ce.entity_name, n.provider_organization_name, n.npi
         FROM covered_entities_340b ce
         JOIN npi_registry n
           ON LOWER(TRIM(n.provider_organization_name)) = LOWER(TRIM(ce.entity_name))
         LIMIT 10""")

    q("Org name overlap (ce entity_name vs npi_registry parent_organization_lbn) — sample matches",
      """SELECT ce.entity_name, n.parent_organization_lbn, n.npi
         FROM covered_entities_340b ce
         JOIN npi_registry n
           ON LOWER(TRIM(n.parent_organization_lbn)) = LOWER(TRIM(ce.entity_name))
         LIMIT 10""")

engine.dispose()
