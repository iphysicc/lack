"""Recall and hook behavior on synthetic data. No external sessions or private content."""
import json
import re
import time
from unittest import mock

from lacklib import check, corrections, recall
from tests.test_hooks import Base, note_text


class Quality(Base):
    def test_compact_keeps_global_decisions_and_recall(self):
        from lacklib import index
        self.write(".local/config.json", '{"compact_index":true}')
        self.good_note("store", desc="Indigo widgets")
        self.decision("rule", "global", "Global behavior")
        self.decision("old", "global", "Rejected: previous choice", status="rejected")
        text = index.render_index(self.brain)
        self.assertIn("## Notes\nstore", text)
        self.assertNotIn("Indigo widgets", text)
        self.assertIn("Global behavior", text)
        self.assertIn("REJECTED old", text)
        self.assertEqual(self.names("indigo widgets")[0], "store")

    def test_stale_references_beyond_decision_titles(self):
        self.write(".local/config.json", json.dumps({"obsolete_claims": {"store": ["store is in test"]}}))
        self.good_note("store")
        self.good_note("billing", desc="The store is in TEST")
        self.decision("switch", "store", "Retire old widgets", "retires: older widgets\n")
        self.write("skills/demo/SKILL.md", "---\nname: demo\ndescription: Check store\n---\nUse older widgets")
        found = {f.rel for f in check.check(self.brain) if f.code == "retired-topic"}
        self.assertEqual(found, {"notes/billing.md", "skills/demo/SKILL.md"})

    def decision(self, name, area, desc, extra="", status="active"):
        self.write("decisions/%s.md" % name, note_text(
            name, desc=desc, extra="status: %s\narea: %s\nsource: owner\n%s" % (status, area, extra)))

    def names(self, text, cwd=""):
        return re.findall(r"notes/([\w-]+).md", recall.suggest(self.brain, text, cwd))

    def test_bilingual(self):
        examples = [
            ("usage-limits", "Shared usage limits", "KULLANIM LİMİTLERİ neydi", "usage limits"),
            ("payments", "Billing, refunds and checkout", "ödeme ve iade", "billing and refunds"),
            ("desktop", "Desktop terminal", "masaüstü uygulamasında terminal", "desktop terminal"),
            ("team-mobile", "Team mobile app notifications", "team mobil bildirimleri", "team mobile"),
            ("support-agent", "Customer support agent", "destek asistanı", "support assistant"),
            ("vpn-service", "VPN devices", "VPN'e cihaz ekleyelim", "add a device to vpn"),
        ]
        self.good_note("team")
        for name, desc, _, _ in examples:
            self.good_note(name, desc=desc)
        for name, _, tr, en in examples:
            for q in (tr, en, name):
                with self.subTest(q=q):
                    self.assertEqual(self.names(q)[:1], [name])
        self.assertEqual(self.names("bambaşka bir şey"), [])
        self.assertEqual(self.names("team"), ["team"])

    def test_path_mapping_and_task_override(self):
        for name in ("alpha", "beta", "gamma"):
            self.good_note(name)
        root = str(self.tmp / "mobile" / "client")
        self.write(".local/config.json", json.dumps({
            "recall_repos": {"client": "alpha", root: "beta"},
            "recall_aliases": {"gamma": ["hesap kurtarma"]}}))
        self.assertEqual(self.names("", root)[0], "beta")
        self.assertEqual(self.names("", str(self.tmp / "web/client"))[0], "alpha")
        self.assertEqual(self.names("hesap kurtarma", root)[0], "gamma")
        self.assertNotIn("beta", self.names("totally unrelated", root))
        self.assertEqual(self.names("", str(self.tmp / "mobile/client2")), [])

    def test_topic_from_current_decision_and_budget(self):
        self.good_note("alpha")
        self.decision("old", "alpha", "Archive violet widgets", "superseded_by: new\n", "superseded")
        self.decision("new", "alpha", "Use indigo containers", "supersedes: old\n")
        self.decision("other", "alpha", "Rejected: " + "abc " * 36, status="rejected")
        self.assertEqual(self.names("violet widgets"), [])
        self.assertEqual(self.names("indigo containers"), ["alpha"])
        text = recall.suggest(self.brain, "alpha", limit=160)
        self.assertLessEqual(len(text), 160)
        self.assertIn("Use indigo containers", text)
        self.assertNotIn("abc", text)
        self.assertIn("more", text)

    def test_retirement_across_areas(self):
        for name in ("alpha", "beta"):
            self.good_note(name)
        self.decision("new", "alpha", "The store now uses plans", "retires: store packs, voucher books\n")
        self.decision("old", "beta", "Store packs can be bought online")
        self.decision("valid", "beta", "Cloud packs can be bought online")
        found = [f.rel for f in check.check(self.brain) if f.code == "retired-topic"]
        self.assertEqual(found, ["decisions/old.md"])
        self.decision("old", "beta", "Store packs can be bought online", "superseded_by: new\n", "superseded")
        self.assertNotIn("retired-topic", [f.code for f in check.check(self.brain)])

    def test_multiple_predecessors_and_cycle(self):
        self.good_note("alpha")
        for name in ("old", "older"):
            self.decision(name, "alpha", "Previous", "superseded_by: new\n", "superseded")
        self.decision("new", "alpha", "Current", "supersedes: old, older\n")
        self.assertNotIn("decision-chain", [f.code for f in check.check(self.brain)])
        self.decision("new", "alpha", "Current", "superseded_by: old\n", "superseded")
        self.assertIn("decision-chain", [f.code for f in check.check(self.brain)])

    def test_shared_shell_reads(self):
        for name in ("alpha", "beta"):
            self.good_note(name)
            self.decision(name + "-choice", name, "Choose " + name)
        for agent in ("claude", "antigravity", "codex"):
            text = self.post("Bash", session=agent, agent=agent, cwd=str(self.root),
                             command="cat notes/{alpha,beta}.md").context
            for name in ("alpha", "beta"):
                self.assertIn("Choose " + name, text)

    def test_nested_review_days(self):
        self.write("notes/example.md", note_text("example").replace("  type: project", "  type: project\n  review_days: 0"))
        self.assertIn("review-days", [f.code for f in check.check(self.brain)])

    def test_adapter_receipts_are_scoped_to_session_and_turn(self):
        now = int(time.time())
        self.write("rules/general.md", note_text("general", typ="feedback"))
        for agent, prefix in (("antigravity", "agy_"), ("codex", "codex_")):
            self.post("Write", agent=agent, session=prefix + "example", file_path=str(self.root / "rules/general.md"))
            turns = [(agent, "example", now - 20, "wrong choice"),
                     (agent, "example", now - 10, "wrong colour"),
                     (agent, "other", now - 5, "wrong size")]
            with mock.patch("lacklib.transcripts.turns", return_value=turns):
                self.assertEqual([r.text for r in corrections.recorded(self.brain)], ["wrong colour"])
                self.assertCountEqual([c.text for c in corrections.find(self.brain)], ["wrong choice", "wrong size"])

    def test_private_examples_fail_closed(self):
        self.good_note("alpha")
        self.assertEqual(recall.benchmark(self.brain)[0], 2)
        path = ".local/recall-cases.json"
        self.write(path, json.dumps([{"query": "unrelated", "expect": None}]))
        self.assertEqual(recall.benchmark(self.brain)[0], 0)
        self.write(path, json.dumps([{"query": "unrelated", "expect": "alpha"}]))
        self.assertEqual(recall.benchmark(self.brain)[0], 1)
        self.write(path, "[]")
        self.assertEqual(recall.benchmark(self.brain)[0], 2)

    def test_decision_preview_balances_status_without_dropping_topic_hit(self):
        self.good_note("example")
        for i in range(4):
            self.decision("option-%d" % i, "example", "Rejected: variant %d" % i, status="rejected")
        for label in ("one", "two", "three"):
            self.decision(label, "example", "Current theme " + label)
        default = recall.suggest(self.brain, "example")
        self.assertIn("REJECTED", default)
        self.assertIn("ACTIVE", default)
        self.assertEqual(recall.suggest(self.brain, "example theme").count("ACTIVE"), 3)

    def test_alias_does_not_override_an_exact_name(self):
        self.good_note("client")
        self.good_note("other")
        self.write(".local/config.json", '{"recall_aliases":{"other":["client"]}}')
        self.assertEqual(self.names("client")[0], "client")

    def test_inflected_turkish_queries(self):
        examples = {
            "providers": ("Network upstreams", ["ağ sağlayıcılarına bakalım", "ağ sağlayıcılarımızı kontrol et"]),
            "plans": ("Cancel subscription", ["üyeliğimi nasıl iptal ediyorum", "aboneliğimi iptal etmek istiyorum"]),
            "accounts": ("Forgot password", ["şifremi unuttum", "parolamı unuttum", "şifreyi unuttum"]),
            "team-mobile": ("Team mobile app", ["ekip mobildeki hatalar"]),
            "client": ("App settings", ["uygulamasının ayarları"]),
        }
        for name, (desc, _) in examples.items():
            self.good_note(name, desc=desc)
        for name, (_, queries) in examples.items():
            for query in queries:
                with self.subTest(query=query):
                    self.assertEqual(self.names(query)[:1], [name])

    def test_recall_words_from_the_machine_config(self):
        self.good_note("ledger", desc="Invoices and the ledger")
        self.good_note("gateway", desc="Edge gateway")
        self.assertEqual(self.names("defter kayıtları"), [])
        self.write(".local/config.json", json.dumps({"recall_words": {
            "defter": "ledger", "Kapı": "gateway", "kullanim": "gateway",      # folded; overrides a built-in word
            "two words": "ledger", "x": "ledger", "bad": 7, "kod": "not one word"}}))
        self.assertEqual(self.names("defter kayıtları")[:1], ["ledger"])
        self.assertEqual(self.names("defterlerimizde ne var")[:1], ["ledger"])      # inflections resolve too
        self.assertEqual(self.names("kapının ayarı")[:1], ["gateway"])
        self.assertEqual(self.names("kullanım")[:1], ["gateway"])
        self.assertEqual(recall.vocabulary({"recall_words": {"kod": "not one word"}})["kod"], "code")
        self.assertIs(recall.vocabulary({"recall_words": ["defter"]}), recall._WORDS)
        self.assertNotIn("defter", recall._WORDS)                                    # the built-in map is not mutated

    def dated_notes(self):
        self.good_note("alpha")
        self.good_note("beta")
        self.decision("2026-12-30-first", "alpha", "Sell blue packs")
        self.decision("2026-12-31-second", "beta", "Sell red packs")
        self.decision("2026-12-31-old", "alpha", "Sell retired packs", status="superseded")
        self.decision("2027-01-01-other", "beta", "Change theme")

    @mock.patch("lacklib.core.today", return_value="2027-01-01")
    def test_date_match_never_revives_old_decisions(self, _):
        self.dated_notes()
        for query in ("dünkü paket mevzusu ne oldu", "yesterday's packs", "dün paketler"):
            result = recall.suggest(self.brain, query)
            self.assertIn("2026-12-31", result)
            self.assertIn("red packs", result)
            self.assertNotIn("retired", result)
            self.assertNotIn("Change theme", result)
            self.assertNotIn("blue packs", result)
        self.assertIn("blue packs", recall.suggest(self.brain, "iki gün önceki paketler"))
        self.assertIn("blue packs", recall.suggest(self.brain, "2026-12-30 packs"))

    @mock.patch("lacklib.core.today", return_value="2027-01-01")
    def test_date_miss_shows_choices_without_claiming_a_match(self, _):
        self.dated_notes()
        text = recall.suggest(self.brain, "bugünkü paket mevzusu")
        self.assertIn("No matching", text)
        self.assertIn("alpha.md", text)
        self.assertIn("beta.md", text)
        self.assertNotIn("ACTIVE", text)
        self.assertNotIn("red packs", text)
        self.assertEqual(self.names("dün akşam ne yedik"), [])
        self.assertEqual(self.names("dünkü paketler alpha"), ["alpha"])

    @mock.patch("lacklib.core.today", return_value="2027-01-04")
    def test_last_week_has_calendar_boundaries(self, _):
        self.dated_notes()
        self.decision("2027-01-04-today", "alpha", "Sell green packs")
        for query in ("geçen haftaki paketler", "last week's packs"):
            text = recall.suggest(self.brain, query)
            self.assertIn("red packs", text)
            self.assertIn("blue packs", text)
            self.assertNotIn("green packs", text)

    @mock.patch("lacklib.core.today", return_value="2027-01-01")
    def test_calendar_recap_and_unrelated_questions(self, _):
        self.dated_notes()
        self.assertIn("red packs", recall.suggest(self.brain, "Dün hangi kararları aldık?"))
        self.assertIn("red packs", recall.suggest(self.brain, "dün ne yaptık"))
        self.assertIn("red packs", recall.suggest(self.brain, "dün alınan kararlar"))
        self.assertIn("blue packs", recall.suggest(self.brain, "2026-12-30"))
        self.assertIn("Change theme", recall.suggest(self.brain, "today's decisions"))
        self.assertEqual(self.names("bugün hava nasıl"), [])
        for q in ("2027-02-31 alpha", "yesterday and today alpha"):
            result = recall.suggest(self.brain, q)
            self.assertIn("Possible topics only", result)
            self.assertNotIn("ACTIVE", result)

    @mock.patch("lacklib.core.today", return_value="2027-01-01")
    def test_avoid_date_matches_from_sibling_topics(self, _):
        self.good_note("store-packs")
        self.good_note("other")
        self.decision("2026-12-30-first", "store-packs", "Sell store packs")
        self.decision("2026-12-31-next", "store-packs", "Change store theme")
        self.decision("2026-12-31-other", "other", "Other packs are free")
        self.write(".local/config.json", '{"recall_aliases":{"store-packs":["store packages"]}}')
        text = recall.suggest(self.brain, "yesterday store packs")
        self.assertIn("No matching", text)
        self.assertNotIn("theme", text)
        self.assertNotIn("other.md", text)
        self.assertIn("Other packs", recall.suggest(self.brain, "dünkü paketler"))

    @mock.patch("lacklib.core.today", return_value="2027-01-01")
    def test_dated_alias_with_additional_topic(self, _):
        self.good_note("shopdesk")
        self.decision("2026-12-30-sales", "shopdesk", "New packages are available")
        self.decision("2026-12-30-layout", "shopdesk", "Update the shop layout")
        self.write(".local/config.json", '{"recall_aliases":{"shopdesk":["shop desk"]}}')
        self.assertIn("New packages", recall.suggest(self.brain, "shop desk decisions two days ago"))
        text = recall.suggest(self.brain, "shop desk paketleri iki gün önce")
        self.assertIn("New packages", text)
        self.assertNotIn("layout", text)
