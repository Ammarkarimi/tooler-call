"""Planner agent (paper §2.3).

The planner has four roles, each implemented as its own agent:

* :class:`QueryAnalyzer`      - high-level plan: objectives, skills, relevant tools.
* :class:`ActionPredictor`    - low-level plan: next sub-goal, tool, and context.
* :class:`ContextVerifier`    - decides whether the trajectory can answer the query.
* :class:`SolutionSummarizer` - writes the final answer from the trajectory.

Prompts follow the official OctoTools implementation (MIT License,
Copyright (c) 2025 Pan Lu) so the behaviour matches the paper.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from ..conversation import Conversation
from ..formatters import MemoryVerification, NextStep, QueryAnalysis
from ..memory import Memory
from ..utils import build_input, get_image_info
from .base import Agent


class _PlannerRole(Agent):
    def __init__(self, llm_engine_name: Optional[str], available_tools: List[str],
                 toolbox_metadata: Dict[str, dict], verbose: bool = False) -> None:
        super().__init__(llm_engine_name, verbose)
        self.available_tools = available_tools
        self.toolbox_metadata = toolbox_metadata


# --------------------------------------------------------------------------- #
class QueryAnalyzer(_PlannerRole):
    role = "Query Analyzer"

    def run(self, question: str, image: Optional[str], conversation: Optional[Conversation] = None) -> str:
        image_info = get_image_info(image)
        query_prompt = f"""
Task: Analyze the given query with accompanying inputs and determine the skills and tools needed to address it effectively.

Available tools: {self.available_tools}

Metadata for the tools: {self.toolbox_metadata}

Image: {image_info}

Query: {question}

Instructions:
1. Carefully read and understand the query and any accompanying inputs.
2. Identify the main objectives or tasks within the query.
3. List the specific skills that would be necessary to address the query comprehensively.
4. Examine the available tools in the toolbox and determine which ones might relevant and useful for addressing the query. Make sure to consider the user metadata for each tool, including limitations and potential applications (if available).
5. Provide a brief explanation for each skill and tool you've identified, describing how it would contribute to answering the query.

Your response should include:
1. A concise summary of the query's main points and objectives, as well as content in any accompanying inputs.
2. A list of required skills, with a brief explanation for each.
3. A list of relevant tools from the toolbox, with a brief explanation of how each tool would be utilized and its potential limitations.
4. Any additional considerations that might be important for addressing the query effectively.

Please present your analysis in a clear, structured format.
"""
        analysis = self.llm_mm(build_input(query_prompt, image_info.get("image_path")), response_format=QueryAnalysis)
        analysis_text = str(analysis).strip()
        self.say(conversation, "Action Predictor", "analysis",
                 "Here is my read of the task and the plan of attack.\n\n" + analysis_text, step=0,
                 data={"query_analysis": analysis_text})
        return analysis_text


# --------------------------------------------------------------------------- #
class ActionPredictor(_PlannerRole):
    role = "Action Predictor"

    def run(self, question: str, image: Optional[str], query_analysis: str, memory: Memory, step_count: int,
            max_step_count: int, verifier_feedback: Optional[str] = None,
            conversation: Optional[Conversation] = None) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        next_step = self.generate_next_step(question, image, query_analysis, memory, step_count,
                                            max_step_count, verifier_feedback)
        context, sub_goal, tool_name = self.extract_context_subgoal_and_tool(next_step)
        justification = getattr(next_step, "justification", "") if isinstance(next_step, NextStep) else ""
        self.say(conversation, "Command Generator", "action",
                 f"Please use **{tool_name}** next.\n\nWhy: {justification}\n\nSub-goal: {sub_goal}\n\nContext: {context}",
                 step=step_count, data={"tool_name": tool_name, "sub_goal": sub_goal, "context": context,
                                        "justification": justification})
        return context, sub_goal, tool_name

    def generate_next_step(self, question: str, image: Optional[str], query_analysis: str, memory: Memory,
                           step_count: int, max_step_count: int, verifier_feedback: Optional[str] = None) -> Any:
        feedback_block = ""
        if verifier_feedback:
            feedback_block = f"\nFeedback from the Context Verifier after the previous step:\n{verifier_feedback}\n"
        prompt_generate_next_step = f"""
Task: Determine the optimal next step to address the given query based on the provided analysis, available tools, and previous steps taken.

Context:
Query: {question}
Image: {image}
Query Analysis: {query_analysis}

