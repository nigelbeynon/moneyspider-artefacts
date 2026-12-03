#!/usr/bin/env python3
"""Refresh data/par-yields.json from the US Treasury daily par yield curve CSV.

Feeds Trajectory Enquiries (te- block on moneyspider.net/macro), Line 4 and the Macro At A Glance
yields card. Browsers can no longer read Treasury's CSV directly (from about late Sep 2026 the
block fell back to its 29 Sep snapshot), so this job reads it server-side and publishes the
latest curve plus the same curve a year earlier.

Output: {schema, as_of, refreshed_at, tenors, latest:{date, v:[3m,2y,10y,30y]},
         year_ago:{date, v:[...]}, source}
Fails loudly (non-zero exit) on missing or implausible data; never writes a partial file.
"""
import csv, io, json, re, sys, datetime as dt, urllib.request, pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "par-yields.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; moneyspider-data-bot; +https://www.moneyspider.net)"}
TSY = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
       "{y}/all?type=daily_treasury_yield_curve&field_tdr_date_value={y}&page&_format=csv")
TENORS = ["3 Mo", "2 Yr", "10 Yr", "30 Yr"]
XML = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml"
       "?data=daily_treasury_yield_curve&field_tdr_date_value={y}")
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS3MO,DGS2,DGS10,DGS30&cosd={y}-01-01&coed={y}-12-31"
XML_TAGS = ["BC_3MONTH", "BC_2YEAR", "BC_10YEAR", "BC_30YEAR"]


def get(url, timeout=60):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except Exception as e:
        raise RuntimeError(f"{e} for {url}") from e


def die(msg):
    print("::error title=Par yields refresh::" + str(msg).replace("%", "%25").replace("\n", "%0A")[:4000])
    print("ERROR:", msg, file=sys.stderr)
    sys.exit(1)


def parse(raw):
    """Return {date: [3m, 2y, 10y, 30y]} for rows where all four tenors are present."""
    rd = csv.reader(io.StringIO(raw))
    hdr = [h.strip().strip('"') for h in next(rd)]
    missing = [t for t in TENORS if t not in hdr]
    if missing:
        raise ValueError("CSV columns missing: " + ", ".join(missing))
    ix = [hdr.index(t) for t in TENORS]
    out = {}
    for row in rd:
        if not row or not row[0].strip():
            continue
        try:
            m, d, y = row[0].strip().strip('"').split("/")
            day = dt.date(int(y), int(m), int(d))
            vals = [float(row[i]) for i in ix]
        except (ValueError, IndexError):
            continue
        out[day] = vals
    return out


def parse_xml(raw):
    """Same curve from Treasury's XML (OData) feed: one <m:properties> block per day."""
    out = {}
    for blk in re.findall(r"<m:properties>(.*?)</m:properties>", raw, re.S):
        dm = re.search(r"<d:NEW_DATE[^>]*>(\d{4}-\d{2}-\d{2})", blk)
        if not dm:
            continue
        vals = []
        for t in XML_TAGS:
            m = re.search(r"<d:%s[^>]*>([-0-9.]+)<" % t, blk)
            vals.append(float(m.group(1)) if m else None)
        if None not in vals:
            out[dt.date.fromisoformat(dm.group(1))] = vals
    return out


def parse_fred(raw):
    """FRED republication of Treasury's constant-maturity (par) yields: DGS3MO, DGS2, DGS10, DGS30."""
    rd = csv.reader(io.StringIO(raw))
    hdr = next(rd)
    want = ["DGS3MO", "DGS2", "DGS10", "DGS30"]
    if any(w not in hdr for w in want):
        raise ValueError("FRED columns missing: " + ",".join(hdr))
    ix = [hdr.index(w) for w in want]
    out = {}
    for row in rd:
        try:
            out[dt.date.fromisoformat(row[0])] = [float(row[i]) for i in ix]
        except (ValueError, IndexError):
            continue
    return out


def year(y):
    """Try the CSV route, then the XML route; return {date: values} and the route used."""
    errs = []
    for name, url, fn in (("csv", TSY, parse), ("xml", XML, parse_xml), ("fred", FRED, parse_fred)):
        try:
            rows = fn(get(url.format(y=y)))
            if rows:
                return rows, name
            errs.append(f"{name}: no complete rows")
        except Exception as e:
            errs.append(f"{name}: {e}")
    die(f"Treasury {y}: " + " | ".join(errs))


def on_or_before(series, day):
    ds = [d for d in series if d <= day]
    return (max(ds), series[max(ds)]) if ds else (None, None)


def main():
    today = dt.datetime.now(dt.timezone.utc).date()
    cur, route = year(today.year) if not (today.month == 1 and today.day < 8) else ({}, "")
    if not cur:  # first days of January: no rows yet this year
        cur, route = year(today.year - 1)
    if not cur:
        die("Treasury CSV: no complete rows for the current year")
    d_now = max(cur)
    v_now = cur[d_now]
    if (today - d_now).days > 10:  # FRED lags Treasury by about a day
        die(f"latest Treasury row {d_now} is more than 10 days old")
    for name, v in zip(TENORS, v_now):
        if not (0 <= v <= 15):
            die(f"{name}={v} on {d_now} outside 0..15")
    prev, _ = year(d_now.year - 1)
    target = dt.date(d_now.year - 1, d_now.month, min(d_now.day, 28) if d_now.month == 2 else d_now.day)
    d_ago, v_ago = on_or_before(prev, target)
    if d_ago is None:
        die("no year-ago row found")
    if OUT.exists():
        old = json.loads(OUT.read_text())
        if old.get("latest", {}).get("date", "") > d_now.isoformat():
            die(f"new latest {d_now} older than stored {old['latest']['date']}")
    data = {
        "schema": 1,
        "as_of": d_now.isoformat(),
        "refreshed_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tenors": ["3m", "2y", "10y", "30y"],
        "latest": {"date": d_now.isoformat(), "v": [round(x, 2) for x in v_now]},
        "year_ago": {"date": d_ago.isoformat(), "v": [round(x, 2) for x in v_ago]},
        "source": "US Treasury daily par yield curve (home.treasury.gov); FRED DGS3MO/DGS2/DGS10/DGS30 republication when Treasury's files are unavailable. Public domain.",
        "route": route,
    }
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":")))
    print(json.dumps(data))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        die(f"{type(e).__name__}: {e}")
