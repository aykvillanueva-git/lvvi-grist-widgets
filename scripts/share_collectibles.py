#!/usr/bin/env python3
"""Copy each office's collectibles data into its shareable team-site doc.

The office docs (Dagupan, Pozorrubio) stay private on Ayk's personal site. Staff
get a separate "Collectibles" doc on their office's team site (lvvi-dag /
lvvi-poz) holding ONLY what the Collectibles Search & Filter, Group Summary and Tax & Contribution
Transactions widgets read:

    Clients            id, code, name, tradename, office, handler, fee_group, ytd other-fee totals
    Fee_Schedule       fees + start month
    Collectibles       expected / collected / outstanding per client
    Tax_Contri_Ledger  tax & contribution collected vs remitted (cache)
    Daily_cash_collections  2026 rows that carry fee/tax/contribution lines the widget shows

Row ids are kept identical to the source so the widget's lookups (client,
fee_group, fee_schedule_entry) work unchanged -- the same widget file is used.
Formula columns are copied as plain values (the shared doc has no formulas).

Runs at the end of every refresh (refresh-fund.yml) or on its own
(share-collectibles.yml). Tables/columns missing in a target doc are created
automatically, so adding a column to COPY below is all it takes.

    GRIST_API_KEY=... python3 scripts/share_collectibles.py [dagupan|pozorrubio]
"""
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

SRC_BASE = "https://docs.getgrist.com/api/docs"
OFFICES = {
    "dagupan": dict(src="xcJuTqTrGePQUeBxAUmtVb", dst="vm9ZawdRYwebwMnE5JVRAK",
                    dst_base="https://lvvi-dag.getgrist.com/api/docs"),
    "pozorrubio": dict(src="o5AfuUgWmt2ho4wm24gq35", dst="x5zgonnBuTrKQcG276Lewb",
                       dst_base="https://lvvi-poz.getgrist.com/api/docs"),
}

# Table -> columns to copy (in creation order: referenced tables first).
# Columns missing from a source doc are skipped (e.g. Pozorrubio has no *_h1 / ytd_* columns).
COPY = {
    "Clients": ["A", "client_name", "tradename", "B", "C", "fee_group", "client_group",
                "ytd_monthly", "ytd_quarterly", "ytd_annual", "ytd_qtr_annual_legacy",
                "ytd_other", "ytd_iar", "ytd_printing",
                "ytd_tax", "ytd_sss", "ytd_phic", "ytd_hdmf", "ytd_permits"],
    "Fee_Schedule": ["fee_key", "client", "monthly_fee", "quarter_fee", "annual_fee",
                     "count_expected_from_month", "defer_annual_fee"],
    "Collectibles": ["client", "fee_key", "fee_schedule_entry", "monthly_fee", "confirmed_months",
                     "expected_monthly", "collected_monthly", "outstanding_monthly",
                     "expected_quarterly", "quarterly_collected_ytd", "outstanding_quarterly",
                     "expected_annual", "annual_collected_ytd", "outstanding_annual",
                     "qtr_annual_collected_ytd",
                     "collected_monthly_h1", "quarterly_collected_h1", "annual_collected_h1",
                     "qtr_annual_collected_h1", "fee_collections_json", "outstanding_total"],
    "Tax_Contri_Ledger": ["client", "ledger_key", "client_name", "txns_json", "synced_at", "tax_collected", "tax_remitted",
                          "contri_collected", "contri_remitted", "txn_count"],
    "Daily_cash_collections": ["B", "C", "A", "client", "method",
                               "monthly_fees", "quarterly_fees", "annual_fees", "quarterly_annual",
                               "other_fees", "iar_fees", "printing",
                               "tax_balancing", "sss", "phic", "hdmf", "others_permits"],
}
DCC_FROM = int(dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc).timestamp())
DCC_AMOUNTS = ["monthly_fees", "quarterly_fees", "annual_fees", "quarterly_annual", "other_fees", "iar_fees", "printing", "tax_balancing", "sss", "phic", "hdmf", "others_permits"]
CHUNK = {"Tax_Contri_Ledger": 25, "Collectibles": 100}
DEFAULT_CHUNK = 300


def _req(method, url, body=None, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Authorization", f"Bearer {os.environ['GRIST_API_KEY']}")
    r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} on {method} {url}: {e.read().decode()[:500]}", file=sys.stderr)
        raise


def target_type(src_type):
    """Refs to tables we copy stay refs (ids are preserved); anything else referencing
    an uncopied table becomes a plain integer."""
    if src_type.startswith("Ref:"):
        return src_type if src_type[4:] in COPY else "Int"
    if src_type.startswith("RefList:"):
        return "Any"
    return src_type


