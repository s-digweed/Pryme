#!/usr/bin/env python3
"""
Amazon Prime Video — free linear channels EPG scraper (XMLTV).

Ported from the iptv-org/epg primevideo.com site config. Cookie-free:
  * Channel list  : getDataByTransform/v1/dv-ios/linear/v1.js  (paginated)
  * EPG per channel: linearedge/GetAiringsForTimeWindowLRC       (12h windows)
  * Fallback       : linearedge/StationDetailLRC

Everything needs a US IP (Amazon geo-locks the linear catalog). No login,
no token, no browser — plain HTTPS GETs routed through a verified-US proxy.

Output: amazon_epg.xml  (flat XMLTV, IPTVBoss-friendly)
"""

import sys
import time
import gzip
import json as _json
import collections
import random
import requests
from datetime import datetime, timezone

# Rolling state: previous runs' programmes are merged with each new run, so
# partial per-run coverage (flaky proxies) accumulates into a full guide.
STATE_FILE = "amazon_epg_state.json.gz"

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DAAPI_HOST = "https://abfq65byepyg.fe.api.amazonvideo.com/cdp/mobile/getDataByTransform/v1/"
EDGE_HOST  = "https://keho.api.amazonvideo.com/cdp/linearedge/"

DEVICE = {"deviceId": "Web", "deviceTypeId": "AOAGZA014O5RE",
          "enabledFeatures": "zeno.daapi.cleanSlate"}
# linearedge uses slightly different key casing:
EDGE_DEVICE = {"deviceID": "Web", "deviceTypeID": "AOAGZA014O5RE",
               "uxLocale": "en_US", "firmware": "1"}

WINDOW_MS = 43_200_000           # 12h per GetAirings call
SEGMENTS  = 4                    # 4 x 12h = 48h of guide (raise for more days)
BATCH_SIZE = 40                  # station IDs per GetAirings call (batched mode)

# Only keep enumerated channels whose name contains one of these (case-insensitive).
# Empty list = ALL enumerated channels.
CHANNEL_NAME_FILTER: list[str] = []

# Walk the anonymous linear catalog too? False = only the EXTRA_CHANNELS below
# (small, fast, reliable). True = the full ~340 anonymous lineup PLUS the extras.
ENUMERATE_ALL = True

# Channels pulled by explicit station ID regardless of the anonymous catalog.
# These are surfaced only in the logged-in guide, but keho serves their EPG
# anonymously by ID — so we fetch them directly. {titleId: display name}
EXTRA_CHANNELS: dict[str, str] = {
    "amzn1.dv.gti.5c6c6e07-9878-4c51-814f-ae9a8b89cc72": "PBS Drama",
    "amzn1.dv.gti.585a82d3-6e98-4b4c-b7b2-56f67f57cdb6": "PBS Documentaries",
    "amzn1.dv.gti.c0bcf892-a1ab-4f3a-b90d-4016355a119d": "PBS Food",
    "amzn1.dv.gti.32f7c3f4-f14c-4a1b-893e-09d6cca7ee7c": "PBS Ken Burns",
    "amzn1.dv.gti.c3624350-a7b1-467c-ade7-d60799ad12df": "PBS Nature",
    "amzn1.dv.gti.a86f8707-7e62-4687-9214-3d9ee8884c9c": "PBS Genealogy",
    "amzn1.dv.gti.09bc4dd0-02d5-4fec-9dc4-9a1e3b07f533": "PBS Travel",
    "amzn1.dv.gti.cbb434fc-303a-45ed-be7f-e87455a0e0c5": "PBS KIDS",
    "amzn1.dv.gti.b737846d-44de-4bf9-9395-f512adbcea55": "PBS Antiques Roadshow",
    "amzn1.dv.gti.4f296149-caa7-4102-98c0-a1b6baae402f": "KLCS Public Media (PBS KLCS)",
    "amzn1.dv.gti.3b112ae4-4f0b-48a5-9d3b-8aa1568f44ba": "PBS SoCal (PBS KOCE)",
    "amzn1.dv.gti.45165fe7-19a0-446e-9336-cd322971954c": "PBS SoCal Plus (PBS KCET)",
    "amzn1.dv.gti.e7e29a5a-db43-44ca-bf60-75717e89c418": "KVCR (PBS KVCR)",
    "amzn1.dv.gti.1816f7ee-7c22-45ea-8427-7f9691590288": "Cartoon Rewind",
}

