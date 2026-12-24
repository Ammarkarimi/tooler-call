import { Ban, Copy, Download, FileJson, FileText, RotateCcw } from "lucide-react";
import { useState, type ReactNode } from "react";
import { ApiError, api, withToken } from "@shared/api";
import { formatCost, formatDateTime, formatDuration, formatTokens } from "@shared/format";
import { RichText as Markdown } from "../RichText";
import type { RunDetail, RunSummary } from "@shared/types";
import { useCopy } from "../../hooks/useCopy";
import { answerText, emphasizeLabels, isActive, queryAnalysis, usedTools } from "../../lib/run";
import { prettyToolName, ToolIcon } from "../../lib/tools";
import type { OpenImages } from "./MessageBody";
import { Clamp, StatusBadge, ToolChip } from "../ui";

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="kv-row">
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

export function CancelButton({
  run,
  onCancelled,
  className = "btn btn-danger",
}: {
  run: RunDetail;
  onCancelled: (result: { summary?: RunSummary; error?: string }) => void;
  className?: string;
}) {
  const [busy, setBusy] = useState(false);
  if (!isActive(run.status)) return null;
  const cancel = async () => {
    setBusy(true);
    try {
      const summary = await api.cancelRun(run.id);
      onCancelled({ summary });
    } catch (err) {
      onCancelled({ error: err instanceof ApiError ? err.message : "Couldn’t cancel the run." });
    } finally {
      setBusy(false);
    }
  };
  return (
    <button type="button" className={className} onClick={cancel} disabled={busy}>
      {busy ? <span className="spinner" aria-hidden="true" /> : <Ban size={15} aria-hidden="true" />}
      {busy ? "Cancelling…" : "Cancel run"}
    </button>
  );
}

