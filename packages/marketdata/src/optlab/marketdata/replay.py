"""Replay a structured-products book over its life on real fixings: a daily loop of events, value, Greeks, cash and
explained P&L.

With a `HedgeConfig` the same life is replayed with the desk's hedges (`hedged.py`): hedged P&L against naked P&L.

Each valuation date prices on `market_at` that date, so only what was known then enters the value. The lifecycle
events come from the product's own script on the real closes. P&L over a step is split between delta, gamma, vega and
time, computed the step before; the residual is published, not hidden. Amounts are in currency for the trade's notional.

An issuer callable is called by the replay itself (`issuer_decisions`): on each notice date, on that date's market, the note
going on (its later calls on the policy fitted that day) against the note called, on the same random numbers; the issuer calls
when the first is worth more. A trade whose sheet already records the issuer's notice keeps it.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import time
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from optlab.core.config import DEFAULT_SEED
from optlab.core.instruments import PLACE_CALENDAR, instrument
from optlab.core.log import get_logger
from optlab.core.snapshot import to_model_scale
from optlab.marketdata.hedges import funding_curve
from optlab.marketdata.lake import Lake, sql_str
from optlab.marketdata.pit import basket_at, context_at, real_fixings
from optlab.structured.calendars import CALENDARS
from optlab.structured.compiler import compile_sheet
from optlab.structured.exercise import next_calls
from optlab.structured.fastmodels import TabulatedLocalVol
from optlab.structured.greeks import ShiftedSurface
from optlab.structured.hedges import LinearEnv, SpreadCurve
from optlab.structured.hedges.instruments import BANK
from optlab.structured.lifecycle import events as lifecycle_events
from optlab.structured.multiasset import BasketContext
from optlab.structured.portfolio import Book, Position
from optlab.structured.quote import on_bank_curve, quote
from optlab.structured.reserves import frozen, remaining
from optlab.structured.schema import TermSheet
from optlab.structured.script.timeline import Clock, build_timeline
from optlab.structured.trade import Trade

LOG = get_logger(__name__)


@dataclass(frozen=True)
class ReplayConfig:
    model: str = "lv"  # lv or slv; a daily barrier or a call needs a path model
    n_paths: int = 20_000
    batch: int = 10_000
    seed: int = DEFAULT_SEED
    reval_every: int = 1  # business days between valuations; event and payment days are always valued
    leverage_every: int = (
        1  # slv: valuations between leverage recalibrations; weekly was off by 0.23 on average (reports/replay.md)
    )
    n_particles: int = 100_000
    greeks: bool = True
    h_spot: float = 0.01
    h_vol: float = 0.01
    fast: bool = True
    as_of: object = None
    surface_layer: str | None = "reconstructed"  # one layer over a life: a switch of layer is not market P&L


DEFAULT_REPLAY = ReplayConfig()  # a frozen default, shared by the functions that take one


def _sheet(trade) -> TermSheet:
    """The trade's term sheet: a replay needs one (a script-only trade has none)."""
    sheet = trade.term_sheet()
    if sheet is None:
        raise ValueError(f"trade {trade.trade_id} has no term sheet to replay")
    return sheet


def place_calendar(names) -> str:
    places = {PLACE_CALENDAR.get(instrument(n).place, "weekend") for n in names}
    return places.pop() if len(places) == 1 else "weekend"


def struck_sheet(sheet: TermSheet, strike: dt.date) -> TermSheet:
    """The sheet struck on a past date, on the calendar of its underlying."""
    return sheet.replace(**{"general.strike_date": strike, "general.calendar": place_calendar(sheet.underlyings)})