Available Tools:
{self.available_tools}

Tool Metadata:
{self.toolbox_metadata}

Previous Steps and Their Results:
{memory.get_actions()}
{feedback_block}
Current Step: {step_count} in {max_step_count} steps
Remaining Steps: {max_step_count - step_count}

Instructions:
1. Analyze the context thoroughly, including the query, its analysis, any image, available tools and their metadata, and previous steps taken.

2. Determine the most appropriate next step by considering:
   - Key objectives from the query analysis
   - Capabilities of available tools
   - Logical progression of problem-solving
   - Outcomes from previous steps
   - Current step count and remaining steps

3. Select ONE tool best suited for the next step, keeping in mind the limited number of remaining steps.

4. Formulate a specific, achievable sub-goal for the selected tool that maximizes progress towards answering the query.

Response Format:
Your response MUST follow this structure:
1. Justification: Explain your choice in detail.
2. Context, Sub-Goal, and Tool: Present the context, sub-goal, and the selected tool ONCE with the following format:

Context: <context>
Sub-Goal: <sub_goal>
Tool Name: <tool_name>

Where:
- <context> MUST include ALL necessary information for the tool to function, structured as follows:
  * Relevant data from previous steps
  * File names or paths created or used in previous steps (list EACH ONE individually)
  * Variable names and their values from previous steps' results
  * Any other context-specific information required by the tool
- <sub_goal> is a specific, achievable objective for the tool, based on its metadata and previous outcomes.
It MUST contain any involved data, file names, and variables from Previous Steps and Their Results that the tool can act upon.
- <tool_name> MUST be the exact name of a tool from the available tools list.

Rules:
- Select only ONE tool for this step.
- The sub-goal MUST directly address the query and be achievable by the selected tool.
- The Context section MUST include ALL necessary information for the tool to function, including ALL relevant file paths, data, and variables from previous steps.
- The tool name MUST exactly match one from the available tools list: {self.available_tools}.
- Avoid redundancy by considering previous steps and building on prior results.
- Your response MUST conclude with the Context, Sub-Goal, and Tool Name sections IN THIS ORDER, presented ONLY ONCE.
- Include NO content after these three sections.

Example (do not copy, use only as reference):
Justification: [Your detailed explanation here]
Context: Image path: "example/image.jpg", Previous detection results: [list of objects]
Sub-Goal: Detect and count the number of specific objects in the image "example/image.jpg"
Tool Name: Object_Detector_Tool

Remember: Your response MUST end with the Context, Sub-Goal, and Tool Name sections, with NO additional content afterwards.
"""
        return self.llm(prompt_generate_next_step, response_format=NextStep)

    def normalize_tool_name(self, tool_name: str) -> str:
        cleaned = (tool_name or "").strip().strip("`'\"*").strip()
        for tool in self.available_tools:
            if tool.lower() == cleaned.lower():
                return tool
        # Prefer the longest available name contained in the answer, so that
        # e.g. "Advanced_Object_Detector_Tool" does not resolve to "Object_Detector_Tool".
        matches = [tool for tool in self.available_tools if tool.lower() in cleaned.lower()]
        if matches:
            return max(matches, key=len)
        return "No matched tool given: " + cleaned

    def extract_context_subgoal_and_tool(self, response: Any) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        try:
            if isinstance(response, str):
                try:
                    response = NextStep(**json.loads(response))
                except Exception:
                    pass
            if isinstance(response, NextStep):
                context = response.context.strip()
                sub_goal = response.sub_goal.strip()
                tool_name = response.tool_name.strip()
            else:
                text = str(response).replace("**", "")
                pattern = r"Context:\s*(.*?)Sub-Goal:\s*(.*?)Tool Name:\s*(.*?)(?=\n\n|\Z)"
                context, sub_goal, tool_name = re.findall(pattern, text, re.DOTALL)[-1]
                context, sub_goal = context.strip(), sub_goal.strip()
            return context, sub_goal, self.normalize_tool_name(tool_name)
        except Exception as exc:
            if self.verbose:
                print(f"Error extracting context, sub-goal, and tool name: {exc}")
            return None, None, None


# --------------------------------------------------------------------------- #
class ContextVerifier(_PlannerRole):
    role = "Context Verifier"

    def run(self, question: str, image: Optional[str], query_analysis: str, memory: Memory, step: int = 0,
            conversation: Optional[Conversation] = None) -> Tuple[str, str]:
        response = self.verify(question, image, query_analysis, memory)
        analysis, conclusion = self.extract_conclusion(response)
        if conclusion == "STOP":
            recipient, opener = "Solution Summarizer", "We have enough to answer. Please write it up."
        else:
            recipient, opener = "Action Predictor", "Not done yet. Here is what is still missing."
        self.say(conversation, recipient, "verification", f"{opener}\n\n{analysis}\n\nConclusion: {conclusion}",
                 step=step, data={"conclusion": conclusion, "analysis": analysis})
        return analysis, conclusion

    def verify(self, question: str, image: Optional[str], query_analysis: str, memory: Memory) -> Any:
        image_info = get_image_info(image)
        prompt_memory_verification = f"""
