"""tools/advise_gear.py (T16): locked slots never change, the budget is never exceeded, a candidate with lightning (or
all-elemental) resistance is never picked as resistance filler on a Doryani's Prototype build. Path of Building is
replaced by a small fake worker that reads life and resistances off the item text."""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import advise_gear  # noqa: E402

XML = """<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding><Build level="90" className="Templar" ascendClassName="Hierophant"/>
<Items activeItemSet="1">
<Item id="1">Rarity: UNIQUE
Doryani's Prototype
Saint's Hauberk
Item Level: 85
Nearby Enemies have Lightning Resistance equal to yours
</Item>
<Item id="2">Rarity: RARE
Own Helmet
Iron Hat
Item Level: 80
+60 to maximum Life
+30% to Fire Resistance
</Item>
<Item id="3">Rarity: RARE
Reflecting Ring
Manifold Ring
Item Level: 85
-130% to Lightning Resistance
+50 to maximum Life
</Item>
<Item id="4">Rarity: RARE
Own Gloves
Iron Gauntlets
Item Level: 80
+40 to maximum Life
</Item>
<ItemSet id="1" useSecondWeaponSet="false">
<Slot name="Body Armour" itemId="1"/><Slot name="Helmet" itemId="2"/><Slot name="Ring 1" itemId="3"/><Slot name="Gloves" itemId="4"/>
<Slot name="Boots" itemId="0"/><Slot name="Ring 2" itemId="0"/><Slot name="Amulet" itemId="0"/><Slot name="Belt" itemId="0"/>
</ItemSet></Items></PathOfBuilding>
"""

LINE = re.compile(r"^([+-]\d+)(%?) to (maximum Life|Fire Resistance|Cold Resistance|Lightning Resistance|Chaos Resistance|all Elemental Resistances)$")


def cand(part, name, price, *lines, base="Base"):
    text = "\n".join(["Rarity: RARE", name, base, "Item Level: 84", "Implicits: 0", *lines])
    return {"key": f"{part}|{name}", "part": part, "name": name, "base": base, "text": text, "price": float(price), "group": "test",
            "round": "test", "pseudo": {}, "item_level": 84}


class FakeWorker:
    """Life 3000 + the items' life; resistances -60 + the items' lines (capped at 75); lightning hits worse the higher the
    lightning resistance (Doryani: enemies share it), so DPS falls with it."""
    def __init__(self):
        self.calls = 0

    def call(self, method, p):
        assert method == "try"
        self.calls += 1
        items = {}
        for it in advise_gear.worn_items(p["xml"]).items():
            items[it[0]] = it[1]["text"]
        out = []
        for candidate in p["candidates"]:
            worn = dict(items)
            for c in list(p.get("changes") or []) + list(candidate):
                if c["type"] == "item_remove":
                    worn.pop(c["slot"], None)
                elif c["type"] == "item_equip":
                    worn[c["slot"]] = c["raw"]
            life, fire, cold, light, chaos = 3000, -60, -60, -200, -60
            for text in worn.values():
                for line in text.splitlines():
                    m = LINE.match(line)
                    if not m:
                        continue
                    v = int(m.group(1))
                    kind = m.group(3)
                    if kind == "maximum Life":
                        life += v
                    elif kind == "Fire Resistance":
                        fire += v
                    elif kind == "Cold Resistance":
                        cold += v
                    elif kind == "Lightning Resistance":
                        light += v
                    elif kind == "Chaos Resistance":
                        chaos += v
                    else:
                        fire += v; cold += v; light += v
            dps = 1e6 * (1 - light / 100)  # Doryani: the enemy's lightning resistance is yours
            out.append({"metrics": {"playerDPS": dps, "Life": life, "EnergyShield": 0, "Armour": 10000, "TotalEHP": life * 10,
                                    "FireResist": min(75, fire), "ColdResist": min(75, cold), "LightningResist": min(75, light), "ChaosResist": min(75, chaos),
                                    "PhysicalMaximumHitTaken": life * 2, "FireMaximumHitTaken": life * 2, "ColdMaximumHitTaken": life * 2,
                                    "LightningMaximumHitTaken": life * 2, "ChaosMaximumHitTaken": life * 2, "LifeRegenRecovery": 100,
                                    "attributeShortfall": 0, "ManaUnreserved": 100, "LifeUnreserved": life}})
        return out


class AdviseGearTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeWorker()
        self.saved = advise_gear.WORKER
        advise_gear.WORKER = self.fake
        self.pool = {
            "helmet": [cand("helmet", "Fire Helm", 8, "+90 to maximum Life", "+45% to Fire Resistance", "+40% to Cold Resistance"),
                       cand("helmet", "Cheap Helm", 2, "+70 to maximum Life", "+40% to Fire Resistance"),
                       cand("helmet", "Lightning Helm", 8, "+90 to maximum Life", "+45% to Lightning Resistance", "+45% to Cold Resistance", "+45% to Fire Resistance")],
            "gloves": [cand("gloves", "Res Gloves", 5, "+80 to maximum Life", "+40% to Cold Resistance", "+30% to Chaos Resistance"),
                       cand("gloves", "All Res Gloves", 5, "+80 to maximum Life", "+40% to Cold Resistance", "+30% to Chaos Resistance", "+15% to all Elemental Resistances")],
            "boots": [cand("boots", "Dear Boots", 400, "+90 to maximum Life", "+45% to Fire Resistance", "+45% to Cold Resistance"),
                      cand("boots", "Fair Boots", 6, "+70 to maximum Life", "+40% to Cold Resistance")],
            "ring": [cand("ring", "Ring A", 3, "+60 to maximum Life", "+40% to Fire Resistance"),
                     cand("ring", "Ring B", 3, "+55 to maximum Life", "+40% to Cold Resistance")],
        }

    def tearDown(self):
        advise_gear.WORKER = self.saved

    def advisor(self, **kw):
        args = dict(slots=("Helmet", "Gloves", "Boots", "Ring 1", "Ring 2", "Body Armour"), budget=100, pool=self.pool, strip=True)
        args.update(kw)
        return advise_gear.Advisor(XML, "test", None, **args)

    def test_profile_and_locks_come_from_the_worn_items(self):
        a = self.advisor()
        self.assertEqual(a.around, "Doryani's Prototype")
        self.assertIn("LightningResist", a.ignored)
        self.assertEqual(a.locked_why["Body Armour"], "unique (Doryani's Prototype)")
        self.assertIn("negative lightning", a.locked_why["Ring 1"])
        self.assertEqual(a.open, ["Helmet", "Gloves", "Boots", "Ring 2"])

    def test_locked_slots_are_never_changed(self):
        a = self.advisor(lock=("Gloves",)).run()
        self.assertEqual(a.locked_why["Gloves"], "locked by request")
        changed = {c["slot"] for c in a.state() if c["type"] in ("item_equip", "item_remove")}
        self.assertNotIn("Gloves", changed)
        self.assertNotIn("Ring 1", changed)
        self.assertNotIn("Body Armour", changed)
        self.assertEqual(set(a.picks) - {"Helmet", "Boots", "Ring 2"}, set())

    def test_force_opens_a_locked_ring(self):
        a = self.advisor(force=("Ring 1",))
        self.assertIn("Ring 1", a.open)

    def test_kalandra_ring_without_a_negative_line_is_locked_too(self):
        xml = XML.replace("Reflecting Ring\nManifold Ring\nItem Level: 85\n-130% to Lightning Resistance", "Plain Band\nCogwork Ring\nItem Level: 85\n+10 to Strength")
        a = advise_gear.Advisor(xml, "test", None, slots=("Ring 1",), budget=100, pool=self.pool)
        self.assertIn("Kalandra ring", a.locked_why["Ring 1"])
        b = advise_gear.Advisor(xml, "test", None, slots=("Ring 1",), budget=100, pool=self.pool, profile="none")
        self.assertEqual(b.open, ["Ring 1"])

    def test_budget_is_never_exceeded(self):
        a = self.advisor(budget=20).run()
        self.assertLessEqual(a.spent(), 20)
        self.assertNotIn("Dear Boots", [c["name"] for c in a.picks.values()])
        b = self.advisor(budget=1000).run()
        self.assertLessEqual(b.spent(), 1000)
        self.assertEqual(b.picks["Boots"]["name"], "Dear Boots")  # affordable now, and better
        # a tight budget leaves the pricey slot empty rather than overspending
        c = self.advisor(budget=5).run()
        self.assertLessEqual(c.spent(), 5)

    def test_lightning_lines_are_left_out_and_never_picked_as_filler(self):
        a = self.advisor().run()
        self.assertEqual(a.lightning_of(self.pool["helmet"][2]), 45)
        self.assertEqual(a.lightning_of(self.pool["gloves"][1]), 15)
        self.assertEqual(a.lightning_of(self.pool["helmet"][0]), 0)
        self.assertEqual(a.picks["Helmet"]["name"], "Fire Helm")
        self.assertEqual(a.picks["Gloves"]["name"], "Res Gloves")  # the all-res gloves would fill fire and cold, and are out
        self.assertEqual(a.excluded, {"Helmet": 1, "Gloves": 1, "Boots": 0, "Ring 2": 0})
        self.assertNotIn("Lightning Helm", a.report())
        # allowed: tried, but the lightning line costs score (the fake's DPS falls with lightning resistance too)
        b = self.advisor(allow_lightning=True).run()
        self.assertEqual(b.picks["Helmet"]["name"], "Fire Helm")
        self.assertLess(b.score(b.after, self.pool["helmet"][2]), b.score(b.after, self.pool["helmet"][0]))
        # the same gear without the profile: lightning resistance is wanted, nothing is left out
        c = self.advisor(profile="none").run()
        self.assertIsNone(c.around)
        self.assertEqual(c.lightning_of(self.pool["helmet"][2]), 0)
        self.assertNotIn("LightningResist", c.ignored)
        self.assertEqual(c.excluded, {})

    def test_two_rings_never_take_the_same_listing(self):
        a = self.advisor(force=("Ring 1",), budget=1000).run()
        self.assertEqual(len({a.picks["Ring 1"]["key"], a.picks["Ring 2"]["key"]}), 2)

    def test_report_and_result_carry_the_numbers(self):
        a = self.advisor().run()
        r = a.result()
        self.assertEqual(r["spent_chaos"], a.spent())
        self.assertEqual(set(r["picks"]), set(a.picks))
        self.assertIn("lightning_max_hit", r["after"])
        self.assertEqual(r["floors_met"]["lightning"], "n/a")
        md = a.report()
        self.assertIn("## Before / after", md)
        self.assertIn("Fire Helm", md)
        self.assertIn("## Not done", md)

    def test_taken_as_conversion_on_a_locked_item_lifts_that_floor(self):
        xml = XML.replace("+40 to maximum Life\n</Item>", "+40 to maximum Life\n{crafted}100% of Cold and Lightning Damage from Hits taken as Fire Damage\n</Item>")
        a = advise_gear.Advisor(xml, "test", None, slots=("Helmet",), lock=("Gloves",), budget=100, pool=self.pool, strip=True)
        self.assertIn("ColdResist", a.ignored)
        self.assertEqual(a.taken_as["Cold"][0], "Gloves")
        # with the gloves open the conversion is not counted on
        b = advise_gear.Advisor(xml, "test", None, slots=("Helmet", "Gloves"), budget=100, pool=self.pool, strip=True).run()
        self.assertNotIn("ColdResist", b.ignored)
        self.assertIn("Gloves", b.result()["taken_as_at_risk"])

    def test_magic_listing_text_has_no_base_line(self):
        import gear_templates
        it = gear_templates.listing({"name": "Athlete's Heavy Belt of Bameth", "base": "", "item_level": 84, "mods": [{"type": "explicit", "text": "+100 to maximum Life"}]}, 1, 1)
        self.assertTrue(it["text"].startswith("Rarity: MAGIC" + chr(10) + "Athlete's Heavy Belt of Bameth" + chr(10) + "Item Level: 84"))
        it = gear_templates.listing({"name": "Woe Cowl", "base": "Pig-Faced Bascinet", "item_level": 77, "mods": []}, 1, 1)
        self.assertTrue(it["text"].startswith("Rarity: RARE" + chr(10) + "Woe Cowl" + chr(10) + "Pig-Faced Bascinet" + chr(10)))

    def test_an_unreadable_candidate_is_skipped_not_fatal(self):
        bad = cand("helmet", "Bad Helm", 1, "+999 to maximum Life")
        self.pool["helmet"].append(bad)
        fake = self.fake

        class Failing(FakeWorker):
            def call(self, method, p):
                if any(c.get("raw") == bad["text"] for cand_ in p["candidates"] for c in cand_):
                    raise advise_gear.WorkerError("attempt to index field 'base' (a nil value)")
                return fake.call(method, p)
        advise_gear.WORKER = Failing()
        a = self.advisor(slots=("Helmet",)).run()
        self.assertEqual(a.picks["Helmet"]["name"], "Fire Helm")
        self.assertIn("Bad Helm", a.unreadable[0][0][0]["raw"])  # (the move tried, PoB's error)

    def test_doryani_prefers_armour_bases_when_listed(self):
        es = cand("helmet", "ES Helm", 1, "+200 to maximum Life", "+45% to Fire Resistance", "+45% to Cold Resistance")
        es["defence"] = {"Energy Shield": 120}
        ar = cand("helmet", "Armour Helm", 1, "+100 to maximum Life", "+40% to Fire Resistance", "+40% to Cold Resistance")
        ar["defence"] = {"Armour": 300, "Evasion Rating": 200}
        self.pool["helmet"] = [es, ar]
        a = self.advisor(slots=("Helmet",)).run()
        self.assertEqual(a.prefer_base, "armour")  # Doryani's profile asks for armour bases
        self.assertEqual(a.picks["Helmet"]["name"], "Armour Helm")  # the ES helm has more life, and is not tried
        b = self.advisor(slots=("Helmet",), prefer_base="any").run()
        self.assertEqual(b.picks["Helmet"]["name"], "ES Helm")
        # nothing with armour listed: every base is tried, and the report says so
        self.pool["helmet"] = [es]
        c = self.advisor(slots=("Helmet",)).run()
        self.assertEqual(c.picks["Helmet"]["name"], "ES Helm")
        self.assertEqual(c.result()["prefer_base_fallback"], ["Helmet"])
        self.assertIn("every base was tried", c.report())

    def test_budget_parsing(self):
        self.assertEqual(advise_gear.parse_budget("5d", 120), 600)
        self.assertEqual(advise_gear.parse_budget("250c", 120), 250)
        self.assertEqual(advise_gear.parse_floors("life=4500, armour=15000"), {"life": 4500, "armour": 15000})
        self.assertEqual(advise_gear.price_chaos({"amount": 2, "currency": "Divine Orb"}, 120), 240)
        self.assertIsNone(advise_gear.price_chaos({"amount": 2, "currency": "Mirror of Kalandra"}, 120))


if __name__ == "__main__":
    unittest.main()
