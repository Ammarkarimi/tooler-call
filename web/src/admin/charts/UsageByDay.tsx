import { useState } from "react";
import { formatCost, formatTokens } from "@shared/format";
import type { UsageReport } from "@shared/types";
import { Segmented } from "../components/ui";
import { ChartCard } from "./ChartCard";
import { DailyColumns } from "./DailyColumns";
import { axisCost, compactNumber, shortDate } from "./scale";

type Metric = "cost" | "tokens" | "runs";

const INPUT = { key: "prompt_tokens", label: "Input tokens", color: "var(--series-1)" };
const OUTPUT = { key: "completion_tokens", label: "Output tokens", color: "var(--series-2)" };

/** Daily cost / tokens / runs; one metric at a time (never two scales on one plot). */
export function UsageByDay({
  report,
  metrics = ["cost", "tokens", "runs"],
  initial = "cost",
  height = 220,
  title,
  dimmed,
}: {
  report: UsageReport;
  metrics?: Metric[];
  initial?: Metric;
  height?: number;
  title?: string;
  dimmed?: boolean;
}) {
  const [metric, setMetric] = useState<Metric>(initial);
  const data = report.by_day.map((d) => ({
    date: d.date,
    values: { cost: d.cost_usd, runs: d.runs, prompt_tokens: d.prompt_tokens, completion_tokens: d.completion_tokens },
  }));
  const total = report.by_day.reduce(
    (acc, d) => ({ cost: acc.cost + d.cost_usd, runs: acc.runs + d.runs, tokens: acc.tokens + d.prompt_tokens + d.completion_tokens }),
    { cost: 0, runs: 0, tokens: 0 },
  );
  const titles: Record<Metric, string> = {
    cost: "Estimated cost per day",
    tokens: "Tokens per day",
    runs: "Runs per day",
  };
  const subtitles: Record<Metric, string> = {
    cost: `${formatCost(total.cost)} over ${report.by_day.length} days · from the pricing table`,
    tokens: `${formatTokens(total.tokens)} tokens over ${report.by_day.length} days`,
    runs: `${total.runs.toLocaleString()} runs over ${report.by_day.length} days`,
  };

  return (
    <ChartCard
      title={title ?? titles[metric]}
      subtitle={subtitles[metric]}
      dimmed={dimmed}
      controls={
        metrics.length > 1 ? (
          <Segmented
            size="sm"
            label="Metric"
            value={metric}
            onChange={setMetric}
            options={metrics.map((m) => ({ value: m, label: m === "cost" ? "Cost" : m === "tokens" ? "Tokens" : "Runs" }))}
          />
        ) : undefined
      }
      legend={metric === "tokens" ? [INPUT, OUTPUT] : undefined}
      table={{
        columns: ["Date", "Runs", "LLM calls", "Input tokens", "Output tokens", "Est. cost"],
        numeric: [1, 2, 3, 4, 5],
        rows: [...report.by_day].reverse().map((d) => [
          shortDate(d.date),
          d.runs,
          d.calls.toLocaleString(),
          d.prompt_tokens.toLocaleString(),
          d.completion_tokens.toLocaleString(),
          formatCost(d.cost_usd),
        ]),
      }}
    >
      {metric === "cost" && (
        <DailyColumns
          data={data}
          series={[{ key: "cost", label: "estimated cost", color: "var(--series-1)" }]}
          format={formatCost}
          axisFormat={axisCost}
          height={height}
          label="Estimated cost per day"
        />
      )}
      {metric === "tokens" && (
        <DailyColumns data={data} series={[INPUT, OUTPUT]} format={(v) => v.toLocaleString()} axisFormat={compactNumber} height={height} label="Tokens per day" />
      )}
      {metric === "runs" && (
        <DailyColumns
          data={data}
          series={[{ key: "runs", label: "runs", color: "var(--series-1)" }]}
          format={(v) => `${v}`}
          axisFormat={(v) => (Number.isInteger(v) ? String(v) : "")}
          height={height}
          label="Runs per day"
        />
      )}
    </ChartCard>
  );
}
