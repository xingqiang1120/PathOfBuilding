"""Gear advisor for an existing character (T16, 2026-11-29): the tree, the gems and the Config stay as they are; only the
slots asked for are re-equipped from the market pool, within a budget, and every pick is measured by Path of Building.

    python tools/advise_gear.py <library id | name | build.xml> [--slots "Helmet,Gloves,Boots,Belt,Amulet,Ring 1,Ring 2"]
        [--lock "Ring 1,Weapon 1"] [--budget 5d | 600c] [--floors life=4500,armour=15000,fire=75,cold=75,chaos=0]
        [--profile "Doryani's Prototype" | none] [--pools 2026-11-29-rE,2026-11-29-rD] [--divine 123] [--strip]
        [--focus balanced] [--top 3] [--out library/advice] [--name "my build"]

Input: a build (the library, or a .xml the user exported from PoB), the slots that may change (the others are locked: by
default every slot not named is locked, and a slot holding a unique is locked unless named), the total budget in chaos
(5d = 5 Divine Orbs at the poe.ninja rate in tools/data/gem_prices.json or --divine) and the floors the finished gear must
keep (life, armour, fire / cold resistance, a chaos resistance minimum).
Candidates: every listing of the private market pool (pob-lab-data/inputs/gear/market/intl-Covens/<round>/<part>.json,
the round-D format: templates.<group>.best10 / all_candidates) for the slot's part, at its listed price; two rings never
take the same listing. The pool keeps item lines, base, item level and price only - never a seller.
Build-around profiles (tools/data/unique_profiles.json) apply when the build wears the unique: with Doryani's Prototype
the lightning resistance penalty is off (the lower the better: nearby enemies have your lightning resistance), and every
candidate carrying '+N% to Lightning Resistance' or '+N% to all Elemental Resistances' is left out (the user's rule: no
lightning resistance on the body); with --allow-lightning it is tried instead and loses LIGHTNING_PENALTY per point in the
score, on top of the DPS Path of Building already takes from it - either way such lines never count as resistance
filler. Items with negative lightning resistance (the Kalandra rings) are locked unless named in --force.
Search: greedy - the open slots are filled one at a time (the slot order below), each with the candidate that scores
best on the build as it stands and fits the remaining budget; then swap passes: every slot tries every other candidate
with the rest fixed, the best improvement within the budget is taken, until nothing improves. The score is the
generator's: ln DPS + focus x defence (ln EHP, ln smallest max hit, recovery) - penalties for the floors.
Output: <out>/<name>.md and .json - before / after (DPS, life, armour, four resistances, lightning and physical maximum
hits, EHP), the pick per slot with its price, the top N alternatives per slot measured on the finished gear, the total
spent, and what the tool does not do (tree, gems, Config, weapons without a pool, flasks, jewels).
--strip empties the open slots first (a rehearsal: the author's rares out, the market's in); without it the build's own
items are the starting point and are kept where nothing better fits the budget.
"""
import argparse
import datetime
import glob
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gear_templates  # noqa: E402
import generate  # noqa: E402
import labdata  # noqa: E402
import library  # noqa: E402
from pob_worker import WORKER, WorkerError  # noqa: E402

MARKET = os.path.join(labdata.DATA, "inputs", "gear", "market", "intl-Covens")
OUT_DIR = os.path.join(library.ROOT, "library", "advice")
# the slots this tool can fill, in the greedy order (the big armour pieces first, the rings last), and the pool part of each
SLOT_PART = {"Body Armour": "chest", "Helmet": "helmet", "Gloves": "gloves", "Boots": "boots", "Belt": "belt", "Amulet": "amulet",
             "Ring 1": "ring", "Ring 2": "ring", "Weapon 1": "weapon", "Weapon 2": "shield"}
