import { Link } from "react-router-dom";
import {
  ArrowRight,
  CircleCheck,
  CircleX,
  Coins,
  FlaskConical,
  Globe,
  History,
  KeyRound,
  Lock,
  Percent,
  Play,
  Server,
  Sparkles,
  TriangleAlert,
  Zap,
} from "lucide-react";
import { api } from "@shared/api";
import { formatCost, formatTokens, timeAgo } from "@shared/format";
import { RankedBars } from "../charts/RankedBars";
import { StatTile } from "../charts/StatTile";
import { StatusBreakdown } from "../charts/StatusBreakdown";
import { UsageByDay } from "../charts/UsageByDay";
import { ChartCard } from "../charts/ChartCard";
import { JobsTable } from "../components/JobsTable";
import { RunsTable } from "../components/RunsTable";
import { toolLabel } from "../components/ToolPicker";
import { EmptyState, ErrorAlert, PageHeader, Skeleton, SkeletonCard, SkeletonRows, isActiveStatus } from "../components/ui";
import { useAppData } from "../lib/appdata";
import { useApi, useDocumentTitle, useInterval } from "../lib/hooks";

function HealthCard({ icon, title, children, action }: { icon: React.ReactNode; title: string; children: React.ReactNode; action?: React.ReactNode }) {
  return (
    <div className="card health-card">
      <div className="health-card-head">
        <span className="health-card-icon" aria-hidden>
          {icon}
        </span>
        <span className="health-card-title">{title}</span>
        <span className="spacer" />
        {action}
      </div>
      <div className="health-card-body">{children}</div>
    </div>
  );
}

function KeyMissingBanner() {
  return (
    <section className="cta-banner" aria-labelledby="cta-title">
      <div className="cta-banner-icon" aria-hidden>
        <KeyRound size={22} />
      </div>
      <div className="cta-banner-text">
        <h2 id="cta-title">Add your OpenAI API key to start</h2>
        <p>
          Tooler's agents and most tools run on OpenAI models. Until a key is configured, nobody can start a run. Setup takes a minute.
        </p>
      </div>
      <div className="cta-banner-actions">
        <Link to="/onboarding" className="btn btn-primary btn-lg">
          Start setup <ArrowRight size={16} />
        </Link>
        <Link to="/keys" className="btn btn-lg">
          API keys
        </Link>
      </div>
    </section>
  );
}

