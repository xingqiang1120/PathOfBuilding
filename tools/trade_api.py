"""Market search through the trade site's own interface, run inside the user's logged-in trade tab (T16 / T17).

The page itself sends two requests: POST /api/trade/search/<league> (the query, returns listing ids) and
GET /api/trade/fetch/<ids>?query=<id> (the listings, ten at a time). This module builds the query, writes the JavaScript
that an AI runs in the open trade tab (Claude in Chrome's javascript tool), and turns what comes back into the market
pool that tools/advise_gear.py reads. Nothing here talks to the site directly: the browser does, with the user's own
session, the same way the page does.

Rules kept here:
- the response's X-Rate-Limit headers are parsed and followed: near a limit the script waits for the period, an active
  restriction or a 429 waits the seconds the site names (one retry), then stops;
- a Cloudflare challenge stops the run (the user clears it by hand);
- sellers are never stored: the script keeps only the item, the listing time and the price (no account, character,
  whisper or stash), and `strip` applies the same allowlist again when saving;
- every search is logged (time, query, counts, rate-limit state) in the raw file's first line.

Flow (an AI with Claude in Chrome, the user's trade tab open and logged in; the user clears Cloudflare):
  1. `define` once per page load -> run its JavaScript in the tab (javascript tool);
  2. per search: `call` -> run it (returns status, total, taken, seconds, rate-limit state; stops on Cloudflare / 429),
     click the page, run JS_COPY (clipboard), `Get-Clipboard -Raw | Out-File -Encoding utf8 rows/<n>.json`, `save`;
  3. `pool` -> the round's folder under inputs/gear/market/<server>-<league>/ in pob-lab-data, read by advise_gear.

    python tools/trade_api.py define --out define.js                             # once per page load
    python tools/trade_api.py query amulet life=50 plusall=1 max=246            # the JSON query and the site URL
    python tools/trade_api.py call amulet life=50 plusall=1 max=246             # one search's JavaScript call
    python tools/trade_api.py js amulet life=50 plusall=1 max=246 --out q.js    # define + call in one snippet
    python tools/trade_api.py save result.json --raw raw/ --name amulet-plusall-2d --part amulet --variant plusall
    python tools/trade_api.py pool --raw raw/ --out <market>/2026-11-29-rF --round F
    python tools/trade_api.py wait result.json                                   # seconds to wait before the next search
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import statistics
import sys
from collections import defaultdict

LEAGUE = "Covens"
SERVER = "intl"
CATEGORY = {"boots": "armour.boots", "helmet": "armour.helmet", "gloves": "armour.gloves", "chest": "armour.chest",
            "shield": "armour.shield", "ring": "accessory.ring", "amulet": "accessory.amulet", "belt": "accessory.belt",
            "quiver": "armour.quiver"}
# search keys -> trade stat ids (pseudo totals, or the explicit stat); every value is a minimum
STATS = {"life": "pseudo.pseudo_total_life", "fire": "pseudo.pseudo_total_fire_resistance",
         "cold": "pseudo.pseudo_total_cold_resistance", "light": "pseudo.pseudo_total_lightning_resistance",
         "chaos": "pseudo.pseudo_total_chaos_resistance", "ms": "pseudo.pseudo_increased_movement_speed",
         "str": "pseudo.pseudo_total_strength",
         "critmulti": "explicit.stat_3556824919",   # +#% to Global Critical Strike Multiplier
         "plusall": "explicit.stat_4283407333",     # +# to Level of all Skill Gems
         "lightatk": "explicit.stat_1754445556",    # Adds # to # Lightning Damage to Attacks (value = average)
         "lightspell": "explicit.stat_2831165374",  # Adds # to # Lightning Damage to Spells
         "as": "explicit.stat_681332047",           # #% increased Attack Speed (gloves)
         "aoe": "explicit.stat_2551600084",         # +# to Level of Socketed AoE Gems (helmet)
         "flatar": "explicit.stat_809229260"}       # +# to Armour (belt, global)
# the line each damage key is read off a listing (value = the number, or the average of "Adds a to b")
KEY_LINE = {"critmulti": r"\+(\d+)% to Global Critical Strike Multiplier", "plusall": r"\+(\d+) to Level of all Skill Gems",
            "lightatk": r"Adds (\d+) to (\d+) Lightning Damage to Attacks", "lightspell": r"Adds (\d+) to (\d+) Lightning Damage to Spells",
            "as": r"(\d+)% increased Attack Speed", "aoe": r"\+(\d+) to Level of Socketed AoE Gems", "flatar": r"\+(\d+) to Armour$",
            "fire_cold": None, "chaos_res": None}
# weight of the key value in the pool score (life + resistances count 1:1); so +1 all gems ~ 100 life
KEY_WEIGHT = {"critmulti": 3.0, "plusall": 100.0, "lightatk": 2.0, "lightspell": 2.0, "as": 8.0, "aoe": 100.0, "flatar": 0.3}
ZH = {"helmet": "頭盔", "gloves": "手套", "boots": "鞋子", "belt": "腰帶", "ring": "戒指", "amulet": "項鍊", "chest": "胸甲", "shield": "盾"}
KEY_ZH = {"critmulti": "暴擊加傷", "plusall": "+1 全技能寶石", "lightatk": "攻擊附加閃電傷害", "lightspell": "法術附加閃電傷害",
          "as": "攻擊速度", "aoe": "+1 範圍寶石", "flatar": "平護甲", "fire_cold": "火抗＋冰抗", "chaos_res": "混沌抗"}
LIGHT = re.compile(r"Lightning Resistance|Lightning and \w+ Resistances|and Lightning Resistances|all Elemental Resistances")
MOD_TYPES = [("implicitMods", "implicit"), ("enchantMods", "enchant"), ("explicitMods", "explicit"),
             ("craftedMods", "crafted"), ("fracturedMods", "fractured"), ("veiledMods", "veiled")]
# what is kept of a fetched listing: the item, when it was listed and its price. No account, whisper, stash, note.
KEEP_ITEM = ["name", "typeLine", "baseType", "ilvl", "identified", "corrupted", "frameType", "properties", "requirements",
             "implicitMods", "explicitMods", "craftedMods", "fracturedMods", "enchantMods", "veiledMods", "pseudoMods",
             "influences", "synthesised", "fractured", "hashes"]
KEEP_LISTING = ["indexed", "price"]
CURRENCY = {"chaos": "Chaos Orb", "divine": "Divine Orb", "exalted": "Exalted Orb", "alch": "Orb of Alchemy", "mirror": "Mirror of Kalandra"}
FETCH_SIZE = 10
DEFAULT_TAKE = 50


# --- the query ---------------------------------------------------------------------------------------------------------
def parse_terms(terms):
    """['life=50', 'plusall=1', 'max=246'] -> ({'life': 50, 'plusall': 1}, 0, 246)"""
    th, lo, hi = {}, 0, 246
    for t in terms:
        k, _, v = t.partition("=")
        if k == "min":
            lo = int(v)
        elif k in ("max", "cap"):
            hi = int(v)
        elif k in STATS:
            th[k] = float(v) if "." in v else int(v)
        else:
            raise SystemExit(f"unknown search key {k!r}; known: {', '.join(STATS)}, min, max")
    return th, lo, hi


def query(part, th, lo=0, hi=246, exclude_lightning=True, status="onlineleague", rarity="nonunique", armour_min=None):
    """The trade site's query JSON: every threshold a minimum in one 'and' group; with exclude_lightning a 'not' group on
    the total lightning resistance pseudo leaves out every listing with +lightning or +all-elemental resistance (a 'max 0'
    filter would match nothing: the pseudo must exist to compare)."""
    filters = [{"id": STATS[k], "value": {"min": v}} for k, v in th.items()]
    stats = [{"type": "and", "filters": filters}]
    if exclude_lightning:
        stats.append({"type": "not", "filters": [{"id": STATS["light"]}]})
    price = {"max": hi, "option": "chaos"}
    if lo:
        price["min"] = lo
    q = {"status": {"option": status}, "stats": stats,
         "filters": {"type_filters": {"filters": {"category": {"option": CATEGORY[part]}, "rarity": {"option": rarity}}},
                     "trade_filters": {"filters": {"price": price, "sale_type": {"option": "priced"}}}}}
    if armour_min:
        q["filters"]["armour_filters"] = {"filters": {"ar": {"min": armour_min}}}
    return q


def search_url(q, league=LEAGUE):
    """The site's own URL for the query (gzip + urlsafe base64), to show the user or open the page."""
    import base64
    import zlib
    blob = json.dumps(q, separators=(",", ":")).encode()
    co = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    return f"https://www.pathofexile.com/trade/search/{league}/" + base64.urlsafe_b64encode(co.compress(blob) + co.flush()).decode().rstrip("=")