# Logos for extras that Amazon doesn't hand us (not in the anonymous catalog).
EXTRA_LOGOS: dict[str, str] = {
    "amzn1.dv.gti.4f296149-caa7-4102-98c0-a1b6baae402f": "https://i.imgur.com/vFd2Hrm.png",  # KLCS
    "amzn1.dv.gti.e7e29a5a-db43-44ca-bf60-75717e89c418": "https://i.imgur.com/rwelzwQ.png",  # KVCR
    "amzn1.dv.gti.3b112ae4-4f0b-48a5-9d3b-8aa1568f44ba": "https://i.imgur.com/P6e7eqB.png",  # PBS SoCal (KOCE)
    "amzn1.dv.gti.45165fe7-19a0-446e-9336-cd322971954c": "https://i.imgur.com/iOUSUKP.png",  # PBS SoCal Plus (KCET)
}

# US free-proxy sources (socks4 + socks5). US-verified ones are scarce, so we
# pull from a couple of lists and probe a lot of them.
PROXY_APIS = [
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks4&timeout=10000&country=US&ssl=all&anonymity=elite",
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks5&timeout=10000&country=US&ssl=all&anonymity=elite",
]
WANT_PROXIES = 5          # size of the working pool to build
PROBE_LIMIT = 150         # how many raw proxies to probe before giving up
REQ_TIMEOUT = 30          # per-request timeout (free proxies are slow)

# False = go DIRECT through the runner's own IP (e.g. a Proton WireGuard tunnel
# brought up by the workflow). No proxy pool, no merge needed — one clean run.
# True = the old free-proxy pool (unreliable; keep only if there's no VPN).
USE_PROXY = False

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")

session = requests.Session()
session.headers.update({"User-Agent": UA, "Accept": "application/json"})

WORKING_PROXIES: list[str] = []
_proxy_idx = 0

def _pd(url):
    # url already carries its scheme, e.g. socks4://ip:port or socks5://ip:port
    return {"http": url, "https": url}

# ---------------------------------------------------------------------------
# Proxy handling — verify against Amazon's OWN endpoint, keep a rotating pool
# ---------------------------------------------------------------------------

def get_proxies():
    out = []
    for scheme, url in (("socks4", PROXY_APIS[0]), ("socks5", PROXY_APIS[1])):
        try:
            r = requests.get(url, timeout=20)
            if r.status_code == 200:
                out += [f"{scheme}://{p.strip()}" for p in r.text.splitlines() if p.strip()]
        except Exception as e:
            print(f"proxy fetch error ({scheme}): {e}")
    return out

# a small daapi call used to prove a proxy can actually reach Amazon fast enough
_PROBE_URL = (DAAPI_HOST + "dv-ios/linear/v1.js"
              "?deviceId=Web&deviceTypeId=AOAGZA014O5RE&enabledFeatures=zeno.daapi.cleanSlate")

def is_us(hp):
    """Amazon geolocates by IP, so the exit MUST be US or we get another
    country's catalog (e.g. German channels)."""
    try:
        r = requests.get("https://ipinfo.io/country", proxies=_pd(hp), timeout=6)
        return r.status_code == 200 and r.text.strip() == "US"
    except Exception:
        return False

def probe(hp):
    # 1) exit must be US, 2) must reach Amazon fast enough
    if not is_us(hp):
        return False
    try:
        r = requests.get(_PROBE_URL, headers=session.headers, proxies=_pd(hp), timeout=15)
        return r.status_code == 200 and isinstance(r.json(), dict) and "resource" in r.json()
    except Exception:
        return False

def build_pool():
    proxies = get_proxies()
    random.shuffle(proxies)
    for hp in proxies[:PROBE_LIMIT]:
        if probe(hp):
            WORKING_PROXIES.append(hp)
            print(f"  US proxy reaches Amazon: {hp}")
            if len(WORKING_PROXIES) >= WANT_PROXIES:
                break
    return WORKING_PROXIES

