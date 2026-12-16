import { useSearchParams } from "react-router-dom";
import { Clock, Coins, Cpu, Footprints, History, Zap } from "lucide-react";
import { api } from "@shared/api";
import { formatCost, formatDuration, formatTokens } from "@shared/format";
import { ChartCard } from "../charts/ChartCard";
import { RankedBars } from "../charts/RankedBars";
import { StatTile } from "../charts/StatTile";
import { UsageByDay } from "../charts/UsageByDay";
import { toolLabel } from "../components/ToolPicker";
import { EmptyState, ErrorAlert, PageHeader, Segmented, SkeletonCard } from "../components/ui";
import { useApi, useDocumentTitle } from "../lib/hooks";

const RANGES = [7, 30, 90] as const;

export function UsagePage() {
  useDocumentTitle("Usage");
  const [params, setParams] = useSearchParams();
  const days = RANGES.includes(Number(params.get("days")) as (typeof RANGES)[number]) ? Number(params.get("days")) : 30;
  const usage = useApi(() => api.admin.usage(days), [days]);
  const report = usage.data;
  const refetching = usage.loading && !!report;
  const totalTokens = report ? report.totals.prompt_tokens + report.totals.completion_tokens : 0;
  const totalCost = report?.totals.cost_usd ?? 0;
  const byModel = [...(report?.by_model ?? [])].sort((a, b) => b.cost_usd - a.cost_usd);
  const maxModelCost = Math.max(0, ...byModel.map((m) => m.cost_usd));

  return (
    <div className="page">
      <PageHeader
        title="Usage"
        description="LLM calls, tokens and estimated cost across runs and benchmark jobs. Costs come from the pricing table in Settings, so treat them as estimates."
      />

      <div className="filter-bar">
        <Segmented
          label="Date range"
          value={days}
          onChange={(d) => setParams({ days: String(d) }, { replace: true })}
          options={RANGES.map((d) => ({ value: d, label: `Last ${d} days` }))}
        />
      </div>

      <ErrorAlert error={usage.error} onRetry={() => usage.reload()} title="Could not load usage" />

      <div className={refetching ? "grid grid-kpi refetching" : "grid grid-kpi"}>
        <StatTile icon={<Coins size={14} />} label="Estimated cost" loading={!report} value={formatCost(totalCost)} sub={`last ${days} days`} />
        <StatTile
          icon={<Zap size={14} />}
          label="Tokens"
          loading={!report}
          value={formatTokens(totalTokens)}
          sub={report ? `${formatTokens(report.totals.prompt_tokens)} in · ${formatTokens(report.totals.completion_tokens)} out` : undefined}
        />
        <StatTile icon={<Cpu size={14} />} label="LLM calls" loading={!report} value={report?.totals.calls.toLocaleString()} sub={report && report.runs.total ? `${(report.totals.calls / report.runs.total).toFixed(1)} per run` : undefined} />
        <StatTile
          icon={<History size={14} />}
          label="Runs"
          loading={!report}
          value={report?.runs.total.toLocaleString()}
          sub={report ? `${report.runs.completed} completed · ${report.runs.failed} failed` : undefined}
        />
        <StatTile icon={<Footprints size={14} />} label="Average steps" loading={!report} value={report ? report.avg_steps.toFixed(1) : undefined} sub="paper: 2.6 with GPT-4o" />
        <StatTile icon={<Clock size={14} />} label="Average duration" loading={!report} value={report ? formatDuration(report.avg_duration_s) : undefined} sub="per finished run" />
      </div>

      <div className="grid grid-2-even">
        {report ? <UsageByDay report={report} metrics={["cost"]} initial="cost" dimmed={refetching} height={230} /> : <SkeletonCard height={300} />}
        {report ? <UsageByDay report={report} metrics={["tokens"]} initial="tokens" dimmed={refetching} height={230} /> : <SkeletonCard height={300} />}
      </div>

      <div className="grid grid-2-1">
        <section className={refetching ? "card refetching" : "card"}>
          <div className="card-header">
            <h3>By model</h3>
          </div>
          {!report ? (
            <div className="card-body">
              <SkeletonCard height={120} />
            </div>
          ) : byModel.length === 0 ? (
            <EmptyState compact title="No LLM calls in this period" />
          ) : (
            <div className="table-wrap">
              <table className="table table-compact">
                <thead>
                  <tr>
                    <th>Model</th>
                    <th className="num">Calls</th>
                    <th className="num">Input tokens</th>
                    <th className="num">Output tokens</th>
                    <th className="num">Est. cost</th>
                    <th className="th-share">Share of cost</th>
                  </tr>
                </thead>
                <tbody>
                  {byModel.map((m) => {
                    const share = totalCost > 0 ? (m.cost_usd / totalCost) * 100 : 0;
                    return (
                      <tr key={m.model}>
                        <td className="mono small">{m.model}</td>
                        <td className="num tabular">{m.calls.toLocaleString()}</td>
                        <td className="num tabular">{m.prompt_tokens.toLocaleString()}</td>
                        <td className="num tabular">{m.completion_tokens.toLocaleString()}</td>
                        <td className="num tabular">{formatCost(m.cost_usd)}</td>
                        <td>
                          <div className="meter-cell" title={`${share.toFixed(1)}% of the estimated cost`}>
                            <span className="meter">
                              <span className="meter-fill" style={{ width: `${maxModelCost > 0 ? (m.cost_usd / maxModelCost) * 100 : 0}%` }} />
                            </span>
                            <span className="tabular small muted">{Math.round(share)}%</span>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>
        <ChartCard title="Tool usage" subtitle="Tool calls across runs" dimmed={refetching}>
          {report ? (
            <RankedBars
              label="Tool calls by tool"
              items={report.tool_usage.map((t) => ({ key: t.tool, label: toolLabel(t.tool), title: t.tool, value: t.count }))}
              limit={10}
              emptyText="No tool calls in this period."
            />
          ) : (
            <SkeletonCard height={200} />
          )}
        </ChartCard>
      </div>
    </div>
  );
}
