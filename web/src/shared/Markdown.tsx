import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { tidyMath } from "./mathText";

/** Renders agent output (answers are Markdown). Raw HTML is not rendered; LaTeX math
 *  is turned into readable plain text (see mathText.ts). */
export function Markdown({ children, className }: { children: string | null | undefined; className?: string }) {
  return (
    <div className={className ? `markdown ${className}` : "markdown"}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noreferrer noopener" />,
        }}
      >
        {tidyMath(children)}
      </ReactMarkdown>
    </div>
  );
}
