"""Trajectory memory: the context s_0..s_T that the agents read and extend."""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Union


class Memory:
    """Stores every action (tool, sub-goal, command, result) taken for one query."""

    FILE_TYPES = {
        "image": [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"],
        "text": [".txt", ".md"],
        "document": [".pdf", ".doc", ".docx"],
        "code": [".py", ".js", ".java", ".cpp", ".h"],
        "data": [".json", ".csv", ".xml"],
        "spreadsheet": [".xlsx", ".xls"],
        "presentation": [".ppt", ".pptx"],
    }
    FILE_TYPE_DESCRIPTIONS = {
        "image": "An image file ({ext} format) provided as context for the query",
        "text": "A text file ({ext} format) containing additional information related to the query",
        "document": "A document ({ext} format) with content relevant to the query",
        "code": "A source code file ({ext} format) potentially related to the query",
        "data": "A data file ({ext} format) containing structured data pertinent to the query",
        "spreadsheet": "A spreadsheet file ({ext} format) with tabular data relevant to the query",
        "presentation": "A presentation file ({ext} format) with slides related to the query",
    }

    def __init__(self) -> None:
        self.query: Optional[str] = None
        self.files: List[Dict[str, str]] = []
        self.actions: Dict[str, Dict[str, Any]] = {}

    def set_query(self, query: str) -> None:
        if not isinstance(query, str):
            raise TypeError("Query must be a string")
        self.query = query

    def _default_description(self, file_name: str) -> str:
        ext = os.path.splitext(file_name)[1].lower()
        for file_type, extensions in self.FILE_TYPES.items():
            if ext in extensions:
                return self.FILE_TYPE_DESCRIPTIONS[file_type].format(ext=ext[1:])
        return f"A file with {ext[1:]} extension, provided as context for the query"

    def add_file(self, file_name: Union[str, List[str]], description: Union[str, List[str], None] = None) -> None:
        names = [file_name] if isinstance(file_name, str) else list(file_name)
        if description is None:
            descriptions = [self._default_description(n) for n in names]
        elif isinstance(description, str):
            descriptions = [description]
        else:
            descriptions = list(description)
        if len(names) != len(descriptions):
            raise ValueError("The number of files and descriptions must match.")
        for name, desc in zip(names, descriptions):
            self.files.append({"file_name": name, "description": desc})

    def add_action(self, step_count: int, tool_name: Optional[str], sub_goal: Optional[str],
                   command: Optional[str], result: Any) -> None:
        self.actions[f"Action Step {step_count}"] = {
            "tool_name": tool_name,
            "sub_goal": sub_goal,
            "command": command,
            "result": result,
        }

    def get_query(self) -> Optional[str]:
        return self.query

    def get_files(self) -> List[Dict[str, str]]:
        return self.files

    def get_actions(self) -> Dict[str, Dict[str, Any]]:
        return self.actions