export function DashboardPage() {
  useDocumentTitle("Dashboard");
  const { config } = useAppData();
  const usage = useApi(() => api.admin.usage(30), []);
  const secrets = useApi(() => api.admin.secrets(), []);
  const health = useApi(() => api.health(), []);
  const runs = useApi(() => api.listRuns({ limit: 5 }), []);
  const jobs = useApi(() => api.admin.listJobs(), []);

  const anyActive = (runs.data?.items ?? []).some((r) => isActiveStatus(r.status)) || (jobs.data ?? []).some((j) => isActiveStatus(j.status));
  useInterval(
    () => {
      void runs.reload(true);
      void jobs.reload(true);
      void usage.reload(true);
    },
    anyActive ? 4000 : 30000,
  );

  const openai = secrets.data?.find((s) => s.name === "OPENAI_API_KEY");
  const ncbi = secrets.data?.find((s) => s.name === "NCBI_API_KEY");
  const report = usage.data;
  const finished = report ? report.runs.completed + report.runs.failed + report.runs.cancelled : 0;
  const successRate = report && finished > 0 ? (report.runs.completed / finished) * 100 : null;
  const totalTokens = report ? report.totals.prompt_tokens + report.totals.completion_tokens : 0;
  const trend = (pick: (d: NonNullable<typeof report>["by_day"][number]) => number) =>
    report?.by_day.slice(-14).map((d) => ({ date: d.date, value: pick(d) }));
  const activeJobs = (jobs.data ?? []).filter((j) => isActiveStatus(j.status));
  const recentJobs = activeJobs.length > 0 ? activeJobs : (jobs.data ?? []).slice(0, 3);

  return (
    <div className="page">
      <PageHeader
        title="Dashboard"
        description="Health of this Tooler server and activity over the last 30 days."
        actions={
          <Link to="/run" className="btn btn-primary">
            <Play size={15} /> Run workflow
          </Link>
        }
      />

      {config && !config.api_key_configured && <KeyMissingBanner />}

      <div className="grid grid-3">
        <HealthCard
          icon={<KeyRound size={16} />}
          title="OpenAI API key"
          action={
            <Link to="/keys" className="btn btn-ghost btn-xs">
              Manage
            </Link>
          }
        >
          {secrets.loading && !secrets.data ? (
            <Skeleton width="70%" height={18} />
          ) : openai?.configured ? (
            <>
              <div className="health-value">
                <CircleCheck size={16} className="text-success" aria-hidden /> Configured
                <span className="mono muted health-mono">{openai.masked}</span>
              </div>
              <div className="health-sub">
                {openai.source === "environment" ? "From the server environment" : "Stored in settings"}
                {openai.last_test && (
                  <>
                    {" · "}
                    {openai.last_test.ok ? "tested OK" : "last test failed"} {timeAgo(openai.last_test.at)}
                  </>
                )}
              </div>
            </>
          ) : (
            <>
              <div className="health-value">
                <TriangleAlert size={16} className="text-warning" aria-hidden /> Missing
              </div>
              <div className="health-sub">Runs cannot start until a key is added.</div>
            </>
          )}
          {ncbi && (
            <div className="health-sub">
              NCBI (PubMed): {ncbi.configured ? <span>configured</span> : <span className="faint">not set (optional)</span>}
            </div>
          )}
        </HealthCard>

        <HealthCard icon={<Server size={16} />} title="Server">
          {health.loading && !health.data ? (
            <Skeleton width="60%" height={18} />
          ) : health.data?.ok ? (
            <>
              <div className="health-value">
                <CircleCheck size={16} className="text-success" aria-hidden /> Healthy
                <span className="mono muted health-mono">v{health.data.version}</span>
              </div>
              <div className="health-sub">
                {config ? `${config.tools.filter((t) => t.available).length} of ${config.tools.length} tools allowed in runs` : " "}
              </div>
            </>
          ) : (
            <div className="health-value">
              <CircleX size={16} className="text-danger" aria-hidden /> Not responding
            </div>
          )}
          {config && (
            <div className="health-sub">
              Default model <span className="mono">{config.default_model}</span> · {config.models.length} allowed
            </div>
          )}
        </HealthCard>

        <HealthCard
          icon={config?.user_access === "code" ? <Lock size={16} /> : <Globe size={16} />}
          title="User access"
          action={
            <Link to="/settings#access" className="btn btn-ghost btn-xs">
              Change
            </Link>
          }
        >
          {!config ? (
            <Skeleton width="60%" height={18} />
          ) : config.user_access === "open" ? (
            <>
              <div className="health-value">
                <Globe size={16} className="muted" aria-hidden /> Open
              </div>
              <div className="health-sub">Anyone who can reach the server can start runs. Fine on localhost.</div>
            </>
          ) : (
            <>
              <div className="health-value">
                <Lock size={16} className="muted" aria-hidden /> Access code
              </div>
              <div className="health-sub">Users enter a shared code before they can start runs.</div>
            </>
          )}
        </HealthCard>
      </div>

      <ErrorAlert error={usage.error} onRetry={() => usage.reload()} title="Usage could not be loaded" />

      <div className="grid grid-kpi">
        <StatTile
          icon={<History size={14} />}
          label="Runs (30 days)"
          loading={!report}
          value={report?.runs.total.toLocaleString()}
          sub={report ? `${report.runs.running + report.runs.queued} active now` : undefined}
          trend={trend((d) => d.runs)}
        />
        <StatTile
          icon={<CircleCheck size={14} />}
          label="Completed"
          loading={!report}
          value={report?.runs.completed.toLocaleString()}
          sub={report ? `${report.runs.cancelled} cancelled` : undefined}
        />
        <StatTile
          icon={<CircleX size={14} />}
          label="Failed"
          loading={!report}
          value={report?.runs.failed.toLocaleString()}
          sub={report ? (report.runs.failed === 0 ? "no failures" : "see Runs for errors") : undefined}
        />
        <StatTile
          icon={<Percent size={14} />}
          label="Success rate"
          loading={!report}
          value={successRate === null ? "—" : `${successRate.toFixed(successRate >= 99.95 || successRate < 10 ? 0 : 1)}%`}
          sub={report ? `of ${finished} finished runs` : undefined}
        />
        <StatTile
          icon={<Zap size={14} />}
          label="Tokens"
          loading={!report}
          value={formatTokens(totalTokens)}
          sub={report ? `${report.totals.calls.toLocaleString()} LLM calls` : undefined}
          trend={trend((d) => d.prompt_tokens + d.completion_tokens)}
          trendFormat={(v) => formatTokens(v)}
        />
        <StatTile
          icon={<Coins size={14} />}
          label="Estimated cost"
          loading={!report}
          value={report ? formatCost(report.totals.cost_usd) : undefined}
          sub="runs + benchmark jobs"
          trend={trend((d) => d.cost_usd)}
          trendFormat={formatCost}
        />
      </div>

      <div className="grid grid-2-1">
        {report ? <UsageByDay report={report} dimmed={usage.loading} /> : <SkeletonCard height={290} />}
        <ChartCard title="Runs by status" subtitle="Last 30 days">
          {report ? <StatusBreakdown counts={report.runs} /> : <SkeletonRows rows={5} cols={2} />}
        </ChartCard>
      </div>

      <div className="grid grid-2-1">
        <section className="card">
          <div className="card-header">
            <h3>Recent runs</h3>
            <span className="spacer" />
            <Link to="/runs" className="btn btn-ghost btn-sm">
              All runs <ArrowRight size={14} />
            </Link>
          </div>
          {runs.loading && !runs.data ? (
            <div className="card-body">
              <SkeletonRows rows={5} cols={4} />
            </div>
          ) : runs.error ? (
            <div className="card-body">
              <ErrorAlert error={runs.error} onRetry={() => runs.reload()} />
            </div>
          ) : runs.data && runs.data.items.length > 0 ? (
            <RunsTable runs={runs.data.items} compact />
          ) : (
            <EmptyState
              compact
              icon={<Sparkles size={20} />}
              title="No runs yet"
              action={
                <Link to="/run" className="btn btn-primary btn-sm">
                  <Play size={13} /> Start a workflow
                </Link>
              }
            >
              Runs started from the user app or from here show up in this list.
            </EmptyState>
          )}
        </section>

        <ChartCard title="Top tools" subtitle="Tool calls across runs, last 30 days">
          {report ? (
            <RankedBars
              label="Tool calls by tool"
              items={report.tool_usage.map((t) => ({ key: t.tool, label: toolLabel(t.tool), title: t.tool, value: t.count }))}
              limit={8}
              emptyText="No tool calls yet."
            />
          ) : (
            <SkeletonRows rows={5} cols={2} />
          )}
        </ChartCard>
      </div>

      <section className="card">
        <div className="card-header">
          <h3>{activeJobs.length > 0 ? "Running jobs" : "Recent jobs"}</h3>
          {activeJobs.length > 0 && <span className="badge badge-info">{activeJobs.length} running</span>}
          <span className="spacer" />
          <Link to="/benchmarks" className="btn btn-ghost btn-sm">
            Benchmarks <ArrowRight size={14} />
          </Link>
        </div>
        {jobs.loading && !jobs.data ? (
          <div className="card-body">
            <SkeletonRows rows={2} cols={4} />
          </div>
        ) : recentJobs.length > 0 ? (
          <JobsTable jobs={recentJobs} compact />
        ) : (
          <EmptyState compact icon={<FlaskConical size={20} />} title="No benchmark jobs yet">
            Measure accuracy on Game of 24, MedQA or MMLU-Pro, or let Algorithm 1 pick a toolset.{" "}
            <Link to="/benchmarks">Start a job</Link>
          </EmptyState>
        )}
      </section>
    </div>
  );
}