def market_for(
    lake: Lake,
    names,
    day,
    cfg: ReplayConfig,
    previous=None,
    T_max: float = 2.0,
    recalibrate: bool = True,
    payment: str | None = None,
) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """(context, {name: spot scale}, provenance by name). Under SLV the leverage comes from the last recalibration."""
    if len(names) > 1:
        ctx, snaps, _ = basket_at(lake, list(names), day, cfg.as_of, layer=cfg.surface_layer, payment=payment)
        return ctx, {n: s.spot_scale for n, s in snaps.items()}, {n: s.provenance for n, s in snaps.items()}
    name = names[0]
    if cfg.model == "slv" and recalibrate:
        ctx, snap = context_at(
            lake,
            name,
            day,
            cfg.as_of,
            leverage="calibrate",
            T_max=T_max,
            n_particles=cfg.n_particles,
            seed=cfg.seed,
            layer=cfg.surface_layer,
            payment=payment,
        )
    else:
        ctx, snap = context_at(lake, name, day, cfg.as_of, layer=cfg.surface_layer, payment=payment)
        if cfg.model == "slv" and previous is not None:
            ctx = dataclasses.replace(
                ctx, slv=previous.slv, heston=previous.heston, leverage_flat=previous.leverage_flat
            )
    return ctx, {name: snap.spot_scale}, {name: snap.provenance}


def note_funding(lake: Lake, sheet, day) -> SpreadCurve | None:
    """The bank's funding curve of a date, for a note discounted on it; None for any other product."""
    return funding_curve(lake, day) if on_bank_curve(sheet) else None


def strike_trade(
    lake: Lake,
    trade_id: str,
    sheet: TermSheet,
    strike,
    quantity: float = 1.0,
    cfg: ReplayConfig = DEFAULT_REPLAY,
    coupon: float | None = None,
    costs=None,
) -> tuple[Trade, dict]:
    """A trade dealt on a past date: the coupon solved on that date's market unless given, then fixed. With `costs` (costs.CostInputs), the desk's
    policy gives the base and the lines, the coupon is solved on the client price, and the lines stay with the trade as its reserves."""
    strike = pd.Timestamp(strike).date()
    sheet = struck_sheet(sheet, strike)
    t0 = time.perf_counter()
    names = sheet.underlyings
    ctx, scales, prov = market_for(
        lake,
        names,
        strike,
        cfg,
        T_max=max(sheet.get("general.maturity_months") / 12, 0.5),
        payment=sheet.payment_currency,
    )
    info = {"strike": strike.isoformat(), "provenance": prov}
    funding = note_funding(lake, sheet, strike)
    has_coupon = sheet.solved_parameter()  # an airbag, a capital-protected note or an accumulator solves nothing
    desk = None
    if costs is not None:
        priced = sheet if coupon is None else sheet.with_solved(coupon)
        q = quote(
            priced,
            ctx,
            control=None,
            n_paths=max(cfg.n_paths, 20_000),
            batch=cfg.batch,
            seed=cfg.seed,
            costs=costs,
            funding=funding,
        )
        desk = q.desk.to_dict() if q.desk is not None else None
        info["policy"] = q.decision.label
        if coupon is None and has_coupon:
            coupon, info["coupon_se"] = q.coupon_rate, q.coupon_rate_se
    elif coupon is None and has_coupon:
        q = quote(
            sheet,
            ctx,
            model=cfg.model,
            control=None,
            n_paths=max(cfg.n_paths, 20_000),
            batch=cfg.batch,
            seed=cfg.seed,
            funding=funding,
        )
        coupon, info["coupon_se"], info["policy"] = q.coupon_rate, q.coupon_rate_se, q.decision.label
    info.update(coupon=coupon, seconds=time.perf_counter() - t0)
    fixed = sheet.with_solved(coupon if has_coupon else None)
    trade = Trade.from_term_sheet(trade_id, fixed, quantity, strike, strike)
    if desk is None:
        return trade, info
    info["desk"] = desk
    return dataclasses.replace(trade, reserves=frozen(desk, strike, sheet_maturity(_sheet(trade)))), info


def filled_fixings(lake: Lake, names, start, end, calendar, as_of=None) -> tuple[dict, list]:
    """Real closes per name on the business days of the product. A day without a close takes the last one, reported:
    Yahoo misses some real trading days of the Euro Stoxx 50."""
    out, filled = {}, []
    days = CALENDARS[calendar].business_days(start, end)
    for n in names:
        real = real_fixings(lake, n, start, end, as_of)
        levels, last = {}, None
        for d in days:
            key = d.isoformat()
            if key in real:
                last = real[key]
            elif last is not None:
                filled.append((n, key))
            if last is not None:
                levels[key] = last
        out[n] = levels
    return out, filled


