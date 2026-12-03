// Trading › Calls, one note's review in full: when the issuer is expected to call, what each branch leaves to hedge and
// what unwinding it costs, and both branches again at a date and on markets the trader chooses.
import { Button, Group, Select, Stack, Text, TextInput } from "@mantine/core";
import { useState } from "react";
import { api, ok, type Schemas } from "../../api/client";
import { useScreenJob } from "../../jobs/useScreenJob";
import { formatDate, formatNumber } from "../../lib/format";
import { JobProgress } from "../../ui/Flow";
import { Panel } from "../../ui/Panel";
import { Failure } from "../../ui/States";
import { Est, Num } from "../../ui/Value";
import { DataTable } from "../common";

export type Review = Schemas["CallReviewRow"];
type Schedule = Schemas["CallSchedule"];
type Revaluation = Schemas["CallRevaluation"];
type Cell = Schemas["CallCell"];

const SPOTS = [-0.3, -0.2, -0.1, 0, 0.1, 0.2];
const MOVES: Record<"vols" | "rates" | "spreads", { label: string; unit: string; sets: Record<string, number[]> }> = {
  vols: {
    label: "Volatility",
    unit: "vol points",
    sets: { "as it is": [0], "0, +5": [0, 0.05], "-5, 0, +5": [-0.05, 0, 0.05] },
  },
  rates: { label: "Rates", unit: "bp", sets: { "as they are": [0], "-100, 0, +100": [-100, 0, 100] } },
  spreads: {
    label: "Issuer's spread",
    unit: "bp",
    sets: { "as it is": [0], "0, +100": [0, 100], "-50, 0, +100": [-50, 0, 100] },
  },
};
type MoveKey = keyof typeof MOVES;

const RISKS: Record<string, string> = {
  vega: "Vega, per vol point",
  rho: "Rates, per bp",
  spread: "Issuer's spread, per bp",
};

function riskLabel(risk: string): string {
  return risk.startsWith("delta|") ? `Delta ${risk.slice(6)}, per 1 %` : (RISKS[risk] ?? risk);
}

/** One branch's amount of a risk line of the unwinding. */
function branchAmount(branch: Schemas["CallBranch"], risk: string): number {
  if (risk.startsWith("delta|")) return branch.deltas[risk.slice(6)] ?? 0;
  return risk === "vega" ? branch.vega : risk === "rho" ? branch.rho : branch.spread;
}

function ScheduleTable({ schedule }: { schedule: Schedule }) {
  return (
    <Stack gap="xs">
      <DataTable
        caption="The probability of a call at each date"
        head={["Call date", "Paid on", "Probability"]}
        num={[2]}
        rows={schedule.calls.map((c) => ({
          key: c.call_date,
          cells: [
            formatDate(c.call_date),
            formatDate(c.pay_date),
            `${formatNumber(100 * c.probability, { digits: 1 })} %`,
          ],
        }))}
      />
      <Text size="xs" c="dimmed">
        Called in {formatNumber(100 * schedule.called, { digits: 1 })} % of the paths
        {schedule.expected_call ? `, on ${formatDate(schedule.expected_call)} on average` : ""}; the note ends on{" "}
        {formatDate(schedule.expected_end)} on average.
      </Text>
    </Stack>
  );
}

function UnwindTable({ review }: { review: Review }) {
  const { going_on: on, called, unwind } = review;
  if (!on || !called || !unwind) return null;
  return (
    <Stack gap="xs">
      <DataTable
        caption="What each branch leaves to hedge, and what closing the difference costs"
        head={["Risk", "Going on", "Called", "Freed", "Closed in", "Cost"]}
        num={[1, 2, 3, 5]}
        rows={unwind.lines.map((x) => ({
          key: x.risk,
          cells: [
            riskLabel(x.risk),
            <Num key="o" value={branchAmount(on, x.risk)} digits={3} />,
            <Num key="c" value={branchAmount(called, x.risk)} digits={3} />,
            <Num key="f" value={x.amount} digits={3} />,
            x.instrument,
            <Num key="k" value={x.cost} digits={4} />,
          ],
        }))}
      />
      <Text size="xs" c="dimmed">
        In currency for the trade's size, at the half-spreads of Trading › Pricing policy;{" "}
        {formatNumber(unwind.percent, { digits: 3 })} % of notional in all, counted in the decision.
      </Text>
    </Stack>
  );
}

function moveLabel(c: Cell): string {
  const parts = [
    c.vol ? `vol ${formatNumber(100 * c.vol, { digits: 0, sign: true })}` : "",
    c.rates ? `rates ${formatNumber(c.rates, { digits: 0, sign: true })} bp` : "",
    c.spread ? `spread ${formatNumber(c.spread, { digits: 0, sign: true })} bp` : "",
  ].filter(Boolean);
  return parts.join(", ") || "as it is";
}

