"""Tests for `sim.manual`: presses resolved by the game rules with no Lua engine.

The claim that matters is equivalence. Feeding an engine-driven fight's own presses back
through `ManualSimulation` has to reproduce that fight exactly; everything the adapter adds
(target checks, codas, haste) is then tested against cases the engine never produces.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sim import manual  # noqa: E402
from sim.core import SimulationError  # noqa: E402
from sim.manual import ManualSimulation, Press, record_presses, run_presses  # noqa: E402
from sim.runconfig import DowntimeWindow, FightConfig, SimConfigError  # noqa: E402
from sim.tables import Tables  # noqa: E402

S = 1_000_000
TABLES = Tables.load()


def at(seconds: float, key: str) -> Press:
    return Press(int(round(seconds * S)), key)


def fight(*presses: Press, seconds: float = 60.0, options: dict | None = None, **config):
    config.setdefault("tick_offset_s", 1.0)
    return run_presses(
        FightConfig(seconds=seconds, seed=1, **config), presses, TABLES, **(options or {})
    )


def verdicts(result: ManualSimulation) -> list[str]:
    return [o.reason or "ok" for o in result.outcomes]


def signature(sim) -> tuple:
    return (
        [(c.t_s, c.key, c.potency, c.is_gcd) for c in sim.casts],
        list(sim.damage_events),
        dict(sim.wasted_procs),
        sim.soul_voice,
        sim.repertoire,
        sorted(sim.codas),
    )


class TestEquivalence(unittest.TestCase):
    """The engine's presses give the engine's fight, byte for byte."""

    def check(self, **config) -> None:
        for seed in (1, 2, 3):
            with self.subTest(seed=seed, **{k: str(v) for k, v in config.items()}):
                setup = FightConfig(seed=seed, **config)
                reference, presses = record_presses(setup, TABLES)
                replay = run_presses(setup, presses, TABLES)
                self.assertGreater(len(presses), 20)
                self.assertEqual(signature(reference), signature(replay))
                self.assertEqual(verdicts(replay), ["ok"] * len(presses))

    def test_short_fight(self) -> None:
        self.check(seconds=60.0)

    def test_long_fight_covers_army_paeon_haste(self) -> None:
        self.check(seconds=300.0)

    def test_ping(self) -> None:
        self.check(seconds=150.0, ping_ms=80.0)

    def test_downtime(self) -> None:
        self.check(seconds=120.0, downtime=(DowntimeWindow(30.0, 45.0),))

    def test_potion(self) -> None:
        self.check(seconds=60.0, use_potion=True)

    def test_engine_is_never_started(self) -> None:
        self.assertIsNone(fight(at(1, "BurstShot")).client)


class TestTargets(unittest.TestCase):
    def test_attack_during_an_outage_is_refused_and_deals_nothing(self) -> None:
        result = fight(
            at(1, "BurstShot"), at(10, "BurstShot"), at(21, "BurstShot"),
            downtime=(DowntimeWindow(5.0, 20.0),),
        )
        self.assertEqual(verdicts(result), ["ok", "no-target", "ok"])
        self.assertEqual([h.t_s for h in result.damage_events], [1.0, 21.0])

    def test_songs_and_buffs_need_no_target(self) -> None:
        result = fight(
            at(10, "WanderersMinuet"), at(11, "RagingStrikes"),
            downtime=(DowntimeWindow(5.0, 20.0),),
        )
        self.assertEqual(verdicts(result), ["ok", "ok"])

    def test_queued_weaponskill_is_judged_when_it_would_fire(self) -> None:
        result = fight(
            at(0, "BurstShot"), at(2.2, "BurstShot"), downtime=(DowntimeWindow(2.4, 10.0),)
        )
        self.assertEqual(verdicts(result), ["ok", "no-target"])

    def test_outage_edges(self) -> None:
        window = (DowntimeWindow(5.0, 20.0),)
        self.assertEqual(verdicts(fight(at(5, "BurstShot"), downtime=window)), ["no-target"])
        self.assertEqual(verdicts(fight(at(20, "BurstShot"), downtime=window)), ["ok"])

    def test_range_loss_refuses_attacks_but_keeps_the_dot(self) -> None:
        window = (DowntimeWindow(5.0, 11.0),)
        presses = (at(0, "Stormbite"), at(6, "BurstShot"))
        ranged = fight(*presses, seconds=12.0, options={"out_of_range": window})
        gone = fight(*presses, seconds=12.0, downtime=window)
        self.assertEqual(verdicts(ranged), ["ok", "out-of-range"])
        ticks = [h.t_s for h in ranged.damage_events if h.source == "dot"]
        self.assertEqual(ticks, [1.0, 4.0, 7.0, 10.0])
        self.assertEqual([h.t_s for h in gone.damage_events if h.source == "dot"], [1.0, 4.0])


class TestRefusals(unittest.TestCase):
    def test_lock(self) -> None:
        result = fight(at(0, "BurstShot"), at(0.599, "Sidewinder"), at(0.6, "Sidewinder"))
        self.assertEqual(verdicts(result), ["ok", "locked", "ok"])

    def test_gcd_queue_window(self) -> None:
        result = fight(at(0, "BurstShot"), at(1.999, "BurstShot"), at(2.0, "BurstShot"))
        self.assertEqual(verdicts(result), ["ok", "gcd-not-ready", "ok"])
        self.assertEqual(result.outcomes[-1].executes_us, 2_500_000)

    def test_queue_can_be_left_to_the_caller(self) -> None:
        result = fight(
            at(0, "BurstShot"), at(2.499999, "BurstShot"), at(2.5, "BurstShot"),
            options={"queue": False},
        )
        self.assertEqual(verdicts(result), ["ok", "gcd-not-ready", "ok"])

    def test_reasons_name_the_cause(self) -> None:
        result = fight(
            at(0, "BlastArrow"), at(1, "ApexArrow"), at(2, "PitchPerfect"),
            at(3, "RadiantFinale"), at(4, "Sidewinder"), at(5, "Sidewinder"),
            at(6, "HeavyShot"), at(7, "NotAnAction"), at(8, "Potion"),
        )
        self.assertEqual(
            verdicts(result),
            ["missing-status", "no-resource", "no-resource", "no-resource", "ok",
             "on-cooldown", "missing-status", "unknown-action", "no-resource"],
        )

    def test_finale_needs_a_coda(self) -> None:
        result = fight(at(0, "RadiantFinale"), at(1, "MagesBallad"), at(2, "RadiantFinale"))
        self.assertEqual(verdicts(result), ["no-resource", "ok", "ok"])

    def test_every_reason_is_declared(self) -> None:
        seen = set()
        for seed in range(1, 13):
            document = manual._random_fixture(seed, 60.0, TABLES)
            seen |= {step["reason"] for step in document["steps"]} - {""}
        self.assertLessEqual(seen, set(manual.REASONS))
        self.assertGreaterEqual(len(seen), 7)


class TestDotTickEdges(unittest.TestCase):
    """The server tick runs before an action at the same microsecond."""

    def ticks(self, press_us: int) -> list[float]:
        result = fight(Press(press_us, "Stormbite"), seconds=8.0, tick_offset_s=1.0)
        return [h.t_s for h in result.damage_events if h.source == "dot"]

    def test_just_before_on_and_just_after(self) -> None:
        self.assertEqual(self.ticks(3_999_999), [4.0, 7.0])
        self.assertEqual(self.ticks(4_000_000), [7.0])
        self.assertEqual(self.ticks(4_000_001), [7.0])


class TestDriving(unittest.TestCase):
    def test_time_cannot_go_back(self) -> None:
        sim = ManualSimulation(FightConfig(seconds=10.0), TABLES)
        sim.press(at(5, "BurstShot"))
        with self.assertRaises(SimulationError):
            sim.press(at(4, "BurstShot"))

    def test_nothing_after_the_end(self) -> None:
        sim = ManualSimulation(FightConfig(seconds=10.0), TABLES)
        with self.assertRaises(SimulationError):
            sim.press(at(11, "BurstShot"))
        sim.finish()
        with self.assertRaises(SimulationError):
            sim.press(at(10, "BurstShot"))

    def test_run_is_refused(self) -> None:
        with self.assertRaises(SimulationError):
            ManualSimulation(FightConfig(seconds=10.0), TABLES).run()

    def test_an_empty_fight_is_allowed(self) -> None:
        self.assertEqual(fight().fixture()["steps"], [])


class TestFixtures(unittest.TestCase):
    def test_same_seed_same_document(self) -> None:
        first = manual._random_fixture(6, 60.0, TABLES)
        self.assertEqual(json.dumps(first), json.dumps(manual._random_fixture(6, 60.0, TABLES)))

    def test_rolls_explain_every_proc(self) -> None:
        document = manual._random_fixture(3, 90.0, TABLES)
        rolls = document["rolls"]
        self.assertTrue(rolls["hawks_eye"])
        self.assertTrue(rolls["repertoire"])
        self.assertTrue(all(0.0 <= roll < 1.0 for name in rolls for roll in rolls[name]))

    def test_final_state_has_the_haste_of_the_final_stacks(self) -> None:
        for seed in range(1, 6):
            fight_ = run_presses(FightConfig(seconds=20.0, seed=seed), [at(0, "ArmysPaeon")], TABLES)
            final = fight_.fixture()["final"]
            self.assertGreater(final["paeonStacks"], 0)
            self.assertEqual(final["gcdUs"], 2_500_000 - 100_000 * final["paeonStacks"])

    def test_first_tick_matches_the_fight(self) -> None:
        config = FightConfig(seconds=20.0, seed=9)
        document = run_presses(config, [at(0, "Stormbite")], TABLES).fixture()
        ticks = [hit["tUs"] for hit in document["hits"] if hit["source"] == "dot"]
        self.assertEqual(ticks[0], document["tickOffsetUs"])

    def test_engine_fixture_without_a_queue_is_playable(self) -> None:
        document = manual._engine_fixture(1, 150.0, TABLES, queue=False)
        accepted = [step for step in document["steps"] if step["accepted"]]
        self.assertGreater(len(accepted), 0.98 * len(document["steps"]))
        self.assertTrue(all(step["executesUs"] == step["tUs"] for step in accepted))
        self.assertLessEqual({"ApexArrow", "BlastArrow", "ArmysPaeon", "RadiantEncore"},
                             {step["key"] for step in accepted})

    def test_trace_errors_name_the_field(self) -> None:
        good = {"schemaVersion": 1, "endUs": 10 * S, "presses": []}
        for change, expected in (
            ({"schemaVersion": 2}, "schemaVersion"),
            ({"colour": 1}, "colour"),
            ({"presses": [{"tUs": 1}]}, r"presses\[0\]"),
            ({"presses": [{"tUs": 11 * S, "key": "BurstShot"}]}, r"presses\[0\].tUs"),
            ({"downtime": [[1]]}, r"downtime\[0\]"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(SimConfigError, expected):
                manual.load_trace({**good, **change})

    def test_command_line(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            trace = Path(folder) / "opener.json"
            trace.write_text(json.dumps({
                "schemaVersion": 1, "endUs": 10 * S,
                "presses": [{"tUs": 0, "key": "Stormbite"}, {"tUs": 100, "key": "Sidewinder"}],
            }), encoding="utf-8")
            out = Path(folder) / "fixture.json"
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                self.assertEqual(manual.main(["--trace", str(trace), "--json", str(out)]), 0)
                self.assertEqual(manual.main(["--random", "2", "--out", folder]), 0)
            self.assertIn("locked", printed.getvalue())
            self.assertEqual(json.loads(out.read_text())["name"], "opener")
            self.assertTrue((Path(folder) / "random-0002.json").is_file())
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(manual.main(["--random", "2"]), 2)


if __name__ == "__main__":
    unittest.main()
