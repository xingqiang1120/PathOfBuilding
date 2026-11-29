"""Build generator building blocks (tools/generate.py, worker methods create_build and try).

    python -m unittest tools.tests.test_generate
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import generate  # noqa: E402
from pob_worker import WORKER  # noqa: E402


class GenerateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.new = WORKER.call("create_build", {"ascendancy": "Necromancer", "skill": "Kinetic Blast of Clustering", "level": 90})

    def test_create_build(self):
        r = self.new
        self.assertEqual((r["class"], r["ascendancy"]), ("Witch", "Necromancer"))
        self.assertTrue(r["skillInfo"]["attack"])
        self.assertEqual(r["skillInfo"]["weaponTypes"], ["Wand"])
        self.assertGreaterEqual(r["metrics"]["passivePointsAvailable"], 89 + 23)  # level - 1 + quest points (+ tree extras)

    def test_template_gear_caps_resistances(self):
        armour, _ = generate.armour_set("Int")
        weapon = generate.weapon_options(self.new["skillInfo"], "Int")[0][1]
        changes = [{"type": "item_equip", "slot": s, "raw": raw} for s, raw in armour.items()] + weapon
        r = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "candidates": [changes]})[0]
        self.assertIn("metrics", r, r)
        m = r["metrics"]
        for res in ("FireResist", "ColdResist", "LightningResist"):
            self.assertGreaterEqual(m[res], 75)
        self.assertGreater(m["playerDPS"], 0)

    def test_replaced_gem_takes_its_own_natural_level(self):
        # 2026-11-29 (the user): Awakened Empower swapped in for a level-20 support kept level 20 (+19 levels to the skill)
        import re
        for new, top in (("Awakened Empower", 5), ("Empower", 4), ("Awakened Added Chaos Damage", 5)):  # natural max, at most
            r = WORKER.call("export", {"xml": self.new["xml"], "name": "t", "changes": [
                {"type": "gem_add", "group": 1, "gem": "Elemental Focus"},
                {"type": "gem_replace", "group": 1, "gem": "Elemental Focus", "with": new}]})
            m = re.search(r'<Gem [^>]*nameSpec="' + re.escape(new) + r'"[^>]*', r["xml"])
            self.assertIsNotNone(m, new)
            level = int(re.search(r' level="(\d+)"', m.group(0)).group(1))
            self.assertTrue(1 <= level <= top, f"{new} level {level}")

    def test_try_undoes_each_candidate(self):
        c = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t"})
        node = c["passives"][0]["id"]
        res = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "candidates": [
            [], [{"type": "passive_add", "node": node}], [{"type": "gem_add", "group": 1, "gem": "Added Fire Damage"}], []]})
        first, added, gem, last = (r["metrics"] for r in res)
        self.assertGreater(added["passivePointsUsed"], 0)
        self.assertEqual(last["passivePointsUsed"], first["passivePointsUsed"])
        self.assertEqual(last["playerDPS"], first["playerDPS"])

    def test_passive_remove_frees_the_path(self):
        # v18 tree swap: PoB alone frees the notable's own point and keeps its path (still connected); with prune the
        # dead-end travel nodes go too, so the whole cost comes back. The worker lists the notable as removable.
        c = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t"})
        node = next(p for p in c["passives"] if p["cost"] >= 3)
        add = [{"type": "passive_add", "node": node["id"]}]
        after = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t", "changes": add})
        self.assertEqual([str(r["id"]) for r in after["removable"]], [str(node["id"])])
        kept, plain, pruned = (r["metrics"] for r in WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": add, "candidates": [
            [], [{"type": "passive_remove", "node": node["id"]}], [{"type": "passive_remove", "node": node["id"], "prune": True}]]}))
        self.assertEqual(kept["passivePointsUsed"] - plain["passivePointsUsed"], 1)
        self.assertEqual(kept["passivePointsUsed"] - pruned["passivePointsUsed"], node["cost"])
        self.assertEqual(pruned["passivePointsUsed"], self.new["metrics"]["passivePointsUsed"])
        # v19: prune only takes the dead end this removal made. A chain of small nodes that was a dead end already (here:
        # the path left behind by a plain removal) stays when another notable is removed with prune. The other notable's
        # path must not lean on the chain: a path that joins it (or merely touches its tip) makes the chain part of the
        # way to that notable, and removing the notable leaves the whole of it as the new dead end. Since v21 the paths
        # are canonical, so the first notable found this way is always the same one.
        chain = add + [{"type": "passive_remove", "node": node["id"]}]  # node's cost - 1 small nodes, a dead end
        far = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t", "changes": chain, "maxPath": 10})
        before = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": chain, "candidates": [[]]})[0]["metrics"]["passivePointsUsed"]
        self.assertEqual(before, self.new["metrics"]["passivePointsUsed"] + node["cost"] - 1)
        kept = []
        for other in [p for p in far["passives"] if p["cost"] >= 2 and p["id"] != node["id"]][:40]:
            both, after = (r["metrics"]["passivePointsUsed"] for r in WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": chain, "candidates": [
                [{"type": "passive_add", "node": other["id"]}],
                [{"type": "passive_add", "node": other["id"]}, {"type": "passive_remove", "node": other["id"], "prune": True}]]}))
            self.assertEqual(both - before, other["cost"], other["name"])  # the cost listed is the cost paid (v21)
            if after == before:
                kept.append(other["name"])
                break
        self.assertTrue(kept, "no notable whose path leaves the old dead end alone")

    def test_a_candidate_measures_the_same_in_a_batch_as_alone(self):
        # v21: the generator measures its candidates forty at a time and keeps the metrics of the one it accepts, so
        # a candidate tried after others in the same request must give what it gives alone, and what the saved state
        # gives when it is replayed. Before canonicalPaths, PoB broke the tie between equal-cost paths by the order of
        # its allocated-nodes table, which the earlier candidates had changed: on this tree 16 of 162 candidates
        # measured differently in a batch (other travel nodes for the same cost).
        state = []
        for _ in range(12):
            c = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t", "changes": state, "maxPath": 10})
            cheap = min((p for p in c["passives"] if p["type"] == "Notable"), key=lambda p: (p["cost"], p["id"]))
            state.append({"type": "passive_add", "node": cheap["id"]})
        c = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t", "changes": state, "maxPath": 10})
        moves = [[{"type": "passive_add", "node": p["id"]}] for p in c["passives"]]
        batch = []
        for i in range(0, len(moves), 40):
            batch.extend(WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": state, "candidates": moves[i:i + 40]}))
        base = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": state, "candidates": [[]]})[0]["metrics"]
        differ = []
        for p, move, b in zip(c["passives"], moves, batch):
            alone = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": state, "candidates": [move]})[0]
            # the metrics of the state with the candidate accepted (replayed, as export does) are the metrics measured
            replayed = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": state + move, "candidates": [[]]})[0]
            if not (alone["metrics"] == b["metrics"] == replayed["metrics"]):
                differ.append(p["name"])
            self.assertEqual(b["metrics"]["passivePointsUsed"] - base["passivePointsUsed"], p["cost"], p["name"])  # the cost listed
        self.assertEqual(differ, [])

    def test_reserving_gems_come_from_pob_data(self):
        # v23: the aura swap can be limited to the skills that reserve mana or life (POB_BUFF_SWAP=reserving)
        gems = set(WORKER.call("reserving", {})["gems"])
        for name in ("Grace", "Hatred", "Herald of Ash", "Tempest Shield", "Arctic Armour", "Precision", "Vitality", "Flesh and Stone",
                     "Blood and Sand", "Purity of Elements"):
            self.assertIn(name, gems)
        # banners and Pact of Beidat reserve nothing in PoB's data (the game reworked them), as PoB's own reservation calculation says
        for name in ("Enduring Cry", "Blood Rage", "Righteous Fire", "Righteous Fire of Arcane Devotion", "Steelskin", "Kinetic Blast",
                     "War Banner", "Pact of Beidat"):
            self.assertNotIn(name, gems)

    def test_tree_phase_draws_the_same_random_candidates_under_each_tie_rule(self):
        # v23: a guided run samples candidates at random; each tie rule of the tree phase starts from the same draws
        # and the search goes on from the kept rule's, whichever order the rules are tried in
        import random

        def run(rules):
            g = generate.Generator.__new__(generate.Generator)
            g.rng, g.state, g.current, g.history, g.tree_known, g.jewel = random.Random(7), [], {"Life": 1}, [], {}, None
            g.life_floor_later, g.life_floor, g.tie, g.step = True, 0, rules[0], "tree"
            draws = []
            g.try_all = lambda c: [{"metrics": g.current}]
            g.grow_tree = lambda: draws.append((g.tie, g.rng.random()))
            g.retune_tree = lambda: None
            g.score = lambda m: 1.0 if g.tie == "desc" else 0.5
            g.dps = lambda m: 0
            old, generate.TIE_RULES = generate.TIE_RULES, rules
            try:
                g.tree_phase()
            finally:
                generate.TIE_RULES = old
            return g, draws

        g1, draws1 = run(("asc", "desc"))
        g2, draws2 = run(("desc", "asc"))
        self.assertEqual(draws1[0][1], draws1[1][1])  # both rules drew the same first candidate
        self.assertEqual(sorted(draws1), sorted(draws2))
        self.assertEqual((g1.tie, g2.tie), ("desc", "desc"))
        self.assertEqual(g1.rng.random(), g2.rng.random())  # the search goes on from the kept rule's draws
        same = random.Random(7)
        same.random()  # the kept rule's one draw
        self.assertEqual(run(("asc", "desc"))[0].rng.random(), same.random())

    def test_tie_rules_cost_the_same_and_replay_alike(self):
        # v22: the tie rule between equal-cost paths is a request parameter. Under another rule every candidate costs
        # the same (it is a tie) and some land on other travel nodes; a candidate still measures the same in a batch,
        # alone and replayed under its rule (so a saved build replays under the rule it records). On this tree (the 20
        # cheapest notables) 5 of 179 candidates take another path under "desc".
        state = []
        for _ in range(20):
            c = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t", "changes": state, "maxPath": 10, "tie": "asc"})
            cheap = min((p for p in c["passives"] if p["type"] == "Notable"), key=lambda p: (p["cost"], p["id"]))
            state.append({"type": "passive_add", "node": cheap["id"]})
        asc = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t", "changes": state, "maxPath": 10, "tie": "asc"})
        desc = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t", "changes": state, "maxPath": 10, "tie": "desc"})
        self.assertEqual([(p["id"], p["cost"]) for p in asc["passives"]], [(p["id"], p["cost"]) for p in desc["passives"]])
        moves = [[{"type": "passive_add", "node": p["id"]}] for p in desc["passives"]]
        batch, other_rule = [], []
        for i in range(0, len(moves), 40):
            batch += WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": state, "candidates": moves[i:i + 40], "tie": "desc"})
            other_rule += WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": state, "candidates": moves[i:i + 40], "tie": "asc"})
        differ = [i for i, (b, o) in enumerate(zip(batch, other_rule)) if b["metrics"] != o["metrics"]]
        self.assertTrue(differ, "no candidate took another path under the other tie rule (nothing to test)")
        for i in differ:
            self.assertEqual(other_rule[i]["metrics"]["passivePointsUsed"], batch[i]["metrics"]["passivePointsUsed"])
        for i in differ + list(range(0, len(moves), max(1, len(moves) // 10))):
            alone = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": state, "candidates": [moves[i]], "tie": "desc"})[0]
            replayed = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": state + moves[i], "candidates": [[]], "tie": "desc"})[0]
            self.assertEqual(alone["metrics"], batch[i]["metrics"], desc["passives"][i]["name"])
            self.assertEqual(replayed["metrics"], batch[i]["metrics"], desc["passives"][i]["name"])

    def test_group_replace_swaps_an_aura_and_undoes(self):
        # v20 buff swap: the group that holds one aura holds another instead; a try puts the first one back
        add = [{"type": "group_add", "gems": ["Zealotry"]}]
        res = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "changes": add, "candidates": [
            [], [{"type": "group_replace", "gem": "Zealotry", "with": "Tempest Shield"}], []]})
        first, swapped, last = res
        self.assertIn("group 2: Zealotry -> Tempest Shield", swapped["applied"][0])
        self.assertNotEqual(swapped["metrics"]["ManaUnreserved"], first["metrics"]["ManaUnreserved"])
        self.assertEqual(last["metrics"]["ManaUnreserved"], first["metrics"]["ManaUnreserved"])
        self.assertEqual(last["metrics"]["playerDPS"], first["metrics"]["playerDPS"])
        g = generate.Generator("Kinetic Blast of Clustering", "Necromancer")
        g.state = [{"type": "group_add", "gems": ["Zealotry"]}, {"type": "group_add", "gems": ["Steelskin"]},
                   {"type": "group_replace", "gem": "Zealotry", "with": "Tempest Shield"}]
        self.assertEqual(g.skill_groups(), ["Tempest Shield", "Steelskin"])

    def gear(self, r, attribute="Dex"):
        armour, _ = generate.armour_set(attribute)
        return [{"type": "item_equip", "slot": s, "raw": raw} for s, raw in armour.items()] + \
            generate.weapon_options(r["skillInfo"], attribute)[0][1]

    def test_stages_without_a_source_are_not_counted(self):
        # PoB counts all 10 Blade Vortex blades when no stage count is set, even with no Blade Vortex in the build
        r = WORKER.call("create_build", {"ascendancy": "Assassin", "skill": "Blade Blast of Unloading", "level": 90})
        on, off = (WORKER.call("try", {"xml": r["xml"], "name": "t", "infer": infer, "candidates": [self.gear(r)]})[0]["metrics"]
                   for infer in (True, False))
        stages = [i for i in on["inferred"] if i.get("kind") == "stages"]
        self.assertEqual((stages[0]["value"], stages[0]["maximum"], stages[0]["applied"]), (1, 10, True))
        self.assertLess(on["playerDPS"], off["playerDPS"] / 5)
        # with Blade Vortex in the build the blades exist: PoB's count is kept and reported
        with_bv = self.gear(r) + [{"type": "group_add", "gems": ["Blade Vortex"]}]
        m = WORKER.call("try", {"xml": r["xml"], "name": "t", "candidates": [with_bv]})[0]["metrics"]
        stages = [i for i in m["inferred"] if i.get("kind") == "stages"]
        self.assertFalse(stages[0]["applied"])
        self.assertAlmostEqual(m["playerDPS"], off["playerDPS"], delta=off["playerDPS"] * 0.2)

    def test_dual_wield_skills_get_two_weapons(self):
        r = WORKER.call("create_build", {"ascendancy": "Slayer", "skill": "Dual Strike", "level": 90})
        self.assertTrue(r["skillInfo"]["dualWield"])
        options = generate.weapon_options(r["skillInfo"], "Str")
        self.assertTrue(all(len(ch) == 2 and ch[1]["slot"] == "Weapon 2" and "Shield" not in ch[1]["raw"] for _, ch in options))
        m = WORKER.call("try", {"xml": r["xml"], "name": "t", "candidates": [self.gear(r, "Str")]})[0]["metrics"]
        self.assertGreater(m["playerDPS"], 0)

    def test_skill_list_has_only_damaging_skills(self):
        names = {s["name"] for s in WORKER.call("skill_list", {})["skills"]}
        for gone in ("Flesh Offering", "Convocation", "Raise Spectre"):
            self.assertNotIn(gone, names)
        for kept in ("Raise Zombie", "Arc", "Dual Strike"):
            self.assertIn(kept, names)


    def test_every_curse_and_buff_gem_exists(self):
        names = generate.DEBUFF_SKILLS + generate.BUFF_SKILLS + [n for _, group, _ in generate.UTILITY for n in group]
        res = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "candidates": [[{"type": "group_add", "gems": [g]}] for g in names]})
        self.assertEqual([n for n, r in zip(names, res) if "metrics" not in r], [])

    def test_profile_avoids_lines_in_the_other_slots(self):
        # v25: Doryani's Prototype wants as little lightning resistance as possible outside the rings (they flip theirs
        # to -130%); per slot the pool listing with the least of it is worn, the rings keep their 5th / 6th listing
        pattern = generate.unique_profile("Doryani's Prototype")["avoidLines"]
        plain, _ = generate.armour_set("Str")
        choices = {}
        avoiding, _ = generate.armour_set("Str", avoid=pattern, choices=choices)
        for slot in ("Helmet", "Gloves", "Boots", "Amulet", "Belt"):
            self.assertLessEqual(generate.line_total(avoiding[slot], pattern), generate.line_total(plain[slot], pattern), slot)
            self.assertIn(slot, choices)
        self.assertEqual(generate.line_total(avoiding["Helmet"], pattern), 0)
        self.assertEqual(avoiding["Ring 1"], plain["Ring 1"])
        self.assertEqual(avoiding["Ring 2"], plain["Ring 2"])
        self.assertEqual(generate.line_total("Implicits: 1\n+16% to Fire and Lightning Resistances\n+40% to Lightning Resistance\n+30% to Cold Resistance",
                                             pattern), 56)
        self.assertTrue(generate.weapon_penalty_deferred())  # v25 default
        os.environ["POB_WEAPON_ATTRIBUTES"] = "penalty"
        try:
            self.assertFalse(generate.weapon_penalty_deferred())
        finally:
            del os.environ["POB_WEAPON_ATTRIBUTES"]

    def test_socket_budget_and_plan(self):
        # v27: sockets come from the worn items (base limits for market rares), the main link fills the body armour,
        # a movement skill is reserved, and the plan never exceeds a slot's sockets or the key total
        r = WORKER.call("create_build", {"ascendancy": "Slayer", "skill": "Cyclone", "level": 90})
        g = generate.Generator("Cyclone", "Slayer")
        g.xml, g.info, g.class_name = r["xml"], r["skillInfo"], r["class"]
        g.links = ["Melee Physical Damage Support", "Brutality Support", "Fortify Support", "Impale Support", "Pulverise Support"]
        armour, _ = generate.armour_set("Str")
        g.state = [{"type": "item_equip", "slot": s, "raw": raw} for s, raw in armour.items()]
        g.state += next(changes for label, changes in generate.weapon_options(r["skillInfo"], "Str") if label == "Two Handed Axe")
        cap, info = g.socket_capacity()
        self.assertEqual(cap, {"Body Armour": 6, "Helmet": 4, "Gloves": 4, "Boots": 4, "Weapon 1": 6, "Weapon 2": 0})
        self.assertEqual(info["Weapon 1"]["type"], "Two Handed Axe")
        b = g.budget()
        self.assertEqual((b["sockets"], b["sockets_used"], b["keys_used"]), (24, 6 + 2, 1 + 1))
        # ten added groups using all 6 free keys (main 1 + movement 1 + guard, three warcries, Enduring Cry, a curse), so
        # the next keyed skill can only come in by a swap for a keyed one
        skills = ["Hatred", "Pride", "Herald of Ash", "Steelskin", "Summon Stone Golem", "Seismic Cry", "Intimidating Cry",
                  "Rallying Cry", "Enduring Cry", "Vulnerability"]
        g.state += [{"type": "group_add", "gems": [s]} for s in skills]
        g.current = WORKER.call("try", {"xml": g.xml, "name": "t", "candidates": [g.state]})[0]["metrics"]
        b = g.budget()
        self.assertEqual((b["free_keys"], b["free_sockets"]), (0, 24 - 6 - 2 - 10))
        moves = g.skill_moves(["Berserk", "Frostbite"], "aura/buff")  # both need a key
        # keys full: swaps for a keyed group, or (v30) a placed warcry / guard automated to free its key; no plain add
        self.assertTrue(moves and all(m[0]["type"] in ("group_replace", "gem_add") for m, _ in moves))
        self.assertTrue(any(m[0]["type"] == "group_replace" and m[0]["gem"] == "Vulnerability" and m[0]["with"] == "Berserk" for m, _ in moves))
        self.assertFalse(any(m[0].get("gem") in ("Hatred", "Pride", "Summon Stone Golem") for m, _ in moves))  # no key to give back
        self.assertTrue(any(m[0]["type"] == "gem_add" and m[0]["group"] == "Seismic Cry" and m[0]["gem"] == "Autoexertion"
                            and m[1] == {"type": "group_add", "gems": ["Berserk"]} for m, _ in moves))
        self.assertEqual(sum(generate.key_cost(s) for s in g.skill_groups()), 6)
        # the blocked skills are measured once as if a key were free, and the best gain is reported: Berserk raises the
        # DPS, a second curse is ignored by the curse limit (nothing is lost, so nothing is reported for it)
        self.assertEqual([(b["reason"], b["step"], b["skill"]) for b in g.blocked], [("keys", "aura/buff", "Berserk")])
        self.assertGreater(g.blocked[0]["gain"], 0)
        before = g.score(g.current)
        g.plan_sockets()
        for slot, gems in g.sockets["plan"].items():
            self.assertLessEqual(len(gems), g.sockets["capacity"][slot], slot)
        self.assertEqual(g.sockets["plan"]["Body Armour"][:1], ["Cyclone"])
        self.assertEqual(g.sockets["movement_slot"], "Boots")
        self.assertEqual(sum(len(g.sockets["plan"][s]) for s in ("Helmet", "Gloves", "Boots", "Weapon 1")), 10 + 2)  # 10 groups, movement 2
        self.assertEqual([p["gem"] for p in g.sockets["placement"]], skills)  # each group placed where PoB scores it best
        self.assertTrue(all(p["slot"] in generate.SOCKET_SLOTS and all(d <= 1e-9 for d in p["alternatives"].values()) for p in g.sockets["placement"]))
        self.assertLessEqual(g.sockets["keys_used"], generate.KEYS_TOTAL)
        self.assertEqual(sum(1 for c in g.state if c["type"] == "group_slot"), 10)
        # placing a gem in an item changes what PoB calculates (a gem in a socket of its colour gets quality, this helmet
        # gives socketed AoE gems a level, curse priority follows the slot): the build is measured again and the shift kept
        self.assertEqual(g.sockets["score_shift"], round(g.score(g.current) - before, 4))
        self.assertLess(abs(g.sockets["score_shift"]), 0.2)
        self.assertTrue(generate.valid_groups(["Hatred", "Steelskin"]))
        self.assertFalse(generate.valid_groups(["Steelskin", "Molten Shell"]))  # two guards
        self.assertFalse(generate.valid_groups(["Righteous Fire", "Righteous Fire of Arcane Devotion"]))
        # the exported state evaluates in PoB: the disabled movement group (the last change) adds nothing
        self.assertEqual(g.state[-1]["type"], "group_add")
        res = WORKER.call("try", {"xml": g.xml, "name": "t", "candidates": [g.state[:-1], g.state]})
        self.assertEqual(res[0]["metrics"]["playerDPS"], res[1]["metrics"]["playerDPS"])
        self.assertEqual(res[1]["metrics"]["playerDPS"], g.current["playerDPS"])

    def test_gear_fill_candidates_cover_the_market_groups(self):
        # v26: every accessory slot has its round-C attribute groups; the fill candidates keep the amulet's anoint and
        # skip the rings a build-around profile rewrote
        slots = generate.GEAR_TEMPLATES["slots"]
        for slot in ("Ring 1", "Ring 2", "Amulet"):
            for group in ("strength", "dexterity", "intelligence"):
                self.assertIn(group, slots[slot], slot)
        self.assertIn("strength", slots["Belt"])
        self.assertNotEqual(slots["Ring 1"]["strength"]["text"], slots["Ring 2"]["strength"]["text"])
        # v28: round D groups (one resistance line fewer) on the armour slots and the belt
        for group in ("chaos_res", "high_armour", "high_evasion", "high_es"):
            self.assertIn(group, slots["Body Armour"])
        for slot in ("Helmet", "Gloves", "Boots"):
            self.assertIn("chaos_res", slots[slot])
        self.assertIn("attack_speed", slots["Gloves"])
        self.assertIn("ele_attack", slots["Belt"])
        self.assertIn("Chaos Resistance", slots["Boots"]["chaos_res"]["text"])
        self.assertIn("increased Attack Speed", slots["Gloves"]["attack_speed"]["text"])
        self.assertIn("Elemental Damage with Attack Skills", slots["Belt"]["ele_attack"]["text"])
        self.assertEqual(slots["Boots"]["chaos_res"]["of"], 6)  # the pool has 6 listings; the 5th is worn
        self.assertEqual(slots["Boots"]["chaos_res"]["rank"], 5)
        g = generate.Generator("Cleave", "Slayer")
        armour, _ = generate.armour_set("Str")
        g.state = [{"type": "item_equip", "slot": s, "raw": raw} for s, raw in armour.items()]
        g.state.append({"type": "item_equip", "slot": "Amulet", "raw": generate.with_enchant(armour["Amulet"], "Allocates Eagle Eye")})
        cands = g.fill_candidates()
        by_slot, labels = {}, {}
        for slot, group, move in cands:
            by_slot.setdefault(slot, set()).add(group.split(" #")[0])
            labels.setdefault(slot, set()).add(group)
            self.assertEqual(move[0]["slot"], slot)
        self.assertEqual(set(by_slot), set(generate.FILL_SLOTS))
        self.assertEqual(len(generate.FILL_SLOTS), 8)  # v28: every rare slot
        # v29: every listing of every group is a candidate (labels 'group #rank'), except the one worn
        self.assertEqual(by_slot["Ring 1"], {"accuracy", "chaos_res", "strength", "dexterity", "intelligence"})
        self.assertNotIn("accuracy #5", labels["Ring 1"])  # the worn listing itself is not a candidate
        self.assertIn("accuracy #6", labels["Ring 1"])
        self.assertEqual(by_slot["Belt"], {"life_res", "strength", "ele_attack"})
        self.assertEqual(by_slot["Body Armour"], {"armour", "evasion", "energy_shield", "chaos_res", "high_armour", "high_evasion", "high_es"})
        self.assertEqual(by_slot["Gloves"], {"armour", "evasion", "energy_shield", "chaos_res", "attack_speed"})
        self.assertEqual(sum(1 for s, _, _ in cands if s == "Boots"), 3 * 10 + 6 - 1)  # three r3 pools of 10, the chaos pool of 6, minus the worn boots
        pick = generate.fill_pick("Belt", "ele_attack #3")
        self.assertEqual((pick["group"], pick["rank"], pick["of"]), ("ele_attack", 3, 10))
        self.assertIsInstance(pick["price_chaos"], float)
        self.assertEqual(generate.fill_pick("Belt", "strength")["rank"], 5)  # a plain label is the worn rank
        self.assertIsNone(generate.fill_pick("Belt", "nope #1"))
        g.state.append({"type": "item_equip", "slot": "Helmet", "raw": generate.with_enchant(armour["Helmet"], "40% increased Cleave Damage")})
        for slot, group, move in g.fill_candidates():
            if slot == "Helmet":
                self.assertIn("{enchant}40% increased Cleave Damage", move[0]["raw"], group)  # the helmet enchant moves with the slot
        for slot, group, move in cands:
            if slot == "Amulet":
                self.assertIn("{enchant}Allocates Eagle Eye", move[0]["raw"], group)
        d = generate.Generator("Storm Call", "Assassin", build_around="Doryani's Prototype")
        d.state = list(g.state)
        # the rewritten rings and the unique's slot (Body Armour) stay; the other rare slots take part (v28)
        self.assertEqual({slot for slot, _, _ in d.fill_candidates()}, {"Amulet", "Belt", "Helmet", "Gloves", "Boots"})
        self.assertEqual(generate.gear_attributes(g.state)["Str"], 0)
        self.assertEqual(generate.gear_attributes([{"type": "item_equip", "slot": "Ring 1", "raw": "Rarity: RARE\nx\ny\nImplicits: 1\n+10 to all Attributes\n+40 to Strength\n{crafted}+5 to Strength and Dexterity"}]),
                         {"Str": 55, "Dex": 15, "Int": 10})

    def test_overcap_value_in_the_score(self):
        # v28: resistance over 75% counts OVERCAP_VALUE a point up to OVERCAP_CAP over; nothing with the cap at 0
        g = generate.Generator.__new__(generate.Generator)
        g.profile, g.resists_later, g.attributes_later, g.life_floor_later = None, False, True, True
        m = {"FireResist": 75, "ColdResist": 75, "LightningResist": 75, "ChaosResist": 75, "ChaosMaximumHitTaken": 1000,
             "ManaUnreserved": 100, "LifeUnreserved": 100, "passivePointsUsed": 0, "passivePointsAvailable": 120}
        base = g.penalty(m)
        over = dict(m, FireResistOverCap=45, ColdResistOverCap=15, LightningResistOverCap=0)  # PoB caps the shown value
        old = generate.OVERCAP_CAP
        try:
            generate.OVERCAP_CAP = 0
            self.assertAlmostEqual(g.penalty(over), base)
            generate.OVERCAP_CAP = 30
            self.assertAlmostEqual(g.penalty(over), base - (30 + 15) * generate.OVERCAP_VALUE)  # 45 over counts 30, 15 counts 15
            generate.OVERCAP_CAP = 15
            self.assertAlmostEqual(g.penalty(over), base - (15 + 15) * generate.OVERCAP_VALUE)
            under = dict(m, FireResist=60)
            self.assertAlmostEqual(g.penalty(under), base + 15 * 0.05)  # under the cap is unchanged
        finally:
            generate.OVERCAP_CAP = old
        self.assertEqual(generate.resists(over)["FireResistOverCap"], 45)
        self.assertEqual(generate.resists(over)["ChaosResistOverCap"], None)
        # the worker exports the overcap: a Str armour set alone is far over the fire cap (every piece carries resistance)
        armour, _ = generate.armour_set("Str")
        mm = WORKER.call("try", {"xml": self.new["xml"], "name": "t", "candidates": [
            [{"type": "item_equip", "slot": s, "raw": raw} for s, raw in armour.items()]]})[0]["metrics"]
        self.assertGreater(mm["FireResistOverCap"], 50)
        self.assertEqual(mm["FireResist"], 75)

    def test_gem_budget_prices_drop_only_gems(self):
        # v30: vendor gems are free at level 20; drop-only gems take the highest level the table prices within the cap;
        # an Awakened gem over the cap or without a price is kept out of the support pool
        r = WORKER.call("create_build", {"ascendancy": "Slayer", "skill": "Cleave", "level": 90})
        g = generate.Generator("Cleave", "Slayer")
        g.xml, g.info, g.class_name = r["xml"], r["skillInfo"], r["class"]
        self.assertEqual(g.gem_plan("Melee Physical Damage"), {"kind": "vendor", "level": 20, "chaos": 0.0})
        self.assertEqual(g.gem_level("Melee Physical Damage"), {})
        emp = g.gem_plan("Empower")
        self.assertEqual((emp["kind"], emp["level"]), ("drop", 1))
        self.assertLessEqual(emp["chaos"], generate.GEM_CAP)
        self.assertEqual(g.gem_level("Empower"), {"level": 1})
        self.assertIsNone(g.gem_plan("Awakened Empower"))
        self.assertIn("over the cap", g.gem_excluded["Awakened Empower"])
        self.assertIsNone(g.gem_plan("Awakened Multistrike"))
        self.assertEqual(g.gem_excluded["Awakened Multistrike"], "no price known")
        self.assertLess(g.gem_max["Awakened Empower"]["max"], 20)
        self.assertEqual(g.gem_max["Melee Physical Damage"], {"max": 20, "support": True})
        self.assertEqual(g.gem_plan("Blood and Sand")["kind"], "vendor")  # an active gem with a low natural maximum is still sold
        self.assertEqual(g.gem_plan("Hatred"), {"kind": "vendor", "level": 20, "chaos": 0.0})
        g.state = [{"type": "item_equip", "slot": s, "raw": raw} for s, raw in generate.armour_set("Str")[0].items()]
        g.refresh_support_pool()
        self.assertIn("Melee Physical Damage", g.support_pool)
        self.assertNotIn("Awakened Empower", g.support_pool)
        self.assertNotIn("Awakened Melee Physical Damage", g.support_pool)
        self.assertTrue(all(not s.startswith("Awakened") for s in g.support_pool))
        # the pure table rule
        t = generate.GEM_PRICES
        self.assertEqual(generate.gem_prices.plan(t, "Anything", 20, 10)["kind"], "vendor")
        self.assertIsNone(generate.gem_prices.plan(t, "Greater Multistrike", 3, 10))
        self.assertEqual(generate.gem_prices.plan(t, "Greater Multistrike", 3, 500)["level"], 1)
        # accounting
        g.links = ["Melee Physical Damage", "Empower"]
        g.state.append({"type": "group_add", "gems": ["Hatred"]})
        costs = g.gem_costs()
        self.assertEqual([i["gem"] for i in costs["items"]], ["Cleave", "Melee Physical Damage", "Empower", "Hatred"])
        self.assertEqual(costs["total"], emp["chaos"])
        self.assertEqual([i["gem"] for i in costs["drop_gems"]], ["Empower"])

    def test_automated_skills_take_two_sockets_and_no_key(self):
        # v30: a warcry with Autoexertion (or a guard with Automation) costs 2 sockets and no key; the fill offers it as an
        # option, converts a placed one to free a key, and the socket plan places the pair together
        r = WORKER.call("create_build", {"ascendancy": "Slayer", "skill": "Cyclone", "level": 90})
        g = generate.Generator("Cyclone", "Slayer")
        g.xml, g.info, g.class_name = r["xml"], r["skillInfo"], r["class"]
        g.links = ["Melee Physical Damage", "Brutality", "Fortify", "Impale", "Pulverise"]
        armour, _ = generate.armour_set("Str")
        g.state = [{"type": "item_equip", "slot": s, "raw": raw} for s, raw in armour.items()]
        g.state += next(changes for label, changes in generate.weapon_options(r["skillInfo"], "Str") if label == "Two Handed Axe")
        self.assertEqual(generate.auto_support("Enduring Cry"), None)  # a buff-list warcry (KEY_FREE handles it)
        self.assertEqual(generate.auto_support("Seismic Cry"), "Autoexertion")
        self.assertEqual(generate.auto_support("Steelskin"), "Automation")
        self.assertIsNone(generate.auto_support("Hatred"))
        g.state.append({"type": "group_add", "gems": ["Seismic Cry", "Autoexertion"]})
        g.state.append({"type": "group_add", "gems": ["Steelskin"]})
        self.assertEqual(g.auto_groups(), {"Seismic Cry"})
        b = g.budget()
        self.assertEqual(b["sockets_used"], 6 + 2 + 3)  # main link, movement reserve, Seismic Cry + Autoexertion, Steelskin
        self.assertEqual(b["keys_used"], 1 + 1 + 1)  # main, movement, Steelskin; the automated warcry costs none
        moves = g.skill_moves(["Rallying Cry"], "warcry")
        notes = [n for _, n in moves]
        self.assertIn("warcry: Rallying Cry + Autoexertion (2 sockets, no key)", notes)
        self.assertIn("warcry: Rallying Cry", notes)
        # keys full: the plain add is gone, the automated add stays, and converting Steelskin to Automation frees a key
        g.state += [{"type": "group_add", "gems": [c]} for c in ("Flammability", "Punishment", "Berserk", "Molten Shell")][:0]
        for c in ("Flammability", "Frostbite", "Conductivity", "Despair", "Berserk"):
            g.state.append({"type": "group_add", "gems": [c]})
        self.assertEqual(g.budget()["free_keys"], 0)
        g.current = g.try_all([[]])[0]["metrics"]  # blocked skills are measured against the current build
        g.blocked = []
        moves = g.skill_moves(["Rallying Cry", "Vulnerability"], "warcry")
        notes = [n for _, n in moves]
        self.assertIn("warcry: Rallying Cry + Autoexertion (2 sockets, no key)", notes)
        self.assertNotIn("warcry: Rallying Cry", notes)
        self.assertIn("warcry: Vulnerability; Steelskin + Automation frees its key", notes)
        conv = next(m for m, n in moves if n == "warcry: Vulnerability; Steelskin + Automation frees its key")
        self.assertEqual(conv[0], {"type": "gem_add", "group": "Steelskin", "gem": "Automation"})
        # the converted state evaluates in PoB and the plan places the pairs
        g.state = g.state[:-5]  # drop the curses and Berserk again
        g.state.append({"type": "gem_add", "group": "Steelskin", "gem": "Automation"})
        self.assertEqual(g.auto_groups(), {"Seismic Cry", "Steelskin"})
        g.current = g.try_all([[]])[0]["metrics"]
        g.blocked = []
        g.plan_sockets()
        placed = [x for s in generate.SOCKET_SLOTS for x in g.sockets["plan"][s]]
        self.assertIn("Seismic Cry + Autoexertion", placed)
        self.assertIn("Steelskin + Automation", placed)
        self.assertEqual(g.sockets["keys_used"], 2)
        self.assertEqual(g.sockets["automated"], ["Seismic Cry", "Steelskin"])
        used = sum(len(g.sockets["plan"][s]) for s in generate.SOCKET_SLOTS)
        self.assertEqual(sum(g.sockets["capacity"].values()) - sum(g.sockets["free"].values()), used + 2)  # the two pairs
        costs = g.gem_costs()
        self.assertIn("Automation", [i["gem"] for i in costs["items"]])
        self.assertIn("Autoexertion", [i["gem"] for i in costs["items"]])

    def test_weapon_repick_options_clear_the_off_hand(self):
        # v30: the re-pick tries every other setup; a two-handed option removes the shield the first pick equipped
        r = WORKER.call("create_build", {"ascendancy": "Slayer", "skill": "Cyclone", "level": 90})
        g = generate.Generator("Cyclone", "Slayer")
        g.xml, g.info, g.class_name = r["xml"], r["skillInfo"], r["class"]
        g.weapon, g.attribute = "One Handed Axe", "Str"
        armour, _ = generate.armour_set("Str")
        g.state = [{"type": "item_equip", "slot": s, "raw": raw} for s, raw in armour.items()]
        g.state += next(changes for label, changes in generate.weapon_options(r["skillInfo"], "Str") if label == "One Handed Axe")
        self.assertIsNotNone(g.worn("Weapon 2"))  # the shield
        opts = dict(g.weapon_repick_options())
        self.assertNotIn("One Handed Axe", opts)
        self.assertEqual(opts["Two Handed Axe"][0], {"type": "item_remove", "slot": "Weapon 2"})
        self.assertFalse(any(c["type"] == "item_remove" for c in opts["One Handed Sword"]))  # keeps / re-equips the shield
        res = WORKER.call("try", {"xml": g.xml, "name": "t", "changes": g.state, "candidates": [opts["Two Handed Axe"]]})[0]
        self.assertIn("metrics", res)
        g.gear_from = "x"
        self.assertEqual(g.weapon_repick_options(), [])

    def test_crit_archetype_gear(self):
        hybrid = generate.weapon_options(self.new["skillInfo"], "Int")[0][1][0]["raw"]
        crit = generate.weapon_options(self.new["skillInfo"], "Int", "crit")[0][1][0]["raw"]
        self.assertIn("37% increased Critical Strike Chance", crit)
        self.assertNotIn("38% increased Critical Strike Chance", hybrid)
        # v24: the crit archetype wears the market crit-multiplier amulet; the others the life + resistances one
        self.assertIn("Global Critical Strike Multiplier", generate.armour_set("Int", "crit")[0]["Amulet"])
        self.assertNotIn("Global Critical Strike Multiplier", generate.armour_set("Int")[0]["Amulet"])
        self.assertEqual(generate.gear_label("crit"), "template crit")

    def test_flasks_count_when_equipped_and_undo(self):
        r = WORKER.call("create_build", {"ascendancy": "Slayer", "skill": "Cleave", "level": 90})
        jade = [{"type": "item_equip", "slot": "Flask 2", "raw": generate.flask_item("Jade Flask")}]
        base, on, after = (x["metrics"] for x in WORKER.call("try", {"xml": r["xml"], "name": "t", "candidates": [[], jade, []]}))
        self.assertGreater(on["Evasion"], base["Evasion"])
        self.assertEqual(after["Evasion"], base["Evasion"])

    def test_charges_need_a_source(self):
        r = WORKER.call("create_build", {"ascendancy": "Slayer", "skill": "Cleave", "level": 90})
        cry = [{"type": "group_add", "gems": ["Enduring Cry"]}]
        res = WORKER.call("try", {"xml": r["xml"], "name": "t", "inferCharges": True, "candidates": [[], cry]})
        flags = [{i["key"]: i["value"] for i in x["metrics"]["inferred"] if i.get("kind") == "config"} for x in res]
        self.assertFalse(flags[0]["useEnduranceCharges"])
        self.assertTrue(flags[1]["useEnduranceCharges"])

    def test_jewel_counts_only_in_an_allocated_socket(self):
        r = WORKER.call("create_build", {"ascendancy": "Slayer", "skill": "Cleave", "level": 90})
        sock = min(WORKER.call("candidates", {"xml": r["xml"], "name": "t", "maxPath": 12})["jewelSockets"], key=lambda j: j["cost"])
        jewel = {"type": "item_equip", "slot": sock["slot"], "raw": generate.JEWELS["Defence"]}
        base, loose, socketed = (x["metrics"] for x in WORKER.call("try", {"xml": r["xml"], "name": "t", "candidates": [
            [], [jewel], [{"type": "passive_add", "node": sock["id"]}, jewel]]}))
        self.assertEqual(loose["FireResist"], base["FireResist"])  # not allocated: the jewel does nothing
        self.assertEqual(socketed["FireResist"], base["FireResist"] + 12)

    def test_enchant_lines_replace_each_other(self):
        armour, _ = generate.armour_set("Str")
        once = generate.with_enchant(armour["Amulet"], "Allocates Eagle Eye")
        twice = generate.with_enchant(once, "Allocates Acuity")
        self.assertIn("Implicits: 2", twice)
        self.assertEqual([x for x in twice.splitlines() if x.startswith("{enchant}")], ["{enchant}Allocates Acuity"])
        c = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t"})
        self.assertIn("Eagle Eye", c["anoints"])

    def test_unique_keeps_the_rares_resistances(self):
        armour, _ = generate.armour_set("Str")
        # v24: the market helmet's resistance lines (whatever they are) and the enchant move; its life and accuracy do not
        moved = generate.moved_lines(generate.with_enchant(armour["Helmet"], "40% increased Cleave Damage"))
        self.assertEqual(moved[0], "40% increased Cleave Damage")
        self.assertEqual(moved[1:], [x for x in armour["Helmet"].splitlines() if "Resistance" in x])
        self.assertTrue(all("Resistance" in x for x in moved[1:]) and len(moved) >= 3)
        c = WORKER.call("candidates", {"xml": self.new["xml"], "name": "t", "changes": self.gear(self.new, "Int")})
        self.assertNotIn("Natural Hierarchy", c["uniques"]["Amulet"])  # Talisman league only
        self.assertTrue(all(n for n in c["uniques"]["Weapon 1"]))

    def test_defence_archetype_gear(self):
        es, es_shield = generate.armour_set("Str", "es")
        # v24: energy-shield-base market items as they are, whatever the class (their life stays; the template shield
        # still trades its life for energy shield)
        self.assertEqual(es["Body Armour"], generate.market_item("Body Armour", "energy_shield"))
        self.assertIn("Energy Shield", es["Body Armour"])
        self.assertNotIn("to maximum Life", es_shield)
        self.assertIn("+80 to maximum Energy Shield", es_shield)
        # every market slot is real item text with a base and no attribute line (v24: attributes come from the tree)
        for attribute in ("Str", "Dex", "Int"):
            worn, _ = generate.armour_set(attribute)
            self.assertEqual(sorted(worn), sorted(["Helmet", "Body Armour", "Gloves", "Boots", "Amulet", "Ring 1", "Ring 2", "Belt"]))
            for slot in ("Helmet", "Gloves", "Ring 1", "Ring 2"):
                self.assertIn("to Accuracy Rating", worn[slot], slot)
            self.assertIn("increased Movement Speed", worn["Boots"])
            self.assertNotEqual(worn["Ring 1"], worn["Ring 2"])
            for slot, raw in worn.items():
                self.assertEqual(raw.splitlines()[0], "Rarity: RARE", slot)
                self.assertNotRegex(raw, r"^\+\d+ to (Strength|Dexterity|Intelligence)$", slot)
        _, shield = generate.armour_set("Int", "block")
        self.assertIn("Mirrored Spiked Shield", shield)  # a spirit shield cannot roll block
        self.assertIn("+14% Chance to Block", shield)
        self.assertNotIn("+30 to Intelligence", shield)
        r = WORKER.call("create_build", {"ascendancy": "Deadeye", "skill": "Tornado Shot", "level": 90})
        self.assertEqual(generate.weapon_options(r["skillInfo"], "Dex", "block"), [])  # bow only: no shield
        self.assertLess(generate.recovery({"Life": 1000, "LifeRegenRecovery": 10}),
                        generate.recovery({"Life": 1000, "LifeRegenRecovery": 50}))
        # v15: the net regeneration counts when PoB gives it (Righteous Fire burns 20% of life a second here)
        self.assertEqual(generate.recovery({"Life": 1000, "LifeRegenRecovery": 300, "NetLifeRegen": 100}),
                         generate.recovery({"Life": 1000, "LifeRegenRecovery": 100}))
        self.assertEqual(generate.recovery({"Life": 1000, "LifeRegenRecovery": 100, "NetLifeRegen": -100}), 0)
        self.assertEqual(generate.unsustainable({"Life": 1000, "LifeRegenRecovery": 100, "NetLifeRegen": 100}), 0)
        self.assertGreater(generate.unsustainable({"Life": 1000, "LifeRegenRecovery": 100, "NetLifeRegen": -100}), 1)  # 10% a second
        self.assertGreater(generate.unsustainable({"Life": 1000, "NetLifeRegen": -300}),
                           generate.unsustainable({"Life": 1000, "NetLifeRegen": -100}))
        # leech and life on hit (half) can carry a negative net regeneration
        self.assertEqual(generate.unsustainable({"Life": 1000, "NetLifeRegen": -100, "LifeLeechGainRate": 400}), 0)

    def test_build_around_profile(self):
        prof = generate.unique_profile("Doryani's Prototype")
        self.assertEqual(prof["slot"], "Body Armour")
        g = generate.Generator("Storm Call", "Assassin", build_around="Doryani's Prototype")
        g.life_floor_later = False  # v19: as from the tree swap on
        full = {"Life": 4000}  # v19: life + energy shield at the floor
        self.assertEqual(g.penalty(dict(full, FireResist=75, ColdResist=75, LightningResist=-160)), 0)  # lightning ignored
        # v17: chaos below 0 costs like an uncapped element (0.05 a point) on top of the soft term; immune (no max hit) costs nothing
        capped = dict(full, FireResist=75, ColdResist=75, LightningResist=-160, ChaosMaximumHitTaken=5000)
        self.assertAlmostEqual(g.penalty(dict(capped, ChaosResist=0)), 60 * generate.CHAOS_PENALTY)
        self.assertAlmostEqual(g.penalty(dict(capped, ChaosResist=-8)), 68 * generate.CHAOS_PENALTY + 8 * generate.CHAOS_FLOOR_PENALTY)
        self.assertEqual(g.penalty(dict(full, FireResist=75, ColdResist=75, LightningResist=-160, ChaosResist=-60)), 0)  # immune
        # v19: life + energy shield below the floor costs LIFE_FLOOR_PENALTY a point once the tree has grown; energy
        # shield counts; with an author's items the floor may be lower
        immune = {"FireResist": 75, "ColdResist": 75, "LightningResist": -160, "ChaosResist": -60}
        self.assertAlmostEqual(g.penalty(dict(immune, Life=3600)), 400 * generate.LIFE_FLOOR_PENALTY)
        self.assertAlmostEqual(g.penalty(dict(immune, Life=1, EnergyShield=3999)), 0)
        self.assertAlmostEqual(g.penalty(dict(immune, Life=5000)), 0)
        g.life_floor = 3400
        self.assertAlmostEqual(g.penalty(dict(immune, Life=3300)), 100 * generate.LIFE_FLOOR_PENALTY)
        g.life_floor_later = True  # while the tree grows the pool is not penalised
        self.assertAlmostEqual(g.penalty(dict(immune, Life=1000)), 0)
        g.resists_later = True  # while supports are chosen only the soft term counts
        self.assertAlmostEqual(g.penalty(dict(capped, ChaosResist=-8)), 68 * generate.CHAOS_PENALTY)
        g.resists_later = False
        with self.assertRaises(SystemExit):
            generate.Generator("Storm Call", "Assassin", build_around="No Such Unique")

    def test_skills_that_need_a_special_weapon_setup(self):
        for skill, asc, attribute, label in (("Explosive Concoction", "Trickster", "Dex", "empty main hand + shield"),
                                             ("Mana-Infused Staff", "Elementalist", "Int", "spell staff")):
            r = WORKER.call("create_build", {"ascendancy": asc, "skill": skill, "level": 90})
            options = generate.weapon_options(r["skillInfo"], attribute)
            self.assertEqual([lab for lab, _ in options], [label])
            m = WORKER.call("try", {"xml": r["xml"], "name": "t", "candidates": [self.gear(r, attribute)]})[0]["metrics"]
            self.assertGreater(m["playerDPS"], 0, skill)

    def test_minion_skill_choice_is_undone(self):
        r = WORKER.call("create_build", {"ascendancy": "Necromancer", "skill": "Summon Reaper", "level": 90})
        gear = self.gear(r, "Int")
        first, combo, after = (x["metrics"] for x in WORKER.call("try", {"xml": r["xml"], "name": "t", "changes": gear, "candidates": [
            [], [{"type": "minion_skill", "skill": "Combo Slash"}], []]}))
        self.assertEqual(first["minionDPS"], 0)  # Consume: a heal
        self.assertGreater(combo["minionDPS"], 0)
        self.assertEqual(after["minionSkill"], first["minionSkill"])

if __name__ == "__main__":
    unittest.main()
