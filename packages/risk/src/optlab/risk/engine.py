"""The revaluation engine: a list of shocks, one full revaluation of the book per shock, on the base's random numbers.

The book comes as groups, each on its own context and seed (one per single name, the worst-ofs together), as the desk values
it. Within a group every shock uses the group's seed and number of paths, so a difference of two revaluations is paired path
by path (pair averages of antithetic pairs, the same as `structured.portfolio.Book`), and its standard error is that of the
paired differences. Groups are independent: values add and errors add in quadrature.

Shocks that differ only by spots, forwards (rates, dividends, repo, quanto drift), discount curves or FX share one
simulation: under sticky moneyness the model is simulated in x = ln(S / F), so a spot move multiplies the paths and a forward
move multiplies them by F'(t) / F(t) date by date, exactly; a discount move only changes the present values. Volatility,
correlation and the roll need a simulation of their own, still on the same seed.

`Measure`s are linear combinations of shocks (a central delta is (up - down) / 2), evaluated on the paired paths. Their pairs
are kept only until every shock they read is valued.

An issuer callable keeps the base's exercise policy under every shock: to first order the issuer's best call does not move,
and the Greeks carry no regression noise. A large move lands where the base's pilot rarely goes, and its policy there is an
extrapolation; the shocks named in `refit` get a policy fitted where they land, one per key ({shock: key}), so the shocks
around one point of a ladder share that point's.

A product already struck keeps its fixings; a product struck today keeps today's spot as its initial fixing. The roll moves
the valuation date by business days with the market frozen in remaining maturity, adds the frozen spot as the fixing of every
day it crosses, and counts what is paid on those days as cash: value + cash is what the desk holds after the roll.

Linear instruments (`structured.hedges`, ADR-0025) ride beside the simulated positions of their group: each shock's moved
market values them in closed form (SE 0), after the simulated ones in every list of positions. A group of instruments only
runs no simulation. The issuer's funding spread (`Shock.funding`) moves the present values of notes (issuer-discounted) and
the instruments on the bank's curve, on the same simulation.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from optlab.core import progress
from optlab.core.config import DEFAULT_SEED
from optlab.risk.curves import bumped_market, forward_ratio
from optlab.risk.shocks import (
    BASE,
    RiskEnv,
    Shock,
    apply,
    context_currency,
    discount_move,
    funding_move,
    fx_factor,
    name_moves,
    shocked_market,
    sim_key,
    simulation_part,
)
from optlab.structured import engine as batch_engine
from optlab.structured.cashflows import FundedSwap, Note, Swap
from optlab.structured.context import PricingContext
from optlab.structured.dates import year_fraction
from optlab.structured.engine import Evaluation
from optlab.structured.hedges.instruments import BANK
from optlab.structured.multiasset import BasketContext
from optlab.structured.policy import PricingDecision
from optlab.structured.portfolio import Book, merged_history
from optlab.structured.replication import replication_result


@dataclass
class RiskGroup:
    """Positions valued together on one context and one seed."""

    label: str
    book: Book
    ctx: PricingContext | BasketContext
    seed: int = DEFAULT_SEED


@dataclass
class RiskSettings:
    n_paths: int = 100_000
    batch: int = 25_000
    model: str | None = (
        None  # None: the pricing policy (local vol, replication for a European book); "slv" as an option
    )
    smoothing: float = 0.0  # digitals as ramps of this relative width (Greeks); 0 for values
    engine: str | None = None  # numpy, cpu, gpu, auto (structured.engine)
    workers: int | None = None
    slv_particles: int = 100_000
    eval_threads: int | None = (
        None  # threads evaluating the engine's batches (None: the engine's choice; 1 in VaR processes)
    )
    engine_threads: int = 0  # CPU engine threads (0: every hardware thread)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass
class Measure:
    """scale * sum_s weight_s V(s): a Greek, a P&L or any combination of revaluations ("base" is the base)."""

    name: str
    weights: dict
    scale: float = 1.0


class RiskFormat:
    """A product format whose present values use another market's discounts (a discount bump) and, after a roll, add what is
    paid in (since, 0] as cash, undiscounted."""

    def __init__(self, fmt, market=None, since: float | None = None):
        self.fmt, self.market, self.since = fmt, market, since
        self.name = fmt.name

    def __getattr__(self, item):
        return getattr(self.__dict__["fmt"], item)

    def present_values(self, flows, market, notional):
        m = self.market or market
        pv = self.fmt.present_values(flows, m, notional)
        if self.since is None:
            return pv
        lo = self.since
        cash = 0.0
        for (t, _tag), f in flows.flows.items():
            if lo < t <= 0:
                cash = cash + f
        if isinstance(self.fmt, (Swap, FundedSwap)):
            for t, w in flows.redemption_weights.items():
                if lo < t <= 0:
                    cash = cash - notional * w
        if isinstance(self.fmt, FundedSwap):
            window = np.array([lo < p <= 0 for _, _, p, _ in self.fmt.periods])
            if window.any():
                amounts = self.fmt.funding_amounts(m, notional) * window
                cash = cash - self.fmt.survival(flows) @ amounts
        return pv + np.broadcast_to(cash, (flows.n_paths,))


def _stat(x: np.ndarray) -> tuple[float, float]:
    return float(x.mean()), float(x.std(ddof=1) / np.sqrt(len(x))) if len(x) > 1 else 0.0


def rolled_book(book: Book, items, old: dt.date, new: dt.date, spot0) -> Book:
    """The positions with the frozen spot as the fixing of every weekday in [old, new] that they do not already have. An
    issuer callable keeps the calls it passes: the base's policy decides them, on the frozen spot."""
    days = [old + dt.timedelta(days=i) for i in range((new - old).days + 1)]
    days = [d.isoformat() for d in days if d.weekday() < 5]
    out = []
    for pos, it in zip(book.positions, items):
        fix = {n: dict((pos.fixings or {}).get(n, {})) for n in it["underlyings"]}
        for n in it["underlyings"]:
            level = spot0[n] if isinstance(spot0, dict) else spot0
            for d in days:
                fix[n].setdefault(d, float(level))
        out.append(dataclasses.replace(pos, fixings=fix, open_from=old))
    return Book(out + book.linear_positions, book.linear)


