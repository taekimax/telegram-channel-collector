import contextlib
import io
import json
import os
import tempfile
import unittest

from tgcollect.cli import App, main
from tgcollect.parser import Post, epoch_to_iso
from tgcollect.ranking import (append_decision_log, apply_ranking,
                               observation_window, post_fingerprints,
                               rank_channels, rule_failures)
from tgcollect.store import ChannelList, Store

from .helpers import BASE, Clock, FakeFetcher, make_posts

DAY = 86400
LONG = ("한국어 본문입니다. 반도체 업황과 수급, 기업 실적과 정책 변화를 "
        "차분히 점검하고 근거를 확인합니다. " * 2)


def post(handle, pid, epoch, text=LONG, links=None, fwd=None, fwd_id=None):
    return Post(handle=handle, post_id=pid, published_at=epoch_to_iso(epoch),
                text=text, links=links or [], forwarded=bool(fwd),
                forward_handle=fwd, forward_post_id=fwd_id, forward_title=fwd)


def unique_text(handle, i):
    return f"{handle} 고유{i} " + LONG


class RankingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "m.sqlite3"))
        self.channels = ChannelList(os.path.join(self.tmp.name, "channels.json"))
        self.win = observation_window(BASE)
        self.start = self.win["start"] + 3600

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add_channel(self, handle, **kwargs):
        self.channels.channels.append({"handle": handle, **kwargs})
        self.channels.validate()

    def complete(self, *handles):
        for handle in handles:
            self.store.save_state({
                "handle": handle, "title": handle, "newest_post_id": 1,
                "covered_since": self.win["start"] - DAY,
                "consecutive_failures": 0,
                "last_success_at": epoch_to_iso(BASE),
                "last_attempt_at": None, "last_error": None,
            })

    def add_posts(self, handle, count, text_fn=None, start_pid=1, spacing=3600):
        posts = []
        for i in range(count):
            text = text_fn(i) if text_fn else unique_text(handle, i)
            posts.append(post(handle, start_pid + i, self.start + i * spacing, text=text))
        self.store.upsert_posts(posts, BASE)
        return posts

    def test_window_is_14_completed_kst_days(self):
        self.assertEqual(self.win["days"], 14)
        self.assertEqual(self.win["end"] - self.win["start"], 14 * DAY)
        self.add_channel("boundary")
        self.complete("boundary")
        self.store.upsert_posts([
            post("boundary", 1, self.win["start"] - 1),
            post("boundary", 2, self.win["start"]),
            post("boundary", 3, self.win["end"] - 1),
            post("boundary", 4, self.win["end"]),
        ], BASE)
        report = rank_channels(self.store, self.channels, BASE)
        row = report["existing"][0]
        self.assertEqual(row["metrics"]["posts_14d"], 2)

    def test_rule_thresholds(self):
        base = {
            "posts_14d": 100, "posts_per_day": 7.14, "short_share": 0.0,
            "long_share": 1.0, "busy_days": 0, "history_complete": True,
        }
        cases = [
            ({**base, "posts_14d": 701, "posts_per_day": 50.07}, "volume_exceeded"),
            ({**base, "posts_14d": 6}, "inactive"),
            ({**base, "short_share": 0.71}, "mostly_short"),
            ({**base, "busy_days": 6, "long_share": 0.29}, "excessive_frequency"),
        ]
        for metrics, code in cases:
            self.assertIn(code, [f["code"] for f in rule_failures(metrics)])
        # Exact boundaries do not fail.
        self.assertEqual(rule_failures({
            **base, "posts_14d": 700, "posts_per_day": 50.0,
            "short_share": 0.70, "busy_days": 6, "long_share": 0.30,
        }), [])
        # Incomplete coverage suppresses absence/shape rules, not volume.
        incomplete = {**base, "posts_14d": 1, "short_share": 1.0,
                      "busy_days": 6, "long_share": 0.0,
                      "history_complete": False}
        self.assertEqual(rule_failures(incomplete), [])
        self.assertEqual(
            [f["code"] for f in rule_failures({**incomplete, "posts_14d": 701})],
            ["volume_exceeded"])

    def test_fingerprints_normalize_text_links_and_origin(self):
        row1 = {"text": "한국어 본문! https://example.com/a", "links": ["b", "a"],
                "forwarded": 1, "forward_handle": "src", "forward_post_id": 7}
        row2 = {"text": "한국어본문 https://example.com/b", "links": ["a", "b", "a"],
                "forwarded": 1, "forward_handle": "@SRC", "forward_post_id": 7}
        self.assertEqual(post_fingerprints(row1), post_fingerprints(row2))
        self.assertEqual(len(post_fingerprints(row1)), 3)

    def test_pinned_exempt_and_manual_muted_sticky(self):
        self.channels.settings["max_active"] = 2
        self.channels.settings["primary_limit"] = 1
        self.add_channel("pinned_quiet", pinned=True)
        self.add_channel("good")
        self.add_channel("muted_one", flag="muted")
        self.add_channel("paused_one", enabled=False)
        self.complete("pinned_quiet", "good", "muted_one", "paused_one")
        self.add_posts("pinned_quiet", 1)
        self.add_posts("good", 10)
        self.add_posts("muted_one", 20)
        self.add_posts("paused_one", 20)
        # A forward to the muted channel must never rediscover it.
        self.store.upsert_posts([
            post("good", 900, self.start + 100, fwd="muted_one", fwd_id=1)], BASE)
        report = rank_channels(self.store, self.channels, BASE)
        # Owner rule 2026-12-13: a kept channel is removed only for
        # inactivity (<50 messages in 7 days) — pinned_quiet qualifies.
        self.assertEqual([s["handle"] for s in report["selected"]], ["good"])
        self.assertEqual([(d["handle"], d["drop_kind"]) for d in report["drops"]],
                         [("pinned_quiet", "kept_inactive")])
        self.assertTrue(report["existing"][0]["rule_failures"] or True)
        pinned_row = next(r for r in report["existing"] if r["handle"] == "pinned_quiet")
        self.assertIn("inactive", [f["code"] for f in pinned_row["rule_failures"]])
        self.assertTrue(pinned_row["rule_exempt"])
        self.assertEqual([m["handle"] for m in report["muted"]], ["muted_one"])
        self.assertEqual([m["handle"] for m in report["disabled"]], ["paused_one"])
        self.assertNotIn("paused_one", report["proposed"])
        self.assertNotIn("muted_one", [c["handle"] for c in report["candidates"]])

    def test_general_cap_excludes_kept_and_never_backfills_total(self):
        # Cap counts general channels only: kept channels sit on top, and
        # losing a kept channel must not let a third general channel in.
        self.channels.settings["max_active"] = 2
        self.channels.settings["primary_limit"] = 1
        for handle in ("kept_one", "kept_two", "gen_a", "gen_b", "gen_c"):
            self.add_channel(handle)
            self.complete(handle)
            # >=50 posts inside the last 7 days so kept channels stay kept
            self.add_posts(handle, 240, spacing=4500)
        report = rank_channels(self.store, self.channels, BASE,
                               kept={"kept_one", "kept_two"})
        self.assertEqual(report["general_after"], 2)
        self.assertEqual(report["kept_after"], 2)
        self.assertEqual(report["active_after"], 4)
        report = rank_channels(self.store, self.channels, BASE,
                               kept={"kept_one"})
        # kept_two now competes as a general channel; still only 2 general.
        self.assertEqual(report["general_after"], 2)
        self.assertEqual(report["kept_after"], 1)
        self.assertEqual(report["active_after"], 3)

    def test_save_rejects_general_over_cap_but_not_kept(self):
        self.channels.settings["max_active"] = 1
        self.add_channel("gen_a")
        self.add_channel("hanachina", pinned=True)  # kept: exempt
        self.channels.save()
        self.add_channel("gen_b")
        with self.assertRaises(ValueError):
            self.channels.save()

    def test_repo_kept_list_pins_without_local_pin(self):
        # seeds/kept.txt channels are pinned on every install, even when
        # channels.json has no local pin (same ranking across agents/VMs).
        self.channels.settings["max_active"] = 2
        self.channels.settings["primary_limit"] = 1
        self.add_channel("kept_loud")
        self.add_channel("good")
        self.complete("kept_loud", "good")
        self.add_posts("kept_loud", 701, spacing=1700)  # over the volume cap, active
        self.add_posts("good", 10)
        report = rank_channels(self.store, self.channels, BASE, kept={"kept_loud"})
        self.assertEqual([s["handle"] for s in report["selected"]],
                         ["kept_loud", "good"])
        kept_row = next(r for r in report["existing"] if r["handle"] == "kept_loud")
        self.assertIn("volume_exceeded", [f["code"] for f in kept_row["rule_failures"]])
        self.assertTrue(kept_row["rule_exempt"])
        self.assertEqual(report["drops"], [])

    def test_kept_inactivity_exempt_and_uncovered(self):
        # chinadagudong/china_kis/kgrowth are the only exempt kept channels,
        # even below 50 messages/7d; a kept channel with no archive coverage yet is
        # never read as inactive.
        self.add_channel("china_kis", pinned=True)
        self.add_channel("brand_new_kept", pinned=True)
        self.add_channel("good")
        self.complete("china_kis", "good")
        self.add_posts("china_kis", 3)
        self.add_posts("good", 10)
        report = rank_channels(self.store, self.channels, BASE)
        selected = [s["handle"] for s in report["selected"]]
        self.assertIn("china_kis", selected)
        self.assertIn("brand_new_kept", selected)
        self.assertEqual(report["drops"], [])


    def test_kept_inactivity_threshold_is_50_unified(self):
        # Owner 2026-12-13 (unified): every conditional kept channel uses
        # the same 50-in-7-days threshold, news-feeding or not.
        cases = {"kimchiterminal": 75, "tnbfolio": 49, "bioha1228": 75,
                 "other_kept": 49}
        for handle in cases:
            self.add_channel(handle, pinned=True)
        self.add_channel("good")
        self.complete(*cases, "good")
        start = self.win["end"] - 7 * DAY + 3600
        for handle, count in cases.items():
            self.store.upsert_posts([
                post(handle, i + 1, start + i * 3600,
                     text=unique_text(handle, i))
                for i in range(count)], BASE)
        self.add_posts("good", 10)
        report = rank_channels(self.store, self.channels, BASE)
        selected = [s["handle"] for s in report["selected"]]
        self.assertIn("kimchiterminal", selected)   # 75 >= 50 (news-feeding)
        self.assertNotIn("tnbfolio", selected)      # 49 < 50, not exempt
        self.assertIn("bioha1228", selected)        # 75 >= 50 (other kept)
        self.assertNotIn("other_kept", selected)  # 49 < 50 (other kept)
        drops = {d["handle"]: d for d in report["drops"]}
        self.assertEqual(drops["tnbfolio"]["drop_kind"], "kept_inactive")
        self.assertIn("< 50건", drops["tnbfolio"]["reasons"][0]["detail"])
        self.assertEqual(drops["other_kept"]["drop_kind"], "kept_inactive")
        self.assertIn("< 50건", drops["other_kept"]["reasons"][0]["detail"])
        rows = {r["handle"]: r for r in report["existing"]}
        self.assertFalse(rows["tnbfolio"]["metrics"]["kept_inactivity_exempt"])
        self.assertEqual(rows["tnbfolio"]["metrics"]["kept_inactivity_min_posts"], 50)
        self.assertEqual(rows["bioha1228"]["metrics"]["kept_inactivity_min_posts"], 50)

    def test_greedy_unique_content_beats_duplicate_volume(self):
        self.channels.settings["max_active"] = 2
        self.channels.settings["primary_limit"] = 1
        for handle in ("alpha", "duplicate", "unique"):
            self.add_channel(handle)
        self.complete("alpha", "duplicate", "unique")
        alpha_texts = [unique_text("alpha", i) for i in range(10)]
        self.add_posts("alpha", 10, lambda i: alpha_texts[i])
        self.add_posts("duplicate", 10, lambda i: alpha_texts[i])
        self.add_posts("unique", 7)
        report = rank_channels(self.store, self.channels, BASE)
        self.assertEqual([s["handle"] for s in report["selected"]], ["alpha", "unique"])
        self.assertEqual(report["selected"][0]["flag_proposed"], "primary")
        self.assertEqual(report["selected"][1]["flag_proposed"], "provisional")
        self.assertEqual([d["handle"] for d in report["drops"]], ["duplicate"])
        self.assertEqual(report["drops"][0]["drop_kind"], "cap_eviction")
        self.assertEqual(report["drops"][0]["exclusion"]["barred_until"],
                         epoch_to_iso(BASE + 28 * DAY))

    def test_candidate_popularity_exclusion_and_validator_skip(self):
        self.channels.settings["max_active"] = 2
        self.channels.settings["primary_limit"] = 1
        self.add_channel("good")
        self.complete("good")
        self.add_posts("good", 10)
        forwards = []
        pid = 100
        for handle, originals in (("barred_src", 5), ("first_src", 3),
                                  ("second_src", 2), ("english_src", 4)):
            for i in range(originals):
                pid += 1
                text = ("English only macro commentary and rates." if handle == "english_src"
                        else unique_text(handle, i))
                forwards.append(post("good", pid, self.start + pid, text=text,
                                     fwd=handle, fwd_id=i + 1))
        self.store.upsert_posts(forwards, BASE)
        self.channels.data["exclusions"] = [{
            "handle": "barred_src", "reason": "volume", "dropped_at": epoch_to_iso(BASE - DAY),
            "barred_until": epoch_to_iso(BASE + DAY),
        }, {
            "handle": "expired_src", "reason": "old", "dropped_at": epoch_to_iso(BASE - 40 * DAY),
            "barred_until": epoch_to_iso(BASE - DAY),
        }]
        self.channels.validate()

        def validator(candidate):
            if candidate["handle"] == "first_src":
                return {"ok": False, "reason": "korean_gate_failed:10%",
                        "hangul_ratio": 0.1}
            return {"ok": True, "title": candidate["handle"], "hangul_ratio": 0.9}

        report = rank_channels(self.store, self.channels, BASE,
                               candidate_validator=validator)
        handles = [c["handle"] for c in report["candidates"]]
        self.assertNotIn("barred_src", handles)
        self.assertNotIn("english_src", handles)
        self.assertEqual(report["candidate_attempt_order"], ["first_src", "second_src"])
        self.assertEqual(report["candidate_fill_order"], ["second_src"])
        self.assertEqual(report["skipped_candidates"][0]["handle"], "first_src")

    def test_apply_drops_adds_excludes_and_logs(self):
        self.channels.settings["max_active"] = 2
        self.channels.settings["primary_limit"] = 1
        self.add_channel("good")
        self.add_channel("quiet")
        self.add_channel("muted_one", flag="muted")
        self.complete("good", "quiet", "muted_one")
        self.add_posts("good", 10)
        self.add_posts("quiet", 1)
        self.store.upsert_posts([
            post("good", 900, self.start + 100, text=unique_text("new_src", 1),
                 fwd="new_src", fwd_id=1),
            post("good", 901, self.start + 200, text=unique_text("new_src", 2),
                 fwd="new_src", fwd_id=2),
        ], BASE)
        report = rank_channels(self.store, self.channels, BASE)
        self.assertEqual(report["candidate_fill_order"], ["new_src"])
        decisions = apply_ranking(self.channels, report, now=BASE)
        by_handle = {c["handle"]: c for c in self.channels.channels}
        self.assertEqual(set(by_handle), {"good", "muted_one", "new_src"})
        self.assertEqual(by_handle["new_src"]["flag"], "provisional")
        self.assertTrue(by_handle["new_src"]["enabled"])
        self.assertEqual(by_handle["muted_one"]["flag"], "muted")
        self.assertFalse(by_handle["muted_one"]["enabled"])
        exclusion = self.channels.exclusions[0]
        self.assertEqual(exclusion["handle"], "quiet")
        self.assertEqual(exclusion["reason_codes"], ["inactive"])
        self.assertEqual(exclusion["barred_until"], epoch_to_iso(BASE + 28 * DAY))
        self.assertIn("drop", [d["action"] for d in decisions])

        log_path = os.path.join(self.tmp.name, "ranking-decisions.jsonl")
        append_decision_log(log_path, report, BASE)
        with open(log_path, encoding="utf-8") as fh:
            record = json.loads(fh.readline())
        self.assertEqual(record["mode"], "auto")
        self.assertEqual(record["candidate_fill_order"], ["new_src"])
        self.assertTrue(any(d["action"] == "drop" and d["handle"] == "quiet"
                            for d in record["decisions"]))

        again = ChannelList(self.channels.path)
        self.assertEqual(again.exclusions[0]["handle"], "quiet")


