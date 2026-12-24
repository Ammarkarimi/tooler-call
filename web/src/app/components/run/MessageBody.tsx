// Kind-specific rendering of one agent message.

import { Ban, CircleCheck, ImageIcon, Repeat, Route, TriangleAlert } from "lucide-react";
import type { ReactNode } from "react";
import { withToken } from "@shared/api";
import { compactJson } from "../../lib/json";
import { RichText as Markdown } from "../RichText";
import type { RunDetail, RunMessage } from "@shared/types";
import {
  emphasizeLabels,
  memoryResult,
  routingInfo,
  str,
  stripImageLine,
  tryParseJson,
  unwrapSingle,
} from "../../lib/run";
import { prettyToolName } from "../../lib/tools";
import type { LightboxImage } from "../Lightbox";
import { Clamp, CodeBlock, ToolChip } from "../ui";

export type OpenImages = (images: LightboxImage[], index?: number) => void;

function Disclosure({ summary, children }: { summary: string; children: ReactNode }) {
  return (
    <details className="disclosure">
      <summary>{summary}</summary>
      <div className="disclosure-body">{children}</div>
    </details>
  );
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="msg-field">
      <div className="msg-field-label">{label}</div>
      <div className="msg-field-value">{children}</div>
    </div>
  );
}

// ------------------------------------------------------------------ query
function QueryBody({ message, run, openImages }: { message: RunMessage; run: RunDetail; openImages: OpenImages }) {
  const text = stripImageLine(message.content);
  const hasImage = !!run.image_url && (message.content.includes("(Image:") || message.step === 0);
  const src = withToken(run.image_url);
  return (
    <div className="msg-query">
      <p className="msg-query-text">{text}</p>
      {hasImage && (
        <button type="button" className="msg-query-image" onClick={() => openImages([{ src, alt: "Attached image" }])} aria-label="Enlarge attached image">
          <img src={src} alt="Attached image" loading="lazy" />
        </button>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ analysis
function AnalysisBody({ message }: { message: RunMessage }) {
  return (
    <Clamp maxHeight={360} watch={message.content}>
      <Markdown className="msg-md">{emphasizeLabels(message.content)}</Markdown>
    </Clamp>
  );
}

// ------------------------------------------------------------------ action
function ActionBody({ message }: { message: RunMessage }) {
  const tool = str(message.data.tool_name);
  const subGoal = str(message.data.sub_goal);
  const justification = str(message.data.justification);
  const context = str(message.data.context);
  if (!tool && !subGoal) return <Markdown className="msg-md">{message.content}</Markdown>;
  return (
    <div className="msg-action">
      {tool && (
        <div className="msg-lead">
          Please use <ToolChip name={tool} /> next.
        </div>
      )}
      {subGoal && (
        <Field label="Sub-goal">
          <p className="msg-subgoal">{subGoal}</p>
        </Field>
      )}
      {(justification || context) && (
        <div className="disclosures">
          {justification && (
            <Disclosure summary="Why this tool">
              <p className="prewrap">{justification}</p>
            </Disclosure>
          )}
          {context && (
            <Disclosure summary="Context passed along">
              <Clamp maxHeight={200} watch={context}>
                <p className="prewrap mono-soft">{context}</p>
              </Clamp>
            </Disclosure>
          )}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ command
function commandArguments(message: RunMessage): { code: string; json: boolean; calls: number } {
  const raw = str(message.data.command);
  if (raw) {
    const parsed = tryParseJson(raw);
    if (parsed.ok) {
      const calls = Array.isArray(parsed.value) ? parsed.value.length : 1;
      return { code: compactJson(unwrapSingle(parsed.value)), json: true, calls };
    }
    return { code: raw, json: false, calls: 1 };
  }
  // Fallback: "Tool with arguments:\n<json>\n\n# explanation"
  const match = message.content.match(/arguments:\s*\n([\s\S]*?)(?:\n\s*\n#|$)/);
  const body = match ? match[1].trim() : message.content;
  const parsed = tryParseJson(body);
  return parsed.ok ? { code: compactJson(unwrapSingle(parsed.value)), json: true, calls: 1 } : { code: body, json: false, calls: 1 };
}

function CommandBody({ message }: { message: RunMessage }) {
  const tool = str(message.data.tool_name);
  const explanation = str(message.data.explanation);
  const analysis = str(message.data.analysis);
  const args = commandArguments(message);
  return (
    <div className="msg-command">
      <div className="msg-lead">
        {tool ? (
          <>
            Calling <ToolChip name={tool} /> {args.calls > 1 ? `${args.calls} times with:` : "with:"}
          </>
        ) : (
          "Tool call:"
        )}
      </div>
      <CodeBlock code={args.code} language={args.json ? "json" : "text"} label={args.json ? "arguments · json" : "command"} maxHeight={260} />
      {explanation && <p className="msg-explanation">{explanation}</p>}
      {analysis && (
        <div className="disclosures">
          <Disclosure summary="How the arguments were chosen">
            <p className="prewrap">{analysis}</p>
          </Disclosure>
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ result
function describeValue(value: unknown): string {
  if (Array.isArray(value)) return `${value.length} ${value.length === 1 ? "item" : "items"}`;
  if (value && typeof value === "object") {
    const keys = Object.keys(value as object);
    return keys.length ? `fields: ${keys.slice(0, 4).join(", ")}${keys.length > 4 ? ", …" : ""}` : "an empty object";
  }
  if (typeof value === "string") return "text";
  return typeof value;
}

function ResultBody({ message, run, openImages }: { message: RunMessage; run: RunDetail; openImages: OpenImages }) {
  const tool = str(message.data.tool_name);
  const full = memoryResult(run, message.step);
  let value: unknown;
  let parsedOk = true;
  if (full !== undefined) value = unwrapSingle(full);
  else {
    const parsed = tryParseJson(message.content);
    if (parsed.ok) value = unwrapSingle(parsed.value);
    else {
      parsedOk = false;
      value = message.content;
    }
  }
  const isText = typeof value === "string";
  const images: LightboxImage[] = (message.files ?? []).map((url, i) => ({
    src: withToken(url),
    alt: `${prettyToolName(tool)} output ${i + 1}`,
    caption: `${prettyToolName(tool)} · image ${i + 1} of ${message.files.length}`,
  }));
  const error =
    value && typeof value === "object" && !Array.isArray(value) && typeof (value as Record<string, unknown>).error === "string"
      ? ((value as Record<string, unknown>).error as string)
      : null;

  return (
    <div className="msg-result">
      <div className="msg-lead">
        {tool ? <ToolChip name={tool} /> : "The tool"} returned{" "}
        <span className="muted">{parsedOk ? describeValue(value) : "output"}</span>
        {images.length > 0 && (
          <span className="msg-files-count">
            <ImageIcon size={13} aria-hidden="true" /> {images.length} image{images.length === 1 ? "" : "s"}
          </span>
        )}
      </div>
      {error && (
        <div className="inline-note inline-note-danger">
          <TriangleAlert size={14} aria-hidden="true" /> {error}
        </div>
      )}
      {isText && parsedOk ? (
        <Clamp maxHeight={220} watch={value}>
          <blockquote className="result-text">{value as string}</blockquote>
        </Clamp>
      ) : (
        <CodeBlock code={isText ? (value as string) : compactJson(value)} language={isText ? "text" : "json"} label={isText ? "output" : "result · json"} maxHeight={240} />
      )}
      {images.length > 0 && (
        <ul className="file-grid" role="list" aria-label="Images produced by the tool">
          {images.map((img, i) => (
            <li key={img.src}>
              <button type="button" className="file-thumb" onClick={() => openImages(images, i)} aria-label={`Enlarge ${img.alt}`}>
                <img src={img.src} alt={img.alt} loading="lazy" />
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ verification
export function VerdictPill({ conclusion }: { conclusion: string }) {
  const stop = conclusion.toUpperCase() === "STOP";
  return (
    <div className={`verdict ${stop ? "verdict-stop" : "verdict-continue"}`}>
      {stop ? <CircleCheck size={18} aria-hidden="true" /> : <Repeat size={18} aria-hidden="true" />}
      <span className="verdict-word">{stop ? "STOP" : "CONTINUE"}</span>
      <span className="verdict-text">{stop ? "Enough evidence — time to answer" : "More work needed — another step"}</span>
    </div>
  );
}

function VerificationBody({ message }: { message: RunMessage }) {
  const conclusion = str(message.data.conclusion) || (/Conclusion:\s*STOP/i.test(message.content) ? "STOP" : "CONTINUE");
  const analysis = str(message.data.analysis);
  const lead = message.content.split("\n")[0];
  return (
    <div className="msg-verification">
      <VerdictPill conclusion={conclusion} />
      {analysis ? (
        <>
          {lead && !analysis.startsWith(lead) && <p className="msg-lead-text">{lead}</p>}
          <Clamp maxHeight={220} watch={analysis}>
            <p className="prewrap">{analysis}</p>
          </Clamp>
        </>
      ) : (
        <Markdown className="msg-md">{emphasizeLabels(message.content)}</Markdown>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ routing
function RoutingBody({ message }: { message: RunMessage }) {
  const { tools, from, to, method, reason } = routingInfo(message);
  if (tools.length === 0) return <Markdown className="msg-md">{message.content}</Markdown>;
  return (
    <div className="msg-routing">
      <div className="msg-lead">
        <Route size={14} aria-hidden="true" className="msg-routing-icon" />
        <span>
          Shortlisted <strong className="tabular">{to}</strong>
          {from !== null ? (
            <>
              {" "}
              of <span className="tabular">{from}</span>
            </>
          ) : null}{" "}
          tools for this question
        </span>
        {method && (
          <span className="badge msg-routing-method" title={method === "keywords" ? "Matched by keywords" : "Chosen by the model"}>
            {method === "keywords" ? "by keywords" : method === "model" ? "by the model" : method}
          </span>
        )}
      </div>
      <ul className="msg-routing-tools" aria-label="Shortlisted tools">
        {tools.map((name) => (
          <li key={name}>
            <ToolChip name={name} size="sm" />
          </li>
        ))}
      </ul>
      {reason && (
        <Field label="Why">
          <Clamp maxHeight={160} watch={reason}>
            <p className="prewrap msg-routing-reason">{reason}</p>
          </Clamp>
        </Field>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ dispatcher
export function MessageBody({ message, run, openImages }: { message: RunMessage; run: RunDetail; openImages: OpenImages }) {
  switch (message.kind) {
    case "query":
      return <QueryBody message={message} run={run} openImages={openImages} />;
    case "analysis":
      return <AnalysisBody message={message} />;
    case "action":
      return <ActionBody message={message} />;
    case "command":
      return <CommandBody message={message} />;
    case "result":
      return <ResultBody message={message} run={run} openImages={openImages} />;
    case "verification":
      return <VerificationBody message={message} />;
    case "routing":
      return <RoutingBody message={message} />;
    case "final_output":
      return (
        <Clamp maxHeight={300} watch={message.content} moreLabel="Read the full write-up">
          <Markdown className="msg-md">{message.content}</Markdown>
        </Clamp>
      );
    case "direct_output":
      return <Markdown className="msg-md msg-answer">{message.content}</Markdown>;
    case "error":
      return (
        <div className="alert alert-danger msg-alert" role="alert">
          <TriangleAlert size={16} aria-hidden="true" className="alert-icon" />
          <div className="prewrap">{message.content}</div>
        </div>
      );
    case "cancelled":
      return (
        <div className="alert msg-alert">
          <Ban size={16} aria-hidden="true" className="alert-icon" />
          <div className="prewrap">{message.content || "The run was cancelled."}</div>
        </div>
      );
    default:
      return <p className="prewrap">{message.content}</p>;
  }
}