def _price(
    trade: Trade,
    ctx,
    cfg: ReplayConfig,
    scales: dict,
    fixings: dict,
    factors=None,
    surface=None,
    ctx_override=None,
    funding: SpreadCurve | None = None,
):
    model_fix = {n: to_model_scale({n: fixings[n]}, scales[n])[n] for n in fixings}
    book = Book([trade.to_position(model_fix)], LinearEnv(funding={BANK: funding}) if funding is not None else None)
    use = ctx_override or ctx
    kw = {}
    if not isinstance(use, BasketContext):
        if cfg.model == "lv" and cfg.fast:
            kw["sim_model"] = TabulatedLocalVol(surface or use.surface)
        if surface is not None:
            kw["surface"] = surface
    if factors is not None:
        kw["spot_factors"] = factors
    return book.price(use, model=cfg.model, n_paths=cfg.n_paths, seed=cfg.seed, batch=cfg.batch, **kw)


def _greeks(trade, ctx, cfg, scales, fixings, names, funding=None):
    """Base value and, per name, delta and gamma (per +1 % spot) on one simulation, and vega (per +1 vol point)."""
    h, out = cfg.h_spot, {}
    if not cfg.greeks:
        base = _price(trade, ctx, cfg, scales, fixings, funding=funding)
        return base, out
    if isinstance(ctx, BasketContext):
        factors = [{n: 1.0 for n in names}]
        for n in names:
            factors += [{**factors[0], n: 1 + h}, {**factors[0], n: 1 - h}]
    else:
        factors = [1.0, 1 + h, 1 - h]
    runs = _price(trade, ctx, cfg, scales, fixings, factors, funding=funding)
    base = runs[0]
    for i, n in enumerate(names):
        up, down = runs[1 + 2 * i].value, runs[2 + 2 * i].value
        scale = 0.01 / h
        out[n] = {"delta": (up - down) / 2 * scale, "gamma": (up - 2 * base.value + down) * scale * scale}
        if cfg.model == "lv":
            if isinstance(ctx, BasketContext):
                hi, lo = ctx.bumped(n, vol_shift=cfg.h_vol), ctx.bumped(n, vol_shift=-cfg.h_vol)
                vu = _price(trade, ctx, cfg, scales, fixings, ctx_override=hi, funding=funding).value
                vd = _price(trade, ctx, cfg, scales, fixings, ctx_override=lo, funding=funding).value
            else:
                hi, lo = ShiftedSurface(ctx.surface, cfg.h_vol), ShiftedSurface(ctx.surface, -cfg.h_vol)
                vu = _price(trade, ctx, cfg, scales, fixings, surface=hi, funding=funding).value
                vd = _price(trade, ctx, cfg, scales, fixings, surface=lo, funding=funding).value
            out[n]["vega"] = (vu - vd) / 2 * (0.01 / cfg.h_vol)
    return base, out


def _time_value(trade, ctx, cfg, scales, fixings, names, new_day, funding=None):
    """Yesterday's market moved to `new_day` with spot and term structure unchanged: yesterday's model spots as fixings."""
    extended = {n: dict(fixings[n]) for n in names}
    prev = max(max(f) for f in fixings.values())
    calendar = CALENDARS[_sheet(trade).get("general.calendar")]
    for d in calendar.business_days(dt.date.fromisoformat(prev) + dt.timedelta(days=1), new_day):
        for n in names:
            extended[n][d.isoformat()] = fixings[n][max(fixings[n])]
    if isinstance(ctx, BasketContext):
        moved = dataclasses.replace(ctx, valuation=new_day)
    else:
        moved = dataclasses.replace(ctx, valuation=new_day)
    return _price(trade, moved, cfg, scales, extended, ctx_override=moved, funding=funding).value


@dataclass
class IssuerDecision:
    """What the issuer does on a notice date: the note going on minus the note called, in % of notional, seen that day."""

    notice: dt.date
    call_date: str
    gap: float
    gap_se: float
    called: bool

    def to_dict(self) -> dict:
        return {**dataclasses.asdict(self), "notice": self.notice.isoformat()}