# --- rate limits -------------------------------------------------------------------------------------------------------
class RateLimit:
    """X-Rate-Limit headers of one response. rules: [{rule, limit: 'max:period:restriction,...', state: 'hits:period:active,...'}]."""

    def __init__(self, rules, retry_after=None, policy=None, status=200):
        self.rules, self.retry_after, self.policy, self.status = rules, retry_after, policy, status

    @classmethod
    def from_headers(cls, headers, status=200):
        h = {k.lower(): v for k, v in headers.items()}
        names = [r.strip() for r in (h.get("x-rate-limit-rules") or "").split(",") if r.strip()]
        rules = [{"rule": r, "limit": h.get(f"x-rate-limit-{r.lower()}"), "state": h.get(f"x-rate-limit-{r.lower()}-state")} for r in names]
        return cls(rules, h.get("retry-after"), h.get("x-rate-limit-policy"), status)

    @classmethod
    def from_log(cls, entry):
        """The entry the JavaScript logs per request."""
        return cls(entry.get("rules") or [], entry.get("retry_after"), entry.get("policy"), entry.get("status", 200))

    def triples(self):
        for r in self.rules:
            limits = [x for x in (r.get("limit") or "").split(",") if x]
            states = [x for x in (r.get("state") or "").split(",") if x]
            for i, lim in enumerate(limits):
                mx, period, restriction = (int(float(x)) for x in lim.split(":"))
                hits, _, active = (int(float(x)) for x in (states[i] if i < len(states) else "0:0:0").split(":"))
                yield r["rule"], mx, period, restriction, hits, active

    def wait(self, headroom=1):
        """Seconds to wait before the next request of this policy: an active restriction (or Retry-After) in full; the whole
        period once the hits are within `headroom` of a window's maximum; else 0."""
        w = 0
        for _, mx, period, _, hits, active in self.triples():
            if active > 0:
                w = max(w, active)
            elif hits >= mx - headroom:
                w = max(w, period)
        if self.retry_after:
            w = max(w, int(float(self.retry_after)))
        if self.status == 429 and not w:
            w = 10
        return w

    def describe(self):
        parts = [f"{rule} {hits}/{mx} per {period}s" + (f" (restricted {active}s)" if active else "") for rule, mx, period, _, hits, active in self.triples()]
        return (f"{self.policy or 'policy ?'}: " + ", ".join(parts)) if parts else "no rate-limit headers"


