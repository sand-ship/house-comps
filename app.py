"""Streamlit app for finding house sale comps via Redfin + AI analysis."""

import math
import os
from datetime import date
import pandas as pd
import streamlit as st
import folium
from streamlit_folium import st_folium
import anthropic

from redfin import geocode_address, fetch_sold_comps, lookup_property_details, enrich_comps_with_rentcast

st.set_page_config(page_title="House Comps", page_icon="🏠", layout="wide")

st.markdown("""
<style>
/* ── Mobile responsiveness ───────────────────────────────────────────── */

/* Make the sidebar toggle button larger and more prominent on mobile */
@media (max-width: 768px) {
    [data-testid="collapsedControl"] {
        display: flex !important;
        top: 0.5rem !important;
        left: 0.5rem !important;
        background: #2563eb !important;
        border-radius: 6px !important;
        padding: 4px 8px !important;
        z-index: 999 !important;
    }
    [data-testid="collapsedControl"] svg {
        fill: white !important;
        width: 20px !important;
        height: 20px !important;
    }

    /* Ensure sidebar takes full width on mobile when open */
    [data-testid="stSidebar"] {
        width: 100% !important;
        min-width: 100% !important;
    }
    [data-testid="stSidebar"] > div:first-child {
        width: 100% !important;
        padding: 1rem !important;
    }

    /* Stack metric cards vertically on small screens */
    [data-testid="stHorizontalBlock"] {
        flex-wrap: wrap !important;
    }
    [data-testid="stHorizontalBlock"] > div {
        min-width: 45% !important;
    }

    /* Make the dataframe scroll horizontally */
    [data-testid="stDataFrame"] {
        overflow-x: auto !important;
    }

    /* Larger touch targets for inputs */
    input, select, textarea {
        font-size: 16px !important; /* prevents iOS zoom on focus */
    }

    /* Full-width buttons */
    .stButton > button {
        width: 100% !important;
    }
}

/* Make folium map responsive */
.folium-map iframe {
    width: 100% !important;
}
</style>
""", unsafe_allow_html=True)

st.title("🏠 House Comps Finder")
st.caption("Pulls recent sold data from Redfin and ranks the best comps using AI.")

# Mobile hint — only visible on small screens via CSS
st.markdown("""
<div style="display:none" id="mobile-hint">
    <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;padding:10px 14px;margin-bottom:12px;font-size:14px">
        📋 <strong>Tap the arrow (←) in the top-left</strong> to open the controls panel.
    </div>
</div>
<style>
@media (max-width: 768px) { #mobile-hint { display: block !important; } }
</style>
""", unsafe_allow_html=True)

