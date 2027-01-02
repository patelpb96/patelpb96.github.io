"""python -m unittest discover projects/model-tracker -p "test_*.py" -v"""
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import build_effort
import build_snapshot as bs
from scraper import aa_source as aa, triage


def rec(slug, name, creator, index, **kw):
    r = {"slug": slug, "name": name, "deprecated": False, "isReasoning": True, "isOpenWeights": False,
         "modelCreatorName": creator, "contextWindowTokens": 1_000_000, "intelligenceIndex": index,
         "omniscience": 30.0, "scores": {"terminalbench-4-0": 0.5, "hle-diamond": 0.25, "aa-briefcase": 1500.0},
         "intelligenceIndexCostPerTask": 2.5, "intelligenceIndexTimePerTask": 600.0, "price1mInputTokens": 2,
         "price1mOutputTokens": 6, "outputSpeed": 80.0, "timeToFirstAnswerToken": 12.0}
    r.update(kw)
    return r


def page(records):
    """An HTML page in the same shape as the real one: the data lives in self.__next_f.push([1,"..."]) chunks."""
    payload = '1:["$","div",null,{"rows":' + json.dumps(records, separators=(",", ":")) + "}]"   # compact, like the real one
    half = len(payload) // 2                                        # split mid-record: the parser must join chunks
    chunks = "".join(f"<script>self.__next_f.push([1,{json.dumps(c)}])</script>" for c in (payload[:half], payload[half:]))
    return f"<html><body><table><tr><td>x</td></tr></table>{chunks}</body></html>"


FILLER = [rec(f"filler-{i}", f"Filler {i} (High)", "Nobody", 5.0 + i * 0.1) for i in range(20)]
RECS = FILLER + [
    rec("grok-4-7", "Grok 4.7 (Xhigh)", "SpaceXAI", 35.48, contextWindowTokens=500_000),
    rec("grok-4-7-low", "Grok 4.7 (Low)", "SpaceXAI", 31.1),
    rec("kimi-k3-1-pro", "Kimi K3.1 Pro", "Kimi", 46.5),
    rec("qwen3-8-max-0902", "Qwen3.8 Max (0902)", "Alibaba", 33.7),
    rec("old-thing", "Old Thing (Max)", "Acme", 40.0, deprecated=True),
    rec("mistral-large-4", "Mistral Large 4 (High)", "Mistral", 26.1),
]