# ---------------------------------------------------------------------------
# API helpers — rotate across the pool on any failure
# ---------------------------------------------------------------------------

def _get_json(url, tries=4):
    global _proxy_idx
    if USE_PROXY and WORKING_PROXIES:
        t = max(tries, len(WORKING_PROXIES))
        last = None
        for _ in range(t):
            hp = WORKING_PROXIES[_proxy_idx % len(WORKING_PROXIES)]
            try:
                r = requests.get(url, headers=session.headers, proxies=_pd(hp), timeout=REQ_TIMEOUT)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                last = e
                _proxy_idx += 1   # rotate to the next proxy and retry
        raise last
    # direct mode — runner's own IP (Proton tunnel)
    last = None
    for _ in range(tries):
        try:
            r = requests.get(url, headers=session.headers, timeout=REQ_TIMEOUT)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last = e
            time.sleep(1)
    raise last

def call_api(endpoint, params=None):
    """daapi getDataByTransform -> returns the `resource` object (or {})."""
    q = dict(params or {})
    if "pageSize" in q:
        try:
            q["pageSize"] = int(q["pageSize"]) * 10
        except (TypeError, ValueError):
            pass
    q.update(DEVICE)
    qs = "&".join(f"{k}={requests.utils.quote(str(v), safe='')}" for k, v in q.items())
    data = _get_json(f"{DAAPI_HOST}{endpoint}?{qs}")
    return data.get("resource", {}) or {}

def get_paged(resource, key):
    """Follow paginationLink, concatenating resource[key] across pages.
    Resilient: a failed page stops pagination and returns what we have."""
    items = list(resource.get(key, []) or [])
    nxt = resource.get("paginationLink")
    guard = 0
    while nxt and guard < 100:
        guard += 1
        rc = nxt.get("requestContext", {})
        try:
            page = call_api(rc.get("transform", ""), rc.get("requestParameters", {}))
        except Exception as e:
            print(f"  pagination stopped ({e.__class__.__name__}); {len(items)} items so far")
            break
        if not page or page.get("error"):
            break
        items.extend(page.get(key, []) or [])
        nxt = page.get("paginationLink")
    return items

def get_channels():
    out, seen = [], set()
    if ENUMERATE_ALL:
        try:
            linear = call_api("dv-ios/linear/v1.js")
            collections_list = get_paged(linear, "collections")
        except Exception as e:
            print(f"  enumeration failed ({e.__class__.__name__}); using locked channels only")
            collections_list = []
        for col in collections_list:
            if col.get("type") != "epgGroup":
                continue
            for it in get_paged(col, "items"):
                tid = it.get("titleId")
                name = (it.get("title") or "").strip()
                if not tid or not name or tid in seen:
                    continue
                if CHANNEL_NAME_FILTER and not any(
                        f.lower() in name.lower() for f in CHANNEL_NAME_FILTER):
                    continue
                seen.add(tid)
                out.append({"id": tid, "name": name, "logo": it.get("imageURL", "")})
    # always add the explicit extras (dedup against whatever enumeration found)
    for tid, name in EXTRA_CHANNELS.items():
        if tid not in seen:
            seen.add(tid)
            out.append({"id": tid, "name": name, "logo": ""})
    for ch in out:                       # fill logos Amazon doesn't provide
        if not ch["logo"] and ch["id"] in EXTRA_LOGOS:
            ch["logo"] = EXTRA_LOGOS[ch["id"]]
    return out

# ---------------------------------------------------------------------------
# EPG
# ---------------------------------------------------------------------------

def edge_url(endpoint, extra):
    q = dict(extra)
    q.update(EDGE_DEVICE)
    qs = "&".join(f"{k}={requests.utils.quote(str(v), safe='')}" for k, v in q.items())
    return f"{EDGE_HOST}{endpoint}?{qs}"

