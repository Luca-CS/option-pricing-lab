// The demo's three guided stories, one per profile (docs/ux.md §5:
// trader, quant, structurer; Risk and Admin stay spaces of the real app). Each step opens a screen and says what to
// look at; `{name}` in a path is a reference the recorder wrote (an id it made: a quote, a run, a trade).
import type { Profile } from "./transport";

export type Step = { title: string; body: string; to: string };

export type Story = {
  profile: Profile;
  label: string;
  /** one line: who this is and what they do on the desk */
  pitch: string;
  steps: Step[];
};

export const STORIES: Story[] = [
  {
    profile: "structurer",
    label: "Structurer",
    pitch: "Builds a product from a preset, solves its coupon, explains its price and hands it to the trader.",
    steps: [
      {
        title: "Start from a preset",
        body: "An autocall on the index, every field from the server's schema. Change nothing yet: press Quote.",
        to: "/structuring/builder?preset={preset}",
      },
      {
        title: "The coupon, solved",
        body: "The coupon that prices the note at par, with its standard error, then the desk's lines that take the base price to the client's: provisions, bumps, digitals. On this calm day with rates near zero, they leave a single index little to pay; the book's notes, struck when rates or volatility were higher, pay 4 to 7 %.",
        to: "/structuring/quotes/{quote}",
      },
      {
        title: "Its model risk",
        body: "The base model the policy chose for this class of product, and the provision for what the others say.",
        to: "/quant/calibration?quote={quote}",
      },
      {
        title: "Booked by the trader",
        body: "The trader books it from the quote; the trade keeps its quote and the reserve the desk's lines froze.",
        to: "/trading/trades/{trade}",
      },
      {
        title: "Variants side by side",
        body: "The Phoenix against an Athena quoted on the same market: what differs in their sheets, and what it does to the coupon and to each line of the desk price.",
        to: "/structuring/compare?quotes={quote},{quote2}",
      },
    ],
  },
  {
    profile: "trader",
    label: "Trader",
    pitch:
      "Runs the book: its Greeks down to a node of the surface, its P&L through a crisis explained day by day, its stress tests and VaR, and its hedges.",
    steps: [
      {
        title: "The book at a glance",
        body: "Its value, the main Greeks and the events of the next weeks, each a link.",
        to: "/trading",
      },
      {
        title: "The book's Greeks",
        body: "Every Greek of the book with its standard error; a figure inside its noise is greyed.",
        to: "/trading/risk?run={greeks}",
      },
      {
        title: "Down to a node",
        body: "Vega by strike and tenor. The node is picked: the trades that carry it are listed, and the surface is one click away.",
        to: "/trading/risk?run={greeks}&view=vega&name={name}&node={node}",
      },
      {
        title: "The node on its surface",
        body: "The same point on its smile, in the market explorer, with where every part of the market comes from.",
        to: "/quant/market/{name}?strike={strike}&tenor={tenor}",
      },
      {
        title: "The P&L through a crisis",
        body: "Eight weeks of end-of-day runs across the fall of the spring of 2020 in the demo's market (the index down a third, the VIX above 60, rates cut to zero), each day revalued step by step (time, spot, vol, skew, rates…) against what the Greeks predicted. The day that moved the book most is open.",
        to: "/trading/pnl?from={pnl_from}&to={pnl_to}&day={pnl_day}",
      },
      {
        title: "Stress the book",
        body: "The signed scenario library (a crash, vol up, rates, dividends, correlation…) run on the book, each scenario a full revaluation, with the spot × vol grid beside it.",
        to: "/risk/stress",
      },
      {
        title: "The VaR and its stressed window",
        body: "Historical VaR by full revaluation on the last year, and the stressed VaR on the worst year the search found: the crisis. Its distribution, the VaR day factor by factor, and each trade's share.",
        to: "/risk/var/{var}",
      },
      {
        title: "The VaR backtested",
        body: "Each day of the crisis's explained P&L against the one-day VaR: the exceptions, and how they cluster when the market breaks.",
        to: "/risk/backtest?var_run={var}&from={pnl_from}&to={pnl_to}",
      },
      {
        title: "The hedges are trades",
        body: "A future, a swap and a dividend swap in the same book as the notes, valued exactly beside them, and a put left as a what-if to promote.",
        to: "/trading/hedging",
      },
      {
        title: "Hedge the book",
        body: "The optimizer's proposal: the trades that bring delta and vega per tenor within their tolerance at the least bid/ask cost, with the spot × vol grid and the VaR before and after.",
        to: "/trading/hedging?view=optimizer&hedgeJob={hedge}",
      },
      {
        title: "The issuer's calls",
        body: "The callable Phoenix's next call date, and the review: the note priced going on and called on the same random numbers, and what the issuer should do. In full, Value there reprices both branches on other spots.",
        to: "/trading/calls?callJob={call}",
      },
    ],
  },
  {
    profile: "quant",
    label: "Quant",
    pitch:
      "Fits the models to a chain, reads the model risk, lives a product through a crisis, writes and prices a payoff.",
    steps: [
      {
        title: "The market in use",
        body: "Smiles by maturity, the term structure, the forward and the discount curve, the volatility indices, and the lake behind them.",
        to: "/quant/market",
      },
      {
        title: "The vol lab",
        body: "A day of option quotes with their bid and ask. Press Fit the models: SSVI, SVI and Heston, each with its error against the quotes and by maturity.",
        to: "/quant/vollab",
      },
      {
        title: "Calibration and model risk",
        body: "The calibration's exotics under Black-Scholes, Heston, local vol and SLV: the spread across models is the model risk.",
        to: "/quant/calibration",
      },
      {
        title: "A product lived through a crisis",
        body: "Struck in January 2020, valued along the closes that followed, through the fall and the rebound: its value, the cash it paid, and its P&L explained by the Greeks.",
        to: "/quant/replay/{replay}",
      },
      {
        title: "A payoff script",
        body: "The language the builder compiles to, checked as it is typed and priced under a model, with its standard error.",
        to: "/quant/script",
      },
      {
        title: "The engine",
        body: "NumPy, the C++ engine on the CPU threads, or CUDA on the GPU: same random numbers, same prices.",
        to: "/quant/engine",
      },
    ],
  },
];

/** A step's path with the recording's references put in. */
export function stepPath(step: Step, refs: Record<string, string>): string {
  return step.to.replace(/\{([a-z_]+)\}/g, (_, k: string) => encodeURIComponent(refs[k] ?? ""));
}

export function storyOf(profile: Profile | null): Story | undefined {
  return STORIES.find((s) => s.profile === profile);
}
