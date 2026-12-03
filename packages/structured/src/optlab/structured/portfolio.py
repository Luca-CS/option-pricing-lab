"""Book of structured products, priced on a single shared simulation (one underlying, or a basket context).

All positions are evaluated on the same paths (the union of their simulation dates), so the book value per path
is the sum of the position values and its standard error accounts for the correlation between positions: a
hedged book has a much smaller error than its legs. Book Greeks bump the shared simulation.

Model: the pricing policy applied to the book. If every position is European-class, each is replicated on the
smile (no simulation); otherwise the whole book goes to the most demanding class's model (SLV), so that the
positions and their hedges are priced consistently.
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field
from typing import Any, overload

import numpy as np

from optlab.core.config import DEFAULT_SEED
from optlab.core.models import BlackScholesModel, LocalVolModel
from optlab.core.products import MCResult
from optlab.structured import engine
from optlab.structured.cashflows import Note, Swap
from optlab.structured.compiler import compile_sheet
from optlab.structured.context import PricingContext
from optlab.structured.engine import Evaluation
from optlab.structured.exercise import decided_call
from optlab.structured.greeks import ShiftedSurface, _recalibrated_slv
from optlab.structured.hedges import Instrument, LinearEnv
from optlab.structured.hedges.instruments import BANK, Vanilla
from optlab.structured.multiasset import BasketContext
from optlab.structured.policy import RULES, PricingDecision, decide
from optlab.structured.pricer import basket_history, check_fixing_scale
from optlab.structured.profile import ProductProfile, profile
from optlab.structured.replication import replication_result
from optlab.structured.schema import TermSheet
from optlab.structured.script.parser import parse
from optlab.structured.script.timeline import Clock, build_timeline
from optlab.structured.script.validate import validate
from optlab.structured.units import BOOK_UNITS

CLASS_ORDER = ("european", "path_dependent", "callable", "issuer_callable")
LINEAR = "linear"  # the class of a linear hedging instrument: closed forms, never simulated


def merged_history(items, ctx, market=None) -> dict:
    """{name: {time: fixing}} of prepared positions together (two positions that disagree on a fixing are an error), each
    name's fixings checked against its spot: the basket's market of the name, else `market` or the context's."""
    basket = isinstance(ctx, BasketContext)
    history: dict = {}
    for it in items:
        for name, h in it["history"].items():
            merged = history.setdefault(name, {})
            for t, v in h.items():
                if t in merged and merged[t] != v:
                    raise ValueError(f"two positions give different fixings of {name} at t = {t:.6f}")
                merged[t] = v
    for name, h in history.items():
        check_fixing_scale(h, (ctx.markets[name] if basket else (market or ctx.market)).spot, name)
    return history


def on_rates_alone(product) -> bool:
    """A single name's issuer callable whose flows never read the underlying (a fixed or snowball coupon, the notional
    back): the rates drive its call, so the stochastic rates model is its base (policy `issuer_callable_rates`)."""
    if not isinstance(product, TermSheet) or product.mask.name != "callable" or len(product.underlyings) > 1:
        return False
    return product.get("coupon.type") in ("fixed", "snowball") and product.get("downside.type") == "none"


def split_rates(positions: list) -> tuple[list, list]:
    """The positions priced on their name's own base, and the notes on the rates alone, a group of their own."""
    alone = [p for p in positions if on_rates_alone(p.product)]
    return [p for p in positions if not on_rates_alone(p.product)], alone


