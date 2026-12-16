import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

/** Renders agent output (answers are Markdown). Raw HTML is not rendered. */
export function Markdown({ children, className }: { children: string | null | undefined; className?: string }) {
  return (
    <div className={className ? `markdown ${className}` : "markdown"}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noreferrer noopener" />,
        }}
      >
        {children ?? ""}
      </ReactMarkdown>
    </div>
  );
}
