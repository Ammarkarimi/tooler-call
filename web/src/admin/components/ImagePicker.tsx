import { useRef, useState, type DragEvent } from "react";
import { ImagePlus, LoaderCircle, X } from "lucide-react";
import { api, withToken } from "@shared/api";
import type { Example } from "@shared/types";
import { errorMessage } from "../lib/errors";

export interface PickedImage {
  id: string;
  url: string;
  name: string;
}

interface ImagePickerProps {
  value: PickedImage | null;
  onChange: (value: PickedImage | null) => void;
  examples?: Example[];
  disabled?: boolean;
  compact?: boolean;
}

/** Choose an image for a run or a tool: upload one, or use a bundled example. */
export function ImagePicker({ value, onChange, examples = [], disabled, compact }: ImagePickerProps) {
  const input = useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const imageExamples = examples.filter((e) => e.image_id && e.image_url);
  // the same image can back several examples
  const uniqueExamples = imageExamples.filter((e, i) => imageExamples.findIndex((x) => x.image_id === e.image_id) === i);

  const upload = async (file: File) => {
    setError(null);
    if (file.size > 10 * 1024 * 1024) {
      setError("The image is larger than 10 MB.");
      return;
    }
    setUploading(true);
    try {
      const result = await api.upload(file);
      onChange({ id: result.id, url: result.url, name: result.filename });
    } catch (err) {
      setError(errorMessage(err, "Upload failed."));
    } finally {
      setUploading(false);
      if (input.current) input.current.value = "";
    }
  };

  const onDrop = (event: DragEvent) => {
    event.preventDefault();
    setDragging(false);
    const file = event.dataTransfer.files?.[0];
    if (file && !disabled) void upload(file);
  };

  if (value) {
    return (
      <div className="image-picked">
        <img src={withToken(value.url)} alt="" />
        <div className="image-picked-text">
          <div className="image-picked-name">{value.name}</div>
          <div className="faint small mono">{value.id}</div>
        </div>
        <button type="button" className="btn btn-ghost btn-icon btn-sm" onClick={() => onChange(null)} disabled={disabled} aria-label="Remove image">
          <X size={15} />
        </button>
      </div>
    );
  }

  return (
    <div className={compact ? "image-picker image-picker-compact" : "image-picker"}>
      <button
        type="button"
        className={dragging ? "dropzone dragging" : "dropzone"}
        onClick={() => input.current?.click()}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={onDrop}
        disabled={disabled || uploading}
      >
        {uploading ? <LoaderCircle size={18} className="spin" aria-hidden /> : <ImagePlus size={18} aria-hidden />}
        <span>
          {uploading ? "Uploading…" : <><strong>Upload an image</strong> <span className="muted">or drop it here</span></>}
        </span>
        <span className="faint small">PNG, JPEG, GIF, WEBP, BMP · max 10 MB</span>
      </button>
      <input
        ref={input}
        type="file"
        accept="image/png,image/jpeg,image/gif,image/webp,image/bmp"
        className="sr-only"
        tabIndex={-1}
        onChange={(e) => {
          const file = e.target.files?.[0];
          if (file) void upload(file);
        }}
      />
      {uniqueExamples.length > 0 && (
        <div className="image-examples">
          <span className="faint small">Examples</span>
          {uniqueExamples.map((ex) => (
            <button
              key={ex.image_id}
              type="button"
              className="image-example"
              disabled={disabled}
              onClick={() => onChange({ id: ex.image_id!, url: ex.image_url!, name: `${ex.title} (example)` })}
              title={`Use the example image from “${ex.title}”`}
            >
              <img src={withToken(ex.image_url)} alt={ex.title} />
            </button>
          ))}
        </div>
      )}
      {error && (
        <div className="field-error" role="alert">
          {error}
        </div>
      )}
    </div>
  );
}
