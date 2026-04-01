"""Redfin data fetching logic + property detail lookup."""

import csv
import urllib.parse
from io import StringIO
from typing import Optional

import requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.redfin.com/",
    "Accept-Language": "en-US,en;q=0.9",
}

GIS_CSV_URL = "https://www.redfin.com/stingray/api/gis-csv"


def geocode_address(address: str) -> dict:
    """Geocode an address. Returns lat, lng, zip, city, state."""
    from geopy.geocoders import Nominatim

    geo = Nominatim(user_agent="house-comps-1.0")
    loc = geo.geocode(address, addressdetails=True)
    if not loc:
        raise ValueError(f"Could not geocode: {address!r}")
    addr = loc.raw.get("address", {})
    return {
        "lat": loc.latitude,
        "lng": loc.longitude,
        "zip": addr.get("postcode", ""),
        "city": addr.get("city") or addr.get("town") or addr.get("village", ""),
        "state": addr.get("state", ""),
    }


def _make_poly(lat: float, lng: float, radius_deg: float = 0.06) -> str:
    """Create a closed bounding-box polygon string for the Redfin poly param."""
    n = lat + radius_deg
    s = lat - radius_deg
    e = lng + radius_deg
    w = lng - radius_deg
    # Format: "lng lat,lng lat,..." (space separates lng/lat, comma separates points)
    return f"{w} {s},{e} {s},{e} {n},{w} {n},{w} {s}"


def fetch_sold_comps(
    lat: float,
    lng: float,
    radius_miles: float = 3.0,
    sold_within_days: int = 180,
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    min_sqft: Optional[int] = None,
    max_sqft: Optional[int] = None,
    property_types: str = "1,2,3",  # 1=house 2=condo 3=townhouse
) -> list:
    """Download sold comps CSV from Redfin and return as list of dicts."""
    # ~1 degree lat ≈ 69 miles, ~1 degree lng ≈ 47 miles at 47°N
    lat_deg = radius_miles / 69.0
    lng_deg = radius_miles / 47.0
    # Use average for a square-ish viewport
    radius_deg = (lat_deg + lng_deg) / 2

    poly = _make_poly(lat, lng, radius_deg)

    base = (
        f"al=1&num_homes=350&ord=redfin-recommended-asc&page_number=1"
        f"&sf=1,2,3,5,6&sold_within_days={sold_within_days}"
        f"&status=9&uipt={property_types}&v=8"
    )
    if min_price:
        base += f"&min_price={min_price}"
    if max_price:
        base += f"&max_price={max_price}"
    if min_sqft:
        base += f"&min_sqft={min_sqft}"
    if max_sqft:
        base += f"&max_sqft={max_sqft}"

    url = f"{GIS_CSV_URL}?{base}&poly={urllib.parse.quote(poly)}"

    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()

    lines = resp.text.splitlines()
    # Skip any disclaimer lines until the CSV header row
    start = 0
    for i, line in enumerate(lines):
        if "SALE TYPE" in line or line.startswith("ADDRESS"):
            start = i
            break

    csv_text = "\n".join(lines[start:])
    reader = csv.DictReader(StringIO(csv_text))
    # Keep only past/closed sales — filter out active, pending, new construction
    sold_types = {"past sale", "mls listing"}
    results = []
    for row in reader:
        if not row.get("ADDRESS"):
            continue
        sale_type = row.get("SALE TYPE", "").lower().strip()
        status    = row.get("STATUS", "").lower().strip()
        # Accept rows explicitly marked as past sales, or rows with no active status
        if sale_type in sold_types or (not status and not sale_type):
            results.append(row)
    return results