# ── Sidebar ──────────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("Subject Property")
    address = st.text_input(
        "Address",
        value="",
        help="Full address including city and state",
    )

    # Clear cached property details if the address changed
    if st.session_state.get("_last_address") != address:
        for k in ("subj_sqft", "subj_lot", "subj_beds", "subj_year", "subj_baths"):
            st.session_state.pop(k, None)
        st.session_state["_last_address"] = address

    # Auto-fill via RentCast (free tier: rentcast.io)
    rentcast_key = st.text_input(
        "RentCast API key (optional)",
        type="password",
        help="Free at rentcast.io — auto-fills property details below.",
    )
    if st.button("Auto-fill from public records", disabled=not rentcast_key):
        with st.spinner("Looking up property…"):
            try:
                details = lookup_property_details(address, rentcast_key)
                st.session_state["subj_sqft"]  = int(details.get("sqft", 2200))
                st.session_state["subj_lot"]   = int(details.get("lot_sqft", 6000))
                st.session_state["subj_beds"]  = int(details.get("beds", 4))
                st.session_state["subj_year"]  = int(details.get("year_built", 2005))
                st.session_state["subj_baths"] = float(details.get("baths", 2.5))
                st.success("Property details loaded!")
            except Exception as e:
                st.error(str(e))

    subj_sqft  = st.number_input("Square feet",     key="subj_sqft",  value=2200, step=100, format="%d")
    subj_lot   = st.number_input("Lot size (sqft)", key="subj_lot",   value=6000, step=500, format="%d")
    col_a, col_b = st.columns(2)
    with col_a:
        subj_beds  = st.number_input("Beds",       key="subj_beds",  value=4,    step=1,   format="%d")
        subj_year  = st.number_input("Year built", key="subj_year",  value=2005, step=1,   format="%d")
    with col_b:
        subj_baths = st.number_input("Baths",      key="subj_baths", value=2.5,  step=0.5, format="%.1f")

    subj_features = st.text_area(
        "Notable features",
        value="Updated kitchen, new roof 2022, 2-car garage, corner lot",
        height=80,
    )

    st.divider()
    st.subheader("Search filters")

    sold_days = st.selectbox(
        "Sold within",
        options=[90, 180, 270, 365],
        index=1,
        format_func=lambda d: f"{d} days ({d // 30} mo)",
    )

    col1, col2 = st.columns(2)
    with col1:
        min_price = st.number_input("Min price ($)", value=850_000, step=50_000, format="%d")
    with col2:
        max_price = st.number_input("Max price ($)", value=1_400_000, step=50_000, format="%d")

    col3, col4 = st.columns(2)
    with col3:
        min_sqft = st.number_input("Min sqft", value=1_500, step=100, format="%d")
    with col4:
        max_sqft = st.number_input("Max sqft", value=0, step=100, format="%d", help="0 = no max")

    radius = st.slider("Search radius (miles)", min_value=1, max_value=10, value=3)

    prop_options = {"House": "1", "Condo": "2", "Townhouse": "3"}
    selected_props = st.multiselect(
        "Property types",
        options=list(prop_options.keys()),
        default=["House"],
    )
    uipt = ",".join(prop_options[p] for p in selected_props) or "1,2,3"

    run = st.button("Find Comps", type="primary", use_container_width=True)

# ── Main ─────────────────────────────────────────────────────────────────────
if run:
    with st.spinner("Geocoding address…"):
        try:
            geo = geocode_address(address)
        except Exception as e:
            st.error(f"Geocoding failed: {e}")
            st.stop()

    with st.spinner("Fetching sold comps from Redfin…"):
        try:
            rows = fetch_sold_comps(
                lat=geo["lat"],
                lng=geo["lng"],
                radius_miles=radius,
                sold_within_days=sold_days,
                min_price=min_price if min_price > 0 else None,
                max_price=max_price if max_price > 0 else None,
                min_sqft=min_sqft if min_sqft > 0 else None,
                max_sqft=max_sqft if max_sqft > 0 else None,
                property_types=uipt,
            )
        except Exception as e:
            st.error(f"Redfin fetch failed: {e}")
            st.stop()

    if not rows:
        st.warning("No sold comps found for these filters. Try widening price/sqft range or increasing days.")
        st.stop()

    # Enrich with sold date / list date / DOM via RentCast if key available
    if rentcast_key:
        with st.spinner("Enriching comps with sold dates via RentCast…"):
            rows = enrich_comps_with_rentcast(rows, rentcast_key)

    # Persist results so other buttons don't wipe them
    st.session_state["comps_rows"] = rows
    st.session_state["comps_geo"]  = geo
    st.session_state["comps_addr"] = address

if "comps_rows" not in st.session_state:
    st.info("Fill in the subject property details in the sidebar and click **Find Comps**.")
    st.stop()

rows    = st.session_state["comps_rows"]
geo     = st.session_state["comps_geo"]
address = st.session_state.get("comps_addr", address)

st.write(f"📍 **{address}** → zip **{geo['zip']}** ({geo['lat']:.4f}, {geo['lng']:.4f})")

df = pd.DataFrame(rows)