Task: Thoroughly evaluate the completeness and accuracy of the memory for fulfilling the given query, considering the potential need for additional tool usage.

Context:
Query: {question}
Image: {image_info}
Available Tools: {self.available_tools}
Toolbox Metadata: {self.toolbox_metadata}
Initial Analysis: {query_analysis}
Memory (tools used and results): {memory.get_actions()}

Detailed Instructions:
1. Carefully analyze the query, initial analysis, and image (if provided):
   - Identify the main objectives of the query.
   - Note any specific requirements or constraints mentioned.
   - If an image is provided, consider its relevance and what information it contributes.

2. Review the available tools and their metadata:
   - Understand the capabilities and limitations and best practices of each tool.
   - Consider how each tool might be applicable to the query.

3. Examine the memory content in detail:
   - Review each tool used and its execution results.
   - Assess how well each tool's output contributes to answering the query.

4. Critical Evaluation (address each point explicitly):
   a) Completeness: Does the memory fully address all aspects of the query?
      - Identify any parts of the query that remain unanswered.
      - Consider if all relevant information has been extracted from the image (if applicable).

   b) Unused Tools: Are there any unused tools that could provide additional relevant information?
      - Specify which unused tools might be helpful and why.

   c) Inconsistencies: Are there any contradictions or conflicts in the information provided?
      - If yes, explain the inconsistencies and suggest how they might be resolved.

   d) Verification Needs: Is there any information that requires further verification due to tool limitations?
      - Identify specific pieces of information that need verification and explain why.

   e) Ambiguities: Are there any unclear or ambiguous results that could be clarified by using another tool?
      - Point out specific ambiguities and suggest which tools could help clarify them.

   f) Deliverables: Does the query ask for something only a tool can make, such as an image, a diagram, a chart, a file or the output of running code?
      - If a step in the memory has not made it yet, the memory is incomplete: name the tool that makes it and answer CONTINUE. The final answer is written as text and cannot make it.

   g) Repetition: Did the last steps call the same tool with the same or nearly the same input and get the same result?
      - Calling it again will not add anything: do not suggest it again.

5. Final Determination:
   Based on your thorough analysis, decide if the memory is complete and accurate enough to generate the final output, or if additional tool usage is necessary.
   - Answer STOP once every part of the query is covered by a result in the memory, every deliverable from f) has been made, and no available tool would add something new.
   - Do not answer CONTINUE only to run the same tool again on something it already answered, or to repeat a call from g). Asking a different tool to confirm a result that one tool can easily get wrong, such as a count or a detection, is still worth a step.

Response Format:

If the memory is complete, accurate, AND verified:
Explanation:
<Provide a detailed explanation of why the memory is sufficient. Reference specific information from the memory and explain its relevance to each aspect of the task. Address how each main point of the query has been satisfied.>

Conclusion: STOP

If the memory is incomplete, insufficient, or requires further verification:
Explanation:
<Explain in detail why the memory is incomplete. Identify specific information gaps or unaddressed aspects of the query. Suggest which additional tools could be used, how they might contribute, and why their input is necessary for a comprehensive response.>

Conclusion: CONTINUE

