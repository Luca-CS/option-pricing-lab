"""An issuer's call, reviewed on the risk engine: the note going on and called at its next date, side by side.

The two branches are two positions of one group on one simulation (`Position.decided`): the next call left out, the later
ones on the issuer's policy, against the call exercised. The second is held with the opposite sign, so the group's total is
the difference and its standard error is paired path by path. The issuer pays the least it can: it calls when the note is
worth more going on than called, by more than what leaving the hedges costs.

Each branch has its Greeks for the trade's quantity: delta (per 1 % of the spots together), vega (per vol point, parallel),
the rates' and the issuer spread's value of a basis point. What a call frees is the difference of the two: hedges held
against the note that nothing offsets once it is called. `unwind` prices closing them at the cost table's half-spreads.

`at` revalues both branches at a later date and on moved markets: the market rolled to the date (frozen in remaining
maturity, the spot frozen as the fixings of the days crossed), then every combination of spot, volatility, rates and spread
moves. Each cell fits the issuer's policy where it lands; the Greeks keep the base's, as in the rest of the risk engine.

`schedule` gives the probability of a call at each date to come, under the policy fitted today, and the date it is expected.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np

from optlab.risk.curves import CurveMove
from optlab.risk.engine import GroupRun, Measure, RiskGroup, RiskSettings, run_group
from optlab.risk.shocks import RiskEnv, Shock, VolMove, context_currency, roll_date
from optlab.structured.dates import year_fraction
from optlab.structured.exercise import next_calls
from optlab.structured.hedges import costs as hedge_costs
from optlab.structured.hedges.contracts import INDEX_FUTURES
from optlab.structured.hedges.instruments import LinearEnv
from optlab.structured.portfolio import Book, Position
from optlab.structured.pricer import price_many
from optlab.structured.schema import TermSheet
from optlab.structured.script.timeline import Clock, build_timeline

SPOT_MOVE = 0.01
VOL_MOVE = 0.01
BP_MOVE = 10.0
MAX_CELLS = 120


@dataclass(frozen=True)
class Revaluation:
    """Where to value the note again: a date (none: the market's) and the moves there, every combination of them: spots
    relative, volatilities in vol points as fractions, rates and the issuer's spread in basis points."""

    date: dt.date | None = None
    spots: tuple[float, ...] = (0.0,)
    vols: tuple[float, ...] = (0.0,)
    rates: tuple[float, ...] = (0.0,)
    spreads: tuple[float, ...] = (0.0,)

    def __post_init__(self):
        if len(self.moves()) > MAX_CELLS:
            raise ValueError(f"a revaluation has at most {MAX_CELLS} cells, this one {len(self.moves())}")

    def moves(self) -> list[tuple[float, float, float, float]]:
        return [(s, v, r, f) for v in self.vols for r in self.rates for f in self.spreads for s in self.spots]

    def roll_days(self, valuation: dt.date) -> int:
        """Business days from the valuation to the date."""
        if self.date is None or self.date <= valuation:
            return 0
        n = 1
        while roll_date(valuation, n) < self.date:
            n += 1
        if roll_date(valuation, n) != self.date:
            raise ValueError(f"{self.date.isoformat()} is not a business day")
        return n


@dataclass
class Branch:
    """The note one way: its value and SE in % of notional, its Greeks in currency for the trade's quantity."""

    value: float
    se: float
    delta: float  # per 1 % of the spots together
    vega: float  # per vol point
    rho: float  # per basis point of the rates
    spread: float  # per basis point of the issuer's funding spread
    deltas: dict = field(default_factory=dict)  # {name: per 1 % of its spot}


@dataclass
class Cell:
    """The note at one market: going on and called, in % of notional, and the difference with its paired SE."""

    spot: float
    vol: float
    rates: float
    spread: float
    going_on: float
    called: float
    gap: float
    gap_se: float


@dataclass
class CallReview:
    going_on: Branch
    called: Branch
    gap: float  # going on minus called, % of notional
    gap_se: float
    cells: list[Cell]
    date: dt.date  # where the cells are
    warnings: list[str]


def _move(shock_up: Shock, shock_down: Shock, key: str) -> dict:
    return {f"{key}|up": shock_up, f"{key}|dn": shock_down}


def _greek_shocks(names: Sequence[str], currency: str, vega: bool) -> tuple[dict, list[Measure]]:
    shocks: dict = {}
    measures = []
    for n in names:
        shocks |= _move(Shock(spot={n: SPOT_MOVE}), Shock(spot={n: -SPOT_MOVE}), f"delta|{n}")
        measures.append(Measure(f"delta|{n}", {f"delta|{n}|up": 1.0, f"delta|{n}|dn": -1.0}, 0.5))
    if vega:
        shocks |= _move(Shock(vol={"*": VolMove(VOL_MOVE)}), Shock(vol={"*": VolMove(-VOL_MOVE)}), "vega")
        measures.append(Measure("vega", {"vega|up": 1.0, "vega|dn": -1.0}, 0.5))
    up, dn = CurveMove(BP_MOVE), CurveMove(-BP_MOVE)
    shocks |= _move(Shock(rates={currency: up}), Shock(rates={currency: dn}), "rho")
    shocks |= _move(Shock(funding={"*": up}), Shock(funding={"*": dn}), "spread")
    for k in ("rho", "spread"):
        measures.append(Measure(k, {f"{k}|up": 1.0, f"{k}|dn": -1.0}, 0.5 / BP_MOVE))
    return shocks, measures


def _cell_shock(currency: str, move: tuple, roll: int) -> Shock:
    s, v, r, f = move
    return Shock(
        spot={"*": s} if s else {},
        vol={"*": VolMove(v)} if v else {},
        rates={currency: CurveMove(r)} if r else {},
        funding={"*": CurveMove(f)} if f else {},
        roll_days=roll,
    )


def _paid(run: GroupRun, shock: str, position: int, since: float) -> float:
    """What a rolled branch was paid on the days crossed, already in the engine's value: the note's value leaves it out."""
    flows = run.cash.get(shock) or []
    return sum(a for t, a in flows[position].items() if since < t <= 1e-9) if flows and since < 0 else 0.0


def review(
    sheet: TermSheet,
    call_date: str,
    ctx,
    quantity: float = 1.0,
    fixings: dict | None = None,
    linear: LinearEnv | None = None,
    settings: RiskSettings | None = None,
    seed: int = 0,
    vega: bool = True,
    at: Revaluation | None = None,
    env: RiskEnv | None = None,
) -> CallReview:
    """The note going on and called at `call_date` (its next call), on one simulation of `ctx`. `vega=False` for a note on
    the rates alone: the volatility of its underlying moves nothing."""
    currency = context_currency(ctx)
    env = env or RiskEnv(currency=currency)
    names = list(sheet.underlyings)
    book = Book(
        [
            Position("on", sheet, 1.0, fixings=fixings, decided=(call_date, False)),
            Position("called", sheet, -1.0, fixings=fixings, decided=(call_date, True)),
        ],
        linear,
    )
    shocks, measures = _greek_shocks(names, currency, vega)
    cells, roll = [], 0
    if at is not None:
        roll = at.roll_days(ctx.valuation)
        for i, move in enumerate(at.moves()):
            shocks[f"at|{i}"] = _cell_shock(currency, move, roll)
            measures.append(Measure(f"at|{i}", {f"at|{i}": 1.0}))
            cells.append(move)
    refit = {f"at|{i}": f"at|{i}" for i in range(len(cells))}
    run = run_group(RiskGroup("call", book, ctx, seed), shocks, measures, settings, env, refit=refit)
    pct = 100.0 / run.notionals[0]

    def branch(i: int, sign: float) -> Branch:
        greek = lambda k: quantity * sign * run.measures[k][0][i] if k in run.measures else 0.0  # noqa: E731
        deltas = {n: greek(f"delta|{n}") for n in names}
        return Branch(
            sign * pct * run.values["base"][i],
            pct * run.base_se[i],
            float(sum(deltas.values())),
            greek("vega"),
            greek("rho"),
            greek("spread"),
            deltas,
        )

    date = roll_date(ctx.valuation, roll)
    since = -year_fraction(ctx.valuation, date)
    out = []
    for i, (s, v, r, f) in enumerate(cells):
        key = f"at|{i}"
        on = pct * (run.values[key][0] - _paid(run, key, 0, since))
        called = -pct * (run.values[key][1] - _paid(run, key, 1, since))
        out.append(Cell(s, v, r, f, on, called, on - called, pct * run.measures[key][3]))
    return CallReview(
        branch(0, 1.0),
        branch(1, -1.0),
        pct * float(sum(run.values["base"])),
        pct * run.base_total_se,
        out,
        date,
        list(run.warnings),
    )


@dataclass
class UnwindLine:
    """One risk a call frees and what closing it costs (currency): the instrument that closes it and its half-spread."""

    risk: str  # delta|name, vega, rho, spread
    amount: float
    instrument: str
    cost: float


def unwind(on: Branch, called: Branch, rows: dict, levels: dict | None = None) -> list[UnwindLine]:
    """What a call leaves to close, at the cost table's half-spreads: the spot in index futures (`levels` holds the real
    level of a name that has one, else in cash), the volatility in OTC vanillas, the rates in swaps, the issuer's spread
    in deposits."""
    r = hedge_costs.merged(rows)
    out = []
    for n, d in on.deltas.items():
        freed = d - called.deltas.get(n, 0.0)
        level = (levels or {}).get(n)
        if n in INDEX_FUTURES and level:
            what, half = INDEX_FUTURES[n].code, r["future_ticks"] * INDEX_FUTURES[n].tick / level
        else:
            what, half = "cash", r["cash_bp"] * 1e-4
        out.append(UnwindLine(f"delta|{n}", freed, what, abs(freed) / SPOT_MOVE * half))
    for k, what, half in (
        ("vega", "OTC vanillas", r["otc_vol_points"]),
        ("rho", "swaps", r["irs_bp"]),
        ("spread", "deposits", r["deposit_bp"]),
    ):
        freed = getattr(on, k) - getattr(called, k)
        out.append(UnwindLine(k, freed, what, abs(freed) * half))
    return out


def decision(gap: float, se: float, cost: float = 0.0) -> str:
    """`call` when the note going on is worth more than called by more than the hedges' unwinding, `keep` when it is worth
    less than that, `close` inside two standard errors; all in % of notional."""
    net = gap - cost
    return "call" if net > 2 * se else "keep" if net < -2 * se else "close"


@dataclass
class CallProbability:
    call_date: str
    pay_date: str
    probability: float


@dataclass
class CallSchedule:
    """The calls to come under the policy fitted today, seen from the valuation date."""

    calls: list[CallProbability]
    called: float  # probability of a call before the maturity
    expected_call: str | None  # the mean call date, over the paths that are called
    expected_end: str  # the mean date the note ends, the maturity included


def schedule(product, model, market, fmt, n_paths: int, seed: int, batch: int | None, fixings=None) -> CallSchedule:
    """The probability that the issuer calls at each date to come (its policy fitted on a pilot, applied out of sample)."""
    timeline = build_timeline(product.program, Clock(product.valuation, product.calendar))
    r = price_many(
        product.program,
        model,
        market,
        [{}],
        fmt,
        n_paths,
        seed,
        batch,
        valuation=product.valuation,
        fixings=fixings,
        calendar=product.calendar,
    )[0]
    calls, when = [], []
    for k in next_calls(product.program, timeline):
        ev = product.program.events[k]
        pay = ev.pay.value if ev.pay is not None else ev.when.value
        calls.append(CallProbability(str(ev.when.value), str(pay), float(r.termination[k])))
        when.append(float(timeline.event_times[k]))
    p = np.array([c.probability for c in calls])
    total = float(p.sum())

    def on(t: float) -> str:
        return (product.valuation + dt.timedelta(days=round(365 * t))).isoformat()

    expected = on(float(p @ np.array(when)) / total) if total > 0 else None
    return CallSchedule(calls, total, expected, on(r.expected_life))