@dataclass
class GroupRun:
    """Raw output of one group: per shock and position the pair values (None under replication) or values."""

    label: str
    method: str
    model: str
    currency: str
    names: list
    quantities: list
    notionals: list
    n_paths: int
    seed: int
    values: dict = field(default_factory=dict)  # shock -> [value per position]
    pnl: dict = field(default_factory=dict)  # shock -> ([mean per position], [se per position], total, total_se)
    measures: dict = field(default_factory=dict)  # measure -> same tuple
    base_se: list = field(default_factory=list)
    base_total_se: float = 0.0
    simulations: int = 0
    seconds: float = 0.0
    timings: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    smoothing_bias: tuple | None = None  # (per position, se, total, total se): smoothed - exact base value
    pairs: list | None = None  # with keep_pairs: the base's values per pair of paths, per position
    cash: dict = field(default_factory=dict)  # base and rolled shocks: per position {payment time: expected cash}

    def to_dict(self) -> dict:
        def block(t):
            return {"positions": t[0], "positions_se": t[1], "total": t[2], "total_se": t[3]}

        return {
            "label": self.label,
            "method": self.method,
            "model": self.model,
            "currency": self.currency,
            "names": self.names,
            "quantities": self.quantities,
            "notionals": self.notionals,
            "n_paths": self.n_paths,
            "seed": self.seed,
            "base": {
                "positions": self.values["base"],
                "positions_se": self.base_se,
                "total": float(sum(self.values["base"])),
                "total_se": self.base_total_se,
            },
            "values": self.values,
            "pnl": {k: block(v) for k, v in self.pnl.items()},
            "measures": {k: block(v) for k, v in self.measures.items()},
            "simulations": self.simulations,
            "seconds": self.seconds,
            "warnings": self.warnings,
            "cash": {k: [{str(t): a for t, a in c.items()} for c in v] for k, v in self.cash.items()},
            "smoothing_bias": block(self.smoothing_bias) if self.smoothing_bias else None,
        }


