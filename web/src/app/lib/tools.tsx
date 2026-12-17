// Display helpers for tool names and icons.

import {
  BookOpen,
  Box,
  Brain,
  Bug,
  CodeXml,
  FolderGit2,
  Globe,
  GraduationCap,
  Image as ImageIcon,
  Link as LinkIcon,
  MessagesSquare,
  Newspaper,
  Package,
  ScanEye,
  ScanText,
  Search,
  Stethoscope,
  Terminal,
  Workflow,
  Wrench,
  ZoomIn,
  type LucideIcon,
} from "lucide-react";

const NAME_FIXES: Record<string, string> = {
  Pubmed: "PubMed",
  Arxiv: "arXiv",
  ArXiv: "arXiv",
  Url: "URL",
  StackOverflow: "Stack Overflow",
};

/** "Wikipedia_Knowledge_Searcher_Tool" → "Wikipedia Knowledge Searcher". */
export function prettyToolName(name: string | null | undefined): string {
  if (!name) return "Unknown tool";
  return name
    .replace(/_Tool$/, "")
    .split("_")
    .filter(Boolean)
    .map((word) => NAME_FIXES[word] ?? word)
    .join(" ");
}

const ICONS: Record<string, LucideIcon> = {
  Generalist_Solution_Generator_Tool: Brain,
  Python_Code_Generator_Tool: CodeXml,
  Image_Captioner_Tool: ImageIcon,
  Relevant_Patch_Zoomer_Tool: ZoomIn,
  Text_Detector_Tool: ScanText,
  Object_Detector_Tool: ScanEye,
  Advanced_Object_Detector_Tool: Box,
  Web_Search_Tool: Globe,
  Wikipedia_Knowledge_Searcher_Tool: BookOpen,
  ArXiv_Paper_Searcher_Tool: GraduationCap,
  Pubmed_Search_Tool: Stethoscope,
  Nature_News_Fetcher_Tool: Newspaper,
  URL_Text_Extractor_Tool: LinkIcon,
  GitHub_Tool: FolderGit2,
  Code_Runner_Tool: Terminal,
  Package_Intelligence_Tool: Package,
  Static_Analysis_Tool: Bug,
  StackOverflow_Search_Tool: MessagesSquare,
  Diagram_Generator_Tool: Workflow,
};

export function toolIcon(name: string | null | undefined): LucideIcon {
  if (!name) return Wrench;
  const known = ICONS[name];
  if (known) return known;
  const lower = name.toLowerCase();
  if (lower.includes("search")) return Search;
  if (lower.includes("image") || lower.includes("vision")) return ImageIcon;
  if (lower.includes("code") || lower.includes("python")) return CodeXml;
  return Wrench;
}

export function ToolIcon({ name, size = 14 }: { name: string | null | undefined; size?: number }) {
  const Icon = toolIcon(name);
  return <Icon size={size} aria-hidden="true" strokeWidth={2} />;
}

/** Split a tool-card input description such as "str - The path to the image." into type + text. */
export function splitInputType(spec: string): { type: string; description: string } {
  const match = spec.match(/^\s*([\w[\]., |]+?)\s+-\s+([\s\S]*)$/);
  if (match) return { type: match[1], description: match[2] };
  return { type: "", description: spec };
}

/** Label for a user_metadata key such as "best_practices" → "Best practices". */
export function prettyKey(key: string): string {
  const text = key.replace(/_/g, " ").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
}
