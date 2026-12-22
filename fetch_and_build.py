#!/usr/bin/env python3
"""
Weekly Oil Market Tracker — Zero-dependency Python script.

Fetches live, freely available public data:
  1. Yahoo Finance: Brent & WTI spot/futures history + 6-month forward curves
  2. EIA Weekly Petroleum Status Report: SPR, Commercial Crude, Distillates, Jet Fuel, Crude Exports
  3. CFTC Disaggregated COT: WTI Managed Money longs, shorts, net longs, open interest (full YTD + latest)
  4. Straits.live + Google News RSS: Strait of Hormuz status & Hormuz/Houthi/KSA/OPEC+ headlines

Saves weekly snapshots to data/weekly_history.json and data/weekly_history.csv,
and renders a self-contained interactive HTML dashboard to dashboard.html.
"""

from __future__ import annotations

import csv
import datetime as dt
import html as html_lib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
HISTORY_JSON = DATA_DIR / "weekly_history.json"
HISTORY_CSV = DATA_DIR / "weekly_history.csv"
LATEST_JSON = DATA_DIR / "latest.json"
DASHBOARD_HTML = BASE_DIR / "dashboard.html"

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MONTH_CODES = {
    1: "F", 2: "G", 3: "H", 4: "J", 5: "K", 6: "M",
    7: "N", 8: "Q", 9: "U", 10: "V", 11: "X", 12: "Z",
}
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _scrub_secret(msg: Any) -> str:
    return re.sub(r"(api_key=)[^&\s\"']+", r"\1***", str(msg))


def _load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from a local .env file without overriding existing env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def fetch_bytes(
    url: str,
    timeout: int = 15,
    retries: int = 3,
    headers: dict[str, str] | None = None,
) -> bytes:
    last_err: Exception | None = None
    req_headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        req_headers.update(headers)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def fetch_text(
    url: str,
    timeout: int = 15,
    retries: int = 3,
    headers: dict[str, str] | None = None,
) -> str:
    return fetch_bytes(url, timeout=timeout, retries=retries, headers=headers).decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 1. Yahoo Finance: Spot/Front-Month History & Forward Curve (+ EIA fallback)
# ---------------------------------------------------------------------------