export function RunSidePanel({
  run,
  elapsed,
  onAskAgain,
  onCancelled,
  openImages,
}: {
  run: RunDetail;
  elapsed: number | null;
  onAskAgain: () => void;
  onCancelled: (result: { summary?: RunSummary; error?: string }) => void;
  openImages: OpenImages;
}) {
  const answer = answerText(run);
  const analysis = queryAnalysis(run);
  const used = usedTools(run.messages);
  const models = Object.entries(run.usage_by_model ?? {});
  const { copied, copy } = useCopy();
  const tokensTotal = run.usage.prompt_tokens + run.usage.completion_tokens;

  const downloadJson = () => {
    const blob = new Blob([JSON.stringify(run, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `tooler-run-${run.id}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  return (
    <aside className="run-side" aria-label="Run details">
      <section className="side-card">
        <h2 className="side-title">Actions</h2>
        <div className="side-actions">
          <CancelButton run={run} onCancelled={onCancelled} className="btn btn-danger side-action" />
          <button type="button" className="btn side-action" disabled={!answer} onClick={() => answer && void copy(answer)}>
            <Copy size={15} aria-hidden="true" />
            {copied ? "Copied!" : "Copy answer"}
          </button>
          <a className="btn side-action" href={api.transcriptUrl(run.id)} download>
            <FileText size={15} aria-hidden="true" />
            Transcript (.md)
            <Download size={13} aria-hidden="true" className="side-action-end" />
          </a>
          <button type="button" className="btn side-action" onClick={downloadJson}>
            <FileJson size={15} aria-hidden="true" />
            Run data (.json)
            <Download size={13} aria-hidden="true" className="side-action-end" />
          </button>
          <button type="button" className="btn side-action" onClick={onAskAgain}>
            <RotateCcw size={15} aria-hidden="true" />
            Ask again
          </button>
        </div>
      </section>

      <section className="side-card">
        <h2 className="side-title">Details</h2>
        <dl className="kv">
          <Row label="Status">
            <StatusBadge status={run.status} />
          </Row>
          <Row label="Elapsed">
            <span className="tabular">{elapsed === null ? "—" : formatDuration(elapsed)}</span>
          </Row>
          <Row label="Steps">
            <span className="tabular">
              {run.step_count} <span className="faint">/ {run.max_steps}</span>
            </span>
          </Row>
          <Row label="Model">
            <span className="mono-chip">{run.model}</span>
          </Row>
          <Row label="Time limit">{formatDuration(run.max_time)}</Row>
          <Row label="Started">
            <span title={run.created_at}>{formatDateTime(run.started_at ?? run.created_at)}</span>
          </Row>
          <Row label="Run ID">
            <span className="mono run-id" title={run.id}>
              {run.id}
            </span>
          </Row>
        </dl>
      </section>

      <section className="side-card">
        <h2 className="side-title">Usage</h2>
        <div className="usage-grid">
          <div className="usage-stat">
            <span className="usage-value tabular">{formatTokens(tokensTotal)}</span>
            <span className="usage-label">tokens</span>
          </div>
          <div className="usage-stat">
            <span className="usage-value tabular">{formatCost(run.usage.cost_usd)}</span>
            <span className="usage-label">est. cost</span>
          </div>
          <div className="usage-stat">
            <span className="usage-value tabular">{run.usage.calls}</span>
            <span className="usage-label">LLM calls</span>
          </div>
        </div>
        <p className="usage-split faint tabular">
          {formatTokens(run.usage.prompt_tokens)} in · {formatTokens(run.usage.completion_tokens)} out
        </p>
        {models.length > 0 && (
          <table className="mini-table">
            <thead>
              <tr>
                <th scope="col">Model</th>
                <th scope="col">Calls</th>
                <th scope="col">Tokens</th>
                <th scope="col">Cost</th>
              </tr>
            </thead>
            <tbody>
              {models.map(([model, u]) => (
                <tr key={model}>
                  <td className="mono">{model}</td>
                  <td className="tabular">{u.calls}</td>
                  <td className="tabular">{formatTokens(u.prompt_tokens + u.completion_tokens)}</td>
                  <td className="tabular">{formatCost(u.cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section className="side-card">
        <h2 className="side-title">Tools</h2>
        {used.length > 0 ? (
          <div className="side-tools">
            {used.map((t) => (
              <ToolChip key={t.name} name={t.name} count={t.count} />
            ))}
          </div>
        ) : (
          <p className="faint side-empty">{isActive(run.status) ? "No tool called yet." : "No tools were called."}</p>
        )}
        <details className="disclosure side-enabled">
          <summary>
            {run.tools.length} tool{run.tools.length === 1 ? "" : "s"} available to the agents
          </summary>
          <ul className="side-tool-list" role="list">
            {run.tools.map((name) => (
              <li key={name}>
                <ToolIcon name={name} size={13} /> {prettyToolName(name)}
              </li>
            ))}
          </ul>
        </details>
        {(run.routed_tools?.length ?? 0) > 0 && (
          <details className="disclosure side-enabled">
            <summary>
              {run.routed_tools!.length} shortlisted by the Tool Router
            </summary>
            <ul className="side-tool-list" role="list">
              {run.routed_tools!.map((name) => (
                <li key={name}>
                  <ToolIcon name={name} size={13} /> {prettyToolName(name)}
                </li>
              ))}
            </ul>
          </details>
        )}
      </section>

      {run.image_url && (
        <section className="side-card">
          <h2 className="side-title">Image</h2>
          <button
            type="button"
            className="side-image"
            onClick={() => openImages([{ src: withToken(run.image_url), alt: "Image attached to the question" }])}
            aria-label="Enlarge attached image"
          >
            <img src={withToken(run.image_url)} alt="Image attached to the question" />
          </button>
        </section>
      )}

      {analysis && (
        <section className="side-card">
          <h2 className="side-title">Query analysis</h2>
          <Clamp maxHeight={220} watch={analysis}>
            <Markdown className="side-md">{emphasizeLabels(analysis)}</Markdown>
          </Clamp>
        </section>
      )}
    </aside>
  );
}