def wait_after(result):
    """Seconds to wait before the next search, from the last logged responses of a run (the search policy and the fetch
    policy are separate; the larger wait counts)."""
    w = 0
    for entry in reversed(result.get("log") or []):
        if "status" in entry:
            w = max(w, RateLimit.from_log(entry).wait())
    if result.get("cloudflare"):
        return -1
    return w


# --- the JavaScript run in the trade tab -------------------------------------------------------------------------------
JS_DEFINE = r"""
window.__tradeRun = async (Q, LEAGUE = __LEAGUE__, TAKE = __TAKE__, FETCH_SIZE = __FETCH_SIZE__) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  // at least __GAP__ s between two searches, whatever the headers say
  if (window.__tradeLast && Date.now() - window.__tradeLast < __GAP__ * 1000) await sleep(__GAP__ * 1000 - (Date.now() - window.__tradeLast));
  window.__tradeLast = Date.now();
  const t0 = Date.now(), log = [];
  const KEEP_ITEM = __KEEP_ITEM__, KEEP_LISTING = __KEEP_LISTING__;
  const limits = res => {
    const rules = (res.headers.get("x-rate-limit-rules") || "").split(",").map(s => s.trim()).filter(Boolean);
    return {policy: res.headers.get("x-rate-limit-policy"), retry_after: res.headers.get("retry-after"),
      rules: rules.map(r => ({rule: r, limit: res.headers.get("x-rate-limit-" + r), state: res.headers.get("x-rate-limit-" + r + "-state")}))};
  };
  const waitFor = lim => {  // same rule as RateLimit.wait in tools/trade_api.py
    let w = 0;
    for (const r of lim.rules) {
      const L = (r.limit || "").split(",").filter(Boolean), S = (r.state || "").split(",").filter(Boolean);
      for (let i = 0; i < L.length; i++) {
        const [mx, per] = L[i].split(":").map(Number), [cur, , act] = (S[i] || "0:0:0").split(":").map(Number);
        if (act > 0) w = Math.max(w, act); else if (cur >= mx - 1) w = Math.max(w, per);
      }
    }
    if (lim.retry_after) w = Math.max(w, Number(lim.retry_after));
    return w;
  };
  const call = async (url, opts, label) => {
    for (let attempt = 0; attempt < 2; attempt++) {
      const res = await fetch(url, Object.assign({credentials: "same-origin"}, opts));
      const lim = limits(res), text = await res.text();
      const cf = (res.status === 403 || res.status === 503) && /cloudflare|cf-chl|cf_chl|Checking your browser|Verify you are human/i.test(text);
      log.push({t: Math.round((Date.now() - t0) / 100) / 10, label, status: res.status, policy: lim.policy, rules: lim.rules, retry_after: lim.retry_after});
      if (cf) return {status: res.status, cf: true, body: null};
      if (res.status === 429) {
        const w = waitFor(lim) || 10;
        if (attempt === 0) { log.push({wait: w, why: "429"}); await sleep(w * 1000 + 500); continue; }
        return {status: 429, cf: false, body: null};
      }
      let body = null; try { body = JSON.parse(text); } catch (e) {}
      const w = waitFor(lim); if (w) { log.push({wait: w, why: "near limit"}); await sleep(w * 1000 + 500); }
      return {status: res.status, cf: false, body};
    }
  };
  const out = {league: LEAGUE, query: Q, searched_at: new Date().toISOString(), listings: [], log};
  const s = await call("/api/trade/search/" + encodeURIComponent(LEAGUE), {method: "POST", headers: {"Content-Type": "application/json", "Accept": "application/json"},
    body: JSON.stringify({query: Q, sort: {price: "asc"}})}, "search");
  out.status = s.status; out.cloudflare = s.cf;
  if (!s.body || !s.body.result) { out.error = s.cf ? "cloudflare" : "search failed " + s.status; }
  else {
    out.search_id = s.body.id; out.total = s.body.total;
    const ids = s.body.result.slice(0, TAKE);
    for (let i = 0; i < ids.length; i += FETCH_SIZE) {
      const f = await call("/api/trade/fetch/" + ids.slice(i, i + FETCH_SIZE).join(",") + "?query=" + s.body.id, {headers: {"Accept": "application/json"}}, "fetch " + (i / FETCH_SIZE + 1));
      if (!f.body || !f.body.result) { out.error = f.cf ? "cloudflare" : "fetch failed " + f.status; out.cloudflare = f.cf; break; }
      for (const r of f.body.result) {
        const it = {}, li = {};
        for (const k of KEEP_ITEM) if (r.item && r.item[k] !== undefined) it[k] = r.item[k];
        if (r.item && r.item.extended && r.item.extended.hashes) it.hashes = r.item.extended.hashes;
        for (const k of KEEP_LISTING) if (r.listing && r.listing[k] !== undefined) li[k] = r.listing[k];
        out.listings.push({listing: li, item: it});   // no account, whisper, stash or note
      }
      if (i + FETCH_SIZE < ids.length) await sleep(1500);
    }
  }
  out.seconds = Math.round((Date.now() - t0) / 100) / 10;
  window.__trade = out;
  return {status: out.status, error: out.error || null, cloudflare: !!out.cloudflare, search_id: out.search_id || null, total: out.total || 0,
    taken: out.listings.length, seconds: out.seconds, waits: log.filter(e => e.wait).map(e => e.wait + "s " + e.why),
    limits: log.filter(e => e.rules).slice(-2).map(e => e.label + ": " + e.policy + " " + e.rules.map(r => r.rule + " " + r.state).join("; "))};
};
"defined"
"""
JS_CALL = "await window.__tradeRun(__QUERY__)"
JS_COPY = "navigator.clipboard.writeText(JSON.stringify(window.__trade)).then(() => 'copied ' + window.__trade.listings.length)"


