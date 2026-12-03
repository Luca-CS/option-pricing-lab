# Showcase: the desk on real history, in fifteen minutes

A book of fourteen trades and four hedges is ready in its own store (`<data>/showcase`), so your own trades stay out of it. Each trade was dealt on a past date,
with its coupon solved on that date's market at the desk's client price, with the lines of that quote kept as its reserve, and real closes are loaded as fixings. The market in use is the close of 4 November 2026.

Open it from the checkout, with the front built (`npm run build` in `frontend/`). `--workers 6` is what the times
below use.

```
uv run optlab users create <name> --roles admin --database <data>/showcase/optlab.sqlite
OPTLAB_FRONTEND=frontend/dist uv run optlab serve --store <data>/showcase/optlab.sqlite --market SPX-20261104T1600-8b7fa10118 --workers 6 --open
```

To start over: delete the `showcase` folder and run `optlab demo seed-showcase`, which prints this command again with the new market id.

## 1. Overview: where every number comes from

The context bar, above every screen, names the market, its date and its **origin**: here `reconstructed`, as no option quote was read. Every market part carries one of four
origins: observed, derived, reconstructed, synthetic. Trading's home lists the fixings to come across the book.

## 2. Market: a crash, then today

Quant › Market explorer shows the market in use; the market drawer (a click on the market in the context bar) lists the
snapshots and switches the desk to one.

- **Today.** ATM volatility rises from 13.8 % at 3 weeks to 18.3 % at 5 years. Forward over spot climbs, with small steps where the dividends of last year come
  back.
- **Use the snapshot of 23 Mar 2020.** ATM volatility falls from 59 % at 3 weeks to 21 % at 5 years, as VIX9D 78.8, VIX 61.6, VIX3M 56.6, VIX6M 46.6 and VIX1Y 36.4 say. Forward over spot now
  falls, with the rates at zero and a yield of 2.5 % of a spot that has just lost a third.
- **Use the snapshot of 04 Nov 2026 again before going on.** Fixings are in the scale of this market.

The snapshot of 01 Jul 2022 is the one market with an SVI fit on a real chain, `observed`.

## 3. Book: thirteen live trades and three hedges, each name on its own market

Trading › Book, then **Value the book**. Quick takes about 26 s, Standard about 57 s.

- **Value about -56.05 m** on Quick (the SPX group ± 18 k). The trades were sold by the desk, so the value is negative. It is the value at the **base**, local vol or replication.
- **Reserves left: about 600 k of 948 k at issue,** so a value net of reserves of about -56.65 m. Each position shows its own. They amortise by the calendar and SHOW-01, called, has released its own. **Open SHOW-09** for the lines of a worst-of, frozen as they were on its strike date.
- **Two simulations:** 10 trades and the 3 live hedges on SPX, 3 worst-ofs. A trade on another single name would get a group of its own, on its own market.
- **Delta by name:** SPX about -168 k per 1 %, the future's long delta in it.
- **Worst-ofs read the lake:** each name its own surface, and a measured correlation (NDX-SPX 0.91, SPX-SX5E 0.61). The market explorer's other names hold inputs for them only if you type some: what is typed wins.
- **Report** writes a standalone HTML page of the book, with the reserves.

## 4. Lifecycle: four stories on real closes

Open each trade from the Book: its page holds its events, and Trading › Lifecycle its timeline and fixings.

| Trade | What it shows |
|---|---|
| SHOW-03 | BRC struck 19/02/2025, daily barrier at 85 %: **knocked in on 04/04/2025**, in the tariff sell-off. Coupons keep paying |
| SHOW-02 | Phoenix on the same date, monthly coupon at an 85 % barrier: **one coupon missed**, then paid back by the memory |
| SHOW-01 | Phoenix struck 15/11/2024: **called** after one coupon, status Called, out of the valuation |
| SHOW-11 | Swap with a floating funding leg, spread from the fictitious bank on its strike date |
| SHOW-12 | The one long position, half a unit bought back: its quote is on the buyer's side, so its SLV gap gives no provision |

