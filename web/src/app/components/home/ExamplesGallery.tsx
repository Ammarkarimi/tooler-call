import { ArrowRight, Lightbulb } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, api, withToken } from "@shared/api";
import type { Example } from "@shared/types";
import { ToolIcon, prettyToolName } from "../../lib/tools";
import { ErrorState, Skeleton } from "../ui";

export function ExamplesGallery({ onPick }: { onPick: (example: Example) => void }) {
  const [examples, setExamples] = useState<Example[] | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    api
      .examples()
      .then((list) => !cancelled && setExamples(list))
      .catch((err) => !cancelled && setError(err as ApiError));
    return () => {
      cancelled = true;
    };
  }, [attempt]);

  return (
    <section className="home-section" aria-labelledby="examples-title">
      <div className="section-head">
        <h2 id="examples-title">
          <Lightbulb size={18} aria-hidden="true" /> Try an example
        </h2>
        <p className="muted">Pick one to fill in the composer — the question, image and a sensible set of tools.</p>
      </div>
      {error ? (
        <ErrorState error={error} onRetry={() => setAttempt((n) => n + 1)} title="Couldn’t load the examples" />
      ) : !examples ? (
        <div className="examples-grid">
          {Array.from({ length: 6 }, (_, i) => (
            <div key={i} className="example-card example-skeleton">
              <Skeleton width={90} height={18} />
              <Skeleton width="80%" height={16} />
              <Skeleton width="100%" height={12} />
              <Skeleton width="60%" height={12} />
            </div>
          ))}
        </div>
      ) : examples.length === 0 ? null : (
        <ul className="examples-grid" role="list">
          {examples.map((example) => (
            <li key={example.id}>
              <button type="button" className="example-card" onClick={() => onPick(example)}>
                <span className="example-top">
                  <span className="example-heading">
                    <span className="example-category">{example.category}</span>
                    <span className="example-title">{example.title}</span>
                  </span>
                  {example.image_url && (
                    <span className="example-thumb">
                      <img src={withToken(example.image_url)} alt="" loading="lazy" />
                    </span>
                  )}
                </span>
                <span className="example-question">{example.question}</span>
                <span className="example-foot">
                  <span className="example-tools" aria-label={example.tools ? `Suggested tools: ${example.tools.map(prettyToolName).join(", ")}` : "Default tools"}>
                    {example.tools ? (
                      example.tools.slice(0, 5).map((t) => (
                        <span key={t} className="example-tool" title={prettyToolName(t)}>
                          <ToolIcon name={t} size={13} />
                        </span>
                      ))
                    ) : (
                      <span className="faint">Default tools</span>
                    )}
                    {example.image_url && <span className="example-tag">with image</span>}
                  </span>
                  <span className="example-use">
                    Use <ArrowRight size={14} aria-hidden="true" />
                  </span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
