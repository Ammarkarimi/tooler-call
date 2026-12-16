import { useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { ApiError, api } from "@shared/api";
import type { Example } from "@shared/types";
import { Composer } from "../components/composer/Composer";
import { ExamplesGallery } from "../components/home/ExamplesGallery";
import { RecentRuns } from "../components/home/RecentRuns";
import { useAppConfig } from "../context/AppContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { loadDraft, normalizeDraft, saveDraft, type ComposerDraft, type ComposerValue } from "../lib/draft";

export function NewTaskPage() {
  const { config } = useAppConfig();
  const location = useLocation();
  const navigate = useNavigate();
  const incoming = (location.state as { draft?: ComposerDraft } | null)?.draft;

  const [value, setValue] = useState<ComposerValue>(() => normalizeDraft(incoming ?? loadDraft(), config));
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [flash, setFlash] = useState(0);
  const inputRef = useRef<HTMLTextAreaElement>(null);

  useDocumentTitle("New task");

  // "Ask again" passes a draft through router state; apply it once, then drop it from history.
  useEffect(() => {
    if (!incoming) return;
    setValue(normalizeDraft(incoming, config));
    setFlash((n) => n + 1);
    navigate(location.pathname, { replace: true, state: null });
  }, [incoming]);

  useEffect(() => saveDraft(value), [value]);

  const patch = (next: Partial<ComposerValue>) => {
    setValue((v) => ({ ...v, ...next }));
    if (submitError) setSubmitError(null);
  };

  const pickExample = (example: Example) => {
    const available = new Set(config.tools.filter((t) => t.available).map((t) => t.name));
    setValue((v) => ({
      ...v,
      question: example.question,
      image: example.image_id && example.image_url ? { id: example.image_id, url: example.image_url, name: example.title } : null,
      tools: (example.tools ?? config.default_tools).filter((name) => available.has(name)),
    }));
    setSubmitError(null);
    setFlash((n) => n + 1);
    window.scrollTo({ top: 0, behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    window.setTimeout(() => inputRef.current?.focus({ preventScroll: true }), 50);
  };

  const submit = async () => {
    setSubmitting(true);
    setSubmitError(null);
    try {
      const run = await api.createRun({
        question: value.question.trim(),
        image_id: value.image?.id ?? null,
        model: value.model,
        tools: value.tools,
        max_steps: value.maxSteps,
        max_time: value.maxTime,
        share_verifier_feedback: value.shareFeedback,
        source: "app",
      });
      // Keep settings for next time, but start the next question fresh.
      saveDraft({ ...value, question: "", image: null });
      navigate(`/runs/${encodeURIComponent(run.id)}`);
    } catch (err) {
      if (err instanceof ApiError && err.code === "no_api_key") {
        setSubmitError("No OpenAI API key is configured yet. An admin needs to add one in the Admin app (/admin/).");
      } else {
        setSubmitError(err instanceof ApiError ? err.message : "Couldn’t start the run. Please try again.");
      }
      setSubmitting(false);
    }
  };

  return (
    <div className="container page page-home">
      <section className="hero" aria-labelledby="hero-title">
        <h1 id="hero-title" className="hero-title">
          Ask a question. <span className="hero-accent">Watch a team of agents solve it.</span>
        </h1>
        <p className="hero-sub muted">
          A planner and an executor hand work back and forth — choosing tools like web search, Wikipedia, arXiv, PubMed,
          vision models and Python — until the verifier is satisfied and the summarizer answers.
        </p>
      </section>

      <Composer
        config={config}
        value={value}
        onChange={patch}
        onSubmit={submit}
        submitting={submitting}
        submitError={submitError}
        onDismissError={() => setSubmitError(null)}
        inputRef={inputRef}
        flash={flash}
      />

      <RecentRuns />
      <ExamplesGallery onPick={pickExample} />
    </div>
  );
}
