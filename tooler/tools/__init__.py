"""Built-in tool cards.

| Tool                                  | Backend                         | Same as official? |
|---------------------------------------|---------------------------------|-------------------|
| Generalist_Solution_Generator_Tool    | OpenAI                          | yes               |
| Python_Code_Generator_Tool            | OpenAI + local process or OpenAI sandbox | yes (safer run) |
| Image_Captioner_Tool                  | OpenAI vision                   | yes               |
| Relevant_Patch_Zoomer_Tool            | OpenAI vision + Pillow          | yes               |
| Text_Detector_Tool                    | OpenAI vision                   | replaces EasyOCR  |
| Object_Detector_Tool                  | OpenAI vision + Pillow          | replaces Grounding DINO |
| Web_Search_Tool                       | OpenAI web search               | replaces Google_Search_Tool |
| Wikipedia_Knowledge_Searcher_Tool     | Wikipedia API (free)            | yes               |
| ArXiv_Paper_Searcher_Tool             | arXiv API (free)                | yes               |
| Pubmed_Search_Tool                    | NCBI E-utilities (free)         | yes               |
| Nature_News_Fetcher_Tool              | nature.com (free)               | yes               |
| URL_Text_Extractor_Tool               | HTTP fetch (free)               | yes               |
| GitHub_Tool                           | GitHub API + OSV.dev (free) + OpenAI | new: repo audits, PR reviews, GitHub questions |
| Code_Runner_Tool                      | OpenAI code interpreter sandbox | new: run/test code in 7 languages |
| Package_Intelligence_Tool             | deps.dev + OSV.dev + endoflife.date (free) | new |
| Static_Analysis_Tool                  | Ruff (local, reads code only)   | new: bug and security lint |
| StackOverflow_Search_Tool             | Stack Exchange API (free)       | new |
| Diagram_Generator_Tool                | OpenAI + Kroki (free) / sandbox Graphviz | new |

The software engineering tools (the last five) are opt-in (``load_with_all = False``): runs use them when they are
picked, or when the admin turns them on by default.
"""

from .base import BaseTool
from .code_runner import Code_Runner_Tool
from .diagram import Diagram_Generator_Tool
from .generalist_solution_generator import Generalist_Solution_Generator_Tool
from .github import GitHub_Tool
from .packages import Package_Intelligence_Tool
from .python_code_generator import Python_Code_Generator_Tool
from .stackoverflow import StackOverflow_Search_Tool
from .static_analysis import Static_Analysis_Tool
from .search import (ArXiv_Paper_Searcher_Tool, Nature_News_Fetcher_Tool, Pubmed_Search_Tool, URL_Text_Extractor_Tool,
                     Web_Search_Tool, Wikipedia_Knowledge_Searcher_Tool)
from .vision import Image_Captioner_Tool, Object_Detector_Tool, Relevant_Patch_Zoomer_Tool, Text_Detector_Tool
from .extra import EXTRA_TOOLS

BUILTIN_TOOLS = [
    Generalist_Solution_Generator_Tool,
    Python_Code_Generator_Tool,
    Image_Captioner_Tool,
    Relevant_Patch_Zoomer_Tool,
    Text_Detector_Tool,
    Object_Detector_Tool,
    Web_Search_Tool,
    Wikipedia_Knowledge_Searcher_Tool,
    ArXiv_Paper_Searcher_Tool,
    Pubmed_Search_Tool,
    Nature_News_Fetcher_Tool,
    URL_Text_Extractor_Tool,
    GitHub_Tool,
    Code_Runner_Tool,
    Package_Intelligence_Tool,
    Static_Analysis_Tool,
    StackOverflow_Search_Tool,
    Diagram_Generator_Tool,
]
CORE_TOOLS = list(BUILTIN_TOOLS)
BUILTIN_TOOLS += [cls for cls in EXTRA_TOOLS if cls.__name__ not in {c.__name__ for c in CORE_TOOLS}]

__all__ = ["BaseTool", "BUILTIN_TOOLS", "CORE_TOOLS", "EXTRA_TOOLS"] + [cls.__name__ for cls in CORE_TOOLS]