def issuer_decisions(lake: Lake, trade: Trade, end: dt.date, cfg: ReplayConfig, known: dict) -> list[IssuerDecision]:
    """The issuer's decision on each notice date of an issuer callable until `end`, the last one its call if it calls; each
    one on that date's market and the closes known then, under the replay's own model."""
    sheet = _sheet(trade)
    if sheet.mask.name != "callable" or sheet.get("issuer_call.notice_given") is not None:
        return []
    product = compile_sheet(sheet, trade.strike_date)
    calendar: Any = product.calendar
    out: list[IssuerDecision] = []
    for k in next_calls(product.program, build_timeline(product.program, Clock(product.valuation, calendar))):
        call_date = str(product.program.events[k].when.value)
        notice = calendar.add_business_days(
            dt.date.fromisoformat(call_date), -int(sheet.get("issuer_call.notice_days"))
        )
        if notice > end:
            break
        ctx, scales, _ = market_for(
            lake,
            sheet.underlyings,
            notice,
            cfg,
            T_max=max((sheet_maturity(sheet) - notice).days / 365, 0.5),
            payment=sheet.payment_currency,
        )
        seen = {n: {d: v for d, v in known[n].items() if d <= notice.isoformat()} for n in sheet.underlyings}
        fixings = {n: to_model_scale({n: f}, scales[n])[n] for n, f in seen.items()}
        funding = note_funding(lake, sheet, notice)
        book = Book(
            [
                Position("on", sheet, 1.0, fixings=fixings, decided=(call_date, False)),
                Position("called", sheet, -1.0, fixings=fixings, decided=(call_date, True)),
            ],
            LinearEnv(funding={BANK: funding}) if funding is not None else None,
        )
        kw: dict[str, Any] = {}
        if cfg.model == "lv" and cfg.fast and not isinstance(ctx, BasketContext):
            kw["sim_model"] = TabulatedLocalVol(ctx.surface)
        r = book.price(ctx, model=cfg.model, n_paths=cfg.n_paths, seed=cfg.seed, batch=cfg.batch, **kw)
        pct = 100 / float(sheet.get("general.notional"))
        out.append(IssuerDecision(notice, call_date, pct * r.value, pct * r.stderr, r.value > 0))
        if out[-1].called:
            break
    return out


def with_notice(trade: Trade, decisions: list[IssuerDecision]) -> Trade:
    """The trade with the issuer's notice recorded in its sheet, when one of its decisions is a call."""
    given = next((x for x in decisions if x.called), None)
    if given is None:
        return trade
    sheet = _sheet(trade).replace(**{"issuer_call.notice_given": given.notice})
    return dataclasses.replace(trade, product={**trade.product, "term_sheet": sheet.to_dict(json_safe=True)})


@dataclass
class ReplayResult:
    trade: Trade
    daily: pd.DataFrame
    events: list
    cash: list
    reconciliation: dict
    explain: dict
    filled: list
    seconds: dict
    provenance: dict = field(default_factory=dict)
    inception: dict = field(default_factory=dict)
    hedged: dict = field(default_factory=dict)  # with a HedgeConfig: naked against hedged (hedged.summary)
    decisions: list = field(default_factory=list)  # an issuer callable's, on each notice date (IssuerDecision)

    def summary(self) -> dict:
        return {
            "trade_id": self.trade.trade_id,
            "events": [
                {
                    "date": e.date.isoformat(),
                    "kind": e.kind,
                    "amount": e.amount,
                    "payment": e.payment.isoformat() if e.payment else None,
                }
                for e in self.events
            ],
            "reconciliation": self.reconciliation,
            "explain": self.explain,
            "seconds": self.seconds,
            "n_valuations": len(self.daily),
            "filled_fixings": len(self.filled),
            "inception": self.inception,
            "provenance": self.provenance,
            "hedged": self.hedged or None,
            **({"issuer_decisions": [x.to_dict() for x in self.decisions]} if self.decisions else {}),
        }