SEARCH_GAP = 10  # seconds between two searches (the user's rule), on top of the site's limits


def js_define(league=LEAGUE, take=DEFAULT_TAKE, gap=SEARCH_GAP):
    """The JavaScript that defines window.__tradeRun in the trade tab (once per page load): runs a search, fetches up to
    `take` listings ten at a time, follows the rate limits, keeps the result in window.__trade (sellers stripped) and
    returns a short summary."""
    return (JS_DEFINE.replace("__LEAGUE__", json.dumps(league)).replace("__TAKE__", str(int(take))).replace("__FETCH_SIZE__", str(FETCH_SIZE))
            .replace("__GAP__", str(int(gap))).replace("__KEEP_ITEM__", json.dumps(KEEP_ITEM)).replace("__KEEP_LISTING__", json.dumps(KEEP_LISTING)))


def js_call(q):
    """One search: the call to run after js_define. JS_COPY then copies window.__trade to the clipboard (the page needs
    focus: click it first), and `save` reads the pasted file."""
    return JS_CALL.replace("__QUERY__", json.dumps(q, separators=(",", ":")))


def js(q, league=LEAGUE, take=DEFAULT_TAKE):
    """Define and call in one snippet."""
    return js_define(league, take) + "\n" + js_call(q)


# --- listings -> pool records ------------------------------------------------------------------------------------------
def strip(entry):
    """The allowlist again, on the Python side: item fields and the listing's time and price only."""
    item = entry.get("item") or {}
    listing = entry.get("listing") or {}
    return {"listing": {k: listing[k] for k in KEEP_LISTING if k in listing}, "item": {k: item[k] for k in KEEP_ITEM if k in item}}