DEFAULT_SLOTS = ("Helmet", "Gloves", "Boots", "Belt", "Amulet", "Ring 1", "Ring 2")
ARMOUR_SLOTS = ("Body Armour", "Helmet", "Gloves", "Boots")
BASE_KIND = {"Str": "armour", "Dex": "evasion", "Int": "energy_shield"}
DEFENCE_SHOWN = {"armour": "Armour", "evasion": "Evasion Rating", "energy_shield": "Energy Shield"}
RESIST_FLOOR_PENALTY = 0.05     # per point under the floor (the generator's)
CHAOS_TARGET, CHAOS_PENALTY = generate.CHAOS_TARGET, generate.CHAOS_PENALTY
LIFE_FLOOR_PENALTY = 0.002      # per point of life + energy shield under the floor (the generator's)
ARMOUR_FLOOR_PENALTY = 0.0002   # per point of armour under the floor (10 armour ~ 1 life)
LIGHTNING_PENALTY = 0.01        # per point of lightning (or all-elemental) resistance a candidate adds to a Doryani build
NEGATIVE_LIGHTNING = re.compile(r"^-\d+% to Lightning Resistance", re.M)
# "100% of Cold and Lightning Damage from Hits taken as Fire Damage" (an amulet enchant): hits of those elements use the fire
# resistance, so their own resistances stop mattering for hits - the floor is not asked of them while the line stays
TAKEN_AS = re.compile(r"^(?:\{\w+\})?100% of (Fire|Cold|Lightning)(?: and (Fire|Cold|Lightning))? Damage from Hits taken as (Fire|Cold|Lightning) Damage")
# Lake of Kalandra ring bases (reflected rings with negative resistances): the Doryani build's own, kept unless --force names the slot
KALANDRA_RINGS = {"Helical Ring", "Manifold Ring", "Cogwork Ring", "Geodesic Ring", "Iolite Ring"}
SWAP_PASSES = 3
CHUNK = 40


def log(*args):
    print(*args, file=sys.stderr, flush=True)


# --- the build ---------------------------------------------------------------------------------------------------------
def worn_items(xml_text):
    """{slot: {"rarity", "title", "base", "text"}} of the items worn in the build's active item set."""
    root = ET.fromstring(xml_text)
    items = root.find("Items")
    by_id = {}
    for it in items.findall("Item"):
        lines = [x.strip() for x in (it.text or "").strip().splitlines() if x.strip()]
        if not lines:
            continue
        rarity = lines[0].replace("Rarity:", "").strip()
        title = lines[1] if len(lines) > 1 else ""
        base = lines[2] if rarity in ("RARE", "UNIQUE", "RELIC") and len(lines) > 2 else title
        by_id[it.get("id")] = {"rarity": rarity, "title": title, "base": base, "text": "\n".join(lines)}
    out = {}
    sets = items.findall("ItemSet")
    active = items.get("activeItemSet")
    chosen = next((s for s in sets if s.get("id") == active), sets[0] if sets else items)
    for slot in chosen.findall("Slot"):
        iid = slot.get("itemId")
        if iid and iid != "0" and iid in by_id:
            out[slot.get("name")] = by_id[iid]
    return out


def profile_for(worn, name=None):
    """(unique, profile) the build is built around: --profile, else the first worn unique with a profile."""
    if name == "none":
        return None, None
    if name:
        prof = generate.unique_profile(name)
        if not prof:
            raise SystemExit(f"no build-around profile for {name!r}")
        return name, prof
    for slot, it in worn.items():
        if it["rarity"] in ("UNIQUE", "RELIC"):
            prof = generate.unique_profile(it["title"])
            if prof:
                return it["title"], prof
    return None, None


# --- the market pool ---------------------------------------------------------------------------------------------------
def price_chaos(price, divine):
    if not price or price.get("amount") is None:
        return None
    cur = (price.get("currency") or "").lower()
    if "divine" in cur:
        return float(price["amount"]) * divine
    if "chaos" in cur:
        return float(price["amount"])
    return None


def listing_key(i):
    return (i["name"], i["base"], json.dumps(i["mods"], sort_keys=True))


def load_pool(rounds, divine, parts=None):
    """{part: [candidate]} from the market rounds (folders under MARKET); every listing of every group once, with its PoB
    text and price in chaos. candidate: {key, part, name, base, text, price, group, round, pseudo, item_level}."""
    pool = {}
    seen = set()
    for folder in rounds:
        for path in sorted(glob.glob(os.path.join(MARKET, folder, "*.json"))):
            part = os.path.basename(path)[:-5]
            if part.startswith("summary") or (parts and part not in parts):
                continue
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for group, t in (data.get("templates") or {}).items():
                for i in (t.get("all_candidates") or []) + (t.get("best10") or []):
                    k = (part,) + listing_key(i)
                    if k in seen:
                        continue
                    seen.add(k)
                    it = gear_templates.listing(i, 0, 0)
                    price = price_chaos(i.get("price"), divine)
                    if price is None:
                        continue
                    pool.setdefault(part, []).append({"key": "|".join(str(x) for x in k), "part": part, "name": i["name"], "base": i["base"],
                                                      "text": it["text"], "price": price, "group": group, "round": folder,
                                                      "pseudo": i.get("pseudo", {}), "item_level": it["item_level"],
                                                      "defence": i.get("defence_shown") or {}})
    return pool