def lookup_property_details(address: str, api_key: str) -> dict:
    """
    Look up property details (sqft, beds, baths, year built, lot size)
    using the RentCast API (free tier: 50 calls/month at rentcast.io).
    Returns a dict with keys: sqft, beds, baths, year_built, lot_sqft, property_type.
    Raises ValueError if the property is not found.
    """
    # Parse address into components for the API
    resp = requests.get(
        "https://api.rentcast.io/v1/properties",
        params={"address": address},
        headers={"X-Api-Key": api_key, "accept": "application/json"},
        timeout=10,
    )
    if resp.status_code == 401:
        raise ValueError("Invalid RentCast API key.")
    if resp.status_code == 404:
        raise ValueError(f"Property not found: {address!r}")
    resp.raise_for_status()

    data = resp.json()
    # RentCast returns a list; take the first match
    props = data if isinstance(data, list) else [data]
    if not props:
        raise ValueError(f"No property data returned for: {address!r}")

    p = props[0]
    return {
        "sqft":          p.get("squareFootage") or 0,
        "beds":          p.get("bedrooms") or 0,
        "baths":         p.get("bathrooms") or 0.0,
        "year_built":    p.get("yearBuilt") or 0,
        "lot_sqft":      p.get("lotSize") or 0,
        "property_type": p.get("propertyType", ""),
    }

def enrich_comps_with_rentcast(comps: list, api_key: str) -> list:
    """
    For each comp, call RentCast to get:
      - sold date  (lastSaleDate)
      - sold price (lastSalePrice — confirms Redfin price)
      - listed date + original list price (from /v1/listings/sale)
      - DOM (calculated as sold_date - listed_date)
    Enriches each comp dict in-place with keys:
      _sold_date, _list_date, _list_price, _dom
    Returns the same list.
    """
    from datetime import datetime

    rc_headers = {"X-Api-Key": api_key, "accept": "application/json"}

    for comp in comps:
        addr = comp.get("ADDRESS", "")
        city = comp.get("CITY", "")
        state = comp.get("STATE OR PROVINCE", "WA")
        zipcode = comp.get("ZIP OR POSTAL CODE", "")

        comp["_sold_date"]  = ""
        comp["_list_date"]  = ""
        comp["_list_price"] = ""
        comp["_dom"]        = ""

        try:
            # 1. Property record → sold date
            r = requests.get(
                "https://api.rentcast.io/v1/properties",
                params={"address": f"{addr}, {city}, {state} {zipcode}"},
                headers=rc_headers,
                timeout=10,
            )
            if r.status_code == 200:
                props = r.json()
                p = (props[0] if isinstance(props, list) else props) if props else {}
                comp["_sold_date"]  = p.get("lastSaleDate", "")[:10] if p.get("lastSaleDate") else ""
                comp["_list_price"] = p.get("lastSalePrice", "")  # may differ; overwrite below

            # 2. Sale listing history → original list price + listed date
            r2 = requests.get(
                "https://api.rentcast.io/v1/listings/sale",
                params={
                    "address": addr,
                    "city": city,
                    "state": state,
                    "zipCode": zipcode,
                    "status": "inactive",  # sold/delisted
                    "limit": 5,
                },
                headers=rc_headers,
                timeout=10,
            )
            if r2.status_code == 200:
                listings = r2.json()
                if isinstance(listings, list) and listings:
                    # Pick the most recent listing matching our sold price
                    sold_price = int(comp.get("PRICE", 0) or 0)
                    best = None
                    for lst in listings:
                        lp = int(lst.get("price", 0) or 0)
                        if best is None or abs(lp - sold_price) < abs(int(best.get("price", 0) or 0) - sold_price):
                            best = lst
                    if best:
                        comp["_list_price"] = str(best.get("price", ""))
                        comp["_list_date"]  = (best.get("listedDate") or "")[:10]

            # 3. Calculate DOM
            sd = comp.get("_sold_date", "")
            ld = comp.get("_list_date", "")
            if sd and ld:
                try:
                    dom = (datetime.fromisoformat(sd) - datetime.fromisoformat(ld)).days
                    comp["_dom"] = str(max(dom, 0))
                except ValueError:
                    pass

        except Exception:
            pass  # silently skip; comp still usable without enrichment

    return comps