def _expected_cash(fmt, flows: dict, redemption: dict, notional: float, n: float, scale: float) -> dict:
    """{payment time: expected undiscounted cash} of one position, from summed (or expected, n = 1) flows."""
    out: dict = {}
    for (t, _tag), f in flows.items():
        out[round(float(t), 10)] = out.get(round(float(t), 10), 0.0) + scale * f / n
    if isinstance(fmt, (Swap, FundedSwap)):
        for t, w in redemption.items():
            out[round(float(t), 10)] = out.get(round(float(t), 10), 0.0) - scale * notional * w / n
    return out


def _sim_model(d_model: str, ctx, sim_ctx, horizon: float, settings: RiskSettings, seed: int, cache: dict, names):
    from optlab.core.models import BlackScholesModel, LocalVolModel

    if isinstance(sim_ctx, BasketContext):
        return sim_ctx.model(d_model, horizon, tuple(names))
    if d_model == "bs":
        return BlackScholesModel(float(sim_ctx.surface.iv(0.0, max(horizon, 1 / 365))))
    if d_model == "lv":
        return LocalVolModel(sim_ctx.surface)
    if d_model == "slv":
        if sim_ctx.surface is ctx.surface:
            return ctx.model("slv", horizon)
        key = id(sim_ctx.surface)
        if key not in cache:
            from optlab.structured.greeks import _recalibrated_slv

            cache[key] = (
                sim_ctx.surface,
                _recalibrated_slv(ctx, sim_ctx.surface, horizon, settings.slv_particles, seed),
            )
        return cache[key][1]
    return sim_ctx.model(d_model, horizon)


def _basket_simulation(ctx: BasketContext, sim_ctx, d_model: str) -> BasketContext:
    """Under SLV, a name whose surface moved needs its own leverage: its context is copied and recalibrates on first use."""
    if d_model != "slv":
        return sim_ctx
    contexts = dict(ctx.contexts)
    for n in ctx.names:
        if sim_ctx.vols[n] is not ctx.vols[n] and not np.isscalar(sim_ctx.vols[n]):
            contexts[n] = dataclasses.replace(
                ctx.name_context(n), surface=sim_ctx.vols[n], slv_cache={}, leverage_flat=True
            )
    return dataclasses.replace(sim_ctx, contexts=contexts)


def _block(xs) -> tuple:
    """([mean per position], [se per position], total, total se) of per-position pair values (or values)."""
    st = [_stat(x) if np.ndim(x) else (float(x), 0.0) for x in xs]
    tot = np.sum(xs, axis=0)
    ts = _stat(tot) if np.ndim(tot) else (float(tot), 0.0)
    return [s[0] for s in st], [s[1] for s in st], ts[0], ts[1]


class _Results:
    """Each shock's values and P&L against the base into a GroupRun, and every measure as soon as its shocks are in; a
    shock's pairs are kept only while a measure still needs them."""

    def __init__(self, run: GroupRun, measures: list):
        self.run = run
        self.measures = measures
        self.refs: dict = {}
        for m in measures:
            for s in m.weights:
                self.refs[s] = self.refs.get(s, 0) + 1
        self.kept: dict = {}  # shock -> per-position pairs (or values), while a measure needs them
        self.done: set = set()
        self.base_pairs: list | None = None

    def finish(self, shock_name, per_position) -> None:
        run = self.run
        run.values[shock_name] = [float(np.mean(p)) for p in per_position]
        if shock_name == "base":
            self.base_pairs = per_position
            run.base_se = [_stat(p)[1] if np.ndim(p) else 0.0 for p in per_position]
            run.base_total_se = _stat(np.sum(per_position, axis=0))[1] if np.ndim(per_position[0]) else 0.0
        run.pnl[shock_name] = _block([np.asarray(p) - np.asarray(b) for p, b in zip(per_position, self.base)])
        if self.refs.get(shock_name):
            self.kept[shock_name] = per_position
        for m in self.measures:
            if m.name in self.done or not all(s in self.kept or s == "base" for s in m.weights):
                continue
            self._measure(m, len(per_position))

    def _measure(self, m: Measure, n_pos: int) -> None:
        pairs = {**self.kept, "base": self.base}
        combo = [m.scale * sum(w * np.asarray(pairs[s][i]) for s, w in m.weights.items()) for i in range(n_pos)]
        self.run.measures[m.name] = _block(combo)
        self.done.add(m.name)
        for s in m.weights:
            self.refs[s] -= 1
            if self.refs[s] <= 0 and s != "base":
                self.kept.pop(s, None)

    @property
    def base(self) -> list:
        """The base's pairs per position (or values); the base's bucket always runs first."""
        if self.base_pairs is None:
            raise RuntimeError("a shock was revalued before the base")
        return self.base_pairs

    def unfinished(self) -> list:
        return [m.name for m in self.measures if m.name not in self.done]


