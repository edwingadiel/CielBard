"""Manual input: resolve timestamped button presses instead of the Lua engine's decisions.

    python -m sim.manual --trace presses.json --json fixture.json
    python -m sim.manual --random 40 --seconds 90 --seed 1 --out fixtures/
    python -m sim.manual --engine 5 --seconds 300 --no-queue --out fixtures/

:class:`~sim.core.Simulation` normally asks the shipped Lua engine what to press on every
pulse.  :class:`ManualSimulation` keeps every game rule and replaces only the source of the
presses, so another implementation of the Bard rules (the CielRaid trainer's C# model) can
be compared with this one action by action.  The Lua engine is never started.

Three things differ from the pulse loop, and each exists because the engine used to do the
job:

* **Haste.** The core refreshes the GCD recast while it mirrors state into the Lua client.
  There is no mirror here, so :meth:`ManualSimulation.press` refreshes it before resolving.
* **Targets.** The engine never asks for an attack without a target, so the core never
  checks.  A person will press anyway: an attack is refused while the target is away or out
  of range.
* **Codas.** The engine never asks for Radiant Finale with no coda.  It is refused here.

Everything a comparison needs is in the output, including the proc rolls in the order they
were consumed.  A port replays those rolls; sharing a numeric seed across languages would
compare random generators rather than rules.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .client import CastRequest
from .core import (
    KEY_FINALE,
    KEY_POTION,
    LEVEL_SYNC_DISABLED,
    US,
    Simulation,
    SimulationError,
)
from .runconfig import DowntimeWindow, FightConfig, SimConfigError
from .tables import SimDataError, Tables

__all__ = [
    "SCHEMA_VERSION",
    "REASONS",
    "Press",
    "PressOutcome",
    "ManualSimulation",
    "record_presses",
    "run_presses",
    "random_presses",
    "load_trace",
]

SCHEMA_VERSION = 1

LOCKED = "locked"
GCD_NOT_READY = "gcd-not-ready"
NO_TARGET = "no-target"
OUT_OF_RANGE = "out-of-range"
MISSING_STATUS = "missing-status"
NO_RESOURCE = "no-resource"
ON_COOLDOWN = "on-cooldown"
UNKNOWN_ACTION = "unknown-action"

#: Every reason a press can be refused for. Part of the fixture format.
REASONS: Tuple[str, ...] = (
    LOCKED,
    GCD_NOT_READY,
    NO_TARGET,
    OUT_OF_RANGE,
    MISSING_STATUS,
    NO_RESOURCE,
    ON_COOLDOWN,
    UNKNOWN_ACTION,
)

#: The random streams whose rolls change what happens next, as opposed to how much
#: damage it does. These are the ones a port has to replay.
PROC_STREAMS: Tuple[str, ...] = ("repertoire", "hawks_eye")


@dataclass(frozen=True)
class Press:
    """One button press: an ability key of `actions.json` at an integer microsecond."""

    t_us: int
    key: str


@dataclass(frozen=True)
class PressOutcome:
    """What the rules did with one press."""

    press: Press
    accepted: bool
    reason: str = ""
    #: When the action fires. Later than the press only for a queued weaponskill.
    executes_us: Optional[int] = None


class _RecordingStream:
    """A `random.Random` stand-in that keeps every roll it hands out."""

    __slots__ = ("_inner", "rolls")

    def __init__(self, inner: random.Random) -> None:
        self._inner = inner
        self.rolls: List[float] = []

    def random(self) -> float:
        value = self._inner.random()
        self.rolls.append(value)
        return value


class ManualSimulation(Simulation):
    """The Bard rules driven by presses. Call :meth:`press` in time order, then :meth:`finish`."""

    def __init__(
        self,
        config: FightConfig,
        tables: Optional[Tables] = None,
        *,
        out_of_range: Sequence[DowntimeWindow] = (),
        queue: bool = True,
    ) -> None:
        """`out_of_range` windows refuse attacks but, unlike `config.downtime`, leave the
        DoTs ticking. With `queue=False` a weaponskill pressed before the GCD is ready is
        refused; use it when the caller does its own queueing.
        """
        super().__init__(config, tables)
        self.out_of_range = tuple(out_of_range)
        if not queue:
            self._queue_window_us = 0
        self.outcomes: List[PressOutcome] = []
        self.states: List[Dict[str, Any]] = []
        self._streams = {
            name: _RecordingStream(self.rng.stream(name)) for name in PROC_STREAMS
        }
        # `SeededRNG.stream` returns the registered object, so registering the recorder is
        # enough: the core draws through it without knowing.
        self.rng._streams.update(self._streams)  # type: ignore[arg-type]
        self._finished = False
        self._schedule_initial()

    # ------------------------------------------------------------------
    # driving
    # ------------------------------------------------------------------
    def run(self) -> Any:
        """Not available: there is no engine to drive. Use `press` and `finish`."""
        raise SimulationError("ManualSimulation has no engine; use press() and finish()")

    def advance(self, t_us: int) -> None:
        """Process everything scheduled up to and including `t_us`."""
        if self._finished:
            raise SimulationError("the fight is already finished")
        if t_us < self._us:
            raise SimulationError(f"time cannot go back from {self._us} to {t_us} us")
        if t_us > self.end_us:
            raise SimulationError(f"{t_us} us is after the end of the fight ({self.end_us} us)")
        for event in self.queue.pop_due(t_us):
            self._us = event.t_us
            self._handle(event)
        self._us = t_us

    def press(self, press: Press) -> PressOutcome:
        """Resolve one press and record the outcome and the state right after it."""
        self.advance(press.t_us)
        self._update_gcd()
        outcome = self._judge(press)
        # With no damage delay the action lands at this very microsecond.
        self.advance(press.t_us)
        self.outcomes.append(outcome)
        self.states.append(self.state())
        return outcome

    def finish(self) -> "ManualSimulation":
        """Run the fight out to its end."""
        self.advance(self.end_us)
        self._close_open_intervals()
        self._finished = True
        return self

    # ------------------------------------------------------------------
    # judging a press
    # ------------------------------------------------------------------
    def _judge(self, press: Press) -> PressOutcome:
        t = press.t_us
        data = self.tables.actions.get(press.key)
        if data is None:
            return PressOutcome(press, False, UNKNOWN_ACTION)
        is_item = press.key == KEY_POTION
        # The lock and the GCD come first, in the core's own order.
        if self.anim_lock_until_us <= t:
            fires_us = max(t, self.gcd_ready_us) if data.is_gcd else t
            if fires_us - t <= self._queue_window_us:
                refusal = self._refusal(press.key, fires_us)
                if refusal:
                    self._reject(t, data.id, refusal)
                    return PressOutcome(press, False, refusal)

        refused = len(self.rejections)
        self._resolve(
            CastRequest(
                action_id=0 if is_item else data.id,
                target_id=self.player_id if data.self_target else self.target_id,
                is_item=is_item,
                request_ms=t // 1000,
            ),
            t,
        )
        if len(self.rejections) > refused:
            return PressOutcome(press, False, self.rejections[-1].reason)
        return PressOutcome(press, True, "", self.last_cast_us)

    def _refusal(self, key: str, fires_us: int) -> str:
        """Why `key` cannot fire at `fires_us`, or "" when it can."""
        data = self.tables.action(key)
        if not data.self_target:
            if any(_covers(window, fires_us) for window in self.config.downtime):
                return NO_TARGET
            if any(_covers(window, fires_us) for window in self.out_of_range):
                return OUT_OF_RANGE
        if key == KEY_POTION:
            if not self.config.use_potion:
                return NO_RESOURCE
            return ON_COOLDOWN if self._potion_ready_us > fires_us else ""
        if not self._usable(key, data):
            return MISSING_STATUS
        if not self._resource_ok(key) or (key == KEY_FINALE and not self.codas):
            return NO_RESOURCE
        if self._cooldown_remaining_s(key, data, fires_us) > 0.0:
            return ON_COOLDOWN
        return ""

    # ------------------------------------------------------------------
    # output
    # ------------------------------------------------------------------
    def state(self) -> Dict[str, Any]:
        """The discrete state a port has to agree on, in integer microseconds."""
        self._update_gcd()  # a stack gained since the last press already moves the recast
        t = self._us
        return {
            "tUs": t,
            "gcdUs": int(round(self.current_gcd_s * US)),
            "gcdReadyUs": self.gcd_ready_us,
            "lockUntilUs": self.anim_lock_until_us,
            "soulVoice": self.soul_voice,
            "repertoire": self.repertoire,
            "paeonStacks": self.paeon_stacks,
            "song": self.song or "",
            "songEndsUs": self.song_ends_us if self.song else 0,
            "codas": sorted(self.codas),
            "chargeProgressUs": min(t - self._charge_anchor_us, int(round(self._charge_cap_s * US))),
            "player": self._statuses(self.player_statuses),
            "target": self._statuses(self.entity_statuses.get(self.target_id, {})),
        }

    @staticmethod
    def _statuses(holder: Mapping[str, Any]) -> Dict[str, int]:
        return {key: holder[key].expires_us for key in sorted(holder)}

    def fixture(self, name: str = "") -> Dict[str, Any]:
        """Everything another implementation needs to repeat and check this fight."""
        if not self._finished:
            raise SimulationError("finish() the fight before exporting it")
        job = self.job
        return {
            "schemaVersion": SCHEMA_VERSION,
            "name": name,
            "endUs": self.end_us,
            "tickOffsetUs": self._first_tick_us(),
            "lockUs": int(round((self._lock_ogcd_s + self.config.ping_ms / 1000.0) * US)),
            "queueWindowUs": self._queue_window_us,
            "procChance": {
                "repertoire": self._proc_chance,
                "hawks_eye": self._hawks_eye_chance,
            },
            "serverTickUs": int(round(float(job["server_tick_s"]) * US)),
            "downtime": _windows(self.config.downtime),
            "outOfRange": _windows(self.out_of_range),
            "rolls": {name_: list(s.rolls) for name_, s in sorted(self._streams.items())},
            "steps": [
                {
                    "tUs": outcome.press.t_us,
                    "key": outcome.press.key,
                    "accepted": outcome.accepted,
                    "reason": outcome.reason,
                    "executesUs": outcome.executes_us,
                    "state": state,
                }
                for outcome, state in zip(self.outcomes, self.states)
            ],
            "hits": [
                {
                    "tUs": int(round(hit.t_s * US)),
                    "key": hit.key,
                    "source": hit.source,
                    "potency": hit.potency,
                }
                for hit in self.damage_events
            ],
            "wasted": dict(sorted(self.wasted_procs.items())),
            "final": self.state(),
        }

    def _first_tick_us(self) -> int:
        """The first DoT tick, which is drawn from the seed unless the config fixes it."""
        tick_us = int(round(self._server_tick_s * US))
        if self.config.tick_offset_s is None:
            # Same derivation as `_schedule_initial`, on a fresh stream.
            offset = type(self.rng)(self.config.seed).stream("tick_offset").uniform(
                0.0, self._server_tick_s
            )
        else:
            offset = float(self.config.tick_offset_s)
        first = int(round((offset % self._server_tick_s) * US))
        return first if first > 0 else tick_us


def _covers(window: DowntimeWindow, t_us: int) -> bool:
    return int(round(window.start_s * US)) <= t_us < int(round(window.end_s * US))


def _windows(windows: Iterable[DowntimeWindow]) -> List[List[int]]:
    return [[int(round(w.start_s * US)), int(round(w.end_s * US))] for w in windows]


# ---------------------------------------------------------------------------
# traces
# ---------------------------------------------------------------------------
class _Recorder(Simulation):
    """The ordinary engine-driven fight, remembering every request it resolved."""

    def __init__(self, config: FightConfig, tables: Optional[Tables] = None) -> None:
        super().__init__(config, tables)
        self.presses: List[Press] = []

    def _resolve(self, request: CastRequest, t: int) -> None:
        data = None if request.is_item else self.tables.by_id(request.action_id)
        if request.is_item or data is not None:
            self.presses.append(Press(t, KEY_POTION if data is None else data.key))
        super()._resolve(request, t)


def record_presses(
    config: FightConfig, tables: Optional[Tables] = None
) -> Tuple[Simulation, List[Press]]:
    """Run one engine-driven fight and return it with the presses the engine made."""
    recorder = _Recorder(config, tables)
    recorder.run()
    return recorder, recorder.presses


def run_presses(
    config: FightConfig,
    presses: Iterable[Press],
    tables: Optional[Tables] = None,
    **options: Any,
) -> ManualSimulation:
    """Resolve `presses` in time order and return the finished fight."""
    fight = ManualSimulation(config, tables, **options)
    for press in sorted(presses, key=lambda p: p.t_us):
        fight.press(press)
    return fight.finish()


def random_presses(seed: int, seconds: float, tables: Optional[Tables] = None) -> List[Press]:
    """A clumsy human: legal and illegal presses at irregular times.

    Parity on sensible rotations proves little about refusals, so these traces mash
    buttons that are locked, on cooldown or missing their proc about as often as not.
    """
    tables = tables if tables is not None else Tables.load()
    rng = random.Random(f"manual:{seed}")
    keys = sorted(
        key
        for key, data in tables.actions.items()
        if key not in LEVEL_SYNC_DISABLED and data.kind != "item"
    )
    weaponskills = [key for key in keys if tables.action(key).is_gcd]
    t_us = 0
    end_us = int(seconds * US)
    presses: List[Press] = []
    while True:
        t_us += rng.randrange(40_000, 1_100_000)
        if t_us >= end_us:
            return presses
        presses.append(Press(t_us, rng.choice(weaponskills if rng.random() < 0.55 else keys)))


def _parse_windows(raw: Any, label: str) -> Tuple[DowntimeWindow, ...]:
    if not isinstance(raw, list):
        raise SimConfigError(f"{label} must be a list of [startUs, endUs] pairs")
    windows = []
    for index, pair in enumerate(raw):
        if not isinstance(pair, list) or len(pair) != 2:
            raise SimConfigError(f"{label}[{index}] must be a [startUs, endUs] pair, got {pair!r}")
        windows.append(DowntimeWindow(int(pair[0]) / US, int(pair[1]) / US))
    return tuple(windows)


def load_trace(raw: Mapping[str, Any]) -> Tuple[FightConfig, List[Press], Dict[str, Any]]:
    """Validate a trace document. Unknown fields and bad values raise SimConfigError."""
    known = {"schemaVersion", "seed", "endUs", "pingMs", "tickOffsetUs", "downtime",
             "outOfRange", "queue", "usePotion", "presses"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise SimConfigError(f"unknown trace field(s): {', '.join(unknown)}")
    if raw.get("schemaVersion") != SCHEMA_VERSION:
        raise SimConfigError(
            f"schemaVersion must be {SCHEMA_VERSION}, got {raw.get('schemaVersion')!r}"
        )
    if "endUs" not in raw:
        raise SimConfigError("endUs is required")
    presses = []
    for index, item in enumerate(raw.get("presses", [])):
        if not isinstance(item, dict) or set(item) != {"tUs", "key"}:
            raise SimConfigError(f"presses[{index}] must have exactly tUs and key, got {item!r}")
        if not isinstance(item["tUs"], int) or not 0 <= item["tUs"] <= raw["endUs"]:
            raise SimConfigError(f"presses[{index}].tUs is outside the fight: {item['tUs']!r}")
        presses.append(Press(item["tUs"], str(item["key"])))
    offset = raw.get("tickOffsetUs")
    config = FightConfig(
        seconds=int(raw["endUs"]) / US,
        seed=int(raw.get("seed", 1)),
        ping_ms=float(raw.get("pingMs", 0.0)),
        downtime=_parse_windows(raw.get("downtime", []), "downtime"),
        use_potion=bool(raw.get("usePotion", False)),
        tick_offset_s=None if offset is None else int(offset) / US,
    )
    options = {
        "out_of_range": _parse_windows(raw.get("outOfRange", []), "outOfRange"),
        "queue": bool(raw.get("queue", True)),
    }
    return config, presses, options


# ---------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------
def _write(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def _random_fixture(
    seed: int, seconds: float, tables: Tables, queue: bool = True
) -> Dict[str, Any]:
    """Random trace `seed`; every other one has an outage and a range loss in it."""
    config = FightConfig(seconds=seconds, seed=seed, ping_ms=float((seed % 3) * 40))
    options: Dict[str, Any] = {"queue": queue and seed % 4 != 0}
    if seed % 2 == 0:
        third = seconds / 3.0
        config = replace(config, downtime=(DowntimeWindow(third, third + 6.0),))
        options["out_of_range"] = (DowntimeWindow(2 * third, 2 * third + 3.0),)
    fight = run_presses(config, random_presses(seed, seconds, tables), tables, **options)
    return fight.fixture(f"random-{seed:04d}")


def _engine_fixture(
    seed: int, seconds: float, tables: Tables, queue: bool = True
) -> Dict[str, Any]:
    """The Lua engine's own rotation: long, sensible play that random mashing never reaches.

    Without a queue each weaponskill is pressed at the moment it fired instead of the
    moment the engine asked for it.
    """
    config = FightConfig(seconds=seconds, seed=seed)
    reference, presses = record_presses(config, tables)
    if not queue:
        presses = [Press(int(round(cast.t_s * US)), cast.key) for cast in reference.casts]
    fight = run_presses(config, presses, tables, queue=queue)
    return fight.fixture(f"engine-{seed:04d}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command line entry point. Exit codes: 0 ok, 2 bad input."""
    parser = argparse.ArgumentParser(prog="python -m sim.manual", description=__doc__.split("\n")[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--trace", type=Path, help="resolve the presses in this JSON trace")
    source.add_argument("--random", type=int, metavar="N", help="write N random fixtures")
    source.add_argument("--engine", type=int, metavar="N", help="write N engine-driven fixtures")
    parser.add_argument("--json", type=Path, help="with --trace: write the fixture here")
    parser.add_argument("--out", type=Path, help="the directory for generated fixtures")
    parser.add_argument("--seconds", type=float, default=90.0, help="length of a generated fight")
    parser.add_argument("--seed", type=int, default=1, help="first seed of a generated set")
    parser.add_argument("--no-queue", action="store_true",
                        help="generated fights refuse a weaponskill pressed early")
    args = parser.parse_args(argv)

    try:
        tables = Tables.load()
        if args.trace is None:
            build = _random_fixture if args.random is not None else _engine_fixture
            count = args.random if args.random is not None else args.engine
            if args.out is None:
                raise SimConfigError("generated fixtures need --out DIRECTORY")
            if count < 1 or args.seconds < 30:
                raise SimConfigError("generated fixtures need N >= 1 and --seconds >= 30")
            for seed in range(args.seed, args.seed + count):
                document = build(seed, args.seconds, tables, not args.no_queue)
                _write(args.out / f"{document['name']}.json", document)
            print(f"wrote {count} fixtures to {args.out}")
            return 0
        raw = json.loads(args.trace.read_text(encoding="utf-8"))
        config, presses, options = load_trace(raw)
        fight = run_presses(config, presses, tables, **options)
        for outcome in fight.outcomes:
            verdict = "ok" if outcome.accepted else outcome.reason
            print(f"{outcome.press.t_us / US:9.3f}  {outcome.press.key:<18} {verdict}")
        if args.json is not None:
            _write(args.json, fight.fixture(args.trace.stem))
        return 0
    except (OSError, ValueError, SimDataError, SimulationError) as exc:
        print(f"sim.manual: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