The others are ordinary: reverse convertible, airbag, capital protected, Athena, three worst-ofs.

## 5. Data: what the lake holds

In Quant › Market explorer:

- **The lake**: coverage and origin, table by table.
- **A market at a past date.** SPX, 2020-03-23, built from the lake: each part with its origin. Using it switches the desk; come back as in step 2.
- **CvC and PvP, 1 year.** Option on the basket against the same option on its members. They are `synthetic`: the correlation goes in as an assumption. Look at
  two things: on one strike CvC and PvP are the same number, and the column *Read back* is the direct formula on a surface with a smile. It overstates by about 2
  points at 100 % and 4 at 110 %, and is right at 90 %.
- **Quality:** what the checks found.

## 6. Vol lab: real quotes against four models

Quant › Vol lab: SPX · historicaldata, day 2022-09-15, then **Fit the models**. About 10 s, more with SLV.

- **SVI 24 bp, SSVI 32 bp, Heston 93 bp** against 785 quotes, each with its share inside the bid-ask.
- Every run is stored with a hash of its quotes. **Fit again** on a run recomputes it and answers Same.
- DoltHub adds short-dated chains from 2019 for AAPL, AMZN, GOOGL, GS, IBM and SPY.

## 7. Replay: a product through its life

In Quant › Replay lab:

- **Open `replay_phx_desk/PHX-2022`.** The Phoenix of January 2022 sold at the client price: 3.24 % p.a. instead of 5.06 % on the base. The reserve falls with the calendar in the first chart, and the 0.361 left is released on the call of 16/01/2024, a line of its own in the P&L, which still adds up to 4e-15.
- **Open `replay_brc_lv/BRC-2020`.** Struck 15/01/2020: knocked in on 23/03/2020 at 68.0 %, while the close before was 70.07 %, then redeemed at 100 because the index came back. The P&L
  table splits delta, gamma, vega, time and a published residual. Cash booked equals the events.
- **New run:** Barrier reverse convertible, SPX, 2020-01-15, every 20 days, local vol, about 35 s. Each value uses only what was known on its date; a test erases the future of the lake
  and finds the same market. Sparse steps make a large residual: daily is the honest setting.
- Replays of a share work too, on its own index and dividends.

## 8. Builder: a base and what is added to it

**The pricing policy** first (Trading › Pricing policy): the overs, the SLV mix and the limits of the digitals, by group of underlyings and size. Everything in italics is a starting value, none given by a trader: this is the table to correct.

**Structuring › Builder, Phoenix, Standard, Quote.** About 20 s. The policy picks local vol, then adds what it does not see: "The pricing model" says which model, why, and against which control. The desk's lines, on the market of 4 November 2026:

| Line | Cost, % of notional | Coupon, bp |
|---|---|---|
| Base | 96.99 ± 0.04 | |
| Model reserve: SLV (mix 0.5) | +0.58 ± 0.03 | -120 |
| Overs, with their interaction | +0.14 | -28 |
| Digital overhedges, with their interaction | +0.29 | -60 |
| Client price | 98.00 ± 0.04 | |

The coupon goes from 5.87 % on the base to 3.80 % ± 0.07.