@dataclass
class _Group:
    """What every simulation of one group shares."""

    group: RiskGroup
    shocks: dict
    settings: RiskSettings
    env: RiskEnv
    decision: PricingDecision  # method, model, warnings
    base_items: list
    names: list
    spot0: float | dict  # {name: spot} for a basket, the spot otherwise
    quantities: list
    notionals: list
    run: GroupRun
    results: _Results
    cash_since: float | None
    keep_pairs: bool
    slv_cache: dict = field(default_factory=dict)
    policies: list | None = None  # the issuer's call policy of each position, the base's, kept by every other shock
    refit: dict = field(default_factory=dict)  # {shock: key}: the shocks with a policy of their own, one per key
    refitted: dict = field(default_factory=dict)  # {key: the policy of each position}

    @property
    def n_linear(self) -> int:
        return len(self.group.book.linear_positions)

    def linear_values(self, shock_name: str, n_pairs: int | None = None) -> list:
        """The linear positions' values under a shock, exact: on its moved market (spot, forwards, discounts, the roll),
        its funding move, in the reporting currency (FX); as constant pairs when `n_pairs` is given."""
        book = self.group.book
        if not book.linear_positions:
            return []
        ctx, s = self.group.ctx, self.shocks[shock_name]
        full = apply(ctx, s, self.env)
        since = ctx.valuation if s.roll_days else None
        if since is None and self.cash_since is not None:
            since = ctx.valuation - dt.timedelta(days=round(-self.cash_since * 365))

        def move(entity: str):
            m = funding_move(s, entity)
            return None if m is None else m.rate

        values = book.linear_values(full, None, 1.0, full.valuation, since, move)
        out = []
        for pos, v in zip(book.linear_positions, values):
            x = v * fx_factor(s, pos.product.currency, self.env.currency)
            out.append(x if n_pairs is None else np.full(n_pairs, x))
        return out

    @property
    def basket(self) -> bool:
        return isinstance(self.group.ctx, BasketContext)

    @property
    def cur(self) -> str:
        return self.run.currency

    @property
    def smooth(self) -> float:
        return self.settings.smoothing if self.decision.method != "replication" else 0.0