class AASourceTests(unittest.TestCase):
    def test_records_survive_chunking_and_escaping(self):
        got = aa.records(page(RECS))
        self.assertEqual(len(got), len(RECS))
        self.assertEqual(got[-6]["slug"], "grok-4-7")

    def test_records_in_the_2026_11_14_shape_still_parse(self):
        # AA moved "slug" under "release" and put an "id" first; the parser used to anchor on '{"slug":"' and found 0.
        def reshape(r):
            r = dict(r)
            slug = r.pop("slug")
            return {"id": f"uuid-{slug}", "release": {"slug": slug, "name": r["name"]}, **r}
        got = aa.records(page([reshape(r) for r in RECS]))
        self.assertEqual(len(got), len(RECS))                       # the nested "release" object is not counted twice
        chosen = {b["model_id"]: b for b in aa.select(got, 25, set())}
        self.assertEqual(chosen["spacexai/grok-4-7"]["effort"], "Xhigh")

    def test_layout_change_is_loud(self):
        with self.assertRaises(aa.SourceError):
            aa.records("<html>no flight data</html>")
        with self.assertRaises(aa.SourceError):
            aa.records(page(RECS[:5]))                       # too few records: refuse rather than publish a thin table

    def test_effort_is_split_but_versions_are_kept(self):
        self.assertEqual(aa.base_name("Grok 4.7 (Xhigh)"), ("Grok 4.7", "Xhigh"))
        self.assertEqual(aa.base_name("Claude Opus 5.5 (Max, Default Fallback)"), ("Claude Opus 5.5", "Max"))
        self.assertEqual(aa.base_name("Qwen3.8 Max (0902)"), ("Qwen3.8 Max (0902)", ""))

    def test_selection_keeps_best_variant_and_threshold(self):
        chosen = aa.select(aa.records(page(RECS)), 30, {"mistral/mistral-large-4"})
        ids = [c["model_id"] for c in chosen]
        self.assertEqual(ids, ["moonshot/kimi-k3-1-pro", "spacexai/grok-4-7", "alibaba/qwen3-8-max-0902", "mistral/mistral-large-4"])
        grok = next(c for c in chosen if c["model_id"] == "spacexai/grok-4-7")
        self.assertEqual((grok["effort"], grok["rec"]["intelligenceIndex"]), ("Xhigh", 35.48))   # Xhigh beat Low
        self.assertNotIn("acme/old-thing", ids)                                                     # deprecated

    def test_renamed_creator_keeps_its_company_and_unknown_ones_fall_back(self):
        self.assertEqual(aa.creator(rec("grok-5", "Grok 5", "SpaceX", 59.8)), ("spacexai", "SpaceXAI"))
        self.assertEqual(aa.creator(rec("x", "X", "China Telecom AI", 30.0)), ("china-telecom-ai", "China Telecom AI"))
        chosen = aa.select([rec("grok-5", "Grok 5 (High)", "SpaceX", 59.8), rec("grok-4-7", "Grok 4.7", "SpaceXAI", 35.5)], 30, set())
        self.assertEqual([(c["model_id"], c["org"]) for c in chosen],
                         [("spacexai/grok-5", "SpaceXAI"), ("spacexai/grok-4-7", "SpaceXAI")])

    def test_names_outside_latin_letters_get_their_own_ids(self):
        zhipu, moonshot, star, fire = "\u667a\u8c31", "\u6708\u4e4b\u6697\u9762", "\u661f\u8fb0 5.0", "\u661f\u706b 5.0"
        recs = [rec("a", "GLM 9", zhipu, 50.0), rec("b", "GLM 9", moonshot, 45.0),
                rec("c", star, "China Telecom AI", 44.0), rec("d", fire, "China Telecom AI", 43.0)]
        ids = [c["model_id"] for c in aa.select(recs, 30, set())]
        self.assertEqual(len(set(ids)), 4)                                  # used to be two: "/glm-9" and "china-telecom-ai/5-0"
        for mid in ids:
            self.assertRegex(mid, r"^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*$")
        self.assertEqual(ids, [c["model_id"] for c in aa.select(recs, 30, set())])
        for name, slug in (("Qwen3.8 Max (0902)", "qwen3-8-max-0902"), ("Z.ai", "z-ai"), ("GLM\u20115.4\u2122", "glm-5-4")):
            self.assertEqual(aa.slugify(name), slug)                        # punctuation alone never adds a hash
        self.assertEqual(aa.slugify(zhipu), "8bcef512")                     # a fixed value: the same in every process and run
        self.assertEqual(aa.slugify("Cafe\u0301 2"), aa.slugify("Caf\u00e9 2"))   # one name, composed or not
        self.assertEqual(aa.slugify(star), aa.slugify("\u661f\u8fb0-5.0"))      # spacing and punctuation do not re-key it
        self.assertEqual(aa.slugify(star), aa.slugify("  \u661f\u8fb0  5.0\u2122"))

    def test_first_sight_of_a_company_is_noted_once(self):
        known = [{"model_id": "zai/glm-5-4", "org": "Z AI"}, {"model_id": "openai/gpt-6-sol", "org": "OpenAI"}]
        chosen = aa.select([rec("a", "GLM-5.4", "Zhipu", 50.0), rec("b", "GPT-6 Sol", "OpenAI", 49.0)], 30, set())
        self.assertEqual(aa.notices(chosen, known), {"new_companies": ["Zhipu"],
                                                     "possible_renames": ["zhipu/glm-5-4 (already tracked as zai/glm-5-4)"]})
        self.assertEqual(aa.notices(chosen, known + [{"model_id": "zhipu/glm-5-4", "org": "Zhipu"}]),
                         {"new_companies": [], "possible_renames": []})

    def test_observations_convert_units(self):
        chosen = aa.select(aa.records(page(RECS)), 35, set())
        obs = aa.observations(chosen, "2026-11-07")
        by = {(r["model_id"], r["benchmark_id"]): r["value"] for r in obs["score_obs"]}
        g = "spacexai/grok-4-7"
        self.assertEqual(by[(g, "aa_intelligence_index")], "35.5")
        self.assertEqual(by[(g, "aa_time_per_task")], "10.0")              # 600 s -> 10 min
        self.assertEqual(by[(g, "aa_context_window")], "500.0")            # thousands of tokens
        self.assertEqual(by[(g, "aa_terminalbench_4")], "50.0")            # fraction -> %
        self.assertEqual(by[(g, "aa_briefcase_elo")], "1500.0")            # Elo stays as published
        price = next(p for p in obs["price_obs"] if p["model_id"] == g)
        self.assertEqual(price["blended_3to1_per_1m"], "3.0")              # (3*2 + 6) / 4
        self.assertTrue(all(r["origin"] == "scraped" and r["source_url"] == aa.URL for r in obs["score_obs"]))


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.seed = self.tmp / "seed"
        shutil.copytree(bs.DEFAULT_SEED, self.seed, ignore=shutil.ignore_patterns("aa"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_refresh_is_append_only_and_hand_models_win(self):
        chosen = aa.select(aa.records(page(RECS)), 30, {"mistral/mistral-large-4"})
        first = aa.write(self.seed, aa.observations(chosen, "2026-11-07"), bs.TABLES)
        again = aa.write(self.seed, aa.observations(chosen, "2026-11-07"), bs.TABLES)
        later = aa.write(self.seed, aa.observations(chosen, "2026-11-08"), bs.TABLES)
        self.assertGreater(first["score_obs"], 0)
        self.assertEqual(again["score_obs"], 0)                            # same day: nothing new
        self.assertEqual(later["score_obs"], first["score_obs"])           # next day: a fresh row per metric (flat line = checked)
        snap, errs = bs.build(self.seed)
        self.assertEqual(errs, [])
        models = {m["model_id"]: m for m in snap["models"]}
        self.assertEqual(models["mistral/mistral-large-4"]["origin"], "manual")   # the hand row's attributes are kept
        self.assertIn("spacexai/grok-4-7", models)

    def test_one_odd_price_or_speed_costs_only_that_value(self):
        recs = [rec("a", "Neg In", "Acme", 50.0, price1mInputTokens=-1), rec("b", "Neg Out", "Acme", 49.0, price1mOutputTokens=-0.5),
                rec("c", "Crawl", "Acme", 48.0, outputSpeed=0.04), rec("d", "Backwards", "Acme", 47.0, outputSpeed=-3),
                rec("e", "Free", "Acme", 46.0, price1mInputTokens=0, price1mOutputTokens=0), rec("f", "Fine", "Acme", 45.0)]
        obs = aa.observations(aa.select(recs, 30, set()), "2026-11-07")
        prices = {r["model_id"]: r["blended_3to1_per_1m"] for r in obs["price_obs"]}
        speeds = {r["model_id"]: r["tok_per_s"] for r in obs["speed_obs"]}
        self.assertEqual(prices, {"acme/crawl": "3.0", "acme/backwards": "3.0", "acme/free": "0.0", "acme/fine": "3.0"})
        self.assertEqual(speeds, {m: "80.0" for m in ("acme/neg-in", "acme/neg-out", "acme/free", "acme/fine")})
        aa.write(self.seed, obs, bs.TABLES)
        snap, errs = bs.build(self.seed)
        self.assertEqual(errs, [])
        self.assertLessEqual({f"acme/{m}" for m in ("neg-in", "neg-out", "crawl", "backwards", "free", "fine")},
                             {m["model_id"] for m in snap["models"]})             # the models themselves stay

    def refresh(self, records):
        """aa_source.main on a saved page, against the temporary seed and without writing the public effort.json."""
        html = self.tmp / "page.html"
        html.write_text(page(records), encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(bs, "DEFAULT_SEED", self.seed), mock.patch.object(build_effort, "build"), contextlib.redirect_stdout(out):
            aa.main(["refresh", "--html", str(html), "--day", "2026-11-07"])
        return json.loads(out.getvalue())

    def test_a_field_lost_for_every_model_stops_the_refresh_before_it_writes(self):
        for bad, table in (({"price1mInputTokens": -1}, "price_obs"), ({"price1mInputTokens": None, "price1mOutputTokens": None}, "price_obs"),
                           ({"price1mInputTokens": None}, "price_obs"),                                   # one side lost: no blend
                           ({"price1mInputTokens": 2e-6, "price1mOutputTokens": 6e-6}, "price_obs"),      # per token: rounds to 0
                           ({"outputSpeed": 0.04}, "speed_obs"), ({"outputSpeed": None}, "speed_obs")):
            with self.subTest(bad=bad), self.assertRaisesRegex(aa.SourceError, table):
                self.refresh([{**r, **bad} for r in RECS])
            self.assertFalse((self.seed / "aa").exists())

    def test_a_partial_loss_is_named_in_the_summary_and_does_not_stop_the_refresh(self):
        got = self.refresh(RECS + [rec("neg", "Neg", "Acme", 50.0, price1mInputTokens=-1), rec("slow", "Slow", "Acme", 49.0, outputSpeed=0.04),
                                   rec("none", "None", "Acme", 48.0, price1mInputTokens=None, price1mOutputTokens=None, outputSpeed=None)])
        self.assertEqual(got["dropped"], {"price": ["acme/neg"], "speed": ["acme/slow"]})      # not published is not "dropped"
        self.assertIn("Acme", got["new_companies"])
        self.assertEqual(bs.build(self.seed)[1], [])

    def test_a_second_run_has_nothing_new_to_note(self):
        first = self.refresh(RECS + [rec("neo", "Neo", "Acme", 50.0)])
        self.assertTrue(first["new_companies"])
        again = self.refresh(RECS + [rec("neo", "Neo", "Acme", 50.0)])
        self.assertEqual((again["new_companies"], again["possible_renames"]), ([], []))

    def test_notes_become_an_annotation_on_the_scheduled_run_only(self):
        for env, expected in (({"GITHUB_ACTIONS": "true"}, "::warning title=Model tracker: new company or possible rename::"), ({}, None)):
            shutil.rmtree(self.seed / "aa", ignore_errors=True)
            err = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=False), contextlib.redirect_stderr(err):
                if not env:
                    os.environ.pop("GITHUB_ACTIONS", None)
                got = self.refresh(RECS + [rec("neo", "Neo", "Acme", 50.0)])    # stdout still parses as JSON
            self.assertTrue(got["new_companies"])
            if expected:
                self.assertEqual(err.getvalue().count("\n"), 1)
                self.assertTrue(err.getvalue().startswith(expected))
            else:
                self.assertEqual(err.getvalue(), "")

    def test_a_missing_hand_seed_stops_the_refresh_before_it_writes(self):
        (self.seed / "models.csv").unlink()
        with self.assertRaises(FileNotFoundError):
            self.refresh(RECS)
        self.assertFalse((self.seed / "aa").exists())


class StaleTests(unittest.TestCase):
    NOW = datetime(2026, 11, 7, 19)

    def test_redated_old_stories_are_flagged(self):
        self.assertTrue(triage.stale_reasons("Switzerland launched Apertus in September 2025.", "https://x.com/a", self.NOW, 750))
        self.assertTrue(triage.stale_reasons("A new model.", "https://x.com/2024/03/new-model/", self.NOW, 750))

    def test_current_stories_pass(self):
        self.assertEqual(triage.stale_reasons("On November 7, 2026 Acme released Orbit-9, beating its 2025 model.",
                                              "https://x.com/2026/11/orbit/", self.NOW, 750), [])
        self.assertEqual(triage.stale_reasons("Acme released Orbit-9 today.", "https://x.com/a", self.NOW, 750), [])


if __name__ == "__main__":
    unittest.main()