def parse_item(item):
    try:
        start = int(item["startTime"]); stop = int(item["endTime"])
    except (KeyError, TypeError, ValueError):
        return None
    if stop <= start:
        return None
    hc = item.get("hierarchyContext") or {}
    return {
        "start": start, "stop": stop,
        "title": item.get("title") or "Unknown",
        "sub": hc.get("episodeTitle") or "",
        "desc": item.get("synopsis") or "",
        "season": hc.get("season"),
        "episode": hc.get("episode"),
        "rating": item.get("rating") or "",
        "descriptors": item.get("contentDescriptors") or [],
        # cover art (poster) preferred; fall back to the 16:9 hero
        "image": item.get("coverImage") or item.get("heroImage") or "",
        "airingId": item.get("airingId"),
    }

def station_detail_fallback(site_id):
    """Used when GetAirings reports the station in failedStationIds."""
    progs, seen = [], set()
    try:
        res = _get_json(edge_url("StationDetailLRC",
                                 {"presentationScheme": "living-room-react",
                                  "stationId": site_id})).get("resource", {})
    except Exception:
        return progs
    for cont in res.get("containerList", []) or []:
        epg = cont.get("stationDetailEpg", {}) or {}
        for st in epg.get("items", []) or []:
            for item in st.get("schedule", []) or []:
                p = parse_item(item)
                if p and p["airingId"] not in seen:
                    seen.add(p["airingId"]); progs.append(p)
    return progs

def airings_single(site_id, base_ms):
    """Per-station EPG across all segments (fallback path)."""
    progs, seen = [], set()
    for seg in range(SEGMENTS):
        url = edge_url("GetAiringsForTimeWindowLRC",
                       {"stationIds": site_id, "durationInMs": WINDOW_MS,
                        "startTimeEpochInMs": base_ms + seg * WINDOW_MS})
        try:
            res = _get_json(url).get("resource", {})
        except Exception:
            continue
        if res.get("failedStationIds"):
            return station_detail_fallback(site_id)
        for schedule in res.get("schedule", []) or []:
            for item in schedule:
                p = parse_item(item)
                if p and p["airingId"] not in seen:
                    seen.add(p["airingId"]); progs.append(p)
    return progs

def airings_batch(ids, base_ms):
    """One GetAirings call for MANY station IDs per segment. Items carry their
    own stationId, so we group by it. Returns {stationId: [parsed programmes]}."""
    by = {sid: [] for sid in ids}
    seen = {sid: set() for sid in ids}
    joined = ",".join(ids)
    for seg in range(SEGMENTS):
        url = edge_url("GetAiringsForTimeWindowLRC",
                       {"stationIds": joined, "durationInMs": WINDOW_MS,
                        "startTimeEpochInMs": base_ms + seg * WINDOW_MS})
        try:
            res = _get_json(url).get("resource", {})
        except Exception:
            continue
        for schedule in res.get("schedule", []) or []:
            for item in schedule:
                sid = item.get("stationId")
                if sid not in by:
                    continue
                p = parse_item(item)
                if p and p["airingId"] not in seen[sid]:
                    seen[sid].add(p["airingId"]); by[sid].append(p)
    return by

# ---------------------------------------------------------------------------
# XMLTV output
# ---------------------------------------------------------------------------

def xt(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")

def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))