def run_group(
    group: RiskGroup,
    shocks: dict,
    measures: list | None = None,
    settings: RiskSettings | None = None,
    env: RiskEnv | None = None,
    cash_since: float | None = None,
    keep_pairs: bool = False,
    refit: dict | None = None,
) -> GroupRun:
    """Every shock of `shocks` ({name: Shock}; "base" is added) on one group. `cash_since` (< 0, years) counts what is paid in
    (cash_since, 0] as cash in every value, as after a roll (the P&L cascade moves the valuation date itself); `keep_pairs`
    keeps the base's pair values per position in `GroupRun.pairs`; `refit` ({shock: key}) names the shocks that fit the
    issuer's call policy again."""
    t_start = time.perf_counter()
    settings = settings or RiskSettings()
    env = env or RiskEnv()
    measures = list(measures or [])
    shocks = {"base": BASE, **{k: v for k, v in shocks.items() if k != "base"}}
    for m in measures:
        missing = set(m.weights) - set(shocks)
        if missing:
            raise KeyError(f"measure {m.name} reads unknown shock(s) {', '.join(sorted(missing))}")
    g = _group(group, shocks, measures, settings, env, cash_since, keep_pairs)
    g.refit = {k: v for k, v in (refit or {}).items() if k != "base"}
    if not g.base_items:  # instruments only: closed forms, no simulation
        for k in ["base", *[k for k in shocks if k != "base"]]:
            vals = g.linear_values(k)
            if k == "base" and keep_pairs:
                g.run.pairs = list(vals)
            if k == "base" or shocks[k].roll_days:
                g.run.cash[k] = [{} for _ in vals]
            g.results.finish(k, vals)
        g.run.seconds = time.perf_counter() - t_start
        return g.run
    buckets: OrderedDict = OrderedDict()
    for k, s in shocks.items():
        buckets.setdefault(sim_key(group.ctx, s, env), []).append(k)
    ordered = sorted(buckets.items(), key=lambda kv: "base" not in kv[1])  # the base's simulation first
    for i, (_key, members) in enumerate(ordered):
        with progress.part(i, len(ordered)):  # each simulation one part of the group's progress
            _run_bucket(g, members)
    unfinished = g.results.unfinished()
    if unfinished:
        raise RuntimeError(f"measures not evaluated: {', '.join(unfinished)}")
    g.run.seconds = time.perf_counter() - t_start
    return g.run


def _group(group: RiskGroup, shocks, measures, settings, env, cash_since, keep_pairs) -> _Group:
    """The group's positions prepared on its context, its pricing decision and its empty GroupRun."""
    ctx, book = group.ctx, group.book
    basket = isinstance(ctx, BasketContext)
    cur = context_currency(ctx)
    base_items = book._prepare(ctx)
    d = book.decision(ctx, base_items, settings.model) if base_items else book.linear_decision(group.seed)
    here = set(ctx.names) if basket else {ctx.underlying}
    used = sorted({n for it in base_items for n in it["underlyings"]} | (book.linear_names() & here))
    names = [n for n in ctx.names if n in used] if basket else used
    spot0 = {n: float(ctx.markets[n].spot) for n in names} if isinstance(ctx, BasketContext) else float(ctx.market.spot)
    notionals = [float({**it["program"].param_values, **it["pos"].params}.get("N", 1.0)) for it in base_items]
    quantities = [float(it["pos"].quantity) for it in base_items]
    notionals += [1.0 for _ in book.linear_positions]
    quantities += [float(p.quantity) for p in book.linear_positions]
    run = GroupRun(
        group.label,
        d.method,
        d.model,
        cur,
        [it["pos"].name for it in base_items] + [p.name for p in book.linear_positions],
        quantities,
        notionals,
        settings.n_paths if d.method != "replication" else 0,
        group.seed,
        warnings=list(d.warnings),
    )
    return _Group(
        group=group,
        shocks=shocks,
        settings=settings,
        env=env,
        decision=d,
        base_items=base_items,
        names=names,
        spot0=spot0,
        quantities=quantities,
        notionals=notionals,
        run=run,
        results=_Results(run, measures),
        cash_since=cash_since,
        keep_pairs=keep_pairs,
    )


def _run_bucket(g: _Group, members: list) -> None:
    """The shocks that share one simulation: the positions rolled if the shocks roll, then replicated or simulated."""
    ctx = g.group.ctx
    first = g.shocks[members[0]]
    sim_ctx = simulation_part(ctx, first, g.env)
    if isinstance(ctx, BasketContext):
        sim_ctx = _basket_simulation(ctx, sim_ctx, g.decision.model)
    items, since = g.base_items, g.cash_since
    if first.roll_days:
        rolled = rolled_book(g.group.book, g.base_items, ctx.valuation, sim_ctx.valuation, g.spot0)
        items = rolled._prepare(sim_ctx)
        since = -year_fraction(ctx.valuation, sim_ctx.valuation)
    fx = {m: fx_factor(g.shocks[m], g.cur, g.env.currency) for m in members}
    if g.decision.method == "replication":
        _replicate(g, members, items, since, fx)
    else:
        _simulate(g, members, sim_ctx, items, since, fx)


