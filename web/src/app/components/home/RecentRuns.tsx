import { ArrowRight, History } from "lucide-react";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "@shared/api";
import { timeAgo, truncate } from "@shared/format";
import type { RunSummary } from "@shared/types";
import { isActive } from "../../lib/run";
import { StatusDot } from "../StatusDot";

export function RecentRuns() {
  const [runs, setRuns] = useState<RunSummary[] | null>(null);

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const load = () =>
      api
        .listRuns({ limit: 5 })
        .then((list) => {
          if (cancelled) return;
          setRuns(list.items);
          if (list.items.some((r) => isActive(r.status))) timer = window.setTimeout(load, 5000);
        })
        .catch(() => !cancelled && setRuns((prev) => prev ?? []));
    void load();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, []);

  if (!runs || runs.length === 0) return null;

  return (
    <section className="recent" aria-labelledby="recent-title">
      <div className="recent-head">
        <h2 id="recent-title" className="recent-title">
          <History size={15} aria-hidden="true" /> Recent runs
        </h2>
        <Link to="/history" className="recent-all">
          View all <ArrowRight size={13} aria-hidden="true" />
        </Link>
      </div>
      <ul className="recent-strip" role="list">
        {runs.map((run) => (
          <li key={run.id}>
            <Link to={`/runs/${run.id}`} className="recent-card" title={run.question}>
              <StatusDot status={run.status} />
              <span className="recent-q">{truncate(run.question, 80)}</span>
              <span className="recent-meta faint">{timeAgo(run.created_at)}</span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}
