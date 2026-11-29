"""Gem prices for the generator (v30): tools/data/gem_prices.json.

    python tools/gem_prices.py build       rebuild the file from the private data repo's latest inputs/gems/<date>/gem_prices.json
    python tools/gem_prices.py show [cap]  print the drop-only gems and the level the basic tier (cap chaos) can afford

Rule (阿準, tools/TASKS.zh-TW.md T14 point 1, 2026-11-29): gems a vendor sells (every ordinary active and support gem, the
transfigured ones too) are free - a player buys them from Lilly and levels them to 20 - so they count as level 20, quality 0,
no price, and the per-gem cap does not apply. The cap applies only to drop-only gems: Awakened gems, Empower / Enlighten /
Enhance, the Greater supports, Eclipse, Invert the Rules and the like - every gem whose natural maximum level is below 20
(PoB's gem data). At the basic tier (10c items) such a gem costs at most GEM_CAP chaos, and the highest level within the cap is
used (Empower 1 at 9c, not Empower 3 at 100c). An Awakened gem with no price in the table is "unknown", not "unbuyable" (poe.ninja
may have no data for it in this league); the basic tier excludes it either way. Quality is 0 everywhere (20 quality later).
The file keeps prices only (league, date, Divine rate) - never a seller.
"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import labdata  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "gem_prices.json")
SRC = os.path.join(labdata.DATA, "inputs", "gems")


def build():
    folders = sorted(glob.glob(os.path.join(SRC, "*", "gem_prices.json")))
    if not folders:
        raise SystemExit(f"no gem price table under {SRC}")
    src = folders[-1]
    with open(src, encoding="utf-8") as f:
        data = json.load(f)
    about = data["_about"]
    # uncorrupted variants only (a corrupted gem cannot be levelled or re-rolled); every quality kept, the generator uses 0
    variants = {}
    for r in data["gems"]:
        if r["corrupted"]:
            continue
        variants.setdefault(r["name"], {}).setdefault(str(r["quality"]), {})[str(r["level"])] = r["chaos"]
    out = {"_about": "Gem prices for the generator (v30), built by tools/gem_prices.py from the private data repo's poe.ninja table; "
                     "typical listed price in chaos per gem name / quality / level, uncorrupted only; no seller.",
           "league": about["league"], "date": about["date"], "time": about.get("time"), "divine_in_chaos": about["divine_in_chaos"],
           "source": about["source"], "variants": variants}
    with open(OUT, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    return out


def load():
    if not os.path.exists(OUT):
        return {"variants": {}, "league": "?", "date": "?", "divine_in_chaos": None}
    with open(OUT, encoding="utf-8") as f:
        return json.load(f)


def levels(table, name, quality=0):
    """{level: chaos} of a gem's uncorrupted listings at one quality (empty when the table has none)."""
    v = table.get("variants", {})
    g = v.get(name) or v.get(name + " Support") or {}  # PoB names supports without the " Support" suffix, the table with it
    return {int(k): c for k, c in (g.get(str(quality)) or {}).items()}


def plan(table, name, natural_max, cap, quality=0):
    """How the basic tier gets a gem: {"kind": "vendor", "level": 20, "chaos": 0} for a vendor gem (natural maximum 20);
    for a drop-only gem the highest level the table prices within cap, {"kind": "drop", "level", "chaos"}; or None with
    the reason in plan_reason() when nothing is affordable or no price is known."""
    if natural_max is None or natural_max >= 20:
        return {"kind": "vendor", "level": natural_max or 20, "chaos": 0.0}
    priced = levels(table, name, quality)
    ok = {lv: c for lv, c in priced.items() if c <= cap and lv <= natural_max}
    if not ok:
        return None
    lv = max(ok)
    return {"kind": "drop", "level": lv, "chaos": ok[lv]}


def plan_reason(table, name, natural_max, cap, quality=0):
    priced = levels(table, name, quality)
    if not priced:
        return "no price known"
    return f"over the cap (cheapest {min(priced.values()):g}c at level {min(priced, key=priced.get)})"


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    table = build() if cmd == "build" else load()
    cap = float(sys.argv[2]) if len(sys.argv) > 2 else 10.0
    print(f"{table.get('league')} {table.get('date')} {table.get('time') or ''}, Divine {table.get('divine_in_chaos')}c, "
          f"{len(table.get('variants', {}))} gems; drop-only gems (natural maximum below 20) and the level the cap {cap:g}c affords:")
    for name, qs in sorted(table.get("variants", {}).items()):
        lv = {int(k): v for k, v in (qs.get("0") or {}).items()}
        if not lv or max(lv) >= 20:
            continue
        p = plan(table, name, max(lv), cap)
        print(f"  {name}: " + ", ".join(f"L{k} {v:g}c" for k, v in sorted(lv.items())) + " -> " + (f"level {p['level']} ({p['chaos']:g}c)" if p else "excluded"))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
