import { ArrowUp, ChevronDown, Cpu, ImagePlus, SlidersHorizontal, TriangleAlert, Upload, Wrench, X } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type ClipboardEvent, type DragEvent, type FormEvent, type KeyboardEvent, type RefObject } from "react";
import { ApiError, api } from "@shared/api";
import { formatDuration } from "@shared/format";
import type { PublicConfig } from "@shared/types";
import type { ComposerValue } from "../../lib/draft";
import { useLightbox } from "../Lightbox";
import { AdvancedOptions } from "./AdvancedOptions";
import { ImageAttachment } from "./ImageAttachment";
import { ToolPicker } from "./ToolPicker";

const MAX_QUESTION = 8000;
const MAX_UPLOAD = 10 * 1024 * 1024;
const isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);

function usePersistentFlag(key: string, initial: boolean): [boolean, (v: boolean) => void] {
  const [value, setValue] = useState<boolean>(() => {
    try {
      const raw = localStorage.getItem(key);
      return raw === null ? initial : raw === "1";
    } catch {
      return initial;
    }
  });
  const set = (v: boolean) => {
    setValue(v);
    try {
      localStorage.setItem(key, v ? "1" : "0");
    } catch {
      /* ignore */
    }
  };
  return [value, set];
}

export function Composer({
  config,
  value,
  onChange,
  onSubmit,
  submitting,
  submitError,
  onDismissError,
  inputRef,
  flash,
}: {
  config: PublicConfig;
  value: ComposerValue;
  onChange: (patch: Partial<ComposerValue>) => void;
  onSubmit: () => void;
  submitting: boolean;
  submitError: string | null;
  onDismissError: () => void;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  flash: number;
}) {
  const fileRef = useRef<HTMLInputElement>(null);
  const formRef = useRef<HTMLFormElement>(null);
  const dragDepth = useRef(0);
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState<{ name: string; preview: string } | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [toolsOpen, setToolsOpen] = usePersistentFlag(
    "tooler.composer.toolsOpen",
    typeof window === "undefined" || window.matchMedia("(min-width: 640px)").matches,
  );
  const [advancedOpen, setAdvancedOpen] = usePersistentFlag("tooler.composer.advancedOpen", false);
  const lightbox = useLightbox();

  // Grow the textarea with its content.
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, Math.max(window.innerHeight * 0.5, 240))}px`;
  }, [value.question, inputRef]);

  // Briefly highlight the composer when an example fills it.
  const [flashing, setFlashing] = useState(false);
  useEffect(() => {
    if (!flash) return;
    setFlashing(true);
    const timer = window.setTimeout(() => setFlashing(false), 900);
    return () => window.clearTimeout(timer);
  }, [flash]);

  const uploadFile = async (file: File) => {
    setUploadError(null);
    if (file.size > MAX_UPLOAD) {
      setUploadError(`“${file.name}” is larger than 10 MB. Please choose a smaller image.`);
      return;
    }
    const preview = URL.createObjectURL(file);
    setUploading({ name: file.name || "Pasted image", preview });
    try {
      const up = await api.upload(file);
      onChange({ image: { id: up.id, url: up.url, name: up.filename, width: up.width, height: up.height } });
    } catch (err) {
      setUploadError(err instanceof ApiError ? err.message : "The upload failed. Please try again.");
    } finally {
      setUploading(null);
      URL.revokeObjectURL(preview);
    }
  };

  const hasFiles = (event: DragEvent) => Array.from(event.dataTransfer?.types ?? []).includes("Files");

  const onDragEnter = (event: DragEvent) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth.current += 1;
    setDragging(true);
  };
  const onDragLeave = (event: DragEvent) => {
    if (!hasFiles(event)) return;
    dragDepth.current = Math.max(0, dragDepth.current - 1);
    if (dragDepth.current === 0) setDragging(false);
  };
  const onDragOver = (event: DragEvent) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  };
  const onDrop = (event: DragEvent) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth.current = 0;
    setDragging(false);
    const file = event.dataTransfer.files?.[0];
    if (file) void uploadFile(file);
  };
  const onPaste = (event: ClipboardEvent) => {
    const file = Array.from(event.clipboardData?.files ?? []).find((f) => f.type.startsWith("image/"));
    if (file) {
      event.preventDefault();
      void uploadFile(file);
    }
  };

  const noKey = !config.api_key_configured;
  const tooLong = value.question.length > MAX_QUESTION;
  const canSubmit = !!value.question.trim() && !tooLong && !uploading && !submitting && !noKey;

  const submit = (event?: FormEvent) => {
    event?.preventDefault();
    if (canSubmit) onSubmit();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      submit();
    }
  };

  const usingDefaults =
    value.maxSteps === config.limits.max_steps_default &&
    value.maxTime === config.limits.max_time_default &&
    value.shareFeedback === config.share_verifier_feedback;

  return (
    <>
      <form
        ref={formRef}
        className={`composer ${dragging ? "composer-dragging" : ""} ${flashing ? "composer-flash" : ""}`}
        onSubmit={submit}
        onDragEnter={onDragEnter}
        onDragLeave={onDragLeave}
        onDragOver={onDragOver}
        onDrop={onDrop}
        onPaste={onPaste}
        aria-label="New task"
      >
        <label htmlFor="question" className="sr-only">
          Your question
        </label>
        <textarea
          id="question"
          ref={inputRef}
          className="composer-input"
          rows={3}
          placeholder="Ask something that needs a bit of research, counting or calculation — e.g. “How many baseballs are in this picture?”"
          value={value.question}
          onChange={(e) => onChange({ question: e.target.value })}
          onKeyDown={onKeyDown}
          aria-describedby="composer-hint"
          autoFocus
        />

        {(value.image || uploading || uploadError) && (
          <div className="composer-attachments">
            <ImageAttachment
              image={value.image}
              uploading={uploading}
              onRemove={() => onChange({ image: null })}
              onOpen={(src, alt) => lightbox.open([{ src, alt }])}
            />
            {uploadError && (
              <div className="inline-error" role="alert">
                <TriangleAlert size={15} aria-hidden="true" />
                <span>{uploadError}</span>
                <button type="button" className="btn btn-ghost btn-icon btn-sm" aria-label="Dismiss" onClick={() => setUploadError(null)}>
                  <X size={14} aria-hidden="true" />
                </button>
              </div>
            )}
          </div>
        )}

        {toolsOpen && (
          <div className="composer-panel" id="composer-tools">
            <ToolPicker
              tools={config.tools}
              selected={value.tools}
              defaults={config.default_tools}
              onChange={(tools) => onChange({ tools })}
              hasImage={!!value.image}
            />
          </div>
        )}
        {advancedOpen && (
          <div className="composer-panel" id="composer-advanced">
            <AdvancedOptions
              limits={config.limits}
              maxSteps={value.maxSteps}
              maxTime={value.maxTime}
              shareFeedback={value.shareFeedback}
              onChange={onChange}
            />
          </div>
        )}

        <div className="composer-toolbar">
          <div className="composer-controls">
            <button
              type="button"
              className="btn btn-sm composer-btn"
              onClick={() => fileRef.current?.click()}
              disabled={!!uploading}
              title={value.image ? "Replace the image (or drop / paste one)" : "Attach an image (or drop / paste one)"}
            >
              <ImagePlus size={15} aria-hidden="true" />
              <span>Image</span>
            </button>
            <input
              ref={fileRef}
              type="file"
              accept="image/*"
              hidden
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file) void uploadFile(file);
                e.target.value = "";
              }}
            />
            <label className="select-pill" title="Model">
              <Cpu size={14} aria-hidden="true" />
              <span className="sr-only">Model</span>
              <select value={value.model} onChange={(e) => onChange({ model: e.target.value })}>
                {config.models.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
              <ChevronDown size={14} aria-hidden="true" className="select-pill-caret" />
            </label>
            <button
              type="button"
              className={`btn btn-sm composer-btn ${toolsOpen ? "is-open" : ""}`}
              aria-expanded={toolsOpen}
              aria-controls="composer-tools"
              onClick={() => setToolsOpen(!toolsOpen)}
            >
              <Wrench size={15} aria-hidden="true" />
              <span>Tools</span>
              <span className="count-pill">{value.tools.length}</span>
            </button>
            <button
              type="button"
              className={`btn btn-sm composer-btn ${advancedOpen ? "is-open" : ""}`}
              aria-expanded={advancedOpen}
              aria-controls="composer-advanced"
              onClick={() => setAdvancedOpen(!advancedOpen)}
            >
              <SlidersHorizontal size={15} aria-hidden="true" />
              <span>Advanced</span>
              <span className="composer-btn-meta">
                {value.maxSteps} steps · {formatDuration(value.maxTime)}
              </span>
              {!usingDefaults && <span className="dot-indicator" aria-label="changed" />}
            </button>
          </div>
          <div className="composer-submit">
            <span id="composer-hint" className="composer-hint faint">
              {tooLong ? (
                <span className="text-danger">
                  {value.question.length.toLocaleString()} / {MAX_QUESTION.toLocaleString()} characters
                </span>
              ) : (
                <span title={`Budget: ${value.maxSteps} steps, ${formatDuration(value.maxTime)}`}>
                  <kbd>{isMac ? "⌘" : "Ctrl"}</kbd>
                  <kbd>Enter</kbd> to run
                </span>
              )}
            </span>
            <button
              type="submit"
              className="btn btn-primary composer-run"
              disabled={!canSubmit}
              title={noKey ? "An admin needs to add an OpenAI API key first" : undefined}
            >
              {submitting ? <span className="spinner" aria-hidden="true" /> : <ArrowUp size={16} aria-hidden="true" />}
              {submitting ? "Starting…" : "Run agents"}
            </button>
          </div>
        </div>

        {dragging && (
          <div className="composer-drop" aria-hidden="true">
            <Upload size={22} />
            Drop the image to attach it
          </div>
        )}
      </form>
      {submitError && (
        <div className="alert alert-danger composer-error" role="alert">
          <TriangleAlert size={16} aria-hidden="true" className="alert-icon" />
          <div className="spacer">{submitError}</div>
          <button type="button" className="btn btn-ghost btn-icon btn-sm" aria-label="Dismiss" onClick={onDismissError}>
            <X size={14} aria-hidden="true" />
          </button>
        </div>
      )}
      {lightbox.element}
    </>
  );
}