def _replicate(g: _Group, members: list, items: list, since, fx: dict) -> None:
    """Each shock priced by replication on its own moved surface and market."""
    name, spot0 = g.names[0], g.spot0
    assert not isinstance(spot0, dict)  # noqa: S101 (narrows the type for pyright: replication prices one name)
    for m in members:
        full = apply(g.group.ctx, g.shocks[m], g.env)
        assert not isinstance(full, BasketContext)  # noqa: S101 (narrows the type for pyright: replication prices one name)
        fund = funding_move(g.shocks[m], BANK)
        vals = []
        for it, q in zip(items, g.quantities):
            tl = it["timeline"]
            T_obs = it["profile"].observation_times[-1] if it["profile"].observation_times else tl.horizon
            pv = bumped_market(full.market, fund) if fund and isinstance(it["fmt"], Note) else None
            fmt = RiskFormat(it["fmt"], pv, since) if since is not None or pv is not None else it["fmt"]
            r = replication_result(
                it["program"],
                tl,
                full.surface,
                full.market,
                T_obs,
                fmt,
                it["pos"].params,
                initial_fixing=spot0,
                history=it["history"].get(name, {}),
            )
            vals.append(q * r.value.price * fx[m])
            if m == "base" or g.shocks[m].roll_days:
                N = float(r.notional)
                g.run.cash.setdefault(m, []).append(
                    _expected_cash(it["fmt"], r.expected_flows, r.redemption_probabilities, N, 1.0, q * fx[m])
                )
        linear = g.linear_values(m)
        vals += linear
        if m == "base" or g.shocks[m].roll_days:
            g.run.cash.setdefault(m, []).extend({} for _ in linear)
        if m == "base" and g.keep_pairs:
            g.run.pairs = list(vals)
        g.results.finish(m, vals)


def _moved_markets(g: _Group, members: list, sim_ctx):
    """Each shock's market per name, and the markets the simulation runs on: the base's, or a lone shock's own forwards
    (no factor per date, so daily windows can still be reduced)."""
    ctx, names = g.group.ctx, g.names
    basket = isinstance(ctx, BasketContext)
    base_markets = dict(ctx.markets) if basket else {names[0]: ctx.market}
    surfaces = ctx.vols if basket else {names[0]: ctx.surface}
    moved_markets = {
        m: {
            n: shocked_market(
                base_markets[n],
                surfaces[n],
                name_moves(g.shocks[m], n, g.cur, g.env),
                None,
                with_spot=False,
                valuation=ctx.valuation,
            )
            for n in names
        }
        for m in members
    }
    sim_markets = dict(base_markets)
    if len(members) == 1 and members[0] != "base":
        sim_markets.update(moved_markets[members[0]])
        if g.basket:
            sim_ctx = dataclasses.replace(sim_ctx, markets={**sim_ctx.markets, **sim_markets})
        else:
            sim_ctx = dataclasses.replace(sim_ctx, market=sim_markets[names[0]])
    return sim_ctx, moved_markets, sim_markets