def result_json(r: ReplayResult) -> dict:
    """Events, flows and P&L as JSON: performances of the fixings rather than levels, which are personal-use data."""
    out = r.summary()
    names = _sheet(r.trade).underlyings
    d = r.daily
    first = {n: d["spot"].iloc[0][n] for n in names}

    def number(x):
        return None if x is None or x != x else float(x)

    out["underlyings"] = list(names)
    out["sheet"] = _sheet(r.trade).to_dict(json_safe=True)
    out["daily"] = [
        {
            "date": x["date"].isoformat(),
            "value": float(x["value"]),
            "se": float(x["value_se"]),
            "cash": float(x["cash"]),
            "perf": {n: x["spot"][n] / first[n] for n in names},
            "pnl": number(x.get("pnl")),
            "explain": x.get("explain") if isinstance(x.get("explain"), dict) else None,
            "residual": number(x.get("residual")),
            "greeks": x["greeks"],
            "layer": x["layer"],
            "reserve": float(x["reserve"]),
            "release": number(x.get("release")),
            **(
                {
                    "hedged_pnl": number(x.get("hedged_pnl")),
                    "hedged_explain": x.get("hedged_explain") if isinstance(x.get("hedged_explain"), dict) else None,
                    "hedge": {
                        k: x["hedge"][k] for k in ("pnl", "costs", "carry", "option_pnl", "hedge_delta", "option_q")
                    },
                }
                if isinstance(x.get("hedge"), dict)
                else {}
            ),
        }
        for _, x in d.iterrows()
    ]
    out["reserves"] = r.trade.reserves
    return out