@dataclass
class Position:
    """`quantity` units of a product (a term sheet, a script, a Quote or a linear hedging instrument), signed: positive
    when the book holds the investor side (an instrument: when the desk is long). One unit pays the script's flows on its
    notional N; an instrument's unit is its own (a lot, a unit, one of notional)."""

    name: str
    product: Any  # a TermSheet, a script, a Program or a Quote
    quantity: float = 1.0
    params: dict = field(default_factory=dict)
    fixings: dict | None = None
    fmt: str | None = None  # note or swap; a term sheet carries its own
    calendar: object = None  # scripts only: business days of their windows (a term sheet carries its own)
    open_from: dt.date | None = None  # an issuer callable rolled to a later date: its calls are open from this one
    decided: tuple[str, bool] | None = None  # one issuer's call decided: (its date, exercised or left out)

    def compiled(self, valuation, funding=None):
        """(program, wrapper, calendar) of the position; `funding`: the bank's curve, for a note on it."""
        product = self.product
        if hasattr(product, "script") and hasattr(product, "product"):  # a Quote: its solved script
            sheet = product.product.sheet
            program = validate(parse(product.script))
            cal = product.product.calendar
        elif isinstance(product, TermSheet):
            sheet = product
            compiled = compile_sheet(product, valuation, open_from=self.open_from)
            program, cal = compiled.program, compiled.calendar
            if self.decided is not None:
                program = decided_call(program, *self.decided)
        else:
            sheet = None
            program = validate(parse(product) if isinstance(product, str) else product)
            cal = self.calendar
        if sheet is not None and self.fmt is None:
            from optlab.structured.quote import wrapper

            return program, wrapper(sheet, compile_sheet(sheet, valuation), funding), cal
        return program, (Swap() if self.fmt == "swap" else Note()), cal


@dataclass
class PositionResult:
    name: str
    quantity: float
    unit_price: float  # % of the unit notional
    unit_stderr: float
    value: float  # currency: quantity x present value of one unit
    stderr: float
    product_class: str


@dataclass
class BookResult:
    positions: list
    value: float
    stderr: float
    method: str
    model: str
    reason: str
    n_paths: int
    seconds: float
    warnings: list = field(default_factory=list)
    pairs: np.ndarray | None = field(default=None, repr=False)
    position_pairs: list | None = field(default=None, repr=False)
    snapshot_id: str | None = None

    def table(self) -> str:
        lines = [
            f"book: {len(self.positions)} positions, {self.method} ({self.model}), {self.reason}",
            f"{'position':28s} {'class':15s} {'qty':>9s} {'unit price %':>18s} {'value':>14s} {'+/- SE':>9s}",
        ]
        for p in self.positions:
            lines.append(
                f"{p.name:28s} {p.product_class:15s} {p.quantity:9.2f} {p.unit_price:9.4f} +/- "
                f"{p.unit_stderr:6.4f} {p.value:14.4f} {p.stderr:9.4f}"
            )
        legs_se = float(np.sqrt(sum(p.stderr**2 for p in self.positions)))
        lines.append(
            f"{'total':28s} {'':15s} {'':9s} {'':18s} {self.value:14.4f} {self.stderr:9.4f}"
            f"   (SE if the legs were independent: {legs_se:.4f})"
        )
        lines.append(f"time {self.seconds:.2f} s" + "".join(f"\nwarning: {w}" for w in self.warnings))
        return "\n".join(lines)


def _linear_market(ctx, market, inst, factor):
    """The market an instrument is valued on, and its spot factor: its name's market in a basket (the first name's for a
    rates instrument), else the single name's (`market` overrides the context's)."""
    name = inst.underlying
    if isinstance(ctx, BasketContext):
        m = ctx.markets[name] if name in ctx.markets else ctx.markets[ctx.names[0]]
    else:
        m = market or ctx.market
    f = factor.get(name, 1.0) if isinstance(factor, dict) else factor
    return m, float(f)


