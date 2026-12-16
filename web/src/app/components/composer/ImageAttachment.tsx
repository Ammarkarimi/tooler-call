import { X } from "lucide-react";
import { withToken } from "@shared/api";
import type { DraftImage } from "../../lib/draft";

function displayName(image: DraftImage): string {
  if (image.name) return image.name;
  if (image.id.startsWith("example-")) return `Example image (${image.id.replace(/^example-/, "")})`;
  return "Attached image";
}

export function ImageAttachment({
  image,
  uploading,
  onRemove,
  onOpen,
}: {
  image: DraftImage | null;
  uploading: { name: string; preview: string } | null;
  onRemove: () => void;
  onOpen: (src: string, alt: string) => void;
}) {
  if (uploading) {
    return (
      <div className="attachment" aria-busy="true">
        <div className="attachment-thumb attachment-uploading">
          <img src={uploading.preview} alt="" />
          <span className="attachment-overlay">
            <span className="spinner" aria-hidden="true" />
          </span>
        </div>
        <div className="attachment-meta">
          <span className="attachment-name">{uploading.name}</span>
          <span className="faint">Uploading…</span>
        </div>
      </div>
    );
  }
  if (!image) return null;
  const src = withToken(image.url);
  const name = displayName(image);
  return (
    <div className="attachment">
      <button type="button" className="attachment-thumb" onClick={() => onOpen(src, name)} aria-label={`Preview ${name}`}>
        <img src={src} alt="" />
      </button>
      <div className="attachment-meta">
        <span className="attachment-name" title={name}>
          {name}
        </span>
        <span className="faint">{image.width && image.height ? `${image.width} × ${image.height}` : "Image attached"}</span>
      </div>
      <button type="button" className="btn btn-ghost btn-icon btn-sm attachment-remove" aria-label="Remove image" title="Remove image" onClick={onRemove}>
        <X size={15} aria-hidden="true" />
      </button>
    </div>
  );
}
