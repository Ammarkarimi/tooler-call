import { Markdown } from "@shared/Markdown";

/** Agent output as Markdown (the shared renderer also tidies LaTeX math). */
export function RichText({ children, className }: { children: string | null | undefined; className?: string }) {
  return <Markdown className={className}>{children}</Markdown>;
}