# ── Normalise numeric columns ─────────────────────────────────────────────
PRICE_COL = next((c for c in df.columns if "PRICE" in c.upper() and "LIST" not in c.upper()), None)
SQFT_COL  = next((c for c in df.columns if "SQ.FT" in c.upper() or "SQFT" in c.upper()), None)
BEDS_COL  = next((c for c in df.columns if "BEDS" in c.upper()), None)
BATH_COL  = next((c for c in df.columns if "BATHS" in c.upper()), None)
LAT_COL   = next((c for c in df.columns if "LAT" in c.upper()), None)
LNG_COL   = next((c for c in df.columns if "LONG" in c.upper() or "LON" in c.upper()), None)
DATE_COL  = next((c for c in df.columns if "SOLD DATE" in c.upper() or "CLOSE" in c.upper()), None)
ADDR_COL  = next((c for c in df.columns if c.upper() == "ADDRESS"), "ADDRESS")
DOM_COL   = next((c for c in df.columns if "DAYS ON MARKET" in c.upper()), None)
YEAR_COL  = next((c for c in df.columns if "YEAR BUILT" in c.upper()), None)
LOT_COL   = next((c for c in df.columns if "LOT SIZE" in c.upper() or "LOT SQ" in c.upper()), None)
URL_COL   = next((c for c in df.columns if "URL" in c.upper()), None)
TYPE_COL  = next((c for c in df.columns if "PROPERTY TYPE" in c.upper()), None)

def to_num(series):
    return pd.to_numeric(series.astype(str).str.replace(r"[$,]", "", regex=True), errors="coerce")

if PRICE_COL:
    df["_price"] = to_num(df[PRICE_COL])
if SQFT_COL:
    df["_sqft"] = to_num(df[SQFT_COL])
if "_price" in df.columns and "_sqft" in df.columns:
    df["_ppsf"] = (df["_price"] / df["_sqft"]).round(0)

# Compute distance from subject property
if LAT_COL and LNG_COL:
    df["_lat"] = pd.to_numeric(df[LAT_COL], errors="coerce")
    df["_lng"] = pd.to_numeric(df[LNG_COL], errors="coerce")

    def _haversine_miles(row):
        lat2, lng2 = row["_lat"], row["_lng"]
        if pd.isna(lat2) or pd.isna(lng2):
            return None
        lat1, lng1 = geo["lat"], geo["lng"]
        R = 3958.8
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlam = math.radians(lng2 - lng1)
        a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
        return round(R * 2 * math.asin(math.sqrt(a)), 2)

    df["_dist_mi"] = df.apply(_haversine_miles, axis=1)

# ── Summary cards ─────────────────────────────────────────────────────────
st.subheader(f"📊 {len(df)} comps found")
c1, c2, c3, c4 = st.columns(4)
if "_price" in df:
    c1.metric("Median sale price", f"${df['_price'].median():,.0f}")
    c2.metric("Avg sale price",    f"${df['_price'].mean():,.0f}")
if "_ppsf" in df:
    c3.metric("Median $/sqft",     f"${df['_ppsf'].median():,.0f}")
if "_sqft" in df:
    c4.metric("Median sqft",       f"{df['_sqft'].median():,.0f}")

# ── Map ───────────────────────────────────────────────────────────────────
if LAT_COL and LNG_COL:
    map_df = df.dropna(subset=["_lat", "_lng"])

    m = folium.Map(location=[geo["lat"], geo["lng"]], zoom_start=13, tiles="CartoDB positron")
    folium.Marker(
        [geo["lat"], geo["lng"]],
        popup=f"<b>SUBJECT</b><br>{address}",
        tooltip="Your property",
        icon=folium.Icon(color="red", icon="home"),
    ).add_to(m)

    for _, row in map_df.iterrows():
        price_str = f"${row['_price']:,.0f}" if "_price" in df.columns and pd.notna(row.get("_price")) else ""
        popup_html = (
            f"<b>{row.get(ADDR_COL, '')}</b><br>{price_str}"
            + (f" · {row['_sqft']:,.0f} sqft" if "_sqft" in df.columns and pd.notna(row.get("_sqft")) else "")
            + (f" · ${row['_ppsf']:,.0f}/sqft" if "_ppsf" in df.columns and pd.notna(row.get("_ppsf")) else "")
        )
        folium.CircleMarker(
            location=[row["_lat"], row["_lng"]],
            radius=7, color="#2563eb", fill=True,
            fill_color="#2563eb", fill_opacity=0.6,
            popup=folium.Popup(popup_html, max_width=250),
            tooltip=row.get(ADDR_COL, ""),
        ).add_to(m)

    st.subheader("Map")
    st_folium(m, width="100%", height=420, returned_objects=[])

