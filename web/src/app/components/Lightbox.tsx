import { ChevronLeft, ChevronRight, ExternalLink, X } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

export interface LightboxImage {
  src: string;
  alt: string;
  caption?: string;
}

export function Lightbox({
  images,
  index,
  onClose,
  onIndexChange,
}: {
  images: LightboxImage[];
  index: number;
  onClose: () => void;
  onIndexChange: (index: number) => void;
}) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const image = images[index];
  const many = images.length > 1;

  const go = useCallback(
    (delta: number) => onIndexChange((index + delta + images.length) % images.length),
    [index, images.length, onIndexChange],
  );

  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    closeRef.current?.focus();
    const { overflow } = document.body.style;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = overflow;
      previous?.focus?.();
    };
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
      else if (event.key === "ArrowRight" && many) go(1);
      else if (event.key === "ArrowLeft" && many) go(-1);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, go, many]);

  if (!image) return null;

  return createPortal(
    <div className="lightbox" role="dialog" aria-modal="true" aria-label={image.alt} onClick={onClose}>
      <div className="lightbox-bar" onClick={(e) => e.stopPropagation()}>
        <span className="lightbox-caption">
          {image.caption ?? image.alt}
          {many && (
            <span className="lightbox-count">
              {index + 1} / {images.length}
            </span>
          )}
        </span>
        <a className="btn btn-ghost btn-icon lightbox-btn" href={image.src} target="_blank" rel="noreferrer" aria-label="Open image in a new tab" title="Open in new tab">
          <ExternalLink size={18} aria-hidden="true" />
        </a>
        <button ref={closeRef} type="button" className="btn btn-ghost btn-icon lightbox-btn" onClick={onClose} aria-label="Close">
          <X size={20} aria-hidden="true" />
        </button>
      </div>
      <figure className="lightbox-figure" onClick={(e) => e.stopPropagation()}>
        <img src={image.src} alt={image.alt} />
      </figure>
      {many && (
        <>
          <button
            type="button"
            className="lightbox-nav lightbox-prev"
            onClick={(e) => {
              e.stopPropagation();
              go(-1);
            }}
            aria-label="Previous image"
          >
            <ChevronLeft size={24} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="lightbox-nav lightbox-next"
            onClick={(e) => {
              e.stopPropagation();
              go(1);
            }}
            aria-label="Next image"
          >
            <ChevronRight size={24} aria-hidden="true" />
          </button>
        </>
      )}
    </div>,
    document.body,
  );
}

/** Hook-style helper: `const lb = useLightbox(); lb.open(images, i); {lb.element}` */
export function useLightbox(): { open: (images: LightboxImage[], index?: number) => void; element: ReactNode } {
  const [state, setState] = useState<{ images: LightboxImage[]; index: number } | null>(null);
  const open = useCallback((images: LightboxImage[], index = 0) => setState({ images, index }), []);
  const close = useCallback(() => setState(null), []);
  const setIndex = useCallback((index: number) => setState((s) => (s ? { ...s, index } : s)), []);
  const element = state ? <Lightbox images={state.images} index={state.index} onClose={close} onIndexChange={setIndex} /> : null;
  return { open, element };
}