def market_rounds():
    return sorted(os.path.basename(p) for p in glob.glob(os.path.join(MARKET, "*")) if os.path.isdir(p))


# --- the advisor -------------------------------------------------------------------------------------------------------
class Advisor:
    def __init__(self, xml, name, build_id=None, slots=DEFAULT_SLOTS, lock=(), force=(), budget=0.0, floors=None, profile=None, pool=None,
                 strip=False, focus="balanced", dps="auto", top=3, divine=None, allow_lightning=False, prefer_base=None):
        """profile: the build-around unique's name, 'none' for no profile, None to take the worn unique that has one.
        force: slots opened even when they hold a unique or a negative-lightning ring. allow_lightning: with a profile that
        avoids lightning resistance, try such candidates (penalised) instead of leaving them out."""
        self.allow_lightning = allow_lightning
        self.excluded = {}  # slot -> number of pool listings left out for their lightning / all-resistance lines
        # armour pieces: the base kind to prefer ("armour" | "evasion" | "energy_shield" | None): --prefer-base, else the
        # profile's armourBases (Doryani: Str = armour); a listing counts when its shown defence includes that kind (pure
        # or hybrid bases); when no listing of a slot has it, every listing is tried (the report says so)
        self.prefer_base = prefer_base
        self.prefer_fallback = {}  # slot -> True when the preferred base kind had no listing there
        self.xml, self.name, self.build_id = xml, name, build_id
        self.worn = worn_items(xml)
        self.around, self.profile = profile_for(self.worn, profile)
        self.floors = {"life": 0, "armour": 0, "fire": 75, "cold": 75, "chaos": 0, **(floors or {})}
        self.budget = float(budget)
        self.weight = generate.FOCUS[focus]
        self.focus = focus
        self.dps_kind = dps
        self.top = top
        self.strip = strip
        self.divine = divine
        self.pool = pool or {}
        self.avoid = (self.profile or {}).get("avoidLines")
        self.ignored = set((self.profile or {}).get("ignoreResistPenalty", []))
        if self.prefer_base is None and self.profile and self.profile.get("armourBases"):
            self.prefer_base = BASE_KIND.get(self.profile["armourBases"])
        if self.prefer_base == "any":
            self.prefer_base = None
        self.lock = set(lock)
        self.taken_as = {}  # element -> (slot, line) of a worn locked item converting 100% of its hits to another element
        self.force = set(force)
        self.open = []
        self.locked_why = {}
        for slot in slots:
            if slot not in SLOT_PART:
                raise SystemExit(f"unknown slot {slot!r}; this tool fills {', '.join(SLOT_PART)}")
            it = self.worn.get(slot)
            if slot in self.lock:
                self.locked_why[slot] = "locked by request"
            elif it and it["rarity"] in ("UNIQUE", "RELIC") and slot not in self.force:
                self.locked_why[slot] = f"unique ({it['title']})"
            elif it and self.profile and slot not in self.force and NEGATIVE_LIGHTNING.search(it["text"]):
                self.locked_why[slot] = f"negative lightning resistance ({it['title']}: the point of {self.around})"
            elif it and self.profile and slot not in self.force and it["base"] in KALANDRA_RINGS:
                self.locked_why[slot] = f"Kalandra ring ({it['title']}, {it['base']}: the build's own reflected ring)"
            elif SLOT_PART[slot] not in self.pool:
                self.locked_why[slot] = f"no market pool for {SLOT_PART[slot]}"
            else:
                self.open.append(slot)
        for slot, it in self.worn.items():
            if slot in self.open:
                continue  # an open slot's item may go: its conversion cannot be counted on (the report says so)
            for line in it["text"].splitlines():
                m = TAKEN_AS.match(line)
                if m:
                    for el in (m.group(1), m.group(2)):
                        if el and el != m.group(3):
                            self.taken_as[el] = (slot, line)
                            self.ignored.add(el + "Resist")
        self.state0 = [{"type": "item_remove", "slot": s} for s in self.open if strip and s in self.worn]
        self.picks = {}        # slot -> candidate
        self.tries = 0
        self.history = []
        self.settings = library.get_settings(build_id) if build_id else {}

    # --- PoB -----------------------------------------------------------------------------------------------------------
    def params(self):
        p = {"xml": self.xml, "name": self.name, "infer": True, "inferCharges": True}
        if self.settings:
            library.apply_settings(p, self.settings)
            p.pop("changes", None)
        return p

    def measure(self, state, candidates):
        """PoB's results for every candidate over state (chunks of CHUNK). When PoB fails on a whole chunk (an item text it
        cannot read breaks the request, not just its candidate), the chunk is retried one by one and the failing
        candidates come back as {"error": ...}."""
        out = []
        for i in range(0, len(candidates), CHUNK):
            chunk = candidates[i:i + CHUNK]
            params = dict(self.params(), changes=list(self.settings.get("changes") or []) + list(state))
            try:
                out.extend(WORKER.call("try", dict(params, candidates=chunk)))
            except WorkerError as e:
                if len(chunk) == 1:
                    raise
                for c in chunk:
                    try:
                        out.extend(WORKER.call("try", dict(params, candidates=[c])))
                    except WorkerError as e1:
                        out.append({"error": str(e1)})
                        self.__dict__.setdefault("unreadable", []).append((c, str(e1)))
            self.tries += len(chunk)
        return out

    def metrics(self, state):
        r = self.measure(state, [[]])[0]
        if "metrics" not in r:
            raise SystemExit(f"PoB could not calculate the build: {r.get('error')}")
        return r["metrics"]

    # --- score ---------------------------------------------------------------------------------------------------------
    def dps(self, m):
        if self.dps_kind == "minion" or (self.dps_kind == "auto" and (m.get("minionDPS") or 0) > (m.get("playerDPS") or 0)):
            return m.get("minionDPS") or 0
        return m.get("playerDPS") or 0

    def penalty(self, m):
        p = 0.0
        f = self.floors
        for res, floor in (("FireResist", f["fire"]), ("ColdResist", f["cold"]), ("LightningResist", 75)):
            if res not in self.ignored:
                p += max(0, floor - (m.get(res) or 0)) * RESIST_FLOOR_PENALTY
        if m.get("ChaosMaximumHitTaken") and "ChaosResist" not in self.ignored:
            chaos = m.get("ChaosResist") or 0
            p += max(0, CHAOS_TARGET - chaos) * CHAOS_PENALTY + max(0, f["chaos"] - chaos) * RESIST_FLOOR_PENALTY
        p += max(0, f["life"] - generate.pool(m)) * LIFE_FLOOR_PENALTY
        p += max(0, f["armour"] - (m.get("Armour") or 0)) * ARMOUR_FLOOR_PENALTY
        p += (m.get("attributeShortfall") or 0) * 0.02
        p += generate.unsustainable(m)
        if (m.get("ManaUnreserved") if m.get("ManaUnreserved") is not None else 0) < 0:
            p += 5
        if (m.get("LifeUnreserved") if m.get("LifeUnreserved") is not None else 1) < 1:
            p += 5
        return p

    def lightning_of(self, cand):
        """The lightning (and all-elemental) resistance a candidate adds, when the profile avoids it; 0 otherwise."""
        return generate.line_total(cand["text"], self.avoid) if self.avoid else 0

    def score(self, m, cand=None, extra=()):
        s = math.log(max(self.dps(m), 1)) + self.weight * generate.Generator.defence(None, m) - self.penalty(m)
        for c in ([cand] if cand else []) + list(extra):
            s -= max(0, self.lightning_of(c)) * LIGHTNING_PENALTY
        return s

    def floors_met(self, m):
        f = self.floors
        out = {"life": generate.pool(m) >= f["life"], "armour": (m.get("Armour") or 0) >= f["armour"],
               "chaos": not m.get("ChaosMaximumHitTaken") or (m.get("ChaosResist") or 0) >= f["chaos"]}
        for el, key, floor in (("fire", "FireResist", f["fire"]), ("cold", "ColdResist", f["cold"]), ("lightning", "LightningResist", 75)):
            if key in self.ignored:
                out[el] = "n/a"  # Doryani's lightning, or an element whose hits are taken as another (taken_as)
            else:
                out[el] = (m.get(key) or 0) >= floor
        return out

    # --- search --------------------------------------------------------------------------------------------------------
    def spent(self, picks=None):
        return sum(c["price"] for c in (picks if picks is not None else self.picks).values())

    def state(self, picks=None):
        picks = self.picks if picks is None else picks
        return self.state0 + [{"type": "item_equip", "slot": s, "raw": c["text"]} for s, c in picks.items()]

    def candidates(self, slot, picks, limit):
        """The pool listings slot may take: within limit chaos, not the listing the other ring wears."""
        taken = {c["key"] for s, c in picks.items() if s != slot}
        cands = [c for c in self.pool.get(SLOT_PART[slot], []) if c["price"] <= limit + 1e-9 and c["key"] not in taken]
        if self.avoid and not self.allow_lightning:
            kept = [c for c in cands if self.lightning_of(c) <= 0]
            self.excluded[slot] = len(cands) - len(kept)
            cands = kept
        if self.prefer_base and slot in ARMOUR_SLOTS:
            kept = [c for c in cands if (c.get("defence") or {}).get(DEFENCE_SHOWN[self.prefer_base])]
            self.prefer_fallback[slot] = not kept
            cands = kept or cands
        return cands

    def rank(self, slot, picks, limit):
        """[(score, candidate, metrics)] of every candidate of slot worn over picks (the slot's own pick removed),
        best first."""
        base = {s: c for s, c in picks.items() if s != slot}
        cands = self.candidates(slot, base, limit)
        if not cands:
            return []
        res = self.measure(self.state(base), [[{"type": "item_equip", "slot": slot, "raw": c["text"]}] for c in cands])
        others = list(base.values())
        ranked = []
        for c, r in zip(cands, res):
            if "metrics" in r:
                ranked.append((self.score(r["metrics"], c, others), c, r["metrics"]))
        ranked.sort(key=lambda x: -x[0])
        return ranked

    def run(self):
        started = time.time()
        self.before = self.metrics(self.state0)
        self.author = self.before if not self.state0 else self.metrics([])
        self.score_before = self.score(self.before)
        log(f"{self.name}: {len(self.open)} open slot(s) {', '.join(self.open) or '-'}; budget {self.budget:g}c"
            + (f"; built around {self.around}" if self.around else "") + f"; floors {self.floors}")
        for s, why in self.locked_why.items():
            log(f"  locked {s}: {why}")
        current = self.score_before
        # greedy fill
        for slot in self.open:
            ranked = self.rank(slot, self.picks, self.budget - self.spent())
            if not ranked:
                log(f"  [{slot}] nothing in the pool fits the remaining {self.budget - self.spent():g}c")
                continue
            sc, c, m = ranked[0]
            # an empty slot (nothing worn, or emptied by --strip) takes the best listing regardless; a worn item is only
            # replaced when the score rises
            if sc > current + generate.TIE or self.strip or slot not in self.worn:
                self.picks[slot] = c
                self.history.append({"step": "fill", "slot": slot, "item": c["name"], "price": c["price"], "score": sc, "gain": sc - current})
                log(f"  [{slot}] {c['name']} ({c['base']}, {c['price']:g}c, {c['group']} {c['round']}) -> DPS {self.dps(m):,.0f}, "
                    f"life {m.get('Life')}, armour {m.get('Armour')}, res {m.get('FireResist')}/{m.get('ColdResist')}/{m.get('LightningResist')}/{m.get('ChaosResist')}, "
                    f"score {sc:.3f} ({sc - current:+.3f}); spent {self.spent():g}c")
                current = sc
            else:
                log(f"  [{slot}] the build's own item stays (best listing {c['name']} {sc - current:+.3f})")
        # swap passes
        for p in range(SWAP_PASSES):
            best = None
            for slot in self.open:
                limit = self.budget - self.spent() + (self.picks[slot]["price"] if slot in self.picks else 0)
                ranked = self.rank(slot, self.picks, limit)
                if ranked and (slot not in self.picks or ranked[0][1]["key"] != self.picks[slot]["key"]) and ranked[0][0] > current + generate.TIE:
                    if best is None or ranked[0][0] > best[0]:
                        best = (ranked[0][0], slot, ranked[0][1], ranked[0][2])
            if not best:
                break
            sc, slot, c, m = best
            was = self.picks.get(slot)
            self.picks[slot] = c
            self.history.append({"step": f"swap {p + 1}", "slot": slot, "item": c["name"], "price": c["price"], "score": sc, "gain": sc - current,
                                 "replaced": was["name"] if was else None})
            log(f"  [swap {p + 1}] {slot}: {was['name'] if was else '(own item)'} -> {c['name']} ({c['price']:g}c), score {sc:.3f} ({sc - current:+.3f}); spent {self.spent():g}c")
            current = sc
        self.after = self.metrics(self.state())
        self.score_after = self.score(self.after, extra=list(self.picks.values()))
        # the alternatives per slot, measured on the finished gear
        self.alternatives = {}
        for slot in self.open:
            limit = self.budget - self.spent() + (self.picks[slot]["price"] if slot in self.picks else 0)
            ranked = self.rank(slot, self.picks, limit)
            self.alternatives[slot] = [{"name": c["name"], "base": c["base"], "price": c["price"], "group": c["group"], "round": c["round"],
                                        "lightning": self.lightning_of(c), "score": sc, "chosen": slot in self.picks and self.picks[slot]["key"] == c["key"],
                                        "metrics": self.summary(m), "text": c["text"]} for sc, c, m in ranked[:self.top]]
        self.elapsed = time.time() - started
        return self

    # --- output --------------------------------------------------------------------------------------------------------
    def summary(self, m):
        return {"dps": round(self.dps(m)), "life": m.get("Life"), "es": m.get("EnergyShield"), "armour": m.get("Armour"), "ehp": m.get("TotalEHP"),
                "fire": m.get("FireResist"), "cold": m.get("ColdResist"), "lightning": m.get("LightningResist"), "chaos": m.get("ChaosResist"),
                "lightning_max_hit": m.get("LightningMaximumHitTaken"), "phys_max_hit": m.get("PhysicalMaximumHitTaken"),
                "fire_max_hit": m.get("FireMaximumHitTaken"), "cold_max_hit": m.get("ColdMaximumHitTaken"), "chaos_max_hit": m.get("ChaosMaximumHitTaken"),
                "attribute_shortfall": m.get("attributeShortfall"), "mana_unreserved": m.get("ManaUnreserved")}

    def result(self):
        return {"tool": "advise_gear", "version": 1, "build": self.name, "build_id": self.build_id, "date": datetime.date.today().isoformat(),
                "profile": self.around, "focus": self.focus, "budget_chaos": self.budget, "divine_in_chaos": self.divine, "floors": self.floors,
                "strip": self.strip, "open_slots": self.open, "locked": self.locked_why,
                "worn_before": {s: {"title": it["title"], "base": it["base"], "rarity": it["rarity"]} for s, it in self.worn.items() if s in SLOT_PART},
                "author": self.summary(self.author), "before": self.summary(self.before), "after": self.summary(self.after),
                "score_before": self.score_before, "score_after": self.score_after, "floors_met": self.floors_met(self.after),
                "resists_ignored": sorted(self.ignored), "taken_as": {el: {"slot": s, "line": l} for el, (s, l) in self.taken_as.items()},
                "taken_as_at_risk": {s: [l for l in it["text"].splitlines() if TAKEN_AS.match(l)] for s, it in self.worn.items()
                                     if s in self.open and any(TAKEN_AS.match(l) for l in it["text"].splitlines())},
                "picks": {s: {"name": c["name"], "base": c["base"], "price": c["price"], "group": c["group"], "round": c["round"],
                              "lightning": self.lightning_of(c), "item_level": c["item_level"], "text": c["text"]} for s, c in self.picks.items()},
                "spent_chaos": self.spent(), "alternatives": self.alternatives, "history": self.history, "tries": self.tries,
                "allow_lightning": self.allow_lightning, "excluded_lightning": self.excluded,
                "prefer_base": self.prefer_base, "prefer_base_fallback": sorted(s for s, f in self.prefer_fallback.items() if f),
                "minutes": round(self.elapsed / 60, 1), "pool": {p: len(v) for p, v in self.pool.items()},
                "not_done": ["the passive tree, the gems and the Config are not touched",
                             "slots without a market pool (weapons, shields, flasks, jewels) are not advised",
                             "prices are the listings' asking prices on the day of the pool; the seller is not recorded",
                             "the search is greedy with swap passes, not exhaustive; the budget is a cap, not a target"]}

    def report(self):
        r = self.result()
        f = lambda x, d=0: "-" if x is None else (f"{x:,.{d}f}" if isinstance(x, (int, float)) else str(x))
        rows = [("author's items", r["author"])] + ([("open slots emptied", r["before"])] if self.strip else [("as given", r["before"])]) + [("advised", r["after"])]
        lines = [f"# Gear advice: {self.name}", "",
                 f"Date {r['date']}; budget {self.budget:g}c" + (f" ({self.budget / self.divine:.1f} Divine at {self.divine:g}c)" if self.divine else "")
                 + f"; focus {self.focus}; floors life {self.floors['life']}, armour {self.floors['armour']}, fire {self.floors['fire']}, cold {self.floors['cold']}, chaos {self.floors['chaos']}"
                 + (f"; built around {self.around} (lightning resistance ignored; listings with +lightning / +all-resistance lines "
                    + ("tried with a penalty" if self.allow_lightning else "left out: " + ", ".join(f"{s} {n}" for s, n in self.excluded.items())) + ")" if self.around else "") + ".",
                 f"Open slots: {', '.join(self.open) or '-'}. Locked: " + ("; ".join(f"{s} ({w})" for s, w in self.locked_why.items()) or "-") + "."
                 + (f" Armour pieces prefer {self.prefer_base} bases (pure or hybrid)" + (", none listed for " + ", ".join(r["prefer_base_fallback"]) + " so every base was tried there" if r["prefer_base_fallback"] else "") + "." if self.prefer_base else ""),
                 f"Pool: " + ", ".join(f"{p} {n}" for p, n in r["pool"].items()) + f". {self.tries} PoB calculations, {r['minutes']} min.", "",
                 "## Before / after", "",
                 "| | DPS | Life (+ES) | Armour | EHP | Fire / Cold / Lightning / Chaos | Lightning max hit | Phys max hit | Score |", "|---|---|---|---|---|---|---|---|---|"]
        for label, m in rows:
            sc = {"author's items": self.score(self.author), "open slots emptied": self.score_before, "as given": self.score_before, "advised": self.score_after}[label]
            lines.append(f"| {label} | {f(m['dps'])} | {f(m['life'])}" + (f" (+{f(m['es'])})" if m.get("es") else "") + f" | {f(m['armour'])} | {f(m['ehp'])} | "
                         f"{f(m['fire'])} / {f(m['cold'])} / {f(m['lightning'])} / {f(m['chaos'])} | {f(m['lightning_max_hit'])} | {f(m['phys_max_hit'])} | {sc:.3f} |")
        met = r["floors_met"]
        lines += ["", "Floors: " + ", ".join(f"{k} {v if v == 'n/a' else ('ok' if v else 'MISSED')}" for k, v in met.items()) + "."]
        for el, (slot, line) in self.taken_as.items():
            lines.append(f"- {el} hits are taken as another element ({slot}: \"{line}\"), so the {el.lower()} resistance floor is not asked; "
                         f"the resistance they land on must hold instead.")
        for slot, ls in r["taken_as_at_risk"].items():
            lines.append(f"- NOTE: the open slot {slot} carries \"{ls[0]}\"; a replacement loses that conversion, so the penalty counts the "
                         f"converted element's own resistance again (compare with a run that locks {slot}).")
        lines += ["",
                  f"## Picks ({self.spent():g}c of {self.budget:g}c)", "", "| Slot | Was | Pick | Base | Price | Group (round) | Lightning on it |", "|---|---|---|---|---|---|---|"]
        for s in self.open:
            was = self.worn.get(s, {}).get("title") or "(empty)"
            c = self.picks.get(s)
            if c:
                lines.append(f"| {s} | {was} | {c['name']} | {c['base']} | {c['price']:g}c | {c['group']} ({c['round']}) | {self.lightning_of(c) or '-'} |")
            else:
                lines.append(f"| {s} | {was} | (kept) | | | | |")
        lines += ["", f"## Alternatives per slot (top {self.top}, measured on the advised gear)", ""]
        for s in self.open:
            lines += [f"### {s}", "", "| # | Item | Price | DPS | Life | Armour | Fire / Cold / Lightning / Chaos | Lightning max hit | Score |", "|---|---|---|---|---|---|---|---|---|"]
            for i, a in enumerate(self.alternatives.get(s, []), 1):
                m = a["metrics"]
                lines.append(f"| {i}{' *' if a['chosen'] else ''} | {a['name']} ({a['base']}, {a['group']} {a['round']}) | {a['price']:g}c | {f(m['dps'])} | {f(m['life'])} | {f(m['armour'])} | "
                             f"{f(m['fire'])} / {f(m['cold'])} / {f(m['lightning'])} / {f(m['chaos'])} | {f(m['lightning_max_hit'])} | {a['score']:.3f} |")
            lines.append("")
        lines += ["## Item text (paste into PoB)", ""]
        for s, c in self.picks.items():
            lines += [f"### {s}: {c['name']} ({c['price']:g}c)", "", "```", c["text"], "```", ""]
        lines += ["## Not done", ""] + [f"- {x}" for x in r["not_done"]]
        return "\n".join(lines) + "\n"


