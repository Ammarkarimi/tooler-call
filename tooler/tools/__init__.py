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
| GitHub_Tool                           | GitHub API + OSV.dev (free) + OpenAI | new: repo audits and GitHub questions |
"""

from .base import BaseTool
from .generalist_solution_generator import Generalist_Solution_Generator_Tool
from .github import GitHub_Tool
from .python_code_generator import Python_Code_Generator_Tool
from .search import (ArXiv_Paper_Searcher_Tool, Nature_News_Fetcher_Tool, Pubmed_Search_Tool, URL_Text_Extractor_Tool,
                     Web_Search_Tool, Wikipedia_Knowledge_Searcher_Tool)
from .vision import Image_Captioner_Tool, Object_Detector_Tool, Relevant_Patch_Zoomer_Tool, Text_Detector_Tool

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
]

__all__ = ["BaseTool", "BUILTIN_TOOLS"] + [cls.__name__ for cls in BUILTIN_TOOLS]