class Book:
    """Positions on one context. The simulated ones (term sheets, scripts, quotes) come first, in their order, then the
    linear instruments, valued in closed form on the context's market (`linear`: their scales and curves)."""

    def __init__(self, positions: list[Position], linear: LinearEnv | None = None):
        if not positions:
            raise ValueError("the book is empty")
        names = [p.name for p in positions]
        if len(set(names)) != len(names):
            raise ValueError("position names must be unique")
        lin = [isinstance(p.product, Instrument) and p.product.linear for p in positions]
        self.simulated = [p for p, x in zip(positions, lin) if not x]
        self.linear_positions = [p for p, x in zip(positions, lin) if x]
        self.positions = self.simulated + self.linear_positions
        self.linear = linear or LinearEnv()

    @property
    def needs_funding(self) -> bool:
        """It reads the bank's funding curve (`linear.funding`): an instrument, or a note discounted on it."""
        from optlab.structured.quote import on_bank_curve

        return bool(self.linear_positions) or any(on_bank_curve(p.product) for p in self.simulated)

    def linear_names(self) -> set:
        """The underlyings the linear instruments hedge (rates instruments have none)."""
        return {p.product.underlying for p in self.linear_positions if p.product.underlying}

    def linear_values(
        self, ctx, market=None, factor: float | dict = 1.0, valuation=None, since=None, funding_move=None
    ):
        """Each linear position's value (currency): on `market` (a single name's) or the basket's market of its name, the
        spot scaled by `factor` (a float, or {name: factor}), at `valuation` (the context's by default)."""
        out = []
        for pos in self.linear_positions:
            inst = pos.product
            m, f = _linear_market(ctx, market, inst, factor)
            if f != 1.0:
                m = m.scaled(m.spot * f)
            v = self.linear.valuation(inst, m, valuation or ctx.valuation, since, funding_move)
            out.append(float(pos.quantity) * inst.value(v))
        return out

    def _linear_only(self, ctx, market, factor, seed: int, t0: float) -> BookResult:
        values = self.linear_values(ctx, market, factor)
        rows = [
            PositionResult(p.name, float(p.quantity), v / p.quantity if p.quantity else 0.0, 0.0, v, 0.0, LINEAR)
            for p, v in zip(self.linear_positions, values)
        ]
        d = self.linear_decision(seed)
        return BookResult(
            rows,
            float(sum(values)),
            0.0,
            d.method,
            d.model,
            d.reason,
            0,
            time.perf_counter() - t0,
            snapshot_id=getattr(ctx, "snapshot_id", None),
        )

    @staticmethod
    def linear_decision(seed: int = DEFAULT_SEED) -> PricingDecision:
        reason = "linear instruments: closed forms on the market, never simulated"
        return PricingDecision(LINEAR, "closed_form", "none", None, reason, 0, None, seed)

    def _with_linear(self, res: BookResult, ctx, market, factor) -> BookResult:
        """A simulated result with the linear positions added: their values are exact, so the errors do not move."""
        if not self.linear_positions:
            return res
        values = self.linear_values(ctx, market, factor)
        for pos, v in zip(self.linear_positions, values):
            q = float(pos.quantity)
            res.positions.append(PositionResult(pos.name, q, v / q if q else 0.0, 0.0, v, 0.0, LINEAR))
        extra = float(sum(values))
        res.value += extra
        if res.pairs is not None:
            res.pairs = res.pairs + extra
            assert res.position_pairs is not None  # noqa: S101 (narrows the type for pyright: pairs come with their positions')
            res.position_pairs = res.position_pairs + [np.full(len(res.pairs), v) for v in values]
        return res

    def _scripted(self, pos: Position) -> Position:
        """A vanilla as the script of its payoff, its strike and size in the model's scale (`linear.scales`)."""
        inst = pos.product
        if not isinstance(inst, Vanilla):
            return pos
        scale = float(self.linear.scales.get(inst.underlying, 1.0))
        return Position(pos.name, inst.script(), pos.quantity, inst.params(scale), pos.fixings, "swap")

    def _prepare(self, ctx):
        items = []
        for pos in map(self._scripted, self.simulated):
            program, fmt, cal = pos.compiled(ctx.valuation, self.linear.funding.get(BANK))
            clock = Clock(ctx.valuation, cal)
            timeline = build_timeline(program, clock)
            names = program.underlying_names
            items.append(
                {
                    "pos": pos,
                    "program": program,
                    "fmt": fmt,
                    "timeline": timeline,
                    "underlyings": names,
                    "profile": profile(program, timeline),
                    "history": basket_history(pos.fixings, names, clock),
                }
            )
        und = sorted({n for it in items for n in it["underlyings"]})
        if len(und) > 1 and not isinstance(ctx, BasketContext):
            raise ValueError(f"the book observes {', '.join(und)}: price it with a BasketContext")
        return items

    def decision(self, ctx, items, model=None):
        worst = max((it["profile"] for it in items), key=lambda p: CLASS_ORDER.index(p.product_class))
        names = tuple(sorted({n for it in items for n in it["underlyings"]}))
        prof = ProductProfile(
            worst.product_class,
            worst.observation_times,
            worst.has_windows,
            worst.early_termination,
            max(it["profile"].horizon for it in items),
            names,
            pays_on_spot=any(it["profile"].pays_on_spot for it in items),
        )
        return decide(
            prof,
            ctx.t_max,
            model,
            control=None,
            has_surfaces=getattr(ctx, "has_surfaces", True),
            has_rates=bool(getattr(ctx, "rates", None)),
        )

    @overload
    def price(
        self,
        ctx: PricingContext | BasketContext | None = ...,
        model: str | None = ...,
        n_paths: int = ...,
        seed: int = ...,
        batch: int | None = ...,
        smoothing: float = ...,
        market=...,
        surface=...,
        initial_fixing: float | dict | None = ...,
        sim_model=...,
        workers: int | None = ...,
        spot_factors: None = ...,
    ) -> BookResult: ...

    @overload
    def price(
        self,
        ctx: PricingContext | BasketContext | None = ...,
        model: str | None = ...,
        n_paths: int = ...,
        seed: int = ...,
        batch: int | None = ...,
        smoothing: float = ...,
        market=...,
        surface=...,
        initial_fixing: float | dict | None = ...,
        sim_model=...,
        workers: int | None = ...,
        *,
        spot_factors: list,
    ) -> list[BookResult]: ...

    def price(
        self,
        ctx: PricingContext | BasketContext | None = None,
        model: str | None = None,
        n_paths: int = 200_000,
        seed: int = DEFAULT_SEED,
        batch: int | None = 25_000,
        smoothing: float = 0.0,
        market=None,
        surface=None,
        initial_fixing: float | dict | None = None,
        sim_model=None,
        workers: int | None = None,
        spot_factors: list | None = None,
    ) -> BookResult | list[BookResult]:
        """Value of the book. `model` forces one model for every position ('bs', 'lv', 'heston', 'slv', or
        'surface' for an all-European book); `market`/`surface` override the context (bumps); `workers` runs the
        batches on a process pool (same numbers bit for bit). With `spot_factors` (Monte Carlo only), a list of
        BookResult is returned, one per factor (a float, or {name: factor} for a basket), all on one simulation."""
        t0 = time.perf_counter()
        if ctx is None:
            raise TypeError(
                "a book needs a market: a PricingContext (from_calibration(path), or the lake's context_at)"
            )
        basket = isinstance(ctx, BasketContext)
        if basket and (market is not None or surface is not None):
            raise ValueError("bump a basket book through BasketContext.bumped")
        market = market or ctx.market
        surface = surface or getattr(ctx, "surface", None)
        items = self._prepare(ctx)
        if not items:  # linear instruments only: closed forms, one per spot factor
            got = [self._linear_only(ctx, market, f, seed, t0) for f in (spot_factors or [1.0])]
            return got if spot_factors is not None else got[0]
        d = self.decision(ctx, items, model)
        rule = "basket" if len(d_names := {n for it in items for n in it["underlyings"]}) > 1 else d.product_class
        reason = RULES[rule].reason.split(":")[0] if not d.forced else d.reason
        warnings = list(d.warnings)
        history = merged_history(items, ctx, market)
        if d.method == "replication":
            assert not isinstance(initial_fixing, dict)  # noqa: S101 (narrows the type for pyright: replication prices one name)
            results, values = [], []
            for it in items:
                tl = it["timeline"]
                T_obs = it["profile"].observation_times[-1] if it["profile"].observation_times else tl.horizon
                r = replication_result(
                    it["program"],
                    tl,
                    surface,
                    market,
                    T_obs,
                    it["fmt"],
                    it["pos"].params,
                    initial_fixing=initial_fixing,
                    history=it["history"].get(it["underlyings"][0], {}),
                )
                v = it["pos"].quantity * r.value.price
                values.append(v)
                results.append(
                    PositionResult(
                        it["pos"].name, it["pos"].quantity, r.price, 0.0, v, 0.0, it["profile"].product_class
                    )
                )
            replicated = BookResult(
                results,
                float(sum(values)),
                0.0,
                "replication",
                "surface",
                reason,
                0,
                time.perf_counter() - t0,
                warnings,
                snapshot_id=getattr(ctx, "snapshot_id", None),
            )
            return self._with_linear(replicated, ctx, market, 1.0)
        horizon = max(it["profile"].horizon for it in items)
        times = np.unique(np.concatenate([it["timeline"].sim_times for it in items]))
        if basket:
            assert initial_fixing is None or isinstance(initial_fixing, dict)  # noqa: S101 (narrows the type for pyright: a basket's fixing is per name)
            names = tuple(n for n in ctx.names if n in d_names)
            sim, name, hist = ctx.model(d.model, horizon, names), names[0], history
            spot0 = {n: (initial_fixing or {}).get(n, ctx.markets[n].spot) for n in names}
        else:
            (name,) = d_names
            sim, hist = sim_model or self._model(d.model, ctx, surface, horizon), history.get(name, {})
            spot0 = market.spot if initial_fixing is None else initial_fixing
        if smoothing:
            warnings.append(f"digital smoothing {smoothing:.2%}: prices are slightly biased")
        notionals = [float({**it["program"].param_values, **it["pos"].params}.get("N", 1.0)) for it in items]
        factors = spot_factors or [1.0]
        evaluations = [
            Evaluation(it["program"], it["timeline"], it["pos"].params, it["fmt"], N, smoothing, True, f)
            for f in factors
            for it, N in zip(items, notionals)
        ]
        totals, _ = engine.run(sim, market, name, times, n_paths, seed, batch, spot0, hist, evaluations, workers)
        out = []
        for k in range(len(factors)):
            chunk = totals[k * len(items) : (k + 1) * len(items)]
            pos_pairs = [it["pos"].quantity * np.concatenate(tot.pairs) for it, tot in zip(items, chunk)]
            book = np.sum(pos_pairs, axis=0)
            results = []
            for it, N, p in zip(items, notionals, pos_pairs):
                q = it["pos"].quantity
                v, se = float(p.mean()), float(p.std(ddof=1) / np.sqrt(len(p)))
                unit = 100 * v / (q * N) if q else 0.0
                unit_se = 100 * se / abs(q * N) if q else 0.0
                results.append(PositionResult(it["pos"].name, q, unit, unit_se, v, se, it["profile"].product_class))
            res = MCResult(float(book.mean()), float(book.std(ddof=1) / np.sqrt(len(book))), n_paths)
            simulated = BookResult(
                results,
                res.price,
                res.stderr,
                "monte_carlo",
                d.model,
                reason,
                n_paths,
                time.perf_counter() - t0,
                warnings,
                book,
                pos_pairs,
                getattr(ctx, "snapshot_id", None),
            )
            out.append(self._with_linear(simulated, ctx, market, factors[k]))
        return out if spot_factors is not None else out[0]

    @staticmethod
    def _model(name, ctx, surface, horizon):
        if name == "bs":
            return BlackScholesModel(float(surface.iv(0.0, max(horizon, 1 / 365))))
        if name == "lv":
            return LocalVolModel(surface)
        return ctx.model(name, horizon)

    def greeks(
        self,
        ctx: PricingContext | BasketContext | None = None,
        model: str | None = None,
        n_paths: int = 200_000,
        seed: int = DEFAULT_SEED,
        batch: int | None = 25_000,
        smoothing: float = 0.005,
        h_spot: float = 0.01,
        h_vol: float = 0.01,
        slv_vega: bool = False,
        n_particles: int = 200_000,
        workers: int | None = None,
    ) -> dict:
        """Book delta (currency per +1 % spot) and vega (per +1 vol point) by central bumps of the shared
        simulation, per position and in total, with standard errors. Products keep their initial fixing."""
        if ctx is None:
            raise TypeError(
                "a book needs a market: a PricingContext (from_calibration(path), or the lake's context_at)"
            )
        if isinstance(ctx, BasketContext):
            return self._basket_greeks(ctx, model, n_paths, seed, batch, smoothing, h_spot, h_vol, workers)
        items = self._prepare(ctx)
        d = self.decision(ctx, items, model) if items else self.linear_decision(seed)
        eps = 0.0 if d.method == "replication" else smoothing
        S0 = ctx.market.spot
        kw: dict[str, Any] = dict(
            ctx=ctx,
            model=model,
            n_paths=n_paths,
            seed=seed,
            batch=batch,
            smoothing=eps,
            initial_fixing=S0,
            workers=workers,
        )
        out = {"method": d.method, "model": d.model, "smoothing": eps, "units": dict(BOOK_UNITS)}

        bump = _bump
        if d.method in ("replication", "closed_form"):
            up = self.price(market=ctx.market.scaled(S0 * (1 + h_spot)), **kw)
            down = self.price(market=ctx.market.scaled(S0 * (1 - h_spot)), **kw)
        else:  # sticky moneyness: the bumped paths are the base paths times the factor, one simulation
            up, down = self.price(spot_factors=[1 + h_spot, 1 - h_spot], **kw)
        out["delta"] = dict(
            zip(("positions", "positions_se", "total", "total_se"), bump(up, down, 0.01 / (2 * h_spot)))
        )
        if d.model == "heston" or (d.model == "slv" and not slv_vega):
            out["vega"] = None
            out["note"] = f"no vega under {d.model.upper()}: a vol bump needs a recalibration of the model"
        else:
            su, sd = ShiftedSurface(ctx.surface, h_vol), ShiftedSurface(ctx.surface, -h_vol)
            mu = md = None
            if d.model == "slv":
                horizon = max(it["profile"].horizon for it in items)
                mu = _recalibrated_slv(ctx, su, horizon, n_particles, seed)
                md = _recalibrated_slv(ctx, sd, horizon, n_particles, seed)
            vu = self.price(surface=su, sim_model=mu, **kw)
            vd = self.price(surface=sd, sim_model=md, **kw)
            out["vega"] = dict(
                zip(("positions", "positions_se", "total", "total_se"), bump(vu, vd, 0.01 / (2 * h_vol)))
            )
        out["names"] = [p.name for p in self.positions]
        return out

    def _basket_greeks(self, ctx, model, n_paths, seed, batch, smoothing, h_spot, h_vol, workers=None) -> dict:
        """Delta and vega per underlying name (each name bumped alone, the others fixed), on common paths."""
        items = self._prepare(ctx)
        d = self.decision(ctx, items, model) if items else self.linear_decision(seed)
        hedged = self.linear_names()
        names = [n for n in ctx.names if n in hedged or any(n in it["underlyings"] for it in items)]
        fixing = {n: ctx.markets[n].spot for n in names}
        kw: dict[str, Any] = dict(
            model=model,
            n_paths=n_paths,
            seed=seed,
            batch=batch,
            smoothing=smoothing,
            initial_fixing=fixing,
            workers=workers,
        )
        out = {
            "method": d.method,
            "model": d.model,
            "smoothing": smoothing,
            "names": [p.name for p in self.positions],
            "delta": {},
            "vega": {},
            "units": dict(BOOK_UNITS),
        }
        # every name's spot bumps on one simulation: only that name's paths are scaled
        factors = [{n: f} for n in names for f in (1 + h_spot, 1 - h_spot)]
        bumped = self.price(ctx, spot_factors=factors, **kw)
        for i, n in enumerate(names):
            up, down = bumped[2 * i], bumped[2 * i + 1]
            out["delta"][n] = dict(
                zip(("positions", "positions_se", "total", "total_se"), _bump(up, down, 0.01 / (2 * h_spot)))
            )
        for n in names:
            vu = self.price(ctx.bumped(n, vol_shift=h_vol), **kw)
            vd = self.price(ctx.bumped(n, vol_shift=-h_vol), **kw)
            out["vega"][n] = dict(
                zip(("positions", "positions_se", "total", "total_se"), _bump(vu, vd, 0.01 / (2 * h_vol)))
            )
        return out


def _bump(a: BookResult, b: BookResult, scale: float):
    """Per-position and total differences of two book prices on the same paths, with standard errors."""
    if a.pairs is None:
        per = [scale * (x.value - y.value) for x, y in zip(a.positions, b.positions)]
        return per, [0.0] * len(per), scale * (a.value - b.value), 0.0
    assert a.position_pairs is not None and b.position_pairs is not None  # noqa: S101 (narrows the type for pyright: pairs come with their positions')
    per = [scale * (x - y) for x, y in zip(a.position_pairs, b.position_pairs)]
    tot = scale * (a.pairs - b.pairs)
    se = [float(p.std(ddof=1) / np.sqrt(len(p))) for p in per]
    return [float(p.mean()) for p in per], se, float(tot.mean()), float(tot.std(ddof=1) / np.sqrt(len(tot)))