# ── Comps table ────────────────────────────────────────────────────────────
st.subheader("All comps")

rename = {
    ADDR_COL: "Address", PRICE_COL: "Sale Price",
    SQFT_COL: "Sqft", BEDS_COL: "Beds", BATH_COL: "Baths",
    YEAR_COL: "Year Built", LOT_COL: "Lot Sqft", DOM_COL: "DOM",
    "_dist_mi": "Dist (mi)",
}

if "_ppsf" in df.columns:
    df["$/sqft"] = df["_ppsf"].apply(lambda v: f"${v:,.0f}" if pd.notna(v) else "")

# Core columns — always show if present
display_cols = [c for c in [ADDR_COL, PRICE_COL, SQFT_COL, BEDS_COL, BATH_COL, YEAR_COL, LOT_COL] if c]
if "$/sqft" in df.columns:
    display_cols.append("$/sqft")
if DOM_COL:
    display_cols.append(DOM_COL)
if "_dist_mi" in df.columns:
    display_cols.append("_dist_mi")

# RentCast-enriched columns (sold date, original list price, overridden DOM)
has_enrichment = "_sold_date" in df.columns and df["_sold_date"].astype(str).str.strip().any()
if has_enrichment:
    df["_list_price_fmt"] = df["_list_price"].apply(
        lambda v: f"${int(float(v)):,}" if str(v).strip() and str(v) != "nan" else ""
    )
    # Insert sold date + list price near the front; replace DOM with enriched value
    enriched_front = [c for c in [ADDR_COL, "_sold_date", PRICE_COL, "_list_price_fmt"] if c]
    enriched_rest  = [c for c in display_cols if c not in enriched_front and c != DOM_COL]
    display_cols = enriched_front + ["_dom"] + enriched_rest
    rename.update({"_sold_date": "Sold Date", "_list_price_fmt": "List Price", "_dom": "DOM"})
else:
    if has_enrichment is False:
        st.caption("ℹ️ Provide a RentCast API key and click **Find Comps** to see Sold Date, List Price, and enriched DOM.")

if URL_COL:
    df["Redfin"] = df[URL_COL].apply(
        lambda u: f"https://www.redfin.com{u}" if str(u).startswith("/") else str(u)
    )
    display_cols.append("Redfin")

show_df = df[[c for c in display_cols if c in df.columns]].copy()
show_df = show_df.rename(columns={k: v for k, v in rename.items() if k in show_df.columns})
if "Sale Price" in show_df.columns:
    show_df = show_df.sort_values("Sale Price", ascending=False, key=lambda s: to_num(s))

st.dataframe(show_df, use_container_width=True, hide_index=True)

csv_bytes = df.to_csv(index=False).encode()
st.download_button("⬇️  Download full CSV", data=csv_bytes, file_name="comps.csv", mime="text/csv")

# ── AI Comp Analysis ───────────────────────────────────────────────────────
st.divider()
st.subheader("🤖 AI Comp Analysis")
st.caption("Powered by Claude Opus · acts as a Windermere/John L. Scott-style listing agent")