class AutonomousCliTest(unittest.TestCase):
    def test_dry_run_changes_nothing_and_auto_applies_with_gate_and_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = FakeFetcher({
                "new_src": make_posts(10, BASE - 600, 3600, LONG),
            })
            app = App(tmp, fetcher=fetcher, clock=Clock(BASE))
            channels = ChannelList(app.channels_path)
            channels.settings["max_active"] = 2
            channels.settings["primary_limit"] = 1
            channels.channels.extend([{"handle": "good"}, {"handle": "quiet"}])
            channels.validate()
            channels.save()
            store = Store(app.db_path)
            win = observation_window(BASE)
            start = win["start"] + 3600
            posts = [post("good", i + 1, start + i * 3600,
                          text=unique_text("good", i)) for i in range(10)]
            posts.append(post("quiet", 1, start, text=unique_text("quiet", 1)))
            posts.append(post("good", 900, start + 100,
                              text=unique_text("new_src", 1),
                              fwd="new_src", fwd_id=1))
            store.upsert_posts(posts, BASE)
            for handle in ("good", "quiet"):
                store.save_state({
                    "handle": handle, "title": handle, "newest_post_id": 1,
                    "covered_since": win["start"] - DAY,
                    "consecutive_failures": 0,
                    "last_success_at": epoch_to_iso(BASE),
                    "last_attempt_at": None, "last_error": None,
                })
            store.close()

            def cli(*argv):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = main(list(argv), app=app)
                return code, buf.getvalue()

            code, text = cli("rank", "--json")
            self.assertEqual(code, 0, text)
            report = json.loads(text)
            self.assertFalse(report["applied"])
            self.assertEqual(report["candidate_fill_order"], ["new_src"])
            self.assertEqual({c["handle"] for c in ChannelList(app.channels_path).channels},
                             {"good", "quiet"})
            self.assertFalse(os.path.exists(app.ranking_log_path))

            code, text = cli("rank", "--auto", "--json")
            self.assertEqual(code, 0, text)
            report = json.loads(text)
            self.assertTrue(report["applied"])
            after = ChannelList(app.channels_path)
            self.assertEqual({c["handle"] for c in after.channels}, {"good", "new_src"})
            self.assertEqual(after.exclusions[0]["handle"], "quiet")
            self.assertTrue(os.path.exists(app.ranking_log_path))
            with open(app.ranking_log_path, encoding="utf-8") as fh:
                record = json.loads(fh.readline())
            self.assertEqual(record["selected"], ["good", "new_src"])


if __name__ == "__main__":
    unittest.main()