def parse_budget(text, divine):
    text = str(text).strip().lower()
    if text.endswith("d"):
        return float(text[:-1]) * divine
    return float(text.rstrip("c"))


def parse_floors(text):
    out = {}
    for part in (text or "").split(","):
        if part.strip():
            k, _, v = part.partition("=")
            out[k.strip()] = float(v)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("build", help="library id prefix / name, or a .xml path")
    ap.add_argument("--slots", default=",".join(DEFAULT_SLOTS), help="slots that may change (comma list); the others are locked")
    ap.add_argument("--lock", default="", help="slots to keep even if named in --slots")
    ap.add_argument("--force", default="", help="slots to open even when they hold a unique or a negative-lightning ring")
    ap.add_argument("--budget", default="5d", help="total budget: 5d (Divine) or 600c (chaos)")
    ap.add_argument("--floors", default="", help="life=4500,armour=15000,fire=75,cold=75,chaos=0")
    ap.add_argument("--profile", default=None, help="build-around unique, or 'none' (default: the worn unique with a profile)")
    ap.add_argument("--pools", default="", help="market rounds to use (comma list of folders; default: every round)")
    ap.add_argument("--divine", type=float, default=None, help="chaos per Divine (default: tools/data/gem_prices.json)")
    ap.add_argument("--strip", action="store_true", help="empty the open slots first (rehearsal)")
    ap.add_argument("--allow-lightning", action="store_true", help="Doryani: try listings with +lightning / +all-res lines (penalised) instead of leaving them out")
    ap.add_argument("--prefer-base", choices=["armour", "evasion", "energy_shield", "any"], default=None,
                    help="base kind the armour pieces should have (pure or hybrid); default: the profile's (Doryani: armour), else any")
    ap.add_argument("--focus", choices=list(generate.FOCUS), default="balanced")
    ap.add_argument("--dps", choices=["auto", "player", "minion"], default="auto")
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--out", default=OUT_DIR)
    ap.add_argument("--name", default=None)
    a = ap.parse_args(argv)
    divine = a.divine or (generate.gem_prices.load().get("divine_in_chaos") or 120.0)
    xml, name, build_id = library.resolve(a.build)
    name = a.name or name
    rounds = [r for r in a.pools.split(",") if r] or market_rounds()
    slots = [s.strip() for s in a.slots.split(",") if s.strip()]
    pool = load_pool(rounds, divine, parts={SLOT_PART[s] for s in slots if s in SLOT_PART})
    split = lambda t: [s.strip() for s in t.split(",") if s.strip()]
    adv = Advisor(xml, name, build_id, slots=slots, lock=split(a.lock), force=split(a.force), budget=parse_budget(a.budget, divine),
                  floors=parse_floors(a.floors), profile=a.profile, pool=pool, strip=a.strip, focus=a.focus, dps=a.dps, top=a.top, divine=divine,
                  allow_lightning=a.allow_lightning, prefer_base=a.prefer_base)
    adv.run()
    os.makedirs(a.out, exist_ok=True)
    safe = re.sub(r"[^\w.-]+", "_", name)
    tag = f"-{a.budget}" + ("-strip" if a.strip else "")
    with open(os.path.join(a.out, safe + tag + ".json"), "w", encoding="utf-8") as fh:
        json.dump(adv.result(), fh, ensure_ascii=False, indent=1)
    with open(os.path.join(a.out, safe + tag + ".md"), "w", encoding="utf-8") as fh:
        fh.write(adv.report())
    print(adv.report())
    print(f"written to {os.path.join(a.out, safe + tag)}.md / .json", file=sys.stderr)
    return adv


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