def replay(
    lake: Lake,
    trade: Trade,
    end=None,
    cfg: ReplayConfig = DEFAULT_REPLAY,
    inception: dict | None = None,
    hedge=None,
) -> ReplayResult:
    """The loop over a trade's life, up to `end` or the last close in the lake; with `hedge` (a `hedged.HedgeConfig`) the
    desk's hedges along it."""
    from optlab.marketdata.hedged import Hedger, hedged_explain, summary

    t_all = time.perf_counter()
    sheet = _sheet(trade)
    names = sheet.underlyings
    calendar = sheet.get("general.calendar")
    strike = trade.strike_date
    last_data = pd.Timestamp(
        lake.read("prices_eod", where=f"instrument = {sql_str(names[0])}", columns="max(obs_date) AS d")["d"].iloc[0]
    ).date()
    end = min(pd.Timestamp(end).date() if end is not None else last_data, last_data)
    fixings_all, filled = filled_fixings(lake, names, strike, end, calendar, cfg.as_of)
    known = {n: {d: v for d, v in fixings_all[n].items() if d <= end.isoformat()} for n in names}
    decisions = issuer_decisions(lake, trade, end, cfg, known)
    trade = with_notice(trade, decisions)
    sheet = _sheet(trade)
    events = lifecycle_events(trade, known, end)
    paid_by_date: dict = {}
    for e in events:
        if e.amount and e.payment:
            paid_by_date[e.payment] = paid_by_date.get(e.payment, 0.0) + trade.quantity * e.amount
    terminal = [e for e in events if e.kind in ("called", "matured")]
    last_day = min(end, max((e.payment or e.date) for e in terminal)) if terminal else end
    ended = min(e.date for e in terminal) if terminal else None

    def reserve_at(when) -> float:
        left = remaining(trade, when, ended)
        return left["amount"] if left else 0.0

    all_days = CALENDARS[calendar].business_days(strike, last_day)
    must = {e.date for e in events} | set(paid_by_date) | {strike, last_day}
    schedule = [d for i, d in enumerate(all_days) if i % cfg.reval_every == 0 or d in must]
    seconds = {"market": 0.0, "value": 0.0, "greeks": 0.0, "leverage": 0.0}
    rows = []
    previous = prev_ctx = prev_scales = prev_greeks = prev_value = prev_day = prev_funding = None
    since_leverage = cfg.leverage_every
    cum_cash = 0.0
    T_rem_years = sheet.get("general.maturity_months") / 12
    provenance = {}
    if hedge is not None and not cfg.greeks:
        raise ValueError("a hedged replay needs the Greeks: the hedge follows the trade's delta and vega")
    hedger = Hedger(hedge, names, lake) if hedge is not None else None
    for day in schedule:
        fix = {n: {d: v for d, v in known[n].items() if d <= day.isoformat()} for n in names}
        t0 = time.perf_counter()
        recalibrate = since_leverage >= cfg.leverage_every
        ctx, scales, prov = market_for(
            lake,
            names,
            day,
            cfg,
            previous,
            T_max=max(T_rem_years, 0.5),
            recalibrate=recalibrate,
            payment=sheet.payment_currency,
        )
        if cfg.model == "slv":
            seconds["leverage" if recalibrate else "market"] += time.perf_counter() - t0
            since_leverage = 1 if recalibrate else since_leverage + 1
        else:
            seconds["market"] += time.perf_counter() - t0
        provenance = prov
        t1 = time.perf_counter()
        funding = note_funding(lake, sheet, day)
        base, greeks = _greeks(trade, ctx, cfg, scales, fix, names, funding)
        seconds["greeks"] += time.perf_counter() - t1
        cash = sum(v for d, v in paid_by_date.items() if (prev_day or strike) < d <= day)
        cum_cash += cash
        reserve = reserve_at(day)
        row = {
            "date": day,
            "value": base.value,
            "value_se": base.stderr,
            "cash": cash,
            "cum_cash": cum_cash,
            "reserve": reserve,
            "spot": {n: fix[n][max(fix[n])] for n in names},
            "greeks": greeks,
            "layer": {n: prov[n]["surface"]["layer"] for n in names},
        }
        if prev_day is not None:
            release = rows[-1]["reserve"] - reserve
            pnl = base.value + cash - prev_value + release
            row["pnl"] = pnl
            row["release"] = release
            t2 = time.perf_counter()
            explain = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "time": 0.0, "reserve": release}
            if cfg.greeks and prev_greeks:
                years_left = max((sheet_maturity(sheet) - prev_day).days / 365.0, 1 / 52)
                for n in names:
                    g = prev_greeks[n]
                    move = rows[-1]["spot"][n]
                    ret = row["spot"][n] / move - 1.0
                    explain["delta"] += g["delta"] * ret / 0.01
                    explain["gamma"] += 0.5 * g["gamma"] * (ret / 0.01) ** 2
                    if "vega" in g:
                        new_v = surface_of(ctx, n).iv(0.0, years_left)
                        old_v = surface_of(prev_ctx, n).iv(0.0, years_left)
                        explain["vega"] += g["vega"] * float(new_v - old_v) * 100
                old_fix = {n: {d: v for d, v in known[n].items() if d <= prev_day.isoformat()} for n in names}
                explain["time"] = (
                    _time_value(trade, prev_ctx, cfg, prev_scales, old_fix, names, day, prev_funding)
                    + cash
                    - prev_value
                )
                seconds["greeks"] += time.perf_counter() - t2
            row["explain"] = explain
            row["residual"] = pnl - sum(explain.values())
        if hedger is not None:
            h = hedger.step(day, ctx, scales, greeks)
            row["hedge"] = h
            if prev_day is not None:
                row["hedged_pnl"] = row["pnl"] + h["pnl"]
                hx = hedged_explain(row, rows[-1], h, rows[-1]["hedge"], names)
                row["hedged_explain"] = hx
                row["hedged_slippage"] = row["hedged_pnl"] - sum(hx.values())
        rows.append(row)
        previous, prev_ctx, prev_scales, prev_greeks, prev_value, prev_day = ctx, ctx, scales, greeks, base.value, day
        prev_funding = funding
    daily = pd.DataFrame(rows)
    seconds["total"] = time.perf_counter() - t_all
    seconds["per_valuation"] = seconds["total"] / max(len(rows), 1)
    return ReplayResult(
        trade,
        daily,
        events,
        sorted(paid_by_date.items()),
        _reconcile(daily, trade, events, paid_by_date, last_day),
        _explained(daily),
        filled,
        seconds,
        provenance,
        inception or {},
        summary(rows) if hedger is not None else {},
        decisions,
    )


def surface_of(ctx, name):
    return ctx.vols[name] if isinstance(ctx, BasketContext) else ctx.surface


def sheet_maturity(sheet: TermSheet) -> dt.date:
    return compile_sheet(sheet, sheet.get("general.strike_date")).maturity