def num(s):
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s or "")
    return float(m.group(0)) if m else None


def mod_entry(kind, line):
    """A mod line as the site sends it: plain text, or (with tiers shown) {description, domain, hash, mods: [{name, tier,
    level, magnitudes}]} -> {type, text[, tier, hash]}."""
    if isinstance(line, str):
        return {"type": kind, "text": line}
    e = {"type": kind, "text": line.get("description") or ""}
    tiers = [m.get("tier") for m in line.get("mods") or [] if m.get("tier")]
    if tiers:
        e["tier"] = "/".join(tiers)
    if line.get("hash"):
        e["hash"] = line["hash"]
    return e


def key_value(mods, variant):
    pat = KEY_LINE.get(variant)
    if not pat:
        return None
    total = 0.0
    for m in mods:
        mm = re.search(pat, m["text"])
        if mm:
            vals = [float(g) for g in mm.groups()]
            total += sum(vals) / len(vals)
    return total


def record(entry, variant):
    """A fetched listing (stripped) as a pool record: the format tools/gear_templates.py and tools/advise_gear.py read
    (name, base, item_level, properties, defence_shown, mods [{type, text}], pseudo, price, key_mod, key_value, score)."""
    e = strip(entry)
    it, li = e["item"], e["listing"]
    mods = [mod_entry(t, line) for field, t in MOD_TYPES for line in (it.get(field) or [])]
    magic = it.get("frameType") == 1 or not it.get("name")
    name = it.get("typeLine") if magic else it.get("name")
    base = "" if magic else (it.get("typeLine") or it.get("baseType") or "")
    props = {}
    for p in it.get("properties") or []:
        vals = p.get("values") or []
        props[p.get("name", "")] = " ".join(str(v[0]) for v in vals) if vals else ""
    if it.get("ilvl") is not None:
        props["Item Level"] = str(it["ilvl"])
    shown = {k: num(props[k]) for k in ("Armour", "Evasion Rating", "Energy Shield") if k in props}
    ps = {"life": 0.0, "ele_res": 0.0, "fire_res": 0.0, "cold_res": 0.0, "lightning_res": 0.0, "chaos_res": 0.0, "movement_speed": 0.0}
    for p in it.get("pseudoMods") or []:
        v = num(p)
        if "total maximum Life" in p: ps["life"] = v
        elif "total to Fire Resistance" in p: ps["fire_res"] = v
        elif "total to Cold Resistance" in p: ps["cold_res"] = v
        elif "total to Lightning Resistance" in p: ps["lightning_res"] = v
        elif "total to Chaos Resistance" in p: ps["chaos_res"] = v
        elif "increased Movement Speed" in p: ps["movement_speed"] = v

    def total(pat):
        return sum(float(mm.group(1)) for m in mods if m["type"] != "enchant" for mm in [re.match(pat, m["text"])] if mm)
    if not ps["life"]: ps["life"] = total(r"\+(\d+) to maximum Life$")
    if not ps["fire_res"]: ps["fire_res"] = total(r"\+(\d+)% to (?:[A-Za-z]+ and )?Fire(?: and [A-Za-z]+)? Resistances?$")
    if not ps["cold_res"]: ps["cold_res"] = total(r"\+(\d+)% to (?:[A-Za-z]+ and )?Cold(?: and [A-Za-z]+)? Resistances?$")
    if not ps["lightning_res"]: ps["lightning_res"] = total(r"\+(\d+)% to (?:[A-Za-z]+ and )?Lightning(?: and [A-Za-z]+)? Resistances?$")
    if not ps["chaos_res"]: ps["chaos_res"] = total(r"\+(\d+)% to (?:[A-Za-z]+ and )?Chaos Resistances?$")
    if not ps["movement_speed"]: ps["movement_speed"] = total(r"(\d+)% increased Movement Speed$")
    ps["ele_res"] = ps["fire_res"] + ps["cold_res"] + ps["lightning_res"]
    lightning_lines = [m["text"] for m in mods if LIGHT.search(m["text"]) and not m["text"].startswith("-")]
    price = li.get("price") or {}
    cur = (price.get("currency") or "").lower()
    rec_price = {"amount": float(price["amount"]), "currency": CURRENCY.get(cur, cur.title())} if price.get("amount") is not None else None
    kv = key_value(mods, variant)
    if kv is None:
        kv = ps["chaos_res"] if variant == "chaos_res" else ps["fire_res"] + ps["cold_res"]
    score = ps["life"] + ps["fire_res"] + ps["cold_res"] + ps["chaos_res"] + ps["movement_speed"] + KEY_WEIGHT.get(variant, 0.0) * kv
    return {"name": name or "", "base": base, "item_level": num(props.get("Item Level")), "properties": props, "defence_shown": shown,
            "corrupted": bool(it.get("corrupted")), "mods": mods, "pseudo": ps, "price": rec_price, "listed": li.get("indexed"),
            "key_mod": variant, "key_value": kv, "lightning_lines": lightning_lines, "score": round(score, 1)}


