"""The issuer's calls on the desk's notes: the call dates to come, the review that prices each note both ways on the
market in use, and the call itself, recorded on the trade.

A review prices the note twice on the same random numbers: the next call left out (the note goes on, its later
calls on the policy fitted for them) and exercised (the call amount paid as the redemption). Both carry the same flows
before the call, so the issuer calls when the note is worth more going on than called by more than what leaving its
hedges costs, at the cost table's half-spreads: it pays less by calling. Both are seen from the valuation date: before the
notice date, the decision may still change. A difference inside two standard errors is said to be close. The calculations
are `optlab.risk.calls`: the Greeks of each branch, the probability of each call to come, and, when asked, both branches at
a later date on moved markets.

A call given is a fact of the note: its sheet keeps the date of the notice (`issuer_call.notice_given`) and the note stays
live, in the book, the risk and the P&L, worth its redemption until the payment. The review it was decided on is kept with it.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import TYPE_CHECKING, Any

from optlab.core import progress
from optlab.core.config import DEFAULT_SEED
from optlab.risk.calls import Revaluation, decision, review, schedule, unwind
from optlab.risk.engine import RiskSettings
from optlab.server.api import ApiError
from optlab.server.serialize import clean, trade_json
from optlab.server.tasks import envelope, register
from optlab.structured.compiler import compile_sheet
from optlab.structured.context import PricingContext
from optlab.structured.exercise import next_calls
from optlab.structured.hedges.contracts import INDEX_FUTURES
from optlab.structured.hedges.instruments import BANK, LinearEnv
from optlab.structured.multiasset import BasketContext
from optlab.structured.portfolio import on_rates_alone
from optlab.structured.quote import wrapper
from optlab.structured.script.timeline import Clock, build_timeline

if TYPE_CHECKING:
    from optlab.server.api import Desk
    from optlab.server.tasks import Frozen

NOTES = {
    "call": "the note is worth more going on than called, by more than its hedges' unwinding: the issuer pays less by calling",
    "keep": "the note is worth less going on, or no more than its hedges' unwinding: the issuer keeps it",
    "close": "within two standard errors: either way, at this precision",
}


class CallsApi:
    def __init__(self, desk: Desk):
        self.desk = desk

    def _callables(self, trade_ids=None) -> list:
        out = []
        for t in self.desk.repo.trades():
            sheet = t.term_sheet()
            if t.status != "live" or sheet is None or sheet.mask.name != "callable":
                continue
            if sheet.get("issuer_call.notice_given") is not None:
                continue
            if trade_ids and t.trade_id not in trade_ids:
                continue
            out.append(t)
        return out

    def _next(self, t, valuation):
        """The trade's product on this date, its timeline and its next call: (product, timeline, event) or None."""
        sheet = self.desk._upfront(t)
        product = compile_sheet(sheet, valuation)
        timeline = build_timeline(product.program, Clock(product.valuation, product.calendar))
        ks = next_calls(product.program, timeline)
        return (product, timeline, ks[0], len(ks)) if ks else None

    def _row(self, t, valuation) -> dict | None:
        got = self._next(t, valuation)
        if got is None:
            return None
        product, _, k, left = got
        sheet = product.sheet
        ev = product.program.events[k]
        obs = ev.when.value
        calendar: Any = product.calendar
        notice = calendar.add_business_days(obs, -int(sheet.get("issuer_call.notice_days")))
        return {
            "trade_id": t.trade_id,
            "quantity": t.quantity,
            "underlyings": list(sheet.underlyings),
            "call_date": obs,
            "pay_date": ev.pay.value if ev.pay is not None else obs,
            "notice_date": notice.isoformat(),
            "call_price": float(sheet.get("issuer_call.call_price")),
            "notional": float(sheet.get("general.notional")),
            "calls_left": left,
        }

    def upcoming(self) -> dict:
        """The next call date of each live issuer callable, with its notice date and call price."""
        valuation = self.desk.ctx.valuation
        rows = [r for t in self._callables() if (r := self._row(t, valuation)) is not None]
        return clean({"valuation": valuation, "calls": sorted(rows, key=lambda r: r["notice_date"])})

    def review(self, body: dict) -> dict:
        """A job: each note priced going on and called at its next date, on the market in use."""
        desk = self.desk
        trades = self._callables(body.get("trade_ids"))
        if not trades:
            raise ApiError("no live issuer callable to review", 422)
        fixings = desk._known_fixings(
            sorted({n for t in trades for n in desk._upfront(t).underlyings}), desk.ctx.valuation
        )
        at = body.get("at")
        if at is not None:
            self._revaluation(at, desk.ctx.valuation)  # a wrong date or too many cells: refused now, not in the job
        frozen = desk._freeze(fixings=fixings, trades=trades, costs=True)
        return desk._submit("call_review", {"options": body.get("options") or {}, "at": at}, frozen)

    def _revaluation(self, at: dict | None, valuation) -> Revaluation | None:
        if at is None:
            return None
        try:
            date = dt.date.fromisoformat(at["date"]) if at.get("date") else None
            grid = {k: tuple(float(x) for x in at.get(k) or (0.0,)) for k in ("spots", "vols", "rates", "spreads")}
            got = Revaluation(date, **grid)
            got.roll_days(valuation)
        except ValueError as exc:
            raise ApiError(str(exc), 422, "at") from exc
        return got

    def run_review(self, p: dict, f: Frozen) -> dict:
        desk = self.desk
        ctx = desk.context_of(f)
        o = desk._options(p["options"])
        reviews = []
        trades = desk._trades_of(f)
        at = self._revaluation(p.get("at"), ctx.valuation)
        for i, t in enumerate(trades):
            progress.tick(i, len(trades), "notes")
            reviews.append(self._review_one(t, ctx, o, f, at))
        method = {"name": "monte_carlo", "model": "lv", "n_paths": o["n_paths"]}
        return envelope(desk._market(ctx), method, clean({"valuation": ctx.valuation, "reviews": reviews}))

    def _review_one(self, t, ctx: PricingContext, o: dict, f: Frozen, at: Revaluation | None) -> dict:
        desk = self.desk
        sheet = desk._upfront(t)
        qctx, _ = desk._context_for(sheet, ctx, f.basket)
        row = self._row(t, qctx.valuation)
        if row is None:
            return {"trade_id": t.trade_id, "note": "no call date to come"}
        late = []
        if at is not None and at.date is not None and at.date.isoformat() > row["notice_date"]:
            late = [f"not valued on {at.date.isoformat()}: the notice is due on {row['notice_date']}, before it"]
            at = None
        # a note on the rates alone: on the stochastic rates, its quote's and its book's base (ADR-0027)
        alone = on_rates_alone(sheet)
        rates = desk.rates_model(qctx.underlying, qctx) if alone and isinstance(qctx, PricingContext) else None
        if rates:
            qctx = dataclasses.replace(qctx, rates=rates)
        model = "hybrid" if rates else "lv"
        funding = desk.note_funding(sheet, qctx.valuation)
        fixings = f.fixings_by_date()
        out = review(
            sheet,
            row["call_date"],
            qctx,
            t.quantity,
            fixings,
            LinearEnv(funding={BANK: funding} if funding is not None else {}),
            RiskSettings(n_paths=o["n_paths"], batch=o["batch"], model=model, workers=desk.workers),
            DEFAULT_SEED,
            vega=not alone,
            at=at,
        )
        product = compile_sheet(sheet, qctx.valuation)
        T = max(product.horizon, 1 / 365)
        run_on = qctx.model("lv", T, row["underlyings"]) if isinstance(qctx, BasketContext) else qctx.model(model, T)
        plan = schedule(
            product,
            run_on,
            qctx.market,
            wrapper(sheet, product, funding),
            o["n_paths"],
            DEFAULT_SEED,
            o["batch"],
            fixings,
        )
        lines = unwind(out.going_on, out.called, desk.hedges.rows(f.costs), self._levels(row["underlyings"], qctx))
        cost = float(sum(x.cost for x in lines))
        # per note of its notional, like the values: what the desk pays to leave the hedges of its whole quantity
        pct = 100 * cost / (abs(t.quantity) * row["notional"]) if t.quantity else 0.0
        said = decision(out.gap, out.gap_se, pct)
        return {
            "trade_id": t.trade_id,
            "call_date": row["call_date"],
            "pay_date": row["pay_date"],
            "notice_date": row["notice_date"],
            "going_on": dataclasses.asdict(out.going_on),
            "called": dataclasses.asdict(out.called),
            "gap": {"value": out.gap, "se": out.gap_se},
            "unwind": {"cost": cost, "percent": pct, "lines": [dataclasses.asdict(x) for x in lines]},
            "schedule": dataclasses.asdict(plan),
            "revaluation": None
            if at is None
            else {
                "date": out.date.isoformat(),
                "cells": [{**dataclasses.asdict(c), "decision": decision(c.gap, c.gap_se, pct)} for c in out.cells],
            },
            "decision": said,
            "note": NOTES[said],
            "warnings": late + out.warnings,
        }

    def _levels(self, names, ctx) -> dict:
        """The real level of each name with a listed future, where the desk knows it: its tick is in index points."""
        out = {}
        for n in names:
            if n not in INDEX_FUTURES:
                continue
            nctx = ctx.contexts.get(n) if isinstance(ctx, BasketContext) else ctx
            scale = self.desk.hedges.scale(n, nctx) if nctx is not None else None
            if nctx is not None and scale:
                out[n] = scale * float(nctx.market.spot)
        return out

    def _reviewed(self, job_id: str, trade_id: str, call_date: str) -> dict:
        """What a review job said of a note's next call, kept with the call: the numbers the decision was taken on."""
        job = self.desk.job(job_id)
        if job["kind"] != "call_review" or job["state"] != "done":
            raise ApiError(f"{job_id} is not a finished call review", 422, "job_id")
        got = next((r for r in job["result"]["reviews"] if r["trade_id"] == trade_id), None)
        if got is None or got.get("call_date") != call_date:
            raise ApiError(f"{job_id} does not review {trade_id}'s call of {call_date}", 422, "job_id")
        keep = ("going_on", "called", "gap", "unwind", "decision")
        return {"job_id": job_id, "valuation": job["result"]["valuation"], **{k: got.get(k) for k in keep}}

    def call(self, trade_id: str, body: dict) -> dict:
        """The issuer's call of a note at its next call date: the notice, given on the valuation date, recorded in the
        note's sheet (its redemption stays in the book until paid), and the call's terms kept on the trade."""
        desk = self.desk
        t = desk.repo.trade(trade_id)
        sheet = t.term_sheet()
        if t.status != "live" or sheet is None or sheet.mask.name != "callable":
            raise ApiError(f"{trade_id} is not a live issuer callable", 409)
        if sheet.get("issuer_call.notice_given") is not None:
            raise ApiError(
                f"{trade_id} is already called: notice given on {sheet.get('issuer_call.notice_given')}", 409
            )
        row = self._row(t, desk.ctx.valuation)
        if row is None:
            raise ApiError(f"{trade_id} has no call date to come", 409)
        if body.get("call_date") and body["call_date"] != row["call_date"]:
            raise ApiError(f"{trade_id}'s next call date is {row['call_date']}, not {body['call_date']}", 422)
        reviewed = self._reviewed(body["job_id"], trade_id, row["call_date"]) if body.get("job_id") else None
        notice = desk.ctx.valuation
        called = sheet.replace(**{"issuer_call.notice_given": notice})
        call = {
            "notice": notice.isoformat(),
            "date": row["call_date"],
            "pay_date": row["pay_date"],
            "price": row["call_price"],
            "amount": t.quantity * _redeemed(sheet, row["calls_left"]),
        }
        if reviewed is not None:
            call["review"] = reviewed
        product = {**t.product, "term_sheet": called.to_dict(json_safe=True), "issuer_call": call}
        return trade_json(desk.repo.save_trade(dataclasses.replace(t, product=product)))


def _redeemed(sheet, calls_left: int) -> float:
    """What one unit of a note pays as its redemption at its next call (a snowball's, with its coupons since the issue)."""
    accrued = 0.0
    if sheet.get("coupon.type") == "snowball":
        freq = sheet.get("issuer_call.frequency_months")
        period = (
            sheet.get("general.maturity_months") // freq - calls_left
        )  # the last call is a period before the maturity
        accrued = sheet.get("coupon.rate") * freq / 12 * period
    return float(sheet.get("general.notional") * (sheet.get("issuer_call.call_price") + accrued))


register("call_review", lambda desk, p, f: desk.calls.run_review(p, f))
