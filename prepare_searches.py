import csv
from pathlib import Path
from runtime_paths import get_data_dir
from agent_support import search_model_name

import catalog_check as checked

folder = get_data_dir()

rejected_lines = {
    line_number
    for line_number, variant_id, reason in checked.issues
}

prepared = []

for line_number, row in enumerate(checked.rows, start=2):
    if line_number in rejected_lines:
        continue

    clean_model = search_model_name(row["product_title"])

    search_query = (
        f"refurbished {clean_model} "
        f"{row['storage']} {row['color']} "
        f"{'Acceptable' if row['condition'] == 'Fair' else row['condition']} unlocked"
    )

    if row["competitor_source"] == "DERIVED_EXCELLENT":
        search_query = ""

    prepared.append({
        **row,
        "search_query": search_query,
        "search_status": "NOT CHECKED",
    })

if not prepared:
    raise SystemExit("HOLD: No catalogue entries passed the checks.")

file_path = folder / "competitor_searches.csv"
temporary_path = file_path.with_suffix(".tmp")

with temporary_path.open("w", newline="", encoding="utf-8-sig") as file:
    writer = csv.DictWriter(file, fieldnames=list(prepared[0]))
    writer.writeheader()
    writer.writerows(prepared)

temporary_path.replace(file_path)

amazon_rows = [
    row for row in prepared
    if row["competitor_source"] == "Amazon.ca"
]

print(f"\nSaved {len(prepared)} entries to {file_path.name}")
print(f"Amazon Excellent search targets: {len(amazon_rows)}")
bestbuy_rows = [row for row in prepared if row["competitor_source"] == "BestBuy.ca"]
derived_rows = [row for row in prepared if row["competitor_source"] == "DERIVED_EXCELLENT"]
print(f"Best Buy searches: {len(bestbuy_rows)}")
print(f"Calculated lower-grade prices (no direct search): {len(derived_rows)}")