def build_xmltv(channels, epg):
    out = ['<?xml version="1.0" encoding="UTF-8"?>', "<tv>"]
    for ch in channels:
        out.append(
            f'<channel id="{esc(ch["id"])}"><display-name>{esc(ch["name"])}</display-name>'
            + (f'<icon src="{esc(ch["logo"])}" />' if ch["logo"] else "")
            + "</channel>")
    for cid, progs in epg.items():
        for p in progs:
            line = (f'<programme start="{xt(p["start"])}" stop="{xt(p["stop"])}" '
                    f'channel="{esc(cid)}"><title>{esc(p["title"])}</title>')
            if p["sub"]:
                line += f'<sub-title>{esc(p["sub"])}</sub-title>'
            if p["desc"]:
                line += f'<desc>{esc(p["desc"])}</desc>'
            # season / episode -> both machine (xmltv_ns, 0-indexed) and onscreen
            s, e = p.get("season"), p.get("episode")
            if isinstance(s, int) and isinstance(e, int):
                line += (f'<episode-num system="xmltv_ns">{s-1}.{e-1}.0</episode-num>'
                         f'<episode-num system="onscreen">S{s}E{e}</episode-num>')
            elif isinstance(e, int):
                line += f'<episode-num system="onscreen">E{e}</episode-num>'
            for d in p.get("descriptors", []):
                if d:
                    line += f'<category>{esc(d)}</category>'
            if p["rating"]:
                line += (f'<rating><value>{esc(p["rating"])}</value></rating>')
            if p["image"]:
                line += f'<icon src="{esc(p["image"])}" />'
            line += "</programme>"
            out.append(line)
    out.append("</tv>")
    return "\n".join(out) + "\n"

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run_once():
    channels = get_channels()
    print(f"Channels found: {len(channels)}")
    for ch in channels:
        print(f"  [{ch['id']}] {ch['name']}")
    if not channels:
        return None

    # start of current UTC day
    now = datetime.now(timezone.utc)
    base_ms = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)

    ids = [c["id"] for c in channels]
    epg = {cid: [] for cid in ids}
    groups = [ids[i:i + BATCH_SIZE] for i in range(0, len(ids), BATCH_SIZE)]

    # Try batched mode; auto-detect whether the API honours multiple stationIds.
    batched = True
    for gi, grp in enumerate(groups):
        got = airings_batch(grp, base_ms)
        for sid, progs in got.items():
            if progs:
                epg[sid] = progs
        if gi == 0 and len(grp) > 1:
            distinct = sum(1 for s in grp if epg.get(s))
            if distinct <= 1:
                batched = False
                print("  batching not supported -> per-station mode")
                break
        elif batched and (gi + 1) % 5 == 0:
            print(f"  ...batched {min((gi + 1) * BATCH_SIZE, len(ids))}/{len(ids)}")

    if not batched:
        for i, ch in enumerate(channels, 1):
            epg[ch["id"]] = airings_single(ch["id"], base_ms)
            if i % 25 == 0:
                print(f"  ...{i}/{len(channels)} channels")
            time.sleep(0.05)
    else:
        # fill any channel that came back empty (batch miss or genuine gap)
        empties = [c for c in channels if not epg[c["id"]]]
        if empties:
            print(f"  batched pass done; filling {len(empties)} empty channels")
            for c in empties:
                got = airings_single(c["id"], base_ms)
                if got:
                    epg[c["id"]] = got

    total = sum(len(v) for v in epg.values())
    print(f"This run: {total} programmes")
    return channels, epg


# ---------------------------------------------------------------------------
# Rolling merge — accumulate coverage across runs
# ---------------------------------------------------------------------------

def merge_with_state(channels, epg):
    """Merge this run's data with saved state. Dedup by (channel, start),
    this run overriding, and prune anything already finished."""
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    chan_map = {}
    merged = {}   # (ch, start) -> programme dict (with 'ch')

    # load prior state
    try:
        with gzip.open(STATE_FILE, "rt", encoding="utf-8") as f:
            st = _json.load(f)
        for c in st.get("channels", []):
            chan_map[c["id"]] = c
        for p in st.get("programmes", []):
            if p.get("stop", 0) > now_ms:            # drop finished shows
                merged[(p["ch"], p["start"])] = p
        print(f"State loaded: {len(merged)} future programmes carried over")
    except FileNotFoundError:
        print("No prior state (first run)")
    except Exception as e:
        print(f"State load warning: {e}")

    # overlay this run (wins on conflict)
    for c in channels:
        chan_map[c["id"]] = {"id": c["id"], "name": c["name"], "logo": c.get("logo", "")}
    for cid, progs in epg.items():
        for p in progs:
            if p["stop"] > now_ms:
                pp = dict(p); pp["ch"] = cid
                merged[(cid, p["start"])] = pp

    # keep only channels seen this run OR that still have future programmes;
    # this lets stale/foreign channels from a bad run drain out over time
    current_ids = {c["id"] for c in channels}
    have_progs = {p["ch"] for p in merged.values()}
    keep = current_ids | have_progs
    channels_out = [c for c in chan_map.values() if c["id"] in keep]
    progs_out = list(merged.values())

    # save state (gzipped to keep the repo lean)
    try:
        with gzip.open(STATE_FILE, "wt", encoding="utf-8") as f:
            _json.dump({"channels": channels_out, "programmes": progs_out}, f)
    except Exception as e:
        print(f"State save warning: {e}")

    print(f"Merged guide: {len(channels_out)} channels, {len(progs_out)} programmes")
    return channels_out, progs_out