def fetch_yahoo_series(symbol: str, range_str: str = "1y", interval: str = "1d") -> dict[str, Any]:
    time.sleep(0.35)
    hosts = ["query2.finance.yahoo.com", "query1.finance.yahoo.com"]
    data = None
    last_err: Exception | None = None
    for host in hosts:
        url = f"https://{host}/v8/finance/chart/{urllib.parse.quote(symbol)}?range={range_str}&interval={interval}"
        try:
            data = json.loads(
                fetch_text(url, timeout=12, retries=2, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
            )
            break
        except Exception as e:
            last_err = e
            time.sleep(0.8)
    if data is None:
        raise last_err  # type: ignore[misc]

    res = data["chart"]["result"][0]
    meta = res.get("meta", {})
    timestamps = res.get("timestamp") or []
    closes = (res.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    series = []
    for ts, close in zip(timestamps, closes):
        if close is not None:
            d = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d")
            series.append({"date": d, "close": round(float(close), 2)})
    dedup = {}
    for pt in series:
        dedup[pt["date"]] = pt["close"]
    clean_series = [{"date": k, "close": v} for k, v in sorted(dedup.items())]
    price = meta.get("regularMarketPrice")
    if price is None and clean_series:
        price = clean_series[-1]["close"]
    return {
        "symbol": symbol,
        "name": meta.get("shortName") or symbol,
        "price": round(float(price), 2) if price is not None else None,
        "prev_close": round(float(meta["chartPreviousClose"]), 2) if meta.get("chartPreviousClose") else None,
        "series": clean_series,
    }


def _fetch_eia_api_v2_points(series_code: str, freq: str = "W") -> list[tuple[str, float]]:
    """Fetch (ISO date, raw float value) pairs from official EIA Open Data API v2."""
    api_key = os.environ.get("EIA_API_KEY", "").strip()
    if not api_key:
        return []
    api_base = os.environ.get("EIA_API_BASE", "https://api.eia.gov").strip().rstrip("/")
    if freq == "D" and series_code in ("RBRTE", "RWTC"):
        url = (
            f"{api_base}/v2/petroleum/pri/spt/data/"
            f"?frequency=daily&data[0]=value&facets[series][]={urllib.parse.quote(series_code)}"
            "&sort[0][column]=period&sort[0][direction]=desc&length=300"
            f"&api_key={urllib.parse.quote(api_key)}"
        )
    elif freq == "W" and series_code in ("WCSSTUS1", "WCESTUS1", "WDISTUS1", "WKJSTUS1"):
        url = (
            f"{api_base}/v2/petroleum/stoc/wstk/data/"
            f"?frequency=weekly&data[0]=value&facets[series][]={urllib.parse.quote(series_code)}"
            "&sort[0][column]=period&sort[0][direction]=desc&length=120"
            f"&api_key={urllib.parse.quote(api_key)}"
        )
    elif freq == "W" and series_code == "WCREXUS2":
        url = (
            f"{api_base}/v2/petroleum/move/wkly/data/"
            f"?frequency=weekly&data[0]=value&facets[series][]={urllib.parse.quote(series_code)}"
            "&sort[0][column]=period&sort[0][direction]=desc&length=120"
            f"&api_key={urllib.parse.quote(api_key)}"
        )
    else:
        url = (
            f"{api_base}/v2/seriesid/PET.{urllib.parse.quote(series_code)}.{freq}"
            f"?api_key={urllib.parse.quote(api_key)}"
        )

    raw: str | None = None
    urllib_err: str | None = None
    api_req = urllib.request.Request(
        url,
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(api_req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = _scrub_secret(e.read().decode("utf-8", errors="replace").strip()[:200])
        except Exception:
            pass
        urllib_err = f"urllib HTTP {e.code} {e.reason}" + (f" ({body})" if body else "")
    except Exception as e:
        urllib_err = f"urllib {_scrub_secret(e)}"

    # If urllib was blocked, retry with curl (HTTP/2)
    if raw is None and shutil.which("curl"):
        proc = subprocess.run(
            [
                "curl", "-sS", "--max-time", "20",
                "-H", "Accept: application/json",
                "-w", "\n%{http_code}",
                url,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        out = proc.stdout or ""
        body_part, _, status_str = out.rpartition("\n")
        if proc.returncode == 0 and status_str.strip() == "200":
            raw = body_part
        else:
            curl_body = _scrub_secret((body_part or proc.stderr or "").strip()[:200])
            raise RuntimeError(
                f"{urllib_err}; curl HTTP {status_str.strip() or proc.returncode} ({curl_body})"
            )

    if raw is None:
        raise RuntimeError(urllib_err or "EIA API v2 request failed")

    payload = json.loads(raw)
    rows = (payload.get("response") or {}).get("data") or []
    pts: list[tuple[str, float]] = []
    for row in rows:
        period = str(row.get("period") or "").strip()
        val_raw = row.get("value")
        if not period or val_raw is None or val_raw == "":
            continue
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", period):
            continue
        try:
            pts.append((period, float(val_raw)))
        except (TypeError, ValueError):
            continue
    pts.sort(key=lambda x: x[0])
    return pts


def _load_cached_daily_price(field: str, symbol_label: str) -> dict[str, Any] | None:
    if not LATEST_JSON.exists():
        return None
    try:
        data = json.loads(LATEST_JSON.read_text(encoding="utf-8"))
        hist = (data.get("prices") or {}).get("daily_history") or []
        points = [
            {"date": row["date"], "close": round(float(row[field]), 2)}
            for row in hist
            if row.get("date") and row.get(field) is not None
        ]
        if not points:
            return None
        return {
            "symbol": symbol_label,
            "name": f"Cached ({symbol_label})",
            "price": points[-1]["close"],
            "prev_close": points[-2]["close"] if len(points) >= 2 else None,
            "series": points,
        }
    except Exception:
        return None


def fetch_eia_daily_spot_fallback(series_code: str, symbol_label: str, cache_field: str | None = None) -> dict[str, Any]:
    """Fallback to EIA daily spot price (API v2 -> HTML table -> cached latest.json)."""
    points: list[dict[str, Any]] = []
    if os.environ.get("EIA_API_KEY", "").strip():
        try:
            api_pts = _fetch_eia_api_v2_points(series_code, freq="D")
            points = [{"date": d, "close": round(v, 2)} for d, v in api_pts]
        except Exception as e:
            print(f"    (EIA API v2 daily {series_code} warning: {_scrub_secret(e)}; trying HTML)")

    if not points:
        try:
            url = f"https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s={series_code}&f=D"
            page = fetch_text(url, timeout=15, headers={"Referer": "https://www.eia.gov/dnav/pet/"})
            for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
                cells = [
                    re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", "", c))).strip()
                    for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S)
                ]
                if len(cells) < 2:
                    continue
                m = re.match(r"^(\d{4})\s+([A-Za-z]{3})-\s*(\d{1,2})\s+to", cells[0])
                if not m:
                    continue
                year = int(m.group(1))
                mon_idx = MONTH_NAMES.index(m.group(2)) + 1
                start_day = int(m.group(3))
                start_dt = dt.date(year, mon_idx, start_day)
                for offset, val_str in enumerate(cells[1:6]):
                    val_str = val_str.replace(",", "").strip()
                    try:
                        val = float(val_str)
                        d = (start_dt + dt.timedelta(days=offset)).isoformat()
                        points.append({"date": d, "close": round(val, 2)})
                    except ValueError:
                        continue
            points.sort(key=lambda x: x["date"])
        except Exception as e:
            print(f"    (EIA HTML daily {series_code} warning: {_scrub_secret(e)})")
            if cache_field:
                cached = _load_cached_daily_price(cache_field, symbol_label)
                if cached:
                    print(f"    (Using cached daily {cache_field} history through {cached['series'][-1]['date']})")
                    return cached
            raise

    return {
        "symbol": symbol_label,
        "name": f"EIA Spot ({series_code})",
        "price": points[-1]["close"] if points else None,
        "prev_close": points[-2]["close"] if len(points) >= 2 else None,
        "series": points[-260:],
    }


def fetch_forward_curve(root: str, suffix: str = ".NYM", months_ahead: int = 6) -> list[dict[str, Any]]:
    """Fetch upcoming monthly futures contracts dynamically from today."""
    today = dt.date.today()
    curve = []
    y, m = today.year, today.month
    for offset in range(1, months_ahead + 3):
        mm = ((m - 1 + offset) % 12) + 1
        yy = y + ((m - 1 + offset) // 12)
        code = MONTH_CODES[mm]
        sym = f"{root}{code}{str(yy)[-2:]}{suffix}"
        try:
            info = fetch_yahoo_series(sym, range_str="5d", interval="1d")
            if info["price"] is not None:
                curve.append({
                    "symbol": sym,
                    "label": f"{MONTH_NAMES[mm - 1]} '{str(yy)[-2:]}",
                    "price": info["price"],
                })
        except Exception:
            continue
        if len(curve) >= months_ahead:
            break
    return curve


def pct_change_from_series(series: list[dict[str, Any]], days_back: int) -> float | None:
    if len(series) < 2:
        return None
    latest = series[-1]
    latest_dt = dt.date.fromisoformat(latest["date"])
    target = latest_dt - dt.timedelta(days=days_back)
    candidate = None
    for pt in series:
        if dt.date.fromisoformat(pt["date"]) <= target:
            candidate = pt
    if not candidate or candidate["close"] == 0:
        return None
    return round(((latest["close"] - candidate["close"]) / candidate["close"]) * 100.0, 2)


def fetch_prices_block() -> dict[str, Any]:
    print("  [1/4] Fetching Yahoo Finance Brent & WTI prices + forward curves...")
    try:
        brent_cont = fetch_yahoo_series("BZ=F", "1y", "1d")
    except Exception as e:
        print(f"    (Yahoo BZ=F warning: {e}; using EIA RBRTE spot fallback)")
        brent_cont = fetch_eia_daily_spot_fallback("RBRTE", "RBRTE", cache_field="brent")
    try:
        wti_cont = fetch_yahoo_series("CL=F", "1y", "1d")
    except Exception as e:
        print(f"    (Yahoo CL=F warning: {e}; using EIA RWTC spot fallback)")
        wti_cont = fetch_eia_daily_spot_fallback("RWTC", "RWTC", cache_field="wti")
    brent_curve = fetch_forward_curve("BZ", ".NYM", 6)
    wti_curve = fetch_forward_curve("CL", ".NYM", 6)

    # Align daily series for Brent-WTI spread
    wti_map = {p["date"]: p["close"] for p in wti_cont["series"]}
    spread_series = []
    for p in brent_cont["series"]:
        if p["date"] in wti_map:
            spread_series.append({
                "date": p["date"],
                "brent": p["close"],
                "wti": wti_map[p["date"]],
                "spread": round(p["close"] - wti_map[p["date"]], 2),
            })

    brent_m1 = brent_curve[0]["price"] if len(brent_curve) >= 1 else brent_cont["price"]
    brent_m2 = brent_curve[1]["price"] if len(brent_curve) >= 2 else None
    brent_m3 = brent_curve[2]["price"] if len(brent_curve) >= 3 else None
    wti_m1 = wti_curve[0]["price"] if len(wti_curve) >= 1 else wti_cont["price"]
    wti_m2 = wti_curve[1]["price"] if len(wti_curve) >= 2 else None

    brent_m1_m2 = round(brent_m1 - brent_m2, 2) if (brent_m1 is not None and brent_m2 is not None) else None
    brent_m2_m3 = round(brent_m2 - brent_m3, 2) if (brent_m2 is not None and brent_m3 is not None) else None
    wti_m1_m2 = round(wti_m1 - wti_m2, 2) if (wti_m1 is not None and wti_m2 is not None) else None

    # Use active front-month (M2 if M1 is expiring within 2 days, else M1) for headline spread,
    # while explicitly showing both prompt (M1) and active (M2) Brent.
    active_brent = brent_m2 if (brent_m1_m2 is not None and abs(brent_m1_m2) > 2.5) else brent_m1
    brent_wti_spread = round(active_brent - wti_m1, 2) if (active_brent is not None and wti_m1 is not None) else None

    return {
        "brent_prompt": brent_m1,
        "brent_prompt_label": brent_curve[0]["label"] if brent_curve else "Front",
        "brent_active": active_brent,
        "brent_active_label": brent_curve[1]["label"] if (brent_m2 == active_brent and len(brent_curve) > 1) else (brent_curve[0]["label"] if brent_curve else "Front"),
        "brent_continuous": brent_cont["price"],
        "wti_prompt": wti_m1,
        "wti_prompt_label": wti_curve[0]["label"] if wti_curve else "Front",
        "brent_wti_spread": brent_wti_spread,
        "brent_m1_m2": brent_m1_m2,
        "brent_m2_m3": brent_m2_m3,
        "wti_m1_m2": wti_m1_m2,
        "brent_1w_pct": pct_change_from_series(brent_cont["series"], 7),
        "brent_1m_pct": pct_change_from_series(brent_cont["series"], 30),
        "brent_1y_pct": pct_change_from_series(brent_cont["series"], 360),
        "wti_1w_pct": pct_change_from_series(wti_cont["series"], 7),
        "wti_1m_pct": pct_change_from_series(wti_cont["series"], 30),
        "wti_1y_pct": pct_change_from_series(wti_cont["series"], 360),
        "brent_curve": brent_curve,
        "wti_curve": wti_curve,
        "daily_history": spread_series[-180:],  # ~9 months of trading days
    }


# ---------------------------------------------------------------------------
# 2. EIA Weekly Petroleum Status Report (API v2 -> HTML -> cached fallback)
# ---------------------------------------------------------------------------

def _load_cached_eia() -> dict[str, Any]:
    if not LATEST_JSON.exists():
        return {}
    try:
        data = json.loads(LATEST_JSON.read_text(encoding="utf-8"))
        return data.get("eia") if isinstance(data, dict) and isinstance(data.get("eia"), dict) else {}
    except Exception:
        return {}


def _format_eia_weekly_result(
    series_code: str,
    points: list[dict[str, Any]],
    release_date: str | None = None,
    next_release: str | None = None,
    source: str = "eia",
) -> dict[str, Any]:
    points.sort(key=lambda x: x["date"])
    latest = points[-1] if points else None
    prev = points[-2] if len(points) >= 2 else None
    yoy = points[-53] if len(points) >= 53 else None

    # Derive standard Wednesday WPSR release dates when API v2 doesn't provide them
    if latest and not release_date:
        try:
            wk_end = dt.date.fromisoformat(latest["date"])
            rel_dt = wk_end + dt.timedelta(days=5)
            nxt_dt = rel_dt + dt.timedelta(days=7)
            release_date = f"{rel_dt.month}/{rel_dt.day}/{rel_dt.year}"
            next_release = f"{nxt_dt.month}/{nxt_dt.day}/{nxt_dt.year}"
        except ValueError:
            pass

    return {
        "code": series_code,
        "source": source,
        "release_date": release_date,
        "next_release": next_release,
        "latest": latest,
        "wow_change": round(latest["value"] - prev["value"], 2) if (latest and prev) else None,
        "yoy_change": round(latest["value"] - yoy["value"], 2) if (latest and yoy) else None,
        "yoy_pct": round(((latest["value"] - yoy["value"]) / yoy["value"]) * 100.0, 1) if (latest and yoy and yoy["value"]) else None,
        "history": points[-104:],  # 2 years of weekly data
    }


def _fetch_eia_weekly_html(series_code: str, scale: float = 0.001) -> dict[str, Any]:
    url = f"https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s={series_code}&f=W"
    page = fetch_text(url, timeout=15, headers={"Referer": "https://www.eia.gov/dnav/pet/"})

    rel_match = re.search(r"Release Date:\s*([0-9/]+)", page)
    next_match = re.search(r"Next Release Date:\s*([0-9/]+)", page)
    release_date = rel_match.group(1) if rel_match else None
    next_release = next_match.group(1) if next_match else None

    points: list[dict[str, Any]] = []
    for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = [
            re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", "", c))).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S)
        ]
        if not cells:
            continue
        ym_match = re.match(r"^(\d{4})-[A-Za-z]{3}$", cells[0])
        if not ym_match:
            continue
        year = int(ym_match.group(1))
        # Pairs of (MM/DD, value) across the row
        for i in range(1, len(cells) - 1, 2):
            md = cells[i].strip()
            val_str = cells[i + 1].replace(",", "").strip()
            if not re.match(r"^\d{2}/\d{2}$", md):
                continue
            try:
                val = float(val_str) * scale
                mm, dd = map(int, md.split("/"))
                iso_date = dt.date(year, mm, dd).isoformat()
                points.append({"date": iso_date, "value": round(val, 2)})
            except ValueError:
                continue

    if not points:
        raise RuntimeError(f"EIA HTML table returned no data points for {series_code}")

    return _format_eia_weekly_result(
        series_code, points, release_date=release_date, next_release=next_release, source="eia_html"
    )


def fetch_eia_weekly_series(
    series_code: str,
    scale: float = 0.001,
    cached: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Fetch an EIA weekly petroleum series with 3-tier resilience:
      1. Official EIA Open Data API v2 (when EIA_API_KEY env var is set)
      2. EIA LeafHandler HTML table scraper
      3. Previous cached snapshot from data/latest.json (avoids crashing the run)
    Default scale=0.001 converts thousand barrels -> million barrels (or kb/d -> mb/d).
    """
    errors: list[str] = []

    # Tier 1: Official EIA API v2
    if os.environ.get("EIA_API_KEY", "").strip():
        try:
            time.sleep(0.25)
            api_pts = _fetch_eia_api_v2_points(series_code, freq="W")
            if api_pts:
                points = [{"date": d, "value": round(v * scale, 2)} for d, v in api_pts]
                return _format_eia_weekly_result(series_code, points, source="eia_api_v2")
            errors.append("API v2 returned empty dataset")
        except Exception as e:
            errors.append(f"API v2: {_scrub_secret(e)}")

    # Tier 2: HTML table scraper
    try:
        time.sleep(0.35)
        return _fetch_eia_weekly_html(series_code, scale=scale)
    except Exception as e:
        errors.append(f"HTML: {_scrub_secret(e)}")

    # Tier 3: Cached snapshot fallback
    if cached and cached.get("latest"):
        print(
            f"    (EIA {series_code} fetch failed [{'; '.join(errors)}]; "
            f"using cached data from {cached['latest'].get('date')})"
        )
        fallback = dict(cached)
        fallback["source"] = "cached_fallback"
        return fallback

    raise RuntimeError(f"Failed to fetch EIA series {series_code}: {'; '.join(errors)}")


def fetch_eia_block() -> dict[str, Any]:
    mode = "API v2 + HTML fallback" if os.environ.get("EIA_API_KEY", "").strip() else "HTML (set EIA_API_KEY for API v2)"
    print(f"  [2/4] Fetching EIA Weekly Petroleum Status Report ({mode})...")
    cached_eia = _load_cached_eia()
    return {
        "spr": fetch_eia_weekly_series("WCSSTUS1", scale=0.001, cached=cached_eia.get("spr")),          # Million barrels
        "commercial_crude": fetch_eia_weekly_series("WCESTUS1", scale=0.001, cached=cached_eia.get("commercial_crude")),  # Million barrels
        "distillates": fetch_eia_weekly_series("WDISTUS1", scale=0.001, cached=cached_eia.get("distillates")),  # Million barrels
        "jet_fuel": fetch_eia_weekly_series("WKJSTUS1", scale=0.001, cached=cached_eia.get("jet_fuel")),     # Million barrels
        "crude_exports": fetch_eia_weekly_series("WCREXUS2", scale=0.001, cached=cached_eia.get("crude_exports")), # Million bbl/d
    }


# ---------------------------------------------------------------------------
# 3. CFTC Disaggregated Commitments of Traders (WTI Managed Money)
# ---------------------------------------------------------------------------

def parse_cftc_rows(text: str) -> list[dict[str, Any]]:
    rows = []
    reader = csv.reader(io.StringIO(text))
    for cols in reader:
        if len(cols) < 16:
            continue
        name = cols[0].strip().upper()
        if name.startswith("WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE"):
            try:
                date_str = cols[2].strip()
                oi = int(cols[7].strip())
                mm_long = int(cols[13].strip())
                mm_short = int(cols[14].strip())
                rows.append({
                    "date": date_str,
                    "open_interest": oi,
                    "mm_long": mm_long,
                    "mm_short": mm_short,
                    "mm_net": mm_long - mm_short,
                })
            except ValueError:
                continue
    return rows


def fetch_cftc_block() -> dict[str, Any]:
    print("  [3/4] Fetching CFTC Disaggregated COT (WTI Managed Money positioning)...")
    year = dt.date.today().year
    records: dict[str, dict[str, Any]] = {}

    # 1. Historical YTD zip
    try:
        zbytes = fetch_bytes(f"https://www.cftc.gov/files/dea/history/fut_disagg_txt_{year}.zip", timeout=20)
        with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
            for fname in zf.namelist():
                if fname.endswith(".txt"):
                    content = zf.read(fname).decode("utf-8", errors="replace")
                    for r in parse_cftc_rows(content):
                        records[r["date"]] = r
    except Exception as e:
        print(f"    (Note: YTD zip fetch warning: {e})")

    # 2. Latest weekly file
    try:
        latest_txt = fetch_text("https://www.cftc.gov/dea/newcot/f_disagg.txt", timeout=15)
        for r in parse_cftc_rows(latest_txt):
            records[r["date"]] = r
    except Exception as e:
        print(f"    (Note: Latest CFTC fetch warning: {e})")

    history = [records[d] for d in sorted(records.keys())]
    latest = history[-1] if history else None
    prev = history[-2] if len(history) >= 2 else None
    wow_net = (latest["mm_net"] - prev["mm_net"]) if (latest and prev) else None

    percentile = None
    if latest and len(history) >= 4:
        nets = [h["mm_net"] for h in history]
        below = sum(1 for n in nets if n <= latest["mm_net"])
        percentile = round((below / len(nets)) * 100.0, 1)

    return {
        "latest": latest,
        "wow_net_change": wow_net,
        "ytd_percentile": percentile,
        "ytd_high": max((h["mm_net"] for h in history), default=None),
        "ytd_low": min((h["mm_net"] for h in history), default=None),
        "history": history[-52:],
    }


# ---------------------------------------------------------------------------
# 4. Chokepoints (Straits.live) & Escalation Headlines (Google News RSS)
# ---------------------------------------------------------------------------

def fetch_hormuz_status() -> dict[str, Any]:
    status = {
        "is_open": False,
        "days_closed": None,
        "latest_transits": None,
        "normal_transits": 85,
        "summary_text": "Unable to fetch live status from straits.live",
        "source": "https://straits.live/",
    }
    try:
        page = fetch_text("https://straits.live/", timeout=12)
        t_match = re.search(r"<title>(.*?)</title>", page, re.S)
        d_match = re.search(r'name="description"\s+content="(.*?)"', page, re.S)
        title = html_lib.unescape(t_match.group(1)).strip() if t_match else ""
        desc = html_lib.unescape(d_match.group(1)).strip() if d_match else ""

        day_m = re.search(r"Day\s+(\d+)", title, re.I)
        if day_m:
            status["days_closed"] = int(day_m.group(1))
        status["is_open"] = "open" in title.lower() and "closed" not in title.lower()

        tr_m = re.search(r"(\d+)\s+ships?\s+transited\s+on\s+([A-Za-z]+\s+\d+)\s+vs\s+~?(\d+)/day", desc, re.I)
        if tr_m:
            status["latest_transits"] = int(tr_m.group(1))
            status["latest_transit_date"] = tr_m.group(2)
            status["normal_transits"] = int(tr_m.group(3))
        if desc:
            status["summary_text"] = desc
    except Exception as e:
        status["error"] = str(e)
    return status


def fetch_rss_headlines(query: str, tag: str, limit: int = 4) -> list[dict[str, str]]:
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"
    items = []
    try:
        xml_text = fetch_text(url, timeout=12)
        root = ET.fromstring(xml_text)
        for item in root.findall("./channel/item")[:limit]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            source_el = item.find("source")
            source = source_el.text.strip() if (source_el is not None and source_el.text) else ""
            # Strip trailing " - Source" if already in source
            if source and title.endswith(f" - {source}"):
                title = title[: -(len(source) + 3)]
            items.append({
                "tag": tag,
                "title": title,
                "source": source,
                "pub_date": pub[:16],
                "link": link,
            })
    except Exception:
        pass
    return items


def fetch_geopolitics_block() -> dict[str, Any]:
    print("  [4/4] Fetching Strait of Hormuz status & Hormuz/Houthi/OPEC+ headlines...")
    hormuz = fetch_hormuz_status()
    seen = set()
    headlines = []
    queries = [
        ("Strait of Hormuz oil tankers when:7d", "Hormuz"),
        ("Houthi Saudi oil OR Yanbu OR Red Sea ports when:7d", "Houthi / KSA"),
        ("OPEC+ oil supply OR IEA oil surplus when:7d", "OPEC+ / Balance"),
    ]
    for q, tag in queries:
        for h in fetch_rss_headlines(q, tag, limit=4):
            key = h["title"].lower()[:55]
            if key not in seen:
                seen.add(key)
                headlines.append(h)
    return {"hormuz": hormuz, "headlines": headlines[:10]}


# ---------------------------------------------------------------------------
# 5. Automated "Glut vs. Shock" Regime Scorecard
# ---------------------------------------------------------------------------

WEEKLY_BRIEF_MD = BASE_DIR / "weekly_brief.md"


def ordinal(n: float | int) -> str:
    v = int(round(n))
    if 11 <= (v % 100) <= 13:
        return f"{v}th"
    return f"{v}{['th', 'st', 'nd', 'rd', 'th'][min(v % 10, 4)]}"


def build_regime_scorecard(prices: dict, eia: dict, cftc: dict, geo: dict) -> dict[str, Any]:
    """
    Normalized -100 (Strongly Bearish / Physical Glut) to +100 (Strongly Bullish / Supply-Shock Risk)
    composite scorecard across 6 transparent, weighted pillars:
      1. Physical Curve (Brent M1-M2)     : +/-25 pts
      2. Strait of Hormuz Chokepoint      : +/-25 pts
      3. U.S. SPR Buffer                  : +/-20 pts
      4. Commercial & Distillate Flow     : +/-10 pts
      5. CFTC Managed Money Positioning   : +/-10 pts
      6. 30-Day Price Momentum            : +/-10 pts
    """
    signals = []
    composite = 0
    bull_points = 0
    bear_points = 0

    def add_signal(pillar: str, reading: str, stance: str, score: int, max_weight: int, note: str) -> None:
        nonlocal composite, bull_points, bear_points
        composite += score
        if score > 0:
            bull_points += score
            tone = "bull"
        elif score < 0:
            bear_points += abs(score)
            tone = "bear"
        else:
            tone = "neutral"
        signals.append({
            "pillar": pillar,
            "reading": reading,
            "stance": stance,
            "score": score,
            "max_weight": max_weight,
            "tone": tone,
            "note": note,
        })

    # 1. Physical Curve (Brent M1-M2) — max +/-25
    m1_m2 = prices.get("brent_m1_m2")
    if m1_m2 is not None:
        if m1_m2 >= 2.0:
            add_signal("Physical Curve (Brent M1–M2)", f"+${m1_m2:.2f}/bbl backwardation", "Strongly Bullish (Tight)", 25, 25, "Steep prompt premium contradicts physical glut.")
        elif m1_m2 >= 0.75:
            add_signal("Physical Curve (Brent M1–M2)", f"+${m1_m2:.2f}/bbl backwardation", "Bullish (Tight)", 15, 25, "Moderate backwardation signals healthy physical bid.")
        elif m1_m2 > 0:
            add_signal("Physical Curve (Brent M1–M2)", f"+${m1_m2:.2f}/bbl mild backwardation", "Mildly Bullish", 5, 25, "Flat-to-tight prompt curve.")
        elif m1_m2 > -1.0:
            add_signal("Physical Curve (Brent M1–M2)", f"${m1_m2:.2f}/bbl mild contango", "Bearish (Loosening)", -15, 25, "Prompt discount indicates barrels looking for storage.")
        else:
            add_signal("Physical Curve (Brent M1–M2)", f"${m1_m2:.2f}/bbl steep contango", "Strongly Bearish (Glut)", -25, 25, "Deep contango confirms physical oversupply.")

    # 2. Strait of Hormuz Chokepoint — max +/-25
    h = geo.get("hormuz", {})
    if not h.get("is_open", True):
        days = f"Day {h['days_closed']}" if h.get("days_closed") else "Closed"
        tr = f"{h['latest_transits']} vs ~{h['normal_transits']}/d" if h.get("latest_transits") is not None else "Severely restricted"
        add_signal("Strait of Hormuz Chokepoint", f"{days} ({tr})", "Strongly Bullish (Chokepoint)", 25, 25, "Commercial shipping remains severely impaired.")
    else:
        add_signal("Strait of Hormuz Chokepoint", "Open to commercial transit", "Strongly Bearish (Normalizing)", -25, 25, "Reopening unlocks trapped Gulf barrels.")

    # 3. U.S. SPR Buffer — max +/-20
    spr_val = (eia.get("spr", {}).get("latest") or {}).get("value")
    spr_wow = eia.get("spr", {}).get("wow_change")
    if spr_val is not None:
        wow_txt = f" ({spr_wow:+.2f}M WoW)" if spr_wow is not None else ""
        if spr_val < 300:
            pts = 20 if (spr_wow is not None and spr_wow < 0) else 16
            add_signal("U.S. SPR Cushion", f"{spr_val:.1f}M bbl{wow_txt}", "Strongly Bullish (No Cushion)", pts, 20, "Four-decade low; minimal emergency supply left.")
        elif spr_val < 400:
            add_signal("U.S. SPR Cushion", f"{spr_val:.1f}M bbl{wow_txt}", "Mildly Bullish (Thin)", 8, 20, "Below historical comfort zone.")
        elif spr_val < 500:
            add_signal("U.S. SPR Cushion", f"{spr_val:.1f}M bbl{wow_txt}", "Neutral", 0, 20, "Moderate strategic buffer.")
        else:
            add_signal("U.S. SPR Cushion", f"{spr_val:.1f}M bbl{wow_txt}", "Bearish (Ample Buffer)", -15, 20, "Deep strategic buffer can cap spikes.")

    # 4. Commercial Crude & Distillate Flow — max +/-10
    comm_wow = eia.get("commercial_crude", {}).get("wow_change")
    dist_yoy = eia.get("distillates", {}).get("yoy_pct")
    if comm_wow is not None:
        score_inv = 0
        if comm_wow <= -2.0:
            score_inv += 6
        elif comm_wow >= 2.0:
            score_inv -= 6
        elif comm_wow > 0:
            score_inv -= 3
        else:
            score_inv += 3
        if dist_yoy is not None:
            if dist_yoy <= -5.0:
                score_inv += 4
            elif dist_yoy >= 5.0:
                score_inv -= 4
        score_inv = max(-10, min(10, score_inv))
        stance_inv = "Bullish (Draws / Tight Products)" if score_inv > 0 else ("Bearish (Stocks Building)" if score_inv < 0 else "Neutral (Mixed Flows)")
        dist_txt = f" · Dist YoY {dist_yoy:+.1f}%" if dist_yoy is not None else ""
        add_signal("Commercial & Distillate Stocks", f"Crude {comm_wow:+.2f}M WoW{dist_txt}", stance_inv, score_inv, 10, "Tracks whether surplus is actually landing in U.S. tanks.")

    # 5. CFTC Positioning (contrarian) — max +/-10
    pct = cftc.get("ytd_percentile")
    net = (cftc.get("latest") or {}).get("mm_net")
    if pct is not None and net is not None:
        ord_pct = ordinal(pct)
        if pct <= 15:
            add_signal("CFTC WTI Positioning", f"{net:,} net long ({ord_pct} pct YTD)", "Bullish (Washed Out)", 10, 10, "Extreme short-covering / re-leveraging asymmetry.")
        elif pct <= 35:
            add_signal("CFTC WTI Positioning", f"{net:,} net long ({ord_pct} pct YTD)", "Mildly Bullish (Light)", 5, 10, "Light speculative length limits forced selling.")
        elif pct >= 85:
            add_signal("CFTC WTI Positioning", f"{net:,} net long ({ord_pct} pct YTD)", "Bearish (Crowded Long)", -10, 10, "Crowded longs vulnerable to sharp liquidation.")
        elif pct >= 65:
            add_signal("CFTC WTI Positioning", f"{net:,} net long ({ord_pct} pct YTD)", "Mildly Bearish (Elevated)", -5, 10, "Elevated speculative length.")
        else:
            add_signal("CFTC WTI Positioning", f"{net:,} net long ({ord_pct} pct YTD)", "Neutral", 0, 10, "Balanced speculative positioning.")

    # 6. 30-Day Price Momentum — max +/-10
    b_1m = prices.get("brent_1m_pct")
    if b_1m is not None:
        if b_1m <= -15:
            add_signal("30-Day Price Momentum", f"Brent {b_1m:+.1f}% (30d)", "Bearish (Paper Sell-off)", -10, 10, "Market aggressively pricing forward surplus / ceasefire.")
        elif b_1m <= -5:
            add_signal("30-Day Price Momentum", f"Brent {b_1m:+.1f}% (30d)", "Mildly Bearish (Soft)", -5, 10, "Modest downward drift in front-month futures.")
        elif b_1m >= 15:
            add_signal("30-Day Price Momentum", f"Brent {b_1m:+.1f}% (30d)", "Bullish (War Premium)", 10, 10, "Strong upside momentum & expanding risk premium.")
        elif b_1m >= 5:
            add_signal("30-Day Price Momentum", f"Brent {b_1m:+.1f}% (30d)", "Mildly Bullish (Firm)", 5, 10, "Constructive upward trend.")
        else:
            add_signal("30-Day Price Momentum", f"Brent {b_1m:+.1f}% (30d)", "Neutral (Range-Bound)", 0, 10, "Consolidating without directional breakout.")

    composite = max(-100, min(100, composite))
    if composite >= 50:
        rating = "Strongly Bullish"
        verdict = "Strongly Bullish · Acute Supply-Shock Risk (Glut Premature)"
    elif composite >= 20:
        rating = "Moderately Bullish"
        verdict = "Moderately Bullish · Physical Tightness & Tail-Risk Bias"
    elif composite > -20:
        rating = "Neutral / Bimodal"
        verdict = "Neutral · Bimodal Tug-of-War (Paper Glut vs. Chokepoint Risk)"
    elif composite > -50:
        rating = "Moderately Bearish"
        verdict = "Moderately Bearish · Surplus Gradually Building"
    else:
        rating = "Strongly Bearish"
        verdict = "Strongly Bearish · Physical Glut Confirmed"

    return {
        "composite_score": composite,
        "rating": rating,
        "verdict": verdict,
        "bull_points": bull_points,
        "bear_points": bear_points,
        "wow_score_delta": None,  # Populated once previous week history is loaded
        "signals": signals,
    }


def build_weekly_summary(prices: dict, eia: dict, cftc: dict, geo: dict, scorecard: dict) -> dict[str, Any]:
    """Generate a concise plain-English weekly executive summary from the live metrics."""
    b_p = prices.get("brent_prompt")
    b_a = prices.get("brent_active")
    w_p = prices.get("wti_prompt")
    m12 = prices.get("brent_m1_m2")
    bw = prices.get("brent_wti_spread")
    b_1m = prices.get("brent_1m_pct")

    spr = eia.get("spr", {})
    comm = eia.get("commercial_crude", {})
    dist = eia.get("distillates", {})
    jet = eia.get("jet_fuel", {})
    exp = eia.get("crude_exports", {})

    c_lat = cftc.get("latest") or {}
    c_wow = cftc.get("wow_net_change")
    c_pct = cftc.get("ytd_percentile")

    h = geo.get("hormuz", {})
    top_headlines = geo.get("headlines", [])

    bullets = []

    # 1. Price & Curve
    curve_word = "steep backwardation (tight near-term physical barrels)" if (m12 or 0) >= 1.5 else (
        "mild backwardation" if (m12 or 0) > 0 else "contango (physical oversupply)"
    )
    bullets.append({
        "topic": "Prices & Curve",
        "text": (
            f"Prompt Brent sits at ${b_p:.2f}/bbl ({prices.get('brent_prompt_label')}, active {prices.get('brent_active_label')} ${b_a:.2f}) "
            f"and WTI at ${w_p:.2f}/bbl (Brent–WTI spread ${bw:.2f}). Despite a {b_1m:+.1f}% 30-day pullback in continuous futures, "
            f"Brent's M1–M2 spread of {m12:+.2f}/bbl signals {curve_word}."
        ) if (b_p and w_p and m12 is not None and b_1m is not None) else "Price curve data partially unavailable.",
    })

    # 2. Inventories & SPR
    spr_v = (spr.get("latest") or {}).get("value")
    comm_v = (comm.get("latest") or {}).get("value")
    dist_v = (dist.get("latest") or {}).get("value")
    jet_v = (jet.get("latest") or {}).get("value")
    exp_v = (exp.get("latest") or {}).get("value")
    if spr_v is not None and comm_v is not None:
        bullets.append({
            "topic": "SPR & Buffers",
            "text": (
                f"U.S. SPR fell {spr.get('wow_change', 0):+.2f}M bbl WoW to {spr_v:.1f}M bbl ({spr.get('yoy_pct', 0):+.1f}% YoY), "
                f"leaving virtually no emergency cushion. Commercial crude moved {comm.get('wow_change', 0):+.2f}M to {comm_v:.1f}M bbl, "
                f"while distillates sit at {dist_v:.1f}M ({dist.get('yoy_pct', 0):+.1f}% YoY), jet fuel at {jet_v:.1f}M, and U.S. crude exports at {exp_v:.2f} mb/d."
            ),
        })

    # 3. Positioning
    if c_lat.get("mm_net") is not None:
        bullets.append({
            "topic": "Speculative Positioning",
            "text": (
                f"CFTC Managed Money WTI net longs stand at {c_lat['mm_net']:,} contracts "
                f"({c_wow:+,} WoW; {ordinal(c_pct)} percentile YTD as of {c_lat.get('date')}). "
                + ("Positioning is heavily washed out, creating asymmetric upside squeeze risk on any fresh supply disruption."
                   if (c_pct or 50) <= 20 else "Positioning is near mid-to-upper YTD ranges.")
            ),
        })

    # 4. Chokepoints & Headlines
    h_status = (
        f"Strait of Hormuz remains closed (Day {h['days_closed']}, {h.get('latest_transits')} transit vs ~{h.get('normal_transits')}/d normal)."
        if not h.get("is_open", True) and h.get("days_closed")
        else (h.get("summary_text") or "Chokepoint status unavailable.")
    )
    houthi_hl = next((x["title"] for x in top_headlines if x["tag"] == "Houthi / KSA"), None)
    opec_hl = next((x["title"] for x in top_headlines if x["tag"] == "OPEC+ / Balance"), None)
    extra_hl = ""
    if houthi_hl:
        extra_hl += f" Red Sea / KSA watch: \"{houthi_hl}.\""
    if opec_hl:
        extra_hl += f" Supply/OPEC+ watch: \"{opec_hl}.\""
    bullets.append({"topic": "Chokepoints & Geopolitics", "text": h_status + extra_hl})

    headline_takeaway = (
        f"Composite Score: {scorecard['composite_score']:+d}/100 ({scorecard['rating']}). "
        f"Physical indicators ({scorecard['bull_points']} bull pts) outweigh paper/momentum drag ({scorecard['bear_points']} bear pts)."
        if scorecard["composite_score"] > 0 else
        f"Composite Score: {scorecard['composite_score']:+d}/100 ({scorecard['rating']}). "
        f"Surplus/bearish indicators ({scorecard['bear_points']} bear pts) outweigh supply-risk signals ({scorecard['bull_points']} bull pts)."
    )

    return {"headline": headline_takeaway, "bullets": bullets}


def write_weekly_brief_md(payload: dict[str, Any]) -> None:
    sc = payload["scorecard"]
    sm = payload["summary"]
    lines = [
        f"# Weekly Oil Market Brief ({payload['generated_at_utc']})",
        "",
        f"**Composite Score:** `{sc['composite_score']:+d} / 100` — **{sc['rating']}**",
        f"**Verdict:** {sc['verdict']}",
        "",
        "## Executive Summary",
        "",
        f"> {sm['headline']}",
        "",
    ]
    for b in sm["bullets"]:
        lines.append(f"- **{b['topic']}:** {b['text']}")
    lines += [
        "",
        "## Bullish vs. Bearish Scorecard",
        "",
        "| Pillar | Reading | Score | Stance |",
        "| :--- | :--- | :---: | :--- |",
    ]
    for s in sc["signals"]:
        lines.append(f"| {s['pillar']} | {s['reading']} | `{s['score']:+d} / ±{s['max_weight']}` | {s['stance']} |")
    lines += ["", "## Top 7-Day Headlines", ""]
    for h in payload["geopolitics"].get("headlines", [])[:8]:
        lines.append(f"- **[{h['tag']}]** [{h['title']}]({h['link']}) — *{h['source']} ({h['pub_date']})*")
    WEEKLY_BRIEF_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 6. Persist Weekly History (JSON + CSV)
# ---------------------------------------------------------------------------

def save_weekly_history(payload: dict[str, Any]) -> list[dict[str, Any]]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    today = dt.date.today()
    iso_year, iso_week, _ = today.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    history: list[dict[str, Any]] = []
    if HISTORY_JSON.exists():
        try:
            history = json.loads(HISTORY_JSON.read_text(encoding="utf-8"))
        except Exception:
            history = []

    # Compute WoW score delta vs most recent prior week
    prev_weeks = [r for r in history if r.get("week") != week_key and r.get("composite_score") is not None]
    if prev_weeks:
        prev_weeks.sort(key=lambda r: r["week"])
        payload["scorecard"]["wow_score_delta"] = payload["scorecard"]["composite_score"] - int(prev_weeks[-1]["composite_score"])

    snapshot = {
        "week": week_key,
        "run_date": today.isoformat(),
        "composite_score": payload["scorecard"]["composite_score"],
        "rating": payload["scorecard"]["rating"],
        "brent_prompt": payload["prices"]["brent_prompt"],
        "brent_active": payload["prices"]["brent_active"],
        "wti_prompt": payload["prices"]["wti_prompt"],
        "brent_wti_spread": payload["prices"]["brent_wti_spread"],
        "brent_m1_m2": payload["prices"]["brent_m1_m2"],
        "spr_mb": (payload["eia"]["spr"]["latest"] or {}).get("value"),
        "comm_crude_mb": (payload["eia"]["commercial_crude"]["latest"] or {}).get("value"),
        "distillates_mb": (payload["eia"]["distillates"]["latest"] or {}).get("value"),
        "jet_fuel_mb": (payload["eia"]["jet_fuel"]["latest"] or {}).get("value"),
        "crude_exports_mbd": (payload["eia"]["crude_exports"]["latest"] or {}).get("value"),
        "cftc_mm_net": (payload["cftc"]["latest"] or {}).get("mm_net"),
        "hormuz_days_closed": payload["geopolitics"]["hormuz"].get("days_closed"),
        "verdict": payload["scorecard"]["verdict"],
    }

    # Upsert current ISO week
    replaced = False
    for i, row in enumerate(history):
        if row.get("week") == week_key:
            history[i] = snapshot
            replaced = True
            break
    if not replaced:
        history.append(snapshot)
    history.sort(key=lambda r: r["week"])

    HISTORY_JSON.write_text(json.dumps(history, indent=2), encoding="utf-8")
    LATEST_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Export CSV for Excel/Sheets
    fieldnames = list(snapshot.keys())
    with HISTORY_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in history:
            writer.writerow({k: row.get(k) for k in fieldnames})

    return history


# ---------------------------------------------------------------------------
# 7. Render Self-Contained Interactive HTML Dashboard
# ---------------------------------------------------------------------------

def render_dashboard_html(payload: dict[str, Any], standalone_fallback_css: bool = True) -> str:
    data_json = json.dumps(payload).replace("</", "<\\/")

    # When opened directly in a local browser (not inside Antigravity iframe), provide clean theme defaults
    # via a non-:root wrapper class or prefers-color-scheme only when standalone_fallback_css=True.
    fallback_style = """
  <style>
    @media (prefers-color-scheme: dark) {
      html:not(.light):not(.dark) {
        --background: #0b0f17;
        --card: #121826;
        --border: #232c3d;
        --card-border: #232c3d;
        --foreground: #e6edf3;
        --muted-foreground: #8b949e;
        --primary: #3b82f6;
        --success: #22c55e;
        --warning: #f59e0b;
        --error: #ef4444;
        --chart-1: #3b82f6;
        --chart-2: #f59e0b;
        --chart-3: #10b981;
        --chart-4: #ef4444;
        --chart-5: #a855f7;
      }
    }
    @media (prefers-color-scheme: light) {
      html:not(.light):not(.dark) {
        --background: #f8fafc;
        --card: #ffffff;
        --border: #e2e8f0;
        --card-border: #e2e8f0;
        --foreground: #0f172a;
        --muted-foreground: #64748b;
        --primary: #2563eb;
        --success: #16a34a;
        --warning: #d97706;
        --error: #dc2626;
        --chart-1: #2563eb;
        --chart-2: #d97706;
        --chart-3: #059669;
        --chart-4: #dc2626;
        --chart-5: #9333ea;
      }
    }
  </style>""" if standalone_fallback_css else ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Weekly Oil Market Tracker</title>
  <script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>{fallback_style}
  <style>
    .tab-btn[data-active="true"] {{
      border-bottom: 2px solid var(--primary);
      color: var(--foreground);
      font-weight: 600;
    }}
    svg text {{ font-size: 12px; fill: var(--muted-foreground); }}
    .tooltip-box {{
      pointer-events: none;
      transition: opacity 0.12s ease;
    }}
  </style>
</head>
<body class="bg-[var(--background)] text-[var(--foreground)] antialiased p-0 m-0">
  <div class="max-w-6xl mx-auto px-4 py-5 space-y-5 min-w-0">

    <!-- Header -->
    <header class="flex flex-wrap items-start justify-between gap-3 pb-4 border-b border-[var(--border)]">
      <div class="min-w-0">
        <div class="flex flex-wrap items-center gap-2">
          <h1 class="text-xl font-bold tracking-tight">Weekly Oil Market Tracker</h1>
          <span id="hormuz-pill" class="px-2.5 py-0.5 rounded-full text-xs font-semibold"></span>
        </div>
        <p id="subtitle" class="text-xs text-[var(--muted-foreground)] mt-1"></p>
      </div>
      <div class="text-right text-xs text-[var(--muted-foreground)]">
        <div id="verdict-badge" class="inline-block px-3 py-1 rounded-md border border-[var(--border)] bg-[var(--card)] font-medium text-[var(--foreground)]"></div>
        <div id="release-meta" class="mt-1"></div>
      </div>
    </header>

    <!-- KPI Strip -->
    <section id="kpi-grid" class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3"></section>

    <!-- Composite Score Gauge & Weekly Executive Summary -->
    <section class="grid grid-cols-1 lg:grid-cols-3 gap-4">
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 flex flex-col justify-between min-w-0">
        <div>
          <div class="flex items-center justify-between gap-2">
            <h2 class="text-sm font-semibold">Composite Bull / Bear Score</h2>
            <span id="score-wow" class="text-xs font-mono text-[var(--muted-foreground)]"></span>
          </div>
          <div class="flex items-baseline gap-2.5 mt-2">
            <span id="composite-num" class="text-3xl font-bold font-mono tabular-nums"></span>
            <span class="text-xs text-[var(--muted-foreground)]">/ 100</span>
            <span id="composite-rating" class="ml-auto px-2 py-0.5 rounded text-xs font-semibold"></span>
          </div>
          <!-- -100 to +100 Gauge Bar -->
          <div class="mt-3">
            <div class="relative h-2.5 rounded-full overflow-hidden border border-[var(--border)]"
                 style="background: linear-gradient(90deg, var(--success) 0%, var(--border) 50%, var(--error) 100%);">
              <div class="absolute top-0 bottom-0 left-1/2 w-px bg-[var(--foreground)] opacity-40"></div>
              <div id="gauge-marker" class="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 w-3.5 h-3.5 rounded-full border-2 border-[var(--background)] bg-[var(--foreground)] shadow"></div>
            </div>
            <div class="flex justify-between text-xs text-[var(--muted-foreground)] font-mono mt-1.5">
              <span>-100 Glut</span>
              <span>0 Neutral</span>
              <span>+100 Shock</span>
            </div>
          </div>
        </div>
        <div id="composite-breakdown" class="mt-3 pt-2.5 border-t border-[var(--border)] flex justify-between text-xs font-mono text-[var(--muted-foreground)]"></div>
      </div>

      <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 min-w-0">
        <div class="flex flex-wrap items-center justify-between gap-2 mb-2">
          <h2 class="text-sm font-semibold">Weekly Executive Summary</h2>
          <span class="text-xs text-[var(--muted-foreground)]">Auto-generated · also saved to <code class="font-mono">weekly_brief.md</code></span>
        </div>
        <p id="summary-headline" class="text-xs font-medium text-[var(--foreground)] mb-2.5"></p>
        <ul id="summary-bullets" class="space-y-1.5 text-xs text-[var(--muted-foreground)] leading-relaxed"></ul>
      </div>
    </section>

    <!-- Tabs -->
    <nav class="flex items-center gap-5 border-b border-[var(--border)] overflow-x-auto whitespace-nowrap text-sm">
      <button class="tab-btn pb-2.5 text-[var(--muted-foreground)] hover:text-[var(--foreground)]" data-tab="overview" data-active="true">Prices &amp; Curve</button>
      <button class="tab-btn pb-2.5 text-[var(--muted-foreground)] hover:text-[var(--foreground)]" data-tab="buffers">SPR &amp; Inventories</button>
      <button class="tab-btn pb-2.5 text-[var(--muted-foreground)] hover:text-[var(--foreground)]" data-tab="positioning">CFTC Positioning</button>
      <button class="tab-btn pb-2.5 text-[var(--muted-foreground)] hover:text-[var(--foreground)]" data-tab="geopolitics">Chokepoints &amp; Headlines</button>
      <button class="tab-btn pb-2.5 text-[var(--muted-foreground)] hover:text-[var(--foreground)]" data-tab="history">Weekly Log</button>
    </nav>

    <!-- TAB 1: Prices & Curve -->
    <section id="tab-overview" class="tab-panel space-y-4">
      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 min-w-0">
          <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
            <div>
              <h2 class="text-sm font-semibold">Brent vs. WTI Continuous Futures (USD/bbl)</h2>
              <p class="text-xs text-[var(--muted-foreground)]">Hover to inspect daily settlement &amp; Brent–WTI spread</p>
            </div>
            <div class="flex gap-1.5 text-xs">
              <button class="range-btn px-2 py-1 rounded border border-[var(--border)]" data-days="30">1M</button>
              <button class="range-btn px-2 py-1 rounded border border-[var(--border)]" data-days="90">3M</button>
              <button class="range-btn px-2 py-1 rounded border border-[var(--border)]" data-days="180">9M</button>
            </div>
          </div>
          <div id="chart-prices" class="w-full overflow-x-auto"></div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 min-w-0">
          <h2 class="text-sm font-semibold">6-Month Forward Curve</h2>
          <p class="text-xs text-[var(--muted-foreground)] mb-3">Downward slope = backwardation (tight physical supply)</p>
          <div id="chart-curve" class="w-full overflow-x-auto"></div>
          <div id="curve-notes" class="mt-3 pt-3 border-t border-[var(--border)] text-xs space-y-1 text-[var(--muted-foreground)]"></div>
        </div>
      </div>

      <!-- Regime Scorecard -->
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4">
        <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
          <h2 class="text-sm font-semibold">Glut vs. Supply-Shock Scorecard</h2>
          <span id="score-tally" class="text-xs text-[var(--muted-foreground)] font-mono"></span>
        </div>
        <div id="scorecard-list" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3"></div>
      </div>
    </section>

    <!-- TAB 2: SPR & Inventories -->
    <section id="tab-buffers" class="tab-panel hidden space-y-4">
      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 min-w-0">
          <div class="flex items-center justify-between mb-2">
            <div>
              <h2 class="text-sm font-semibold">U.S. Strategic Petroleum Reserve (SPR)</h2>
              <p class="text-xs text-[var(--muted-foreground)]">Million barrels — Weekly EIA (WCSSTUS1)</p>
            </div>
            <span id="spr-stat" class="text-xs font-mono font-semibold"></span>
          </div>
          <div id="chart-spr" class="w-full overflow-x-auto"></div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 min-w-0">
          <div class="flex items-center justify-between mb-2">
            <div>
              <h2 class="text-sm font-semibold">U.S. Commercial Crude Stocks (ex-SPR)</h2>
              <p class="text-xs text-[var(--muted-foreground)]">Million barrels — Weekly EIA (WCESTUS1)</p>
            </div>
            <span id="comm-stat" class="text-xs font-mono font-semibold"></span>
          </div>
          <div id="chart-comm" class="w-full overflow-x-auto"></div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 min-w-0">
          <div class="flex items-center justify-between mb-2">
            <div>
              <h2 class="text-sm font-semibold">Distillate &amp; Jet Fuel Buffers</h2>
              <p class="text-xs text-[var(--muted-foreground)]">Million barrels — EIA WDISTUS1 &amp; WKJSTUS1</p>
            </div>
            <span id="dist-stat" class="text-xs font-mono font-semibold"></span>
          </div>
          <div id="chart-products" class="w-full overflow-x-auto"></div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 min-w-0">
          <div class="flex items-center justify-between mb-2">
            <div>
              <h2 class="text-sm font-semibold">U.S. Crude Oil Exports</h2>
              <p class="text-xs text-[var(--muted-foreground)]">Million bbl/day — EIA WCREXUS2</p>
            </div>
            <span id="exp-stat" class="text-xs font-mono font-semibold"></span>
          </div>
          <div id="chart-exports" class="w-full overflow-x-auto"></div>
        </div>
      </div>
    </section>

    <!-- TAB 3: CFTC Positioning -->
    <section id="tab-positioning" class="tab-panel hidden space-y-4">
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 min-w-0">
        <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
          <div>
            <h2 class="text-sm font-semibold">WTI Managed Money Net Position (CFTC Disaggregated COT)</h2>
            <p class="text-xs text-[var(--muted-foreground)]">Futures-only net long contracts (Longs minus Shorts). Low percentile = washed-out positioning.</p>
          </div>
          <div id="cftc-summary" class="text-xs font-mono"></div>
        </div>
        <div id="chart-cftc" class="w-full overflow-x-auto"></div>
      </div>
      <div id="cftc-cards" class="grid grid-cols-2 sm:grid-cols-4 gap-3"></div>
    </section>

    <!-- TAB 4: Chokepoints & Headlines -->
    <section id="tab-geopolitics" class="tab-panel hidden space-y-4">
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4">
        <h2 class="text-sm font-semibold mb-1">Strait of Hormuz Monitor</h2>
        <p id="hormuz-detail" class="text-sm text-[var(--muted-foreground)]"></p>
      </div>
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4">
        <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
          <h2 class="text-sm font-semibold">Latest 7-Day Escalation &amp; Supply Headlines</h2>
          <div id="tag-filters" class="flex flex-wrap gap-1.5 text-xs"></div>
        </div>
        <div id="headline-list" class="divide-y divide-[var(--border)]"></div>
      </div>
    </section>

    <!-- TAB 5: Weekly Log -->
    <section id="tab-history" class="tab-panel hidden space-y-4">
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-4 overflow-x-auto">
        <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
          <div>
            <h2 class="text-sm font-semibold">Weekly Snapshot Log</h2>
            <p class="text-xs text-[var(--muted-foreground)]">Auto-saved each time you run <code class="font-mono">python3 fetch_and_build.py</code> (also exported to <code class="font-mono">data/weekly_history.csv</code>).</p>
          </div>
        </div>
        <table class="w-full text-left text-xs border-collapse">
          <thead>
            <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
              <th class="py-2 pr-3">Week</th>
              <th class="py-2 pr-3">Run Date</th>
              <th class="py-2 pr-3">Score</th>
              <th class="py-2 pr-3">Brent (M1)</th>
              <th class="py-2 pr-3">WTI (M1)</th>
              <th class="py-2 pr-3">M1–M2</th>
              <th class="py-2 pr-3">SPR (M)</th>
              <th class="py-2 pr-3">Comm (M)</th>
              <th class="py-2 pr-3">CFTC Net</th>
              <th class="py-2">Verdict</th>
            </tr>
          </thead>
          <tbody id="history-tbody" class="divide-y divide-[var(--border)] font-mono"></tbody>
        </table>
      </div>
    </section>

    <footer class="pt-3 border-t border-[var(--border)] text-xs text-[var(--muted-foreground)] flex flex-wrap justify-between gap-2">
      <span>Sources: EIA Weekly Petroleum Status Report, CFTC Disaggregated COT, Yahoo Finance Futures, Straits.live, Google News RSS.</span>
      <span id="gen-ts"></span>
    </footer>
  </div>

  <!-- Shared floating tooltip -->
  <div id="tooltip" class="tooltip-box fixed z-50 px-2.5 py-1.5 rounded bg-[var(--card)] border border-[var(--border)] text-xs shadow-lg opacity-0"></div>

  <script>
    const DATA = {data_json};
    let currentRangeDays = 90;
    let activeHeadlineTag = "All";

    const fmt = (n, d = 2, prefix = "", suffix = "") =>
      n === null || n === undefined || Number.isNaN(n) ? "—" : `${{prefix}}${{Number(n).toFixed(d)}}${{suffix}}`;
    const fmtSign = (n, d = 2, prefix = "", suffix = "") =>
      n === null || n === undefined || Number.isNaN(n) ? "—" : `${{n >= 0 ? "+" : ""}}${{prefix}}${{Number(n).toFixed(d)}}${{suffix}}`;

    const tip = document.getElementById("tooltip");
    function showTip(evt, html) {{
      tip.innerHTML = html;
      tip.style.opacity = "1";
      const x = Math.min(window.innerWidth - 220, evt.clientX + 12);
      const y = Math.max(12, evt.clientY - 48);
      tip.style.left = x + "px";
      tip.style.top = y + "px";
    }}
    function hideTip() {{ tip.style.opacity = "0"; }}

    // Reusable clean SVG line/area chart
    function drawLineChart(containerId, seriesList, opts = {{}}) {{
      const el = document.getElementById(containerId);
      if (!el) return;
      const W = Math.max(460, el.clientWidth || 560);
      const H = opts.height || 230;
      const pad = {{ t: 18, r: 18, b: 30, l: 48 }};
      const allPts = seriesList.flatMap(s => s.points);
      if (!allPts.length) {{
        el.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-8 text-center">No data available</div>';
        return;
      }}
      const labels = seriesList[0].points.map(p => p.x);
      let yMin = Math.min(...allPts.map(p => p.y));
      let yMax = Math.max(...allPts.map(p => p.y));
      if (opts.includeZero) {{ yMin = Math.min(0, yMin); yMax = Math.max(0, yMax); }}
      const span = yMax - yMin || 1;
      yMin -= span * 0.08;
      yMax += span * 0.08;

      const xScale = i => pad.l + (i / Math.max(1, labels.length - 1)) * (W - pad.l - pad.r);
      const yScale = v => pad.t + (1 - (v - yMin) / (yMax - yMin)) * (H - pad.t - pad.b);

      let grid = "";
      for (let k = 0; k <= 4; k++) {{
        const val = yMin + (k / 4) * (yMax - yMin);
        const y = yScale(val);
        grid += `<line x1="${{pad.l}}" y1="${{y}}" x2="${{W - pad.r}}" y2="${{y}}" stroke="var(--border)" stroke-dasharray="3,3" />`;
        grid += `<text x="${{pad.l - 6}}" y="${{y + 4}}" text-anchor="end">${{opts.yFmt ? opts.yFmt(val) : val.toFixed(1)}}</text>`;
      }}

      // X ticks
      const tickCount = Math.min(6, labels.length);
      let xTicks = "";
      for (let t = 0; t < tickCount; t++) {{
        const idx = Math.round((t / Math.max(1, tickCount - 1)) * (labels.length - 1));
        const x = xScale(idx);
        const lbl = labels[idx].length === 10 ? labels[idx].slice(5) : labels[idx];
        xTicks += `<text x="${{x}}" y="${{H - 8}}" text-anchor="middle">${{lbl}}</text>`;
      }}

      let zeroLine = "";
      if (yMin < 0 && yMax > 0) {{
        const zy = yScale(0);
        zeroLine = `<line x1="${{pad.l}}" y1="${{zy}}" x2="${{W - pad.r}}" y2="${{zy}}" stroke="var(--muted-foreground)" stroke-width="1" stroke-dasharray="4,2" />`;
      }}

      let paths = "";
      let legend = "";
      seriesList.forEach((s, si) => {{
        const d = s.points.map((p, i) => `${{i === 0 ? "M" : "L"}}${{xScale(i).toFixed(1)}},${{yScale(p.y).toFixed(1)}}`).join(" ");
        paths += `<path d="${{d}}" fill="none" stroke="${{s.color}}" stroke-width="2.2" />`;
        if (s.dots) {{
          s.points.forEach((p, i) => {{
            paths += `<circle cx="${{xScale(i).toFixed(1)}}" cy="${{yScale(p.y).toFixed(1)}}" r="3.5" fill="${{s.color}}" />`;
          }});
        }}
        legend += `<span class="inline-flex items-center gap-1.5 mr-3"><span class="w-2.5 h-2.5 rounded-full inline-block" style="background:${{s.color}}"></span>${{s.name}}</span>`;
      }});

      // Hover hit strips
      let hits = "";
      const stepW = (W - pad.l - pad.r) / Math.max(1, labels.length);
      labels.forEach((lbl, i) => {{
        const cx = xScale(i);
        const rows = seriesList.map(s => {{
          const pt = s.points[i];
          return pt ? `<div><span style="color:${{s.color}}">●</span> ${{s.name}}: <b>${{opts.tipFmt ? opts.tipFmt(pt.y) : pt.y}}</b></div>` : "";
        }}).join("");
        const extra = opts.extraTip ? opts.extraTip(i) : "";
        const tipHtml = `<div class="font-semibold mb-0.5">${{lbl}}</div>${{rows}}${{extra}}`;
        hits += `<rect x="${{(cx - stepW/2).toFixed(1)}}" y="${{pad.t}}" width="${{Math.max(4, stepW).toFixed(1)}}" height="${{H - pad.t - pad.b}}" fill="transparent"
          onmouseenter="showTip(event, decodeURIComponent('${{encodeURIComponent(tipHtml)}}'))"
          onmousemove="showTip(event, decodeURIComponent('${{encodeURIComponent(tipHtml)}}'))"
          onmouseleave="hideTip()" />`;
      }});

      el.innerHTML = `
        <div class="text-xs text-[var(--muted-foreground)] mb-1">${{legend}}</div>
        <svg viewBox="0 0 ${{W}} ${{H}}" class="w-full h-auto block">
          ${{grid}}${{zeroLine}}${{xTicks}}${{paths}}${{hits}}
        </svg>`;
    }}

    function renderHeaderAndKPIs() {{
      const p = DATA.prices;
      const e = DATA.eia;
      const c = DATA.cftc;
      const g = DATA.geopolitics;
      const s = DATA.scorecard;

      const hPill = document.getElementById("hormuz-pill");
      if (!g.hormuz.is_open) {{
        hPill.textContent = g.hormuz.days_closed ? `Hormuz Closed · Day ${{g.hormuz.days_closed}}` : "Hormuz Restricted";
        hPill.style.background = "color-mix(in srgb, var(--error) 18%, transparent)";
        hPill.style.color = "var(--error)";
      }} else {{
        hPill.textContent = "Hormuz Open";
        hPill.style.background = "color-mix(in srgb, var(--success) 18%, transparent)";
        hPill.style.color = "var(--success)";
      }}

      document.getElementById("subtitle").textContent =
        `As of ${{DATA.generated_at_utc}} · Free public feeds (EIA, CFTC, Yahoo Finance, Straits.live)`;
      document.getElementById("verdict-badge").textContent = s.verdict;
      document.getElementById("release-meta").textContent =
        `EIA Released: ${{e.spr.release_date || "—"}} · Next: ${{e.spr.next_release || "—"}}`;
      document.getElementById("gen-ts").textContent = `Updated ${{DATA.generated_at_utc}}`;

      const kpis = [
        {{
          label: `Brent (${{p.brent_prompt_label}})`,
          val: fmt(p.brent_prompt, 2, "$"),
          sub: `${{p.brent_active_label}}: ${{fmt(p.brent_active, 2, "$")}} · 30d ${{fmtSign(p.brent_1m_pct, 1, "", "%")}}`,
          tone: (p.brent_1m_pct || 0) < 0 ? "var(--error)" : "var(--success)"
        }},
        {{
          label: `WTI (${{p.wti_prompt_label}})`,
          val: fmt(p.wti_prompt, 2, "$"),
          sub: `Brent–WTI: ${{fmt(p.brent_wti_spread, 2, "$")}} · 30d ${{fmtSign(p.wti_1m_pct, 1, "", "%")}}`,
          tone: (p.wti_1m_pct || 0) < 0 ? "var(--error)" : "var(--success)"
        }},
        {{
          label: "Brent M1–M2 Spread",
          val: fmtSign(p.brent_m1_m2, 2, "$"),
          sub: (p.brent_m1_m2 || 0) > 0 ? "Backwardation (physical tightness)" : "Contango (physical surplus)",
          tone: (p.brent_m1_m2 || 0) > 0 ? "var(--warning)" : "var(--success)"
        }},
        {{
          label: "U.S. SPR Reserve",
          val: fmt((e.spr.latest || {{}}).value, 1, "", "M bbl"),
          sub: `WoW: ${{fmtSign(e.spr.wow_change, 2, "", "M")}} · YoY: ${{fmtSign(e.spr.yoy_pct, 1, "", "%")}}`,
          tone: ((e.spr.latest || {{}}).value || 999) < 300 ? "var(--error)" : "var(--foreground)"
        }},
        {{
          label: "CFTC WTI Net Long",
          val: c.latest ? c.latest.mm_net.toLocaleString() : "—",
          sub: `WoW: ${{c.wow_net_change !== null ? (c.wow_net_change >= 0 ? "+" : "") + c.wow_net_change.toLocaleString() : "—"}} · ${{fmt(c.ytd_percentile, 0, "", "th pct")}}`,
          tone: (c.ytd_percentile || 50) <= 20 ? "var(--warning)" : "var(--foreground)"
        }}
      ];

      document.getElementById("kpi-grid").innerHTML = kpis.map(k => `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-3.5 min-w-0">
          <div class="text-xs text-[var(--muted-foreground)]">${{k.label}}</div>
          <div class="text-xl font-bold font-mono tabular-nums mt-1" style="color:${{k.tone}}">${{k.val}}</div>
          <div class="text-xs text-[var(--muted-foreground)] mt-1 truncate" title="${{k.sub}}">${{k.sub}}</div>
        </div>
      `).join("");

      // Composite Score Gauge
      const score = s.composite_score;
      const cNum = document.getElementById("composite-num");
      cNum.textContent = (score >= 0 ? "+" : "") + score;
      const toneColor = score >= 20 ? "var(--error)" : score <= -20 ? "var(--success)" : "var(--warning)";
      cNum.style.color = toneColor;

      const cRat = document.getElementById("composite-rating");
      cRat.textContent = s.rating;
      cRat.style.background = `color-mix(in srgb, ${{toneColor}} 16%, transparent)`;
      cRat.style.color = toneColor;

      const wowEl = document.getElementById("score-wow");
      wowEl.textContent = s.wow_score_delta !== null && s.wow_score_delta !== undefined
        ? `WoW: ${{s.wow_score_delta >= 0 ? "+" : ""}}${{s.wow_score_delta}} pts`
        : "Baseline Week";

      const pctPos = Math.max(2, Math.min(98, ((score + 100) / 200) * 100));
      document.getElementById("gauge-marker").style.left = pctPos + "%";
      document.getElementById("composite-breakdown").innerHTML =
        `<span>Bullish: <b style="color:var(--error)">+${{s.bull_points}}</b></span><span>Bearish: <b style="color:var(--success)">-${{s.bear_points}}</b></span>`;

      // Weekly Executive Summary
      const sm = DATA.summary || {{ headline: "", bullets: [] }};
      document.getElementById("summary-headline").textContent = sm.headline;
      document.getElementById("summary-bullets").innerHTML = (sm.bullets || []).map(b =>
        `<li><span class="font-semibold text-[var(--foreground)]">${{b.topic}}:</span> ${{b.text}}</li>`
      ).join("");
    }}

    function renderOverview() {{
      const p = DATA.prices;
      const slice = p.daily_history.slice(-currentRangeDays);
      drawLineChart("chart-prices", [
        {{ name: "Brent (BZ=F)", color: "var(--chart-1)", points: slice.map(d => ({{ x: d.date, y: d.brent }})) }},
        {{ name: "WTI (CL=F)", color: "var(--chart-2)", points: slice.map(d => ({{ x: d.date, y: d.wti }})) }}
      ], {{
        height: 240,
        yFmt: v => "$" + v.toFixed(0),
        tipFmt: v => "$" + v.toFixed(2),
        extraTip: i => `<div class="text-[var(--muted-foreground)] mt-0.5">Brent–WTI: <b>$${{slice[i].spread.toFixed(2)}}</b></div>`
      }});

      const curveLen = Math.min(p.brent_curve.length, p.wti_curve.length);
      drawLineChart("chart-curve", [
        {{ name: "Brent Curve", color: "var(--chart-1)", dots: true, points: p.brent_curve.slice(0, curveLen).map(c => ({{ x: c.label, y: c.price }})) }},
        {{ name: "WTI Curve", color: "var(--chart-2)", dots: true, points: p.wti_curve.slice(0, curveLen).map(c => ({{ x: c.label, y: c.price }})) }}
      ], {{
        height: 200,
        yFmt: v => "$" + v.toFixed(0),
        tipFmt: v => "$" + v.toFixed(2)
      }});

      document.getElementById("curve-notes").innerHTML = `
        <div class="flex justify-between"><span>Brent M1–M2:</span><span class="font-mono text-[var(--foreground)]">${{fmtSign(p.brent_m1_m2, 2, "$")}}/bbl</span></div>
        <div class="flex justify-between"><span>Brent M2–M3:</span><span class="font-mono text-[var(--foreground)]">${{fmtSign(p.brent_m2_m3, 2, "$")}}/bbl</span></div>
        <div class="flex justify-between"><span>WTI M1–M2:</span><span class="font-mono text-[var(--foreground)]">${{fmtSign(p.wti_m1_m2, 2, "$")}}/bbl</span></div>
      `;

      const sc = DATA.scorecard;
      document.getElementById("score-tally").textContent = `Composite: ${{sc.composite_score >= 0 ? "+" : ""}}${{sc.composite_score}}/100 (+${{sc.bull_points}} bull / -${{sc.bear_points}} bear)`;
      document.getElementById("scorecard-list").innerHTML = sc.signals.map(sig => {{
        const color = sig.tone === "bull" ? "var(--error)" : sig.tone === "bear" ? "var(--success)" : "var(--muted-foreground)";
        const sTxt = `${{sig.score >= 0 ? "+" : ""}}${{sig.score}} / ±${{sig.max_weight}}`;
        return `
          <div class="p-3 rounded-md border border-[var(--border)] bg-[var(--background)]">
            <div class="flex items-center justify-between gap-2">
              <span class="text-xs text-[var(--muted-foreground)]">${{sig.pillar}}</span>
              <span class="text-xs font-mono font-semibold" style="color:${{color}}">${{sTxt}}</span>
            </div>
            <div class="text-sm font-mono font-semibold mt-0.5">${{sig.reading}}</div>
            <div class="text-xs font-medium mt-1" style="color:${{color}}">${{sig.stance}}</div>
            <div class="text-xs text-[var(--muted-foreground)] mt-0.5">${{sig.note || ""}}</div>
          </div>`;
      }}).join("");

      document.querySelectorAll(".range-btn").forEach(btn => {{
        const active = Number(btn.dataset.days) === currentRangeDays;
        btn.style.background = active ? "var(--primary)" : "transparent";
        btn.style.color = active ? "#fff" : "var(--muted-foreground)";
      }});
    }}

    function renderBuffers() {{
      const e = DATA.eia;
      document.getElementById("spr-stat").textContent = `${{fmt((e.spr.latest||{{}}).value, 1, "", "M")}} (${{fmtSign(e.spr.wow_change, 2, "", "M WoW")}})`;
      document.getElementById("comm-stat").textContent = `${{fmt((e.commercial_crude.latest||{{}}).value, 1, "", "M")}} (${{fmtSign(e.commercial_crude.wow_change, 2, "", "M WoW")}})`;
      document.getElementById("dist-stat").textContent = `Dist ${{fmt((e.distillates.latest||{{}}).value, 1, "", "M")}} · Jet ${{fmt((e.jet_fuel.latest||{{}}).value, 1, "", "M")}}`;
      document.getElementById("exp-stat").textContent = `${{fmt((e.crude_exports.latest||{{}}).value, 2, "", " mb/d")}}`;

      drawLineChart("chart-spr", [
        {{ name: "SPR (M bbl)", color: "var(--chart-4)", points: e.spr.history.slice(-52).map(d => ({{ x: d.date, y: d.value }})) }}
      ], {{ height: 210, yFmt: v => v.toFixed(0) + "M", tipFmt: v => v.toFixed(2) + "M bbl" }});

      drawLineChart("chart-comm", [
        {{ name: "Commercial Crude (M bbl)", color: "var(--chart-1)", points: e.commercial_crude.history.slice(-52).map(d => ({{ x: d.date, y: d.value }})) }}
      ], {{ height: 210, yFmt: v => v.toFixed(0) + "M", tipFmt: v => v.toFixed(2) + "M bbl" }});

      drawLineChart("chart-products", [
        {{ name: "Distillates (M bbl)", color: "var(--chart-2)", points: e.distillates.history.slice(-52).map(d => ({{ x: d.date, y: d.value }})) }},
        {{ name: "Jet Fuel (M bbl)", color: "var(--chart-5)", points: e.jet_fuel.history.slice(-52).map(d => ({{ x: d.date, y: d.value }})) }}
      ], {{ height: 210, yFmt: v => v.toFixed(0) + "M", tipFmt: v => v.toFixed(2) + "M bbl" }});

      drawLineChart("chart-exports", [
        {{ name: "U.S. Crude Exports (mb/d)", color: "var(--chart-3)", points: e.crude_exports.history.slice(-52).map(d => ({{ x: d.date, y: d.value }})) }}
      ], {{ height: 210, yFmt: v => v.toFixed(1), tipFmt: v => v.toFixed(2) + " mb/d" }});
    }}

    function renderPositioning() {{
      const c = DATA.cftc;
      const latest = c.latest || {{}};
      document.getElementById("cftc-summary").textContent =
        latest.date ? `Report Date: ${{latest.date}} · YTD ${{fmt(c.ytd_percentile, 0, "", "th pct")}}` : "";

      drawLineChart("chart-cftc", [
        {{ name: "Managed Money Net Long", color: "var(--chart-1)", points: c.history.map(h => ({{ x: h.date, y: h.mm_net }})) }}
      ], {{
        height: 240,
        includeZero: true,
        yFmt: v => (v / 1000).toFixed(0) + "k",
        tipFmt: v => Math.round(v).toLocaleString() + " contracts"
      }});

      const cards = [
        ["Managed Money Longs", latest.mm_long ? latest.mm_long.toLocaleString() : "—"],
        ["Managed Money Shorts", latest.mm_short ? latest.mm_short.toLocaleString() : "—"],
        ["Open Interest", latest.open_interest ? latest.open_interest.toLocaleString() : "—"],
        ["YTD Net Range", c.ytd_low !== null ? `${{c.ytd_low.toLocaleString()}} to ${{c.ytd_high.toLocaleString()}}` : "—"]
      ];
      document.getElementById("cftc-cards").innerHTML = cards.map(([lbl, val]) => `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-lg p-3">
          <div class="text-xs text-[var(--muted-foreground)]">${{lbl}}</div>
          <div class="text-base font-bold font-mono mt-1">${{val}}</div>
        </div>
      `).join("");
    }}

    function renderGeopolitics() {{
      const g = DATA.geopolitics;
      document.getElementById("hormuz-detail").textContent = g.hormuz.summary_text || "";

      const tags = ["All", ...Array.from(new Set(g.headlines.map(h => h.tag)))];
      document.getElementById("tag-filters").innerHTML = tags.map(t => `
        <button class="tag-btn px-2.5 py-1 rounded border border-[var(--border)]" data-tag="${{t}}"
          style="background:${{t === activeHeadlineTag ? 'var(--primary)' : 'transparent'}};color:${{t === activeHeadlineTag ? '#fff' : 'var(--muted-foreground)'}}">${{t}}</button>
      `).join("");

      document.querySelectorAll(".tag-btn").forEach(b => b.addEventListener("click", () => {{
        activeHeadlineTag = b.dataset.tag;
        renderGeopolitics();
      }}));

      const filtered = activeHeadlineTag === "All" ? g.headlines : g.headlines.filter(h => h.tag === activeHeadlineTag);
      document.getElementById("headline-list").innerHTML = filtered.map(h => `
        <div class="py-2.5 flex flex-wrap items-baseline justify-between gap-2">
          <div class="min-w-0">
            <span class="inline-block px-2 py-0.5 rounded text-xs font-medium mr-2 border border-[var(--border)] text-[var(--muted-foreground)]">${{h.tag}}</span>
            <a href="${{h.link}}" target="_blank" rel="noopener noreferrer" class="text-sm hover:underline text-[var(--foreground)]">${{h.title}}</a>
          </div>
          <span class="text-xs text-[var(--muted-foreground)] whitespace-nowrap">${{h.source}} · ${{h.pub_date}}</span>
        </div>
      `).join("") || '<div class="py-4 text-xs text-[var(--muted-foreground)]">No headlines fetched.</div>';
    }}

    function renderHistory() {{
      const rows = (DATA.weekly_history || []).slice().reverse();
      document.getElementById("history-tbody").innerHTML = rows.map(r => `
        <tr>
          <td class="py-2 pr-3 font-semibold">${{r.week}}</td>
          <td class="py-2 pr-3">${{r.run_date}}</td>
          <td class="py-2 pr-3 font-semibold">${{r.composite_score !== null && r.composite_score !== undefined ? (r.composite_score >= 0 ? "+" : "") + r.composite_score : "—"}}</td>
          <td class="py-2 pr-3">${{fmt(r.brent_prompt, 2, "$")}}</td>
          <td class="py-2 pr-3">${{fmt(r.wti_prompt, 2, "$")}}</td>
          <td class="py-2 pr-3">${{fmtSign(r.brent_m1_m2, 2, "$")}}</td>
          <td class="py-2 pr-3">${{fmt(r.spr_mb, 1)}}</td>
          <td class="py-2 pr-3">${{fmt(r.comm_crude_mb, 1)}}</td>
          <td class="py-2 pr-3">${{r.cftc_mm_net !== null ? r.cftc_mm_net.toLocaleString() : "—"}}</td>
          <td class="py-2 font-sans">${{r.verdict}}</td>
        </tr>
      `).join("");
    }}

    // Tab switching
    document.querySelectorAll(".tab-btn").forEach(btn => {{
      btn.addEventListener("click", () => {{
        const target = btn.dataset.tab;
        document.querySelectorAll(".tab-btn").forEach(b => b.dataset.active = (b.dataset.tab === target) ? "true" : "false");
        document.querySelectorAll(".tab-panel").forEach(p => p.classList.toggle("hidden", p.id !== "tab-" + target));
        if (target === "overview") renderOverview();
        if (target === "buffers") renderBuffers();
        if (target === "positioning") renderPositioning();
        if (target === "geopolitics") renderGeopolitics();
        if (target === "history") renderHistory();
      }});
    }});

    document.querySelectorAll(".range-btn").forEach(btn => {{
      btn.addEventListener("click", () => {{
        currentRangeDays = Number(btn.dataset.days);
        renderOverview();
      }});
    }});

    renderHeaderAndKPIs();
    renderOverview();
    window.addEventListener("resize", () => {{
      const activeTab = document.querySelector('.tab-btn[data-active="true"]')?.dataset.tab;
      if (activeTab === "overview") renderOverview();
      if (activeTab === "buffers") renderBuffers();
      if (activeTab === "positioning") renderPositioning();
    }});
  </script>
</body>
</html>
"""


def main() -> int:
    _load_dotenv(BASE_DIR / ".env")
    print("Running Weekly Oil Market Tracker...")
    prices = fetch_prices_block()
    eia = fetch_eia_block()
    cftc = fetch_cftc_block()
    geo = fetch_geopolitics_block()
    scorecard = build_regime_scorecard(prices, eia, cftc, geo)
    summary = build_weekly_summary(prices, eia, cftc, geo, scorecard)

    payload: dict[str, Any] = {
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "prices": prices,
        "eia": eia,
        "cftc": cftc,
        "geopolitics": geo,
        "scorecard": scorecard,
        "summary": summary,
    }

    weekly_history = save_weekly_history(payload)
    payload["weekly_history"] = weekly_history

    # Write standalone Markdown brief + HTML dashboard
    write_weekly_brief_md(payload)
    DASHBOARD_HTML.write_text(render_dashboard_html(payload, standalone_fallback_css=True), encoding="utf-8")

    # Optional: if --artifact-out PATH is passed, also write a clean host-themed HTML (no fallback CSS)
    if len(sys.argv) >= 3 and sys.argv[1] == "--artifact-out":
        Path(sys.argv[2]).write_text(render_dashboard_html(payload, standalone_fallback_css=False), encoding="utf-8")

    print("Done! Saved:")
    print(f"  Dashboard   : {DASHBOARD_HTML}")
    print(f"  Weekly Brief: {WEEKLY_BRIEF_MD}")
    print(f"  Latest JSON : {LATEST_JSON}")
    print(f"  Weekly Log  : {HISTORY_JSON} & {HISTORY_CSV}")
    print(f"  Composite   : {scorecard['composite_score']:+d}/100 ({scorecard['rating']})")
    print(f"  Verdict     : {scorecard['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
