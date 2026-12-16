#!/usr/bin/env python3
"""Copy each office's collectibles data into its shareable team-site doc (minimum API calls).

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

Call budget (v2, 2026-12-16): only rows that differ are written, and every change
goes into ONE /apply request (split only if the body nears the size cap).
Steady state per office = 12 Grist calls:
    1 schema query (team doc) + 5 source reads + 5 team-doc reads + 1 apply
The Sync_Info stamp rides in that same apply. Missing tables/columns are still
created automatically (extra calls only on that first run).

Runs at the end of every refresh (refresh-fund.yml) or on its own
(share-collectibles.yml).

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
BODY_LIMIT = 900_000  # bytes per /apply request (Grist's JSON body cap is about 1 MB)

SCHEMA_SQL = ("SELECT t.tableId AS tbl, c.colId AS col FROM _grist_Tables t "
              "LEFT JOIN _grist_Tables_column c ON c.parentId = t.id")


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


def cell(v):
    """Value as stored in the team doc: reflists / lists become JSON text."""
    if isinstance(v, list):
        return json.dumps(v) if v else None
    return v


def canon(v):
    """Comparison form: blank-ish values are equal, floats compared to 6 dp."""
    if v is None or v == "" or v == 0:
        return None
    if isinstance(v, float):
        return round(v, 6)
    return v


def dst_schema(dst_base, dst):
    """{tableId: {colId, ...}} for the team doc, in ONE call."""
    rows = _req("POST", f"{dst_base}/{dst}/sql", body={"sql": SCHEMA_SQL})["records"]
    out = {}
    for r in rows:
        f = r["fields"]
        cols = out.setdefault(f["tbl"], set())
        if f.get("col"):
            cols.add(f["col"])
    return out


def diff_table(table, cols, src_recs, dst_recs):
    """Actions that turn the team-doc table into a copy of the source rows."""
    src = {r["id"]: {c: cell(r["fields"].get(c)) for c in cols} for r in src_recs}
    dst = {r["id"]: r["fields"] for r in dst_recs}
    actions = []
    gone = sorted(set(dst) - set(src))
    if gone:
        actions.append(["BulkRemoveRecord", table, gone])
    new = sorted(set(src) - set(dst))
    if new:
        actions.append(["BulkAddRecord", table, new, {c: [src[i][c] for i in new] for c in cols}])
    changed = sorted(i for i in set(src) & set(dst)
                     if any(canon(src[i][c]) != canon(dst[i].get(c)) for c in cols))
    if changed:
        actions.append(["BulkUpdateRecord", table, changed, {c: [src[i][c] for i in changed] for c in cols}])
    return actions, len(gone), len(new), len(changed)


def pieces(a, limit):
    """Split one bulk action into row slices that fit under the body limit."""
    if len(a) < 3 or not isinstance(a[2], list):
        return [a]
    size = len(json.dumps(a))
    ids = a[2]
    if size <= limit or len(ids) < 2:
        return [a]
    n = max(1, len(ids) // (size // limit + 1))
    out = []
    for i in range(0, len(ids), n):
        b = a[:2] + [ids[i:i + n]]
        if len(a) > 3:
            b.append({c: v[i:i + n] for c, v in a[3].items()})
        out.append(b)
    return out


def pack(actions, limit=BODY_LIMIT):
    """Group actions into as few /apply requests as the size cap allows (usually one)."""
    calls, cur, size = [], [], 0
    for a in actions:
        for p in pieces(a, limit):
            s = len(json.dumps(p))
            if cur and size + s > limit:
                calls.append(cur)
                cur, size = [], 0
            cur.append(p)
            size += s
    if cur:
        calls.append(cur)
    return calls


def apply_calls(dst_base, dst, calls, stamp_row):
    for i, acts in enumerate(calls):
        try:
            _req("POST", f"{dst_base}/{dst}/apply", body=acts)
        except urllib.error.HTTPError:
            # Last call carries the Sync_Info stamp; if its row id 1 is missing, look it up and retry once.
            if i != len(calls) - 1 or not any(a[1] == "Sync_Info" for a in acts):
                raise
            ex = _req("GET", f"{dst_base}/{dst}/tables/Sync_Info/records")["records"]
            fix = (["UpdateRecord", "Sync_Info", ex[0]["id"], stamp_row] if ex
                   else ["AddRecord", "Sync_Info", None, stamp_row])
            _req("POST", f"{dst_base}/{dst}/apply", body=[a for a in acts if a[1] != "Sync_Info"] + [fix])


def sync_office(name, cfg):
    src, dst, dst_base = cfg["src"], cfg["dst"], cfg["dst_base"]
    print(f"== {name}: {src} -> {dst}")
    schema = dst_schema(dst_base, dst)  # call 1
    actions = []
    totals = [0, 0, 0]

    for table, wanted in COPY.items():
        src_recs = _req("GET", f"{SRC_BASE}/{src}/tables/{table}/records", params={"limit": 20000})["records"]
        if table == "Daily_cash_collections":
            src_recs = [r for r in src_recs if (r["fields"].get("B") or 0) >= DCC_FROM
                        and any(r["fields"].get(a) for a in DCC_AMOUNTS)]
        # columns that exist in the source (every record carries every column)
        if src_recs:
            cols = [c for c in wanted if c in src_recs[0]["fields"]]
        else:
            cols = [c for c in wanted if c in schema.get(table, set())]

        # schema: create the table / missing columns (needs the source column specs; first run only)
        fresh = table not in schema
        if fresh or any(c not in schema[table] for c in cols):
            src_cols = {c["id"]: c for c in _req("GET", f"{SRC_BASE}/{src}/tables/{table}/columns")["columns"]}
            cols = [c for c in wanted if c in src_cols]
            if fresh:
                _req("POST", f"{dst_base}/{dst}/tables", body={"tables": [{
                    "id": table, "columns": [{"id": c, "fields": col_spec(src_cols[c])} for c in cols]}]})
                print(f"   created table {table} ({len(cols)} columns)")
            else:
                missing = [c for c in cols if c not in schema[table]]
                _req("POST", f"{dst_base}/{dst}/tables/{table}/columns",
                     body={"columns": [{"id": c, "fields": col_spec(src_cols[c])} for c in missing]})
                print(f"   added columns to {table}: {missing}")

        dst_recs = [] if fresh else _req("GET", f"{dst_base}/{dst}/tables/{table}/records",
                                         params={"limit": 20000})["records"]
        acts, g, n, c = diff_table(table, cols, src_recs, dst_recs)
        actions += acts
        totals = [totals[0] + g, totals[1] + n, totals[2] + c]
        print(f"   {table}: {len(src_recs)} rows (+{n} new, ~{c} changed, -{g} removed)")

    # empty starter table of a new doc, and the sync stamp -- both ride in the same apply
    if "Table1" in schema:
        actions.append(["RemoveTable", "Table1"])
    stamp = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    row = {"last_synced": stamp, "source": f"LVVI {name.title()} office doc (read-only copy)"}
    if "Sync_Info" not in schema:
        _req("POST", f"{dst_base}/{dst}/tables", body={"tables": [{"id": "Sync_Info", "columns": [
            {"id": "last_synced", "fields": {"type": "Text", "label": "Last synced (Manila)",
             "description": "When the collectibles data was last copied from the office doc."}},
            {"id": "source", "fields": {"type": "Text", "label": "Source",
             "description": "Where the data comes from."}}]}]})
        actions.append(["AddRecord", "Sync_Info", 1, row])
    else:
        actions.append(["UpdateRecord", "Sync_Info", 1, row])

    apply_calls(dst_base, dst, pack(actions), row)  # the one apply (more only if the body is huge)
    print(f"   synced at {stamp} (+{totals[1]} new, ~{totals[2]} changed, -{totals[0]} removed)")


def main():
    which = [a.lower() for a in sys.argv[1:]] or list(OFFICES)
    for name in which:
        sync_office(name, OFFICES[name])


if __name__ == "__main__":
    main()