IMPORTANT: Your response MUST end with either 'Conclusion: STOP' or 'Conclusion: CONTINUE' and nothing else. Ensure your explanation thoroughly justifies this conclusion.
"""
        return self.llm_mm(build_input(prompt_memory_verification, image_info.get("image_path")),
                           response_format=MemoryVerification)

    @staticmethod
    def extract_conclusion(response: Any) -> Tuple[str, str]:
        if isinstance(response, str):
            try:
                response = MemoryVerification(**json.loads(response))
            except Exception:
                pass
        if isinstance(response, MemoryVerification):
            return response.analysis, ("STOP" if response.stop_signal else "CONTINUE")
        text = str(response)
        matches = list(re.finditer(r"conclusion\**:?\s*\**\s*(\w+)", text, re.IGNORECASE | re.DOTALL))
        if matches:
            conclusion = matches[-1].group(1).upper()
            if conclusion in ("STOP", "CONTINUE"):
                return text, conclusion
        lowered = text.lower()
        if "stop" in lowered:
            return text, "STOP"
        return text, "CONTINUE"


# --------------------------------------------------------------------------- #
class SolutionSummarizer(_PlannerRole):
    role = "Solution Summarizer"

    def final_output(self, question: str, image: Optional[str], memory: Memory,
                     conversation: Optional[Conversation] = None, step: int = 0) -> str:
        image_info = get_image_info(image)
        prompt_generate_final_output = f"""
Task: Generate the final output based on the query, image, and tools used in the process.

Context:
Query: {question}
Image: {image_info}
Actions Taken:
{memory.get_actions()}

Instructions:
1. Review the query, image, and all actions taken during the process.
2. Consider the results obtained from each tool execution.
3. Incorporate the relevant information from the memory to generate the step-by-step final output.
4. The final output should be consistent and coherent using the results from the tools.

Output Structure:
Your response should be well-organized and include the following sections:

1. Summary:
   - Provide a brief overview of the query and the main findings.

2. Detailed Analysis:
   - Break down the process of answering the query step-by-step.
   - For each step, mention the tool used, its purpose, and the key results obtained.
   - Explain how each step contributed to addressing the query.

3. Key Findings:
   - List the most important discoveries or insights gained from the analysis.
   - Highlight any unexpected or particularly interesting results.

4. Answer to the Query:
   - Directly address the original question with a clear and concise answer.
   - If the query has multiple parts, ensure each part is answered separately.

5. Additional Insights (if applicable):
   - Provide any relevant information or insights that go beyond the direct answer to the query.
   - Discuss any limitations or areas of uncertainty in the analysis.

6. Conclusion:
   - Summarize the main points and reinforce the answer to the query.
   - If appropriate, suggest potential next steps or areas for further investigation.
"""
        output = self.llm_mm(build_input(prompt_generate_final_output, image_info.get("image_path")))
        self.say(conversation, "User", "final_output", str(output), step=step)
        return output

    def direct_output(self, question: str, image: Optional[str], query_analysis: str, memory: Memory,
                      conversation: Optional[Conversation] = None, step: int = 0) -> str:
        image_info = get_image_info(image)
        prompt_generate_direct_output = f"""
Context:
Query: {question}
Image: {image_info}
Initial Analysis:
{query_analysis}
Actions Taken:
{memory.get_actions()}

Please generate the concise output based on the query, image information, initial analysis, and actions taken. Break down the process into clear, logical, and conherent steps. Conclude with a precise and direct answer to the query.

Answer:
"""
        output = self.llm_mm(build_input(prompt_generate_direct_output, image_info.get("image_path")))
        self.say(conversation, "User", "direct_output", str(output), step=step)
        return output


# --------------------------------------------------------------------------- #
class Planner:
    """The planner agent: groups its four roles and the zero-shot base response."""

    def __init__(self, llm_engine_name: Optional[str], toolbox_metadata: Dict[str, dict],
                 available_tools: List[str], verbose: bool = False) -> None:
        self.llm_engine_name = llm_engine_name
        self.toolbox_metadata = toolbox_metadata
        self.available_tools = available_tools
        self.verbose = verbose
        args = (llm_engine_name, available_tools, toolbox_metadata, verbose)
        self.query_analyzer = QueryAnalyzer(*args)
        self.action_predictor = ActionPredictor(*args)
        self.context_verifier = ContextVerifier(*args)
        self.solution_summarizer = SolutionSummarizer(*args)

    def restricted(self, tool_names: List[str]) -> "Planner":
        """A planner whose prompts list only ``tool_names`` (the tool router's shortlist for one query)."""
        names = [name for name in tool_names if name in self.toolbox_metadata]
        return Planner(self.llm_engine_name, {name: self.toolbox_metadata[name] for name in names}, names,
                       verbose=self.verbose)

    def generate_base_response(self, question: str, image: Optional[str], max_tokens: int = 4000) -> str:
        """Zero-shot answer from the base LLM (the paper's GPT-4o baseline)."""
        return self.query_analyzer.llm_mm(build_input(question, image), max_tokens=max_tokens)