def _evaluations(g: _Group, members, items, since, market, times, moved_markets, sim_markets) -> tuple[list, list]:
    """One Evaluation per shock and position (spot factors, discounts and the roll's cash), and the shocks in that order;
    with smoothing, the base again without it."""
    evaluations, layout = [], []
    for m in members:
        s = g.shocks[m]
        disc = discount_move(s, g.cur)
        pv_market = bumped_market(market, disc) if disc else None
        fund = funding_move(s, BANK)
        pv_note = bumped_market(pv_market or market, fund) if fund else pv_market
        factor = {}
        for n in g.names:
            moved, on = moved_markets[m][n], sim_markets[n]
            ratio = 1.0 if moved is on else forward_ratio(on, moved, times)
            factor[n] = (1.0 + name_moves(s, n, g.cur, g.env).spot) * ratio
        if not g.basket:
            factor = factor[g.names[0]]
        for it, N in zip(items, g.notionals):
            pv = pv_note if isinstance(it["fmt"], Note) else pv_market
            fmt = it["fmt"] if pv is None and since is None else RiskFormat(it["fmt"], pv, since)
            j = len(evaluations) % max(len(items), 1)
            key = g.refit.get(m)
            kept = g.policies if key is None else g.refitted.get(key)
            evaluations.append(
                Evaluation(
                    it["program"],
                    it["timeline"],
                    it["pos"].params,
                    fmt,
                    N,
                    g.smooth,
                    True,
                    factor,
                    policy=kept[j] if kept else None,
                    policy_key=key,
                )
            )
        layout.append(m)
        if m == "base" and g.smooth:
            for it, N in zip(items, g.notionals):
                evaluations.append(
                    Evaluation(it["program"], it["timeline"], it["pos"].params, it["fmt"], N, 0.0, True, 1.0)
                )  # the base without smoothing fits its own policy: it is the exact base, not a shock
            layout.append("base@exact")
    return evaluations, layout


def _simulate(g: _Group, members: list, sim_ctx, items: list, since, fx: dict) -> None:
    """Every shock of the bucket on one simulation: factors on the paths, then each shock's pairs into the results."""
    ctx, names, settings = g.group.ctx, g.names, g.settings
    horizon = max(it["profile"].horizon for it in items)
    times = np.unique(np.concatenate([it["timeline"].sim_times for it in items]))
    sim_ctx, moved_markets, sim_markets = _moved_markets(g, members, sim_ctx)
    model = _sim_model(g.decision.model, ctx, sim_ctx, horizon, settings, g.group.seed, g.slv_cache, names)
    history = merged_history(items, ctx)
    hist = history if g.basket else history.get(names[0], {})
    market = sim_ctx.market
    evaluations, layout = _evaluations(g, members, items, since, market, times, moved_markets, sim_markets)
    extra: dict[str, Any] = {"eval_threads": settings.eval_threads} if settings.eval_threads else {}
    totals, timings = batch_engine.run(
        model,
        market,
        names[0],
        times,
        settings.n_paths,
        g.group.seed,
        settings.batch,
        g.spot0,
        hist,
        evaluations,
        settings.workers,
        engine=settings.engine,
        threads=settings.engine_threads,
        **extra,
    )
    if g.policies is None and "base" in layout:  # the base's simulation runs first: its policies serve every shock
        b, n_pos = layout.index("base"), len(items)
        g.policies = [t.policy for t in totals[b * n_pos : (b + 1) * n_pos]]
    for b, m in enumerate(layout):
        key = g.refit.get(m)
        if key is not None and key not in g.refitted:
            g.refitted[key] = [t.policy for t in totals[b * len(items) : (b + 1) * len(items)]]
    run = g.run
    run.simulations += 1
    run.timings.append({k: v for k, v in timings.items() if isinstance(v, (int, float, str))})
    if timings.get("engine_note") and timings["engine_note"] not in run.warnings:
        run.warnings.append(timings["engine_note"])
    exact = _collect(g, totals, layout, items, fx)
    if exact is not None:  # smoothing, and the base among the shocks
        n_pos = len(items)
        base_pairs = g.results.base
        bias = [run.values["base"][i] - float(np.mean(exact[i])) for i in range(n_pos)]
        diffs = [base_pairs[i] - exact[i] for i in range(n_pos)]
        tot = np.sum(diffs, axis=0)
        zeros = [0.0] * g.n_linear  # the instruments are exact: smoothing does not touch them
        run.smoothing_bias = (bias + zeros, [_stat(x)[1] for x in diffs] + zeros, float(tot.mean()), _stat(tot)[1])