/** Rows by market, columns by spot: the note going on, and whether the issuer calls there. */
export function RevaluationTable({ at }: { at: Revaluation }) {
  const spots = [...new Set(at.cells.map((c) => c.spot))];
  const rows = new Map<string, Cell[]>();
  for (const c of at.cells) {
    const key = moveLabel(c);
    rows.set(key, [...(rows.get(key) ?? []), c]);
  }
  return (
    <DataTable
      caption={`The note going on, on ${formatDate(at.date)}`}
      head={["Market", ...spots.map((s) => `Spot ${formatNumber(100 * s, { digits: 0, sign: true })} %`)]}
      num={spots.map((_, i) => i + 1)}
      rows={[...rows].map(([key, cells]) => ({
        key,
        cells: [
          key,
          ...cells.map((c) => (
            <Stack key={c.spot} gap={0} align="flex-end" title={`called: ${formatNumber(c.called, { digits: 2 })} %`}>
              <Num value={c.going_on} digits={2} unit=" %" />
              <Text size="xs" c={c.decision === "call" ? "orange" : "dimmed"}>
                {c.decision}
              </Text>
            </Stack>
          )),
        ],
      }))}
    />
  );
}

function Elsewhere({ review, precision, canRun }: { review: Review; precision: string; canRun: boolean }) {
  const job = useScreenJob("call_review", `${review.trade_id} elsewhere`, "callAt");
  const [date, setDate] = useState("");
  const [sets, setSets] = useState<Record<MoveKey, string>>({
    vols: "0, +5",
    rates: "as they are",
    spreads: "as it is",
  });
  const at = job.envelope?.result.reviews.find((r) => r.trade_id === review.trade_id);
  const pick = (k: MoveKey) => MOVES[k].sets[sets[k]] ?? [0];
  return (
    <Stack gap="sm">
      {canRun && (
        <Group align="flex-end">
          <TextInput
            type="date"
            label="On"
            description="a business day, until the notice"
            value={date}
            max={review.notice_date ?? undefined}
            onChange={(e) => setDate(e.currentTarget.value)}
            w={190}
          />
          {(Object.keys(MOVES) as MoveKey[]).map((k) => (
            <Select
              key={k}
              label={MOVES[k].label}
              description={MOVES[k].unit}
              data={Object.keys(MOVES[k].sets)}
              value={sets[k]}
              onChange={(v) => v && setSets({ ...sets, [k]: v })}
              allowDeselect={false}
              w={150}
            />
          ))}
          {job.running && job.tracked ? (
            <JobProgress job={job.tracked} label="Revaluation" onCancel={() => void job.cancel()} />
          ) : (
            <Button
              size="xs"
              variant="light"
              loading={job.start.isPending}
              onClick={() =>
                job.start.mutate(() =>
                  ok(
                    api.POST("/api/v1/trading/calls/reviews", {
                      body: {
                        trade_ids: [review.trade_id],
                        options: { precision: precision as "quick" },
                        at: {
                          date: date || null,
                          spots: SPOTS,
                          vols: pick("vols"),
                          rates: pick("rates"),
                          spreads: pick("spreads"),
                        },
                      },
                    }),
                  ),
                )
              }
            >
              Value there
            </Button>
          )}
        </Group>
      )}
      {job.start.error ? <Failure error={job.start.error} /> : null}
      {job.failed ? <Failure error={job.failed} /> : null}
      {at?.revaluation ? (
        <>
          <RevaluationTable at={at.revaluation} />
          <Text size="xs" c="dimmed">
            The note going on, on {formatDate(at.revaluation.date)}, in % of notional, what it paid until then left out;
            under it, what the issuer does there. The market is today's in remaining maturity, the spot frozen until the
            date, then moved; the issuer's policy is fitted again in each cell.
          </Text>
        </>
      ) : at?.warnings?.length ? (
        <Text size="sm">{at.warnings[0]}</Text>
      ) : null}
    </Stack>
  );
}

export function ReviewDetail({ review, precision, canRun }: { review: Review; precision: string; canRun: boolean }) {
  return (
    <Panel title={`${review.trade_id} in full`} hint={review.note}>
      <Stack gap="md">
        <Group gap="xl">
          <Text size="sm">
            Going on <Est value={review.going_on ?? null} digits={2} unit=" %" />
          </Text>
          <Text size="sm">
            Called <Est value={review.called ?? null} digits={2} unit=" %" />
          </Text>
        </Group>
        <Group align="flex-start" gap="xl">
          {review.schedule ? <ScheduleTable schedule={review.schedule} /> : null}
          <UnwindTable review={review} />
        </Group>
        <Elsewhere review={review} precision={precision} canRun={canRun} />
      </Stack>
    </Panel>
  );
}
