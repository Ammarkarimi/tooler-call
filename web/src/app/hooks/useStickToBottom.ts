// Follow new chat messages while the reader is at the bottom of the conversation;
// otherwise count unseen messages so a "Jump to latest" button can be shown.

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

const THRESHOLD = 160; // px from the end of the chat that still counts as "at the bottom"

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** `count`: number of messages (for the unseen badge); `trigger`: anything else that grows the chat (e.g. the typing row). */
export function useStickToBottom(count: number, trigger: unknown, enabled: boolean) {
  const endRef = useRef<HTMLDivElement>(null);
  const atBottom = useRef(false);
  const programmaticUntil = useRef(0);
  const lastCount = useRef(count);
  const [unseen, setUnseen] = useState(0);
  const [showJump, setShowJump] = useState(false);

  const measure = useCallback(() => {
    const end = endRef.current;
    if (!end) return false;
    const rect = end.getBoundingClientRect();
    return rect.top - window.innerHeight <= THRESHOLD;
  }, []);

  useEffect(() => {
    const onScroll = () => {
      if (Date.now() < programmaticUntil.current) return;
      const bottom = measure();
      atBottom.current = bottom;
      if (bottom) {
        setUnseen(0);
        setShowJump(false);
      }
    };
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onScroll);
    return () => {
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onScroll);
    };
  }, [measure]);

  const scrollToEnd = useCallback((smooth = true) => {
    const end = endRef.current;
    if (!end) return;
    programmaticUntil.current = Date.now() + 700;
    atBottom.current = true;
    end.scrollIntoView({ block: "end", behavior: smooth && !prefersReducedMotion() ? "smooth" : "auto" });
    setUnseen(0);
    setShowJump(false);
  }, []);

  // React to new content after it is in the DOM (before paint).
  useLayoutEffect(() => {
    const added = count - lastCount.current;
    lastCount.current = count;
    if (!enabled) return;
    if (atBottom.current) {
      if (added > 0 || trigger) scrollToEnd(true);
    } else if (added > 0) {
      setUnseen((n) => n + added);
      setShowJump(true);
    }
  }, [count, trigger, enabled, scrollToEnd]);

  return { endRef, unseen, showJump, scrollToEnd };
}