if st.button("Analyze Best Comps", type="primary"):
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        st.error("Set your `ANTHROPIC_API_KEY` environment variable to use AI analysis.")
        st.stop()

    # Build a clean CSV of the comps to feed Claude
    analysis_col_candidates = [
        ADDR_COL, PRICE_COL, SQFT_COL, BEDS_COL, BATH_COL,
        YEAR_COL, LOT_COL, DOM_COL, TYPE_COL, "_dist_mi",
    ]
    analysis_cols = [c for c in analysis_col_candidates if c and c in df.columns]
    for enriched in ["_sold_date", "_list_price_fmt", "_dom"]:
        if enriched in df.columns and enriched not in analysis_cols:
            analysis_cols.append(enriched)
    if "$/sqft" in df.columns:
        analysis_cols.append("$/sqft")
    analysis_rename = {
        **rename,
        "_sold_date": "Sold Date", "_list_price_fmt": "List Price",
        "_dom": "DOM", "_dist_mi": "Dist (mi)",
    }
    comps_csv = df[[c for c in analysis_cols if c in df.columns]].rename(columns=analysis_rename).to_csv(index=False)

    subject_block = f"""Address: {address}
Square Feet: {subj_sqft:,}
Bedrooms: {subj_beds}
Bathrooms: {subj_baths}
Lot Size: {subj_lot:,} sqft
Year Built: {subj_year}
Notable Features: {subj_features}"""

    today = date.today()
    cutoff_90  = today.replace(day=1)  # just used for label; actual date math below
    from datetime import timedelta
    cutoff_90d  = (today - timedelta(days=90)).isoformat()
    cutoff_180d = (today - timedelta(days=sold_days)).isoformat()

    prompt = f"""You are a real estate comps analyst supporting a listing agent in the Seattle metro area (Windermere/John L. Scott caliber). Your job is to evaluate recent home sales to identify the best comparable properties (comps) for pricing a single-family home.

**Today's date: {today.isoformat()}**
The comp data covers sales from {cutoff_180d} through today. Reference all dates and recency relative to {today.isoformat()}, not any other assumed date.

**Subject Property:**
{subject_block}

**Your Task:**
Review the provided list of candidate comps and select the 3–5 strongest ones to support a listing price recommendation.

**Comp Selection Criteria (prioritize in this order):**
1. Sold within the last 90 days (on or after {cutoff_90d}); use up to {sold_days} days ({cutoff_180d}) only if market is thin
2. Within 1-mile radius if possible; expand to 2 miles only if necessary — use the "Dist (mi)" column
3. Within ±200 sq ft of subject property — use the "Sqft" column
4. Same property type (single-family preferred, no condos or townhomes unless unavoidable)
5. Similar bed/bath count (±1 bed acceptable)
6. Similar lot size (within ~20%) and age (within ~10 years) — use "Lot Sqft" and "Year Built" columns
7. No distressed sales (foreclosures, estate sales) unless market warrants

**For each selected comp, provide:**
- Address, sale price, $/sqft, distance from subject
- Sqft, lot size, year built, beds/baths
- Days on market
- Key similarities and differences vs. the subject property
- Dollar adjustments for sqft difference, lot size difference, age difference, and condition

**Output format:**
1. **Recommended Comps Table** — top 3–5 in a markdown table with columns: Address | Sale Price | $/sqft | Sqft | Lot | Year | Beds/Baths | DOM | Dist
2. **Adjustments** — for each comp, list the adjustments applied and net adjusted value
3. **Suggested List Price Range** — with brief justification (2–3 sentences)
4. **Market Observations** — outliers, trends, or anomalies worth flagging; note any data gaps

**Comp data (CSV):**
{comps_csv}"""

    client = anthropic.Anthropic(api_key=api_key)
    analysis_box = st.empty()
    full_text = ""

    with st.spinner("Analyzing comps with Claude Opus…"):
        with client.messages.stream(
            model="claude-opus-4-6",
            max_tokens=8192,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            for event in stream:
                if event.type == "content_block_delta":
                    if event.delta.type == "text_delta":
                        full_text += event.delta.text
                        analysis_box.markdown(full_text)

    analysis_box.markdown(full_text)
    # Persist so download works after page reruns
    st.session_state["comp_analysis"] = full_text

if st.session_state.get("comp_analysis"):
    st.download_button(
        "⬇️  Download analysis",
        data=st.session_state["comp_analysis"].encode(),
        file_name="comp_analysis.md",
        mime="text/markdown",
    )