def _reconcile(daily, trade, events, paid_by_date, last_day) -> dict:
    """Cash booked in the loop against the lifecycle's amounts, and total P&L against value and cash."""
    from_events = sum(trade.quantity * e.amount for e in events if e.amount and e.payment and e.payment <= last_day)
    booked = float(daily["cash"].sum())
    pnl = float(daily["pnl"].fillna(0.0).sum()) if "pnl" in daily else 0.0
    final, initial = float(daily["value"].iloc[-1]), float(daily["value"].iloc[0])
    r0, r1 = float(daily["reserve"].iloc[0]), float(daily["reserve"].iloc[-1])
    return {
        "cash_booked": booked,
        "cash_from_events": from_events,
        "cash_gap": booked - from_events,
        "total_pnl": pnl,
        "value_start": initial,
        "value_end": final,
        "reserve_start": r0,
        "reserve_end": r1,
        "reserve_released": r0 - r1,
        "pnl_gap": pnl - (final - r1 + booked - (initial - r0) - float(daily["cash"].iloc[0])),
    }


def _explained(daily: pd.DataFrame) -> dict:
    if "explain" not in daily or daily["explain"].dropna().empty:
        return {}
    steps = daily.dropna(subset=["pnl"])
    parts = pd.DataFrame(list(steps["explain"]))
    residual = steps["residual"].astype(float)
    pnl = steps["pnl"].astype(float)
    return {
        "steps": len(steps),
        "sum": {c: float(parts[c].sum()) for c in parts},
        "sum_pnl": float(pnl.sum()),
        "sum_residual": float(residual.sum()),
        "mean_abs_pnl": float(pnl.abs().mean()),
        "mean_abs_residual": float(residual.abs().mean()),
        "residual_share": float(residual.abs().sum() / max(pnl.abs().sum(), 1e-12)),
        "mean_value_se": float(steps["value_se"].astype(float).mean()),
    }


def replay_book(lake: Lake, trades, end=None, cfg: ReplayConfig = DEFAULT_REPLAY) -> dict:
    """Each trade through its life, and the book's value, cash and P&L by date (a trade adds nothing before its strike or
    after its last payment). Trades are valued apart, so errors add as if independent."""
    results = [replay(lake, t, end, cfg) for t in trades]
    frames = []
    for r in results:
        d = r.daily[["date", "value", "value_se", "cash"]].copy()
        d["pnl"] = r.daily["pnl"].astype(float).fillna(0.0) if "pnl" in r.daily else 0.0
        frames.append(d.set_index("date"))
    days = sorted(set().union(*(f.index for f in frames)))
    value = sum(
        f["value"].reindex(days).ffill().where(pd.Series(days, index=days) <= f.index.max(), 0.0).fillna(0.0)
        for f in frames
    )
    cash = sum(f["cash"].reindex(days).fillna(0.0) for f in frames)
    pnl = sum(f["pnl"].reindex(days).fillna(0.0) for f in frames)
    return {"results": results, "book": pd.DataFrame({"value": value, "cash": cash, "pnl": pnl})}


def cost_table(
    lake: Lake, name: str, day, trade: Trade, n_paths=(20_000, 100_000), particles=(50_000, 100_000, 200_000)
) -> dict:
    """What a valuation costs, measured, to choose the frequencies of revaluation and of leverage recalibration."""
    sheet = _sheet(trade)
    T = max(sheet.get("general.maturity_months") / 12, 0.5)
    day = pd.Timestamp(day).date()
    fix = {n: real_fixings(lake, n, trade.strike_date, day) for n in sheet.underlyings}
    out: dict[str, Any] = {"valuation": {}, "leverage": {}}
    t = time.perf_counter()
    context_at(lake, name, day)
    out["market_seconds"] = time.perf_counter() - t
    for n in n_paths:
        for model in ("lv", "slv"):
            cfg = ReplayConfig(model=model, n_paths=n, greeks=False)
            ctx, scales, _ = market_for(
                lake, sheet.underlyings, day, cfg, T_max=T, recalibrate=model == "slv", payment=sheet.payment_currency
            )
            t = time.perf_counter()
            r = _price(trade, ctx, cfg, scales, fix, funding=note_funding(lake, sheet, day))
            out["valuation"][f"{model}_{n}"] = {"seconds": time.perf_counter() - t, "value": r.value, "se": r.stderr}
    for n in particles:
        t = time.perf_counter()
        context_at(lake, name, day, leverage="calibrate", T_max=T, n_particles=n, seed=DEFAULT_SEED)
        out["leverage"][str(n)] = {"seconds": time.perf_counter() - t}
    return out