1. **Override an over.** In the sheet's "Desk's costs for this sheet", each field shows its default as a placeholder. Enter -1 in Overvol and quote again: the line is marked overridden, and the coupon falls by about 45 bp.
2. **Change the size.** A notional of 20 m takes the next tier and the defaults double. At 1 billion the builder asks for the values, and Quote stays disabled until they are entered.
3. **Barrier reverse convertible.** SLV is below local vol here, gap -0.18: no model reserve, and the coupon only moves by the overs and the barrier moved by the minimum spread.
4. **Underlying AAPL.** Its own surface, well above SPX in implied vol, and larger default overs.
5. **Basket: Worst of, SPX, NDX, RUT.** The first quote of a basket takes a minute and a half: three leverages, then the correlation skew fitted on CvC and PvP. They stay for later quotes of that basket and date. Two model reserves now, the second marked `synthetic`, with its fit shown next to it: this one rests on an assumption, as no broker levels exist.
6. **Book it** (a trader's action). Quantity -1 for a sale: the trade's page shows the frozen lines.

Numbers and limits, including what the mix and the correlation of the variances move: [pricing.md](pricing.md).

## 9. Hedging: the hedges are trades

**Trading › Hedging.** The seed books four hedges on the market in use, at their fair levels, tagged `showcase-hedge`:
a long index future (5 lots), a receiver swap of 2 m over 5 years at par, a dividend swap on next year's SPX dividends
(20 per point), and an OTC put at 95 % for 3 months (300 units) left as a what-if.

- **The book takes them.** The live ones sit in the SPX group beside the notes, valued in closed form (SE 0), worth
  nothing at their fair levels: the SPX group is about -41.68 m, with an SPX delta of about -167.9 k per 1 %.
- **The what-if.** With "Include the what-ifs" ticked, the put joins: the SPX group is then about -41.65 m, and its delta
  -171.5 k. Promote the put to book it live, or discard it.
- **New risk factors.** Book risk now shows the dividends of each calendar year (SPX 2027: about 1,930 per +1 %) and the
  bank's funding spread (about 5,075 per bp), on the notes and on the instruments that read them.
- **The optimizer.** Start with delta alone and futures only: it is quick. Vega by tenor, the OTC vanillas and a 250-day
  VaR control on this book take much longer at Standard.
- **A hedged life.** Quant › Replay, with a hedge: the 2020 BRC hedged by futures, daily, is in [replay.md](replay.md).

## 10. Calls: the issuer's calls

Trading › Calls lists the next call date of each live issuer callable. The review prices each note going on and called at
that date, on the same random numbers, and says what the issuer should do, the unwinding of its hedges counted. "In full" opens
the call probabilities, what the call frees, and the note at a later date on moved markets. The showcase has no issuer callable: quote one
in the Builder (Issuer callable, a preset) and book it to see it here.

## What this does not show

- **FX is loaded, and the quanto reaches the builder, the Book and the replay.** The lake has ECB spots since 2015 (H.10 as a check), EURUSD forwards by covered parity, and realised FX volatility and correlation. A term sheet has a payment currency. When the lake builds a name, a worst-of on SPX and SX5E has SX5E on its quanto forward and the dollar curve, and the Book values trades paying in different currencies in separate groups. A name on typed or flat inputs is not adjusted: the quote says so, and an explicit payment currency is refused. SHOW-09 was dealt before the quanto reached the desk, so its dealt price is unadjusted while the Book now values it adjusted. [fx_check.md](fx_check.md).
- **The FX inputs have limits.** The volatility is realised (`derived`): no free source quotes an implied one. From six months out, EURUSD forwards sit about 22 bp a year above the CME future, on Treasury and AAA curves with no basis. The adjustment is a deterministic drift, exact under Black-Scholes. Under local vol the state-dependent term is left out: on a 2-year 80 % put, 5 to 16 bp, a half or more of the adjustment itself.
- **Defaults are starting values,** and on worst-ofs they hold more in reserves than the 2 % margin.
- **The correlation skew is an assumption:** no broker level exists, and on three indices its provision also rests on extrapolating below 90 % ([pricing.md](pricing.md)).
- **Reconstructed surfaces are not quotes.** Above a VIX of 60 the at-the-money level is still about 3.5 points low. From 70 to 95 % of the forward they ran about 2 points high in 2022, so coupons
  solved on them are a little high. [surface_reconstruction.md](surface_reconstruction.md).
- **Forwards sit about 0.25 % below put-call parity at one year** on SPX in 2022: the Treasury curve is not the funding of the index.
- **The SX5E dividend season is an assumption**, as is the yield of NDX and SX5E.
- **A shared desk** (the LAN profile, `OPTLAB_LAN=true`) hides quotes and index levels: tested at the API.