# --- raw files and the pool --------------------------------------------------------------------------------------------
def save(result, raw_dir, name, part, variant, rnd, kind="final", note="", date=None, league=LEAGUE):
    """result: what the JavaScript left in window.__trade. Writes <raw_dir>/<name>.jsonl: first line {_meta}, then one
    stripped listing per line. Returns the meta."""
    q = result.get("query") or {}
    th = {}
    for g in q.get("stats", []):
        if g.get("type") == "and":
            for f in g["filters"]:
                th[f["id"].split(".", 1)[1]] = (f.get("value") or {}).get("min")
    excluded = any(g.get("type") == "not" and any(f["id"] == STATS["light"] for f in g["filters"]) for g in q.get("stats", []))
    if excluded:
        th["pseudo_total_lightning_resistance"] = "none (not group)"
    price = (((q.get("filters") or {}).get("trade_filters") or {}).get("filters") or {}).get("price") or {}
    status = ((q.get("status") or {}).get("option"))
    listings = [strip(e) for e in result.get("listings") or []]
    when = result.get("searched_at") or dt.datetime.now().isoformat(timespec="seconds")
    meta = {"part": part, "variant": variant, "round": rnd, "kind": kind, "server": SERVER, "league": result.get("league") or league,
            "date": date or when[:10], "time": when[11:16], "searched_at": when, "price_filter": price,
            "status": status + (" (In Person, Online in League)" if status == "onlineleague" else ""), "thresholds": th,
            "matched": result.get("total"), "taken": len(listings), "search_id": result.get("search_id"), "seconds": result.get("seconds"),
            "requests": sum(1 for e in result.get("log") or [] if "status" in e), "waits": [e for e in result.get("log") or [] if "wait" in e],
            "rate_limits": [{"label": e.get("label"), "status": e.get("status"), "limits": RateLimit.from_log(e).describe()} for e in result.get("log") or [] if "status" in e],
            "error": result.get("error"), "note": note, "source": "api (/api/trade/search + fetch in the user's trade tab)"}
    os.makedirs(raw_dir, exist_ok=True)
    with open(os.path.join(raw_dir, name + ".jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"_meta": meta}, ensure_ascii=False) + "\n")
        for e in listings:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    return meta


def read_raw(path):
    with open(path, encoding="utf-8") as f:
        lines = [json.loads(l) for l in f if l.strip()]
    return lines[0]["_meta"], lines[1:]


def dedup_key(i):
    return (i["name"], i["base"], json.dumps(i["mods"], sort_keys=True))


def chaos_price(p, divine):
    if not p:
        return 1e9
    return p["amount"] * divine if "Divine" in p["currency"] else p["amount"]


def threshold_name(stat):
    """'stat_4283407333' -> 'plusall', 'pseudo_total_life' -> 'life' (the search key)."""
    for k, sid in STATS.items():
        if sid.split(".", 1)[1] == stat:
            return k
    return stat.replace("pseudo_total_", "").replace("_", " ")


def med(xs):
    return round(statistics.median(xs), 1) if xs else None


def build_pool(raw_dir, out_dir, rnd, date=None, divine=123.0, allow_lightning=False, league=LEAGUE):
    """Every raw file of the round -> <out_dir>/<part>.json (templates.<variant>: thresholds, key_mod, searches, best10,
    all_candidates) and summary.md / summary.json. A variant's candidates are every listing its searches saved (dedup),
    without +lightning / +all-resistance lines unless allow_lightning; best10 = highest score, ties -> cheaper."""
    parts = defaultdict(lambda: {"searches": [], "pool": defaultdict(list), "thresholds": {}, "variant_prices": defaultdict(list)})
    for path in sorted(glob.glob(os.path.join(raw_dir, "*.jsonl"))):
        meta, rows = read_raw(path)
        if meta.get("round") != rnd:
            continue
        part, variant = meta["part"], meta["variant"]
        items = [record(r, variant) for r in rows]
        p = parts[part]
        p["searches"].append({**meta, "file": os.path.basename(path), "items_saved": len(items)})
        p["pool"][variant] += items
        p["thresholds"].setdefault(variant, meta["thresholds"])
        p["variant_prices"][variant].append(meta.get("price_filter") or {})
    rule = ("挑選規則：每個部位、每種組合，候選 = 這輪該部位該組合所有搜尋（兩個價格檔）存下的刊登去重後、沒有任何 +電抗／+全抗詞綴的；"
            "best10 = 分數最高的 10 件（分數 = 生命＋火抗＋冰抗＋混沌抗＋移速 ＋ 關鍵詞綴×權重），同分取便宜的。價格是刊登當時的開價，不記賣家。")
    os.makedirs(out_dir, exist_ok=True)
    summary = {"round": rnd, "date": date, "league": league, "server": SERVER, "divine_chaos": divine, "parts": {}}
    md = [f"# 市場 {rnd} 輪（{date}，{SERVER}/{league}，Divine={divine:g}c）", "", rule, "", "| 部位 | 組合 | 門檻 | 搜尋 | 符合 | 存下 | 候選（去重、無電抗） | 候選價格中位數 | best10 分數範圍 |", "|---|---|---|---|---|---|---|---|---|"]
    for part in sorted(parts):
        p = parts[part]
        templates = {}
        for variant, items in p["pool"].items():
            seen, cands = set(), []
            for i in sorted(items, key=lambda i: (chaos_price(i["price"], divine), -i["score"])):
                k = dedup_key(i)
                if k in seen or (i["lightning_lines"] and not allow_lightning) or not i["price"]:
                    continue
                seen.add(k)
                cands.append(i)
            best = sorted(cands, key=lambda i: (-i["score"], chaos_price(i["price"], divine)))[:10]
            th = p["thresholds"][variant]
            searches = [s for s in p["searches"] if s["variant"] == variant]
            templates[variant] = {"thresholds": th, "key_mod": variant, "key_mod_zh": KEY_ZH.get(variant, variant), "price_filters": p["variant_prices"][variant],
                                  "searches": [s["file"] for s in searches], "matched_total": sum(s.get("matched") or 0 for s in searches),
                                  "best10": best, "all_candidates": cands}
            prices = [chaos_price(i["price"], divine) for i in cands]
            th_txt = ", ".join(threshold_name(k) + "≥" + str(v) for k, v in th.items() if isinstance(v, (int, float)))
            md.append(f"| {ZH.get(part, part)} | {KEY_ZH.get(variant, variant)} | {th_txt} "
                      f"| {len(searches)} | {sum(s.get('matched') or 0 for s in searches)} | {sum(s['items_saved'] for s in searches)} | {len(cands)} "
                      f"| {str(med(prices)) + 'c' if prices else '-'} | {best[-1]['score'] if best else '-'}–{best[0]['score'] if best else '-'} |")
            summary["parts"].setdefault(part, {})[variant] = {"searches": len(searches), "candidates": len(cands), "median_price_chaos": med(prices),
                                                             "requests": sum(s.get("requests") or 0 for s in searches)}
        data = {"part": part, "server": SERVER, "league": league, "date": date, "round": rnd, "status": "onlineleague (In Person, Online in League)",
                "source": "api (/api/trade/search + fetch in the user's trade tab; sellers not stored)", "selection_rule": rule,
                "searches": p["searches"], "templates": templates}
        with open(os.path.join(out_dir, part + ".json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    requests_total = sum(s.get("requests") or 0 for p in parts.values() for s in p["searches"])
    searches_total = sum(len(p["searches"]) for p in parts.values())
    waits = [w for p in parts.values() for s in p["searches"] for w in s.get("waits") or []]
    md += ["", f"搜尋 {searches_total} 次、HTTP 請求 {requests_total} 次（1 次 search ＋ 每 10 件 1 次 fetch）；因查詢上限等待 {len(waits)} 次。",
           "搜尋方式：在使用者已登入的交易分頁內呼叫頁面自己會送的 /api/trade/search 和 /api/trade/fetch，照回應的 X-Rate-Limit 標頭放慢；不存賣家帳號與角色名。"]
    summary.update(searches=searches_total, requests=requests_total, waits=len(waits))
    with open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    return summary


# --- CLI ---------------------------------------------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("define", help="the JavaScript that defines window.__tradeRun in the trade tab (once per page load)")
    p.add_argument("--league", default=LEAGUE)
    p.add_argument("--take", type=int, default=DEFAULT_TAKE)
    p.add_argument("--out")
    for name in ("query", "js", "call"):
        p = sub.add_parser(name)
        p.add_argument("part", choices=sorted(CATEGORY))
        p.add_argument("terms", nargs="*", help="life=50 fire=30 ... min=0 max=246")
        p.add_argument("--league", default=LEAGUE)
        p.add_argument("--allow-lightning", action="store_true", help="no 'not' group on lightning resistance")
        p.add_argument("--armour-min", type=int)
        p.add_argument("--take", type=int, default=DEFAULT_TAKE)
        p.add_argument("--out", help="write the JavaScript here (js)")
    p = sub.add_parser("save")
    p.add_argument("result")
    p.add_argument("--raw", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--part", required=True)
    p.add_argument("--variant", required=True)
    p.add_argument("--round", default="F")
    p.add_argument("--kind", default="final")
    p.add_argument("--note", default="")
    p = sub.add_parser("pool")
    p.add_argument("--raw", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--round", default="F")
    p.add_argument("--date", default=dt.date.today().isoformat())
    p.add_argument("--divine", type=float, default=123.0)
    p.add_argument("--allow-lightning", action="store_true")
    p = sub.add_parser("wait")
    p.add_argument("result")
    a = ap.parse_args(argv)
    if a.cmd == "define":
        code = js_define(a.league, a.take)
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(code)
            print(a.out, len(code), "bytes")
        else:
            print(code)
    elif a.cmd in ("query", "js", "call"):
        th, lo, hi = parse_terms(a.terms)
        q = query(a.part, th, lo, hi, exclude_lightning=not a.allow_lightning, armour_min=a.armour_min)
        if a.cmd == "query":
            print(json.dumps(q, ensure_ascii=False, indent=1))
            print(search_url(q, a.league))
        elif a.cmd == "call":
            print(js_call(q))
            print(search_url(q, a.league))
        else:
            code = js(q, a.league, a.take)
            if a.out:
                with open(a.out, "w", encoding="utf-8") as f:
                    f.write(code)
                print(a.out, len(code), "bytes;", search_url(q, a.league))
            else:
                print(code)
    elif a.cmd == "save":
        with open(a.result, encoding="utf-8-sig") as f:  # PowerShell Out-File writes a BOM
            result = json.load(f)
        meta = save(result, a.raw, a.name, a.part, a.variant, a.round, a.kind, a.note)
        print(f"{a.name}: matched {meta['matched']}, saved {meta['taken']}, {meta['requests']} requests, {meta['seconds']}s"
              + (f", error {meta['error']}" if meta.get("error") else ""))
        for r in meta["rate_limits"][-2:]:
            print("  ", r["label"], r["status"], r["limits"])
        w = wait_after(result)
        print("  wait before the next search:", "cloudflare - stop" if w < 0 else f"{w}s")
    elif a.cmd == "pool":
        s = build_pool(a.raw, a.out, a.round, a.date, a.divine, a.allow_lightning)
        print(json.dumps(s, ensure_ascii=False, indent=1))
    elif a.cmd == "wait":
        with open(a.result, encoding="utf-8-sig") as f:  # PowerShell Out-File writes a BOM
            w = wait_after(json.load(f))
        print("cloudflare" if w < 0 else w)


if __name__ == "__main__":
    main()