def _collect(g: _Group, totals, layout: list, items: list, fx: dict):
    """Each shock's pairs per position (quantity and FX applied) into the results, with the expected cash of the base and
    of the rolled shocks; returns the unsmoothed base's pairs (None without smoothing)."""
    n_pos, exact = len(items), None
    for b, m in enumerate(layout):
        chunk = totals[b * n_pos : (b + 1) * n_pos]
        mult = fx.get(m, 1.0)
        per = [q * mult * np.concatenate(t.pairs) for q, t in zip(g.quantities, chunk)]
        if m == "base@exact":
            exact = per
            continue
        per += g.linear_values(m, len(per[0]))
        if m == "base" and g.keep_pairs:
            g.run.pairs = per
        if m == "base" or g.shocks[m].roll_days:
            g.run.cash[m] = [
                _expected_cash(it["fmt"], t.flows, t.redemption, N, g.settings.n_paths, q * mult)
                for it, t, N, q in zip(items, chunk, g.notionals, g.quantities)
            ] + [{} for _ in range(g.n_linear)]
        g.results.finish(m, per)
    return exact


def run_group_safe(
    group: RiskGroup,
    shocks: dict,
    measures: list | None = None,
    settings: RiskSettings | None = None,
    env: RiskEnv | None = None,
    refit: dict | None = None,
) -> GroupRun:
    """`run_group`, except that a replicated group whose shocked surface is in butterfly arbitrage (replication refuses it) is
    valued by local vol Monte Carlo instead, with a warning."""
    settings = settings or RiskSettings()
    try:
        return run_group(group, shocks, measures, settings, env, refit=refit)
    except ValueError as exc:
        if "arbitrage" not in str(exc) or settings.model is not None:
            raise
        run = run_group(group, shocks, measures, dataclasses.replace(settings, model="lv"), env, refit=refit)
        run.warnings.append(
            f"replication refused a shocked surface ({exc}): the group is valued by local vol Monte Carlo"
        )
        return run


@dataclass
class RiskRun:
    """Every group of a book under the same shocks and measures, and the book totals (groups independent)."""

    groups: list
    shocks: dict
    settings: RiskSettings
    seconds: float

    def total(self, kind: str, name: str) -> tuple[float, float]:
        """(value, se) of a P&L ("pnl"), a measure ("measures") or the base value ("base") over the book."""
        v = var = 0.0
        for g in self.groups:
            if kind == "base":
                v += float(sum(g.values["base"]))
                var += g.base_total_se**2
                continue
            got = getattr(g, kind).get(name)
            if got is None:
                continue
            v += got[2]
            var += got[3] ** 2
        return v, float(np.sqrt(var))

    def position(self, kind: str, name: str) -> dict:
        """{position: (value, se)} over every group."""
        out = {}
        for g in self.groups:
            got = getattr(g, kind).get(name)
            if got is None:
                continue
            for p, v, s in zip(g.names, got[0], got[1]):
                out[p] = (v, s)
        return out

    def to_dict(self) -> dict:
        names = sorted({k for g in self.groups for k in g.measures})
        return {
            "groups": [g.to_dict() for g in self.groups],
            "shocks": {k: v.to_dict() for k, v in self.shocks.items()},
            "settings": self.settings.to_dict(),
            "seconds": self.seconds,
            "book": {
                "base": self.total("base", "base"),
                "pnl": {k: self.total("pnl", k) for k in self.shocks},
                "measures": {k: self.total("measures", k) for k in names},
            },
        }


def revalue(
    groups: list,
    shocks: dict,
    measures: list | None = None,
    settings: RiskSettings | None = None,
    env: RiskEnv | None = None,
) -> RiskRun:
    t0 = time.perf_counter()
    settings = settings or RiskSettings()
    out = [run_group(g, shocks, measures, settings, env) for g in groups]
    return RiskRun(out, {"base": BASE, **shocks}, settings, time.perf_counter() - t0)


def single_group(book: Book, ctx, seed: int = DEFAULT_SEED, label: str | None = None) -> list:
    return [RiskGroup(label or (ctx.underlying if not isinstance(ctx, BasketContext) else "basket"), book, ctx, seed)]


__all__ = [
    "RiskGroup",
    "RiskSettings",
    "Measure",
    "RiskRun",
    "GroupRun",
    "RiskFormat",
    "revalue",
    "run_group",
    "rolled_book",
    "single_group",
    "Shock",
]
