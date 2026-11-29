"""tools/trade_api.py: the query carries the 'not' group on lightning resistance and the price range; the rate-limit
headers are followed (wait for the period near a limit, the restriction or Retry-After when hit, a 429 waits); a
Cloudflare answer stops the run; sellers never reach the saved file; a fetched listing becomes the pool record that
tools/advise_gear.py reads. The site is replaced by fake responses."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import advise_gear  # noqa: E402
import trade_api  # noqa: E402

FETCHED = {"id": "abc", "listing": {"method": "psapi", "indexed": "2026-11-29T10:00:00Z",
                                    "stash": {"name": "~price 5 chaos", "x": 1, "y": 2},
                                    "whisper": "@SellerChar Hi, I would like to buy your Rune Medallion",
                                    "account": {"name": "SellerAccount#1234", "lastCharacterName": "SellerChar", "online": {"league": "Covens"}},
                                    "price": {"type": "~price", "amount": 5, "currency": "chaos"}},
           "item": {"verified": True, "name": "Rune Medallion", "typeLine": "Onyx Amulet", "baseType": "Onyx Amulet", "ilvl": 85,
                    "identified": True, "frameType": 2, "note": "~price 5 chaos",
                    "properties": [{"name": "Quality", "values": [["+20%", 1]], "displayMode": 0}],
                    "requirements": [{"name": "Level", "values": [["64", 0]]}],
                    "implicitMods": ["+16 to all Attributes"],
                    "explicitMods": ["+1 to Level of all Skill Gems", "+72 to maximum Life", "+38% to Fire Resistance", "Adds 10 to 30 Lightning Damage to Attacks"],
                    "craftedMods": [{"description": "+20% to Cold Resistance", "domain": "crafted", "hash": "stat.crafted.stat_4220027924",
                                     "mods": [{"name": "of Craft", "tier": "R1", "level": 60, "magnitudes": [{"min": "16", "max": "20"}]}]}],
                    "pseudoMods": ["+72 total maximum Life"],
                    "extended": {"mods": {"explicit": [{"name": "Paragon's"}]}, "hashes": {"explicit": [["explicit.stat_4283407333", [0]]]}}}}


def headers(rules, limit, state, retry=None, policy="trade-search-request-limit"):
    h = {"X-Rate-Limit-Policy": policy, "X-Rate-Limit-Rules": rules, f"X-Rate-Limit-{rules}": limit, f"X-Rate-Limit-{rules}-State": state}
    if retry:
        h["Retry-After"] = str(retry)
    return h


class Query(unittest.TestCase):
    def test_not_group_and_price_range(self):
        th, lo, hi = trade_api.parse_terms(["life=50", "plusall=1", "min=247", "max=1230"])
        q = trade_api.query("amulet", th, lo, hi)
        self.assertEqual(q["status"], {"option": "onlineleague"})
        self.assertEqual(q["stats"][0], {"type": "and", "filters": [{"id": "pseudo.pseudo_total_life", "value": {"min": 50}},
                                                                  {"id": "explicit.stat_4283407333", "value": {"min": 1}}]})
        self.assertEqual(q["stats"][1], {"type": "not", "filters": [{"id": "pseudo.pseudo_total_lightning_resistance"}]})
        tf = q["filters"]["trade_filters"]["filters"]
        self.assertEqual(tf["price"], {"min": 247, "max": 1230, "option": "chaos"})
        self.assertEqual(tf["sale_type"], {"option": "priced"})
        self.assertEqual(q["filters"]["type_filters"]["filters"]["category"], {"option": "accessory.amulet"})
        self.assertTrue(trade_api.search_url(q).startswith("https://www.pathofexile.com/trade/search/Covens/"))

    def test_lightning_allowed_drops_the_not_group(self):
        q = trade_api.query("ring", {"life": 50}, exclude_lightning=False)
        self.assertEqual([g["type"] for g in q["stats"]], ["and"])
        self.assertNotIn("min", q["filters"]["trade_filters"]["filters"]["price"])

    def test_unknown_key_rejected(self):
        with self.assertRaises(SystemExit):
            trade_api.parse_terms(["lief=50"])

    def test_js_carries_query_and_no_contact(self):
        code = trade_api.js(trade_api.query("helmet", {"life": 60, "aoe": 1}), "Covens", 50)
        self.assertIn("/api/trade/search/", code)
        self.assertIn("/api/trade/fetch/", code)
        self.assertIn('"explicit.stat_2551600084"', code)
        self.assertIn('"type":"not"', code)
        self.assertNotIn("@", code)             # no e-mail, no whisper
        self.assertNotIn("account", trade_api.KEEP_ITEM + trade_api.KEEP_LISTING)   # the allowlists never name the seller
        self.assertNotIn("whisper", trade_api.KEEP_ITEM + trade_api.KEEP_LISTING)
        self.assertNotIn("note", trade_api.KEEP_ITEM)
        self.assertIn("cloudflare", code)
        self.assertIn("429", code)
        self.assertIn("retry-after", code)
        self.assertEqual(trade_api.js_call({"a": 1}), 'await window.__tradeRun({"a":1})')
        self.assertIn("window.__tradeRun = async", trade_api.js_define())
        self.assertIn("10 * 1000", trade_api.js_define())    # the 10 s gap between searches


class RateLimits(unittest.TestCase):
    def test_free(self):
        rl = trade_api.RateLimit.from_headers(headers("Ip", "8:10:60,15:60:120", "1:10:0,3:60:0"))
        self.assertEqual(rl.wait(), 0)
        self.assertIn("Ip 1/8 per 10s", rl.describe())

    def test_near_a_window_waits_its_period(self):
        rl = trade_api.RateLimit.from_headers(headers("Ip", "8:10:60,15:60:120", "7:10:0,3:60:0"))
        self.assertEqual(rl.wait(), 10)
        rl = trade_api.RateLimit.from_headers(headers("Ip", "8:10:60,15:60:120", "2:10:0,14:60:0"))
        self.assertEqual(rl.wait(), 60)

    def test_active_restriction_and_retry_after(self):
        rl = trade_api.RateLimit.from_headers(headers("Ip", "8:10:60", "9:10:60", retry=60), status=429)
        self.assertEqual(rl.wait(), 60)
        rl = trade_api.RateLimit.from_headers(headers("Ip", "8:10:60", "9:10:0", retry=12), status=429)
        self.assertEqual(rl.wait(), 12)
        rl = trade_api.RateLimit({}, status=429)
        self.assertEqual(rl.wait(), 10)

    def test_two_rules(self):
        h = headers("Account,Ip", "", "")
        h.update({"X-Rate-Limit-Account": "3:5:60", "X-Rate-Limit-Account-State": "2:5:0", "X-Rate-Limit-Ip": "8:10:60", "X-Rate-Limit-Ip-State": "1:10:0"})
        del h["X-Rate-Limit-Account,Ip"], h["X-Rate-Limit-Account,Ip-State"]
        rl = trade_api.RateLimit.from_headers(h)
        self.assertEqual(rl.wait(), 5)

    def test_wait_after_a_run(self):
        result = {"log": [{"label": "search", "status": 200, "policy": "p", "rules": [{"rule": "Ip", "limit": "8:10:60", "state": "7:10:0"}]},
                          {"label": "fetch 1", "status": 200, "policy": "f", "rules": [{"rule": "Ip", "limit": "12:4:10", "state": "2:4:0"}]}]}
        self.assertEqual(trade_api.wait_after(result), 10)
        self.assertEqual(trade_api.wait_after({"log": [], "cloudflare": True}), -1)


class Listings(unittest.TestCase):
    def test_strip_keeps_no_seller(self):
        e = trade_api.strip(FETCHED)
        self.assertEqual(set(e["listing"]), {"indexed", "price"})
        self.assertNotIn("note", e["item"])
        self.assertNotIn("extended", e["item"])
        self.assertNotIn("Seller", json.dumps(e))

    def test_record(self):
        r = trade_api.record(FETCHED, "plusall")
        self.assertEqual((r["name"], r["base"], r["item_level"]), ("Rune Medallion", "Onyx Amulet", 85))
        self.assertEqual(r["properties"]["Quality"], "+20%")
        self.assertEqual([m["type"] for m in r["mods"]], ["implicit", "explicit", "explicit", "explicit", "explicit", "crafted"])
        self.assertEqual(r["pseudo"]["life"], 72)
        self.assertEqual(r["pseudo"]["fire_res"], 38)
        self.assertEqual(r["pseudo"]["cold_res"], 20)     # the crafted line counts, no pseudo line was searched for it
        self.assertEqual(r["pseudo"]["lightning_res"], 0)
        self.assertEqual(r["lightning_lines"], [])         # flat lightning damage is not lightning resistance
        self.assertEqual(r["price"], {"amount": 5.0, "currency": "Chaos Orb"})
        self.assertEqual(r["key_value"], 1)
        self.assertEqual(r["score"], 72 + 38 + 20 + 100)
        self.assertEqual(trade_api.record(FETCHED, "lightatk")["key_value"], 20)   # average of 10-30
        text = advise_gear.gear_templates.listing(r, 1, 1)["text"]
        self.assertIn("Rarity: RARE\nRune Medallion\nOnyx Amulet\nQuality: 20\nItem Level: 85\nImplicits: 1\n+16 to all Attributes\n+1 to Level of all Skill Gems", text)
        self.assertIn("{crafted}+20% to Cold Resistance", text)
        self.assertEqual(r["mods"][-1], {"type": "crafted", "text": "+20% to Cold Resistance", "tier": "R1", "hash": "stat.crafted.stat_4220027924"})

    def test_record_divine_price_and_magic_item(self):
        e = json.loads(json.dumps(FETCHED))
        e["listing"]["price"] = {"amount": 1.5, "currency": "divine"}
        e["item"].update(name="", typeLine="Paragon's Onyx Amulet of the Lynx", frameType=1, explicitMods=["+1 to Level of all Skill Gems", "+45% to Lightning Resistance"])
        r = trade_api.record(e, "plusall")
        self.assertEqual(r["price"], {"amount": 1.5, "currency": "Divine Orb"})
        self.assertEqual((r["name"], r["base"]), ("Paragon's Onyx Amulet of the Lynx", ""))
        self.assertEqual(r["lightning_lines"], ["+45% to Lightning Resistance"])
        self.assertTrue(advise_gear.gear_templates.listing(r, 1, 1)["text"].startswith("Rarity: MAGIC\nParagon's Onyx Amulet of the Lynx\n"))


class SaveAndPool(unittest.TestCase):
    def result(self, listings, total=None, error=None, cf=False):
        q = trade_api.query("amulet", {"life": 50, "plusall": 1}, 0, 246)
        return {"league": "Covens", "query": q, "searched_at": "2026-11-29T20:01:02", "status": 200, "cloudflare": cf, "search_id": "xyz",
                "total": total if total is not None else len(listings), "listings": listings, "seconds": 7.5, "error": error,
                "log": [{"t": 0.4, "label": "search", "status": 200, "policy": "trade-search-request-limit", "rules": [{"rule": "Ip", "limit": "8:10:60", "state": "1:10:0"}]},
                        {"t": 1.1, "label": "fetch 1", "status": 200, "policy": "trade-fetch-request-limit", "rules": [{"rule": "Ip", "limit": "12:4:10", "state": "1:4:0"}]}]}

    def test_save_and_pool(self):
        other = json.loads(json.dumps(FETCHED))
        other["item"].update(name="Storm Collar", explicitMods=["+1 to Level of all Skill Gems", "+90 to maximum Life", "+30% to Lightning Resistance"])
        cheap = json.loads(json.dumps(FETCHED))
        cheap["item"].update(name="Dusk Gorget", explicitMods=["+1 to Level of all Skill Gems", "+60 to maximum Life"])
        cheap["listing"]["price"] = {"type": "~price", "amount": 3, "currency": "chaos"}
        with tempfile.TemporaryDirectory() as tmp:
            raw, out = os.path.join(tmp, "raw"), os.path.join(tmp, "market", "2026-11-29-rF")
            meta = trade_api.save(self.result([FETCHED, other, cheap, FETCHED], total=57), raw, "amulet-plusall-2d", "amulet", "plusall", "F", note="first 50")
            self.assertEqual((meta["matched"], meta["taken"], meta["requests"]), (57, 4, 2))
            self.assertEqual(meta["thresholds"], {"pseudo_total_life": 50, "stat_4283407333": 1, "pseudo_total_lightning_resistance": "none (not group)"})
            self.assertEqual(meta["price_filter"], {"max": 246, "option": "chaos"})
            self.assertEqual(meta["time"], "20:01")
            with open(os.path.join(raw, "amulet-plusall-2d.jsonl"), encoding="utf-8") as f:
                saved = f.read()
            self.assertNotIn("Seller", saved)
            self.assertNotIn("whisper", saved)
            self.assertNotIn("stash", saved)
            # a second price tier of the same variant joins the same pool; another round is left out
            trade_api.save(self.result([cheap]), raw, "amulet-plusall-10d", "amulet", "plusall", "F")
            trade_api.save(self.result([other]), raw, "amulet-old", "amulet", "plusall", "E")
            s = trade_api.build_pool(raw, out, "F", "2026-11-29", divine=123.0)
            self.assertEqual(s["parts"]["amulet"]["plusall"]["searches"], 2)
            self.assertEqual(s["parts"]["amulet"]["plusall"]["candidates"], 2)   # Storm Collar (lightning) left out, duplicates merged
            with open(os.path.join(out, "amulet.json"), encoding="utf-8") as f:
                data = json.load(f)
            t = data["templates"]["plusall"]
            self.assertEqual([i["name"] for i in t["best10"]], ["Rune Medallion", "Dusk Gorget"])
            self.assertEqual(t["matched_total"], 58)
            self.assertTrue(os.path.exists(os.path.join(out, "summary.md")))
            # advise_gear reads the pool
            old = advise_gear.MARKET
            try:
                advise_gear.MARKET = os.path.join(tmp, "market")
                pool = advise_gear.load_pool(["2026-11-29-rF"], 123.0)
            finally:
                advise_gear.MARKET = old
            self.assertEqual(sorted(c["name"] for c in pool["amulet"]), ["Dusk Gorget", "Rune Medallion"])
            self.assertEqual({c["price"] for c in pool["amulet"]}, {3.0, 5.0})
            self.assertEqual(trade_api.wait_after(self.result([])), 0)

    def test_cloudflare_result_saved_as_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = trade_api.save(self.result([], error="cloudflare", cf=True), tmp, "x", "amulet", "plusall", "F")
            self.assertEqual((meta["taken"], meta["error"]), (0, "cloudflare"))
            self.assertEqual(trade_api.wait_after(self.result([], cf=True)), -1)


if __name__ == "__main__":
    unittest.main()