def build_xmltv_merged(channels, progs):
    epg = collections.defaultdict(list)
    for p in progs:
        epg[p["ch"]].append(p)
    return build_xmltv(channels, epg)

# ---------------------------------------------------------------------------
# Status page (status.json, read by status.html in the PlexTV repo)
# ---------------------------------------------------------------------------

def write_status(channels, progs, run_count):
    """Every channel (all US for now), whether it has listings, plus freshness."""
    try:
        from status_page import update_status, epg_stats
    except ImportError:
        print("status_page.py missing - status page skipped"); return
    with_guide = {p["ch"] for p in progs}
    rows = [{"id": c["id"], "name": c["name"], "logo": c.get("logo", ""), "group": "",
             "status": "guide" if c["id"] in with_guide else "noguide",
             "detail": "" if c["id"] in with_guide else "No listings right now"}
            for c in channels]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = ["Guide only: Amazon's channels are Widevine DRM, so there is no playlist",
             f"This run fetched {run_count:,} programmes; the merged guide holds {len(progs):,}"]
    health = {"repo": "s-digweed/Pryme", "every_h": 1, "guide_only": True,
              "epg_updated": now, "notes": notes}
    health.update(epg_stats("amazon_epg.xml"))
    update_status("Prime Video (Pryme)", {"us": {"name": "United States", "channels": rows}},
                  "status.json", "status_state.json", health=health)


EXIT_COUNTRY_SERVICES = ("https://ipinfo.io/country",
                         "https://ifconfig.co/country-iso",
                         "https://ipapi.co/country/")


def exit_country(attempts=3, pause=5):
    """Country of the runner's exit IP -> (code, service, tries). Up to `attempts` rounds,
    `pause` s apart; each round tries ipinfo.io, then ifconfig.co, then ipapi.co. Only a real
    two-letter answer counts (an error page or rate-limit text is skipped). ("", "", n) if none."""
    for n in range(1, attempts + 1):
        for url in EXIT_COUNTRY_SERVICES:
            try:
                r = requests.get(url, timeout=8, headers={"User-Agent": "curl/8"})
                cc = r.text.strip().upper()
                if r.ok and len(cc) == 2 and cc.isalpha():
                    return cc, url.split("/")[2], n
            except Exception:
                pass
        if n < attempts:
            time.sleep(pause)
    return "", "", attempts


def main():
    if USE_PROXY:
        print("Building proxy pool (verifying against Amazon)...")
        if not build_pool():
            print("No US proxy reached Amazon this run; re-run (free list churns). Aborting.")
            sys.exit(1)
        print(f"Pool: {len(WORKING_PROXIES)} proxies\n")
    else:
        cc, svc, tries = exit_country()
        if cc:
            print(f"Direct mode (no proxy). Runner exit country: {cc} "
                  f"(from {svc}, after {tries} {'try' if tries == 1 else 'tries'})")
        else:
            print(f"Direct mode (no proxy). Runner exit country: unknown "
                  f"(no lookup service answered in {tries} tries)")
        if cc != "US":
            print("WARNING: exit is not US — the VPN tunnel is down or non-US; "
                  "Amazon will serve the wrong catalog.")
            sys.exit(1)

    try:
        result = run_once()
    except Exception as e:
        print(f"ERROR: {e}")
        result = None

    if not result:
        print("ERROR: scrape failed; leaving previous files untouched.")
        sys.exit(1)

    channels, epg = result
    merged_channels, merged_progs = merge_with_state(channels, epg)
    xml = build_xmltv_merged(merged_channels, merged_progs)

    with open("amazon_epg.xml", "w", encoding="utf-8") as f:
        f.write(xml)
    print("Wrote amazon_epg.xml")
    try:
        write_status(merged_channels, merged_progs, sum(len(v) for v in epg.values()))
    except Exception as e:                       # the guide matters more than the status page
        print(f"status page skipped: {e}")

if __name__ == "__main__":
    main()