def col_spec(c):
    f = c["fields"]
    spec = {"type": target_type(f.get("type") or "Any"), "label": f.get("label") or c["id"]}
    if f.get("widgetOptions"):
        spec["widgetOptions"] = f["widgetOptions"]
    desc = f.get("description") or ""
    if f.get("isFormula") and f.get("formula"):
        desc = (desc + " " if desc else "") + "(Copied value from the office doc; refreshed on each sync.)"
    if desc:
        spec["description"] = desc
    return spec


def sync_office(name, cfg):
    src, dst, dst_base = cfg["src"], cfg["dst"], cfg["dst_base"]
    print(f"== {name}: {src} -> {dst}")
    dst_tables = {t["id"] for t in _req("GET", f"{dst_base}/{dst}/tables")["tables"]}
    actions_total = 0

    for table, wanted in COPY.items():
        src_cols = {c["id"]: c for c in _req("GET", f"{SRC_BASE}/{src}/tables/{table}/columns")["columns"]}
        cols = [c for c in wanted if c in src_cols]

        # 1. schema: create the table / missing columns
        if table not in dst_tables:
            _req("POST", f"{dst_base}/{dst}/tables", body={"tables": [{
                "id": table, "columns": [{"id": c, "fields": col_spec(src_cols[c])} for c in cols]}]})
            have = set(cols)
            print(f"   created table {table} ({len(cols)} columns)")
        else:
            have = {c["id"] for c in _req("GET", f"{dst_base}/{dst}/tables/{table}/columns")["columns"]}
            missing = [c for c in cols if c not in have]
            if missing:
                _req("POST", f"{dst_base}/{dst}/tables/{table}/columns",
                     body={"columns": [{"id": c, "fields": col_spec(src_cols[c])} for c in missing]})
                print(f"   added columns to {table}: {missing}")

        # 2. data: read source rows
        recs = _req("GET", f"{SRC_BASE}/{src}/tables/{table}/records", params={"limit": 20000})["records"]
        if table == "Daily_cash_collections":
            recs = [r for r in recs if (r["fields"].get("B") or 0) >= DCC_FROM
                    and any(r["fields"].get(a) for a in DCC_AMOUNTS)]
        ids = [r["id"] for r in recs]
        values = {c: [r["fields"].get(c) for r in recs] for c in cols}
        for c in cols:  # refs to uncopied tables -> plain int; reflists -> text
            t = src_cols[c]["fields"].get("type") or ""
            if t.startswith("RefList:"):
                values[c] = [json.dumps(v) if v else None for v in values[c]]

        # 3. replace target rows (same ids as source)
        old_ids = [r["id"] for r in _req("GET", f"{dst_base}/{dst}/tables/{table}/records",
                                         params={"limit": 20000})["records"]]
        n = CHUNK.get(table, DEFAULT_CHUNK)
        batches = []
        for i in range(0, len(ids), n):
            batches.append(["BulkAddRecord", table, ids[i:i + n],
                            {c: values[c][i:i + n] for c in cols}])
        first = ([["BulkRemoveRecord", table, old_ids]] if old_ids else []) + batches[:1]
        if first:
            _req("POST", f"{dst_base}/{dst}/apply", body=first)
        for b in batches[1:]:
            _req("POST", f"{dst_base}/{dst}/apply", body=[b])
        actions_total += len(batches)
        print(f"   {table}: {len(ids)} rows")

    # 4. remove the empty starter table of a new doc; stamp the sync time
    if "Table1" in dst_tables:
        _req("POST", f"{dst_base}/{dst}/apply", body=[["RemoveTable", "Table1"]])
    stamp = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    if "Sync_Info" not in dst_tables:
        _req("POST", f"{dst_base}/{dst}/tables", body={"tables": [{"id": "Sync_Info", "columns": [
            {"id": "last_synced", "fields": {"type": "Text", "label": "Last synced (Manila)",
             "description": "When the collectibles data was last copied from the office doc."}},
            {"id": "source", "fields": {"type": "Text", "label": "Source",
             "description": "Where the data comes from."}}]}]})
    row = {"last_synced": stamp, "source": f"LVVI {name.title()} office doc (read-only copy)"}
    existing = _req("GET", f"{dst_base}/{dst}/tables/Sync_Info/records")["records"]
    if existing:
        _req("PATCH", f"{dst_base}/{dst}/tables/Sync_Info/records",
             body={"records": [{"id": existing[0]["id"], "fields": row}]})
    else:
        _req("POST", f"{dst_base}/{dst}/tables/Sync_Info/records", body={"records": [{"fields": row}]})
    print(f"   synced at {stamp}")


def main():
    which = [a.lower() for a in sys.argv[1:]] or list(OFFICES)
    for name in which:
        sync_office(name, OFFICES[name])


if __name__ == "__main__":
    main()
