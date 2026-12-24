"""Vision tools backed by the OpenAI multimodal model.

* Image_Captioner_Tool and Relevant_Patch_Zoomer_Tool match the official tools.
* Text_Detector_Tool and Object_Detector_Tool keep the official names and
  inputs, but the official versions run EasyOCR and Grounding DINO locally
  (PyTorch). With only an OpenAI key, these versions ask the vision model for
  text and bounding boxes instead. Boxes are approximate, and the tool cards
  say so, so the planner can weigh them accordingly.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from PIL import Image
from pydantic import BaseModel

from ..engine import create_llm_engine
from .base import BaseTool


def _read_image(image: str) -> bytes:
    with open(image, "rb") as handle:
        return handle.read()


def _to_pixels(box: List[float], width: int, height: int) -> List[int]:
    """Convert a [x1, y1, x2, y2] box on a 0-1000 grid to clamped pixel coordinates."""
    x1, y1, x2, y2 = (float(v) for v in box[:4])
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    return [max(0, min(width, round(x1 / 1000 * width))), max(0, min(height, round(y1 / 1000 * height))),
            max(0, min(width, round(x2 / 1000 * width))), max(0, min(height, round(y2 / 1000 * height)))]


# --------------------------------------------------------------------------- #
class Image_Captioner_Tool(BaseTool):
    tool_category = "Vision"
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Image_Captioner_Tool",
            tool_description="A tool that generates captions for images using OpenAI's multimodal model.",
            tool_version="1.0.0",
            input_types={
                "image": "str - The path to the image file.",
                "prompt": "str - The prompt to guide the image captioning (default: 'Describe this image in detail.').",
            },
            output_type="str - The generated caption for the image.",
            demo_commands=[
                {"command": 'execution = tool.execute(image="path/to/image.png")',
                 "description": "Generate a caption for an image using the default prompt and model."},
                {"command": 'execution = tool.execute(image="path/to/image.png", prompt="Explain the mood of this scene.")',
                 "description": "Generate a caption focusing on the mood using a specific prompt and model."},
            ],
            user_metadata={
                "limitation": "The Image_Captioner_Tool provides general image descriptions but has limitations: 1) May make mistakes in complex scenes, counting, attribute detection, and understanding object relationships. 2) Might not generate comprehensive captions, especially for images with multiple objects or abstract concepts. 3) Performance varies with image complexity. 4) Struggles with culturally specific or domain-specific content. 5) May overlook details or misinterpret object relationships. For precise descriptions, consider: using it with other tools for context/verification, as an initial step before refinement, or in multi-step processes for ambiguity resolution. Verify critical information with specialized tools or human expertise when necessary."
            },
            model_string=model_string,
        )

    def execute(self, image: str, prompt: str = "Describe this image in detail.") -> str:
        if not image or not os.path.isfile(image):
            return "Error: Invalid image file path."
        return create_llm_engine(self.model_string, is_multimodal=True)([prompt, _read_image(image)])


# --------------------------------------------------------------------------- #
class PatchZoomerResponse(BaseModel):
    analysis: str
    patch: List[str]


class Relevant_Patch_Zoomer_Tool(BaseTool):
    tool_category = "Vision"
    require_llm_engine = True
    MATCHING = {"A": "top-left", "B": "top-right", "C": "bottom-left", "D": "bottom-right", "E": "center"}

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Relevant_Patch_Zoomer_Tool",
            tool_description="A tool that analyzes an image, divides it into 5 regions (4 quarters + center), and identifies the most relevant patches based on a question. The returned patches are zoomed in by a factor of 2.",
            tool_version="1.0.0",
            input_types={
                "image": "str - The path to the image file.",
                "question": "str - The question about the image content.",
            },
            output_type="dict - Contains analysis text and list of saved zoomed patch paths.",
            demo_commands=[
                {"command": 'execution = tool.execute(image="path/to/image.jpg", question="What is the color of the car?")',
                 "description": "Analyze image and return relevant zoomed patches that show the car's color."},
            ],
            user_metadata={
                "best_practices": [
                    "It might be helpful to zoom in on the image first to get a better look at the object(s).",
                    "It might be helpful if the question requires a close-up view of the object(s), symbols, texts, etc.",
                    "The tool should be used to provide a high-level analysis first, and then use other tools for fine-grained analysis. For example, you can use Relevant_Patch_Zoomer_Tool first to get a zoomed patch of specific objects, and then use Image_Captioner_Tool to describe the objects in detail.",
                ]
            },
            model_string=model_string,
        )

    def _save_patch(self, image_path: str, patch: str, save_path: str, zoom_factor: int = 2) -> str:
        """Crop one of the five regions (with 10% margins), enlarge it, and save it."""
        with Image.open(image_path) as img:
            img = img.convert("RGB")
            width, height = img.size
            qh, qw = height // 2, width // 2
            mh, mw = int(qh * 0.1), int(qw * 0.1)
            coords = {
                "A": (0, 0, min(width, qw + mw), min(height, qh + mh)),
                "B": (max(0, qw - mw), 0, width, min(height, qh + mh)),
                "C": (0, max(0, qh - mh), min(width, qw + mw), height),
                "D": (max(0, qw - mw), max(0, qh - mh), width, height),
                "E": (max(0, qw // 2 - mw), max(0, qh // 2 - mh), min(width, qw // 2 + qw + mw),
                      min(height, qh // 2 + qh + mh)),
            }
            crop = img.crop(coords[patch])
            crop = crop.resize((crop.width * zoom_factor, crop.height * zoom_factor), Image.BILINEAR)
            os.makedirs(os.path.dirname(save_path), exist_ok=True)
            crop.save(save_path)
        return save_path

    def execute(self, image: str, question: str, zoom_factor: int = 2) -> Any:
        if not image or not os.path.isfile(image):
            return "Error: Invalid image file path."
        prompt = f"""
Analyze this image to identify the most relevant region(s) for answering the question:

Question: {question}

The image is divided into 5 regions:
- (A) Top-left quarter
- (B) Top-right quarter
- (C) Bottom-left quarter
- (D) Bottom-right quarter
- (E) Center region (1/4 size, overlapping middle section)

Instructions:
1. First describe what you see in each of the five regions.
2. Then select the most relevant region(s) to answer the question.
3. Choose only the minimum necessary regions - avoid selecting redundant areas that show the same content. For example, if one patch contains the entire object(s), do not select another patch that only shows a part of the same object(s).


Response format:
<analysis>: Describe the image and five patches first. Then analyze the question and select the most relevant patch or list of patches.
<patch>: List of letters (A-E)
"""
        response = create_llm_engine(self.model_string, is_multimodal=True)([prompt, _read_image(image)],
                                                                            response_format=PatchZoomerResponse)
        if not isinstance(response, PatchZoomerResponse):
            return {"error": "The model did not return a patch selection.", "raw_response": str(response)[:2000]}
        name = os.path.splitext(os.path.basename(image))[0]
        patches = []
        for letter in response.patch:
            letter = letter.strip().strip("()").upper()[:1]
            if letter not in self.MATCHING:
                continue
            region = self.MATCHING[letter]
            save_path = os.path.abspath(os.path.join(self.ensure_output_dir(),
                                                     f"{name}_{region}_zoomed_{zoom_factor}x.png"))
            self._save_patch(image, letter, save_path, zoom_factor)
            patches.append({"path": save_path, "description": f"The {region} region of the image: {image}."})
        return {"analysis": response.analysis, "patches": patches}


# --------------------------------------------------------------------------- #
class TextBlock(BaseModel):
    text: str
    box_2d: List[float]


class TextDetection(BaseModel):
    blocks: List[TextBlock]


class Text_Detector_Tool(BaseTool):
    tool_category = "Vision"
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Text_Detector_Tool",
            tool_description="A tool that detects text in an image (OCR) using OpenAI's multimodal model, returning each text block with an approximate bounding box.",
            tool_version="1.0.0",
            input_types={
                "image": "str - The path to the image file.",
                "languages": "list - A list of language codes expected in the image (default: ['en']).",
                "detail": "int - The level of detail in the output. Set to 0 for text only, 1 for text with approximate pixel boxes (default: 1).",
            },
            output_type="list - A list of detected text blocks: [box, text] pairs when detail=1, or strings when detail=0.",
            demo_commands=[
                {"command": 'execution = tool.execute(image="path/to/image.png", languages=["en"])',
                 "description": "Detect text in an image using the default language (English)."},
                {"command": 'execution = tool.execute(image="path/to/image.png", languages=["en", "de"])',
                 "description": "Detect text in an image using multiple languages (English and German)."},
                {"command": 'execution = tool.execute(image="path/to/image.png", languages=["en"], detail=0)',
                 "description": "Detect text in an image with simpler output (text without coordinates)."},
            ],
            user_metadata={
                "limitation": "Text is read by a vision-language model, not a dedicated OCR engine: bounding boxes are approximate, very small or dense text may be misread or skipped, and no per-block confidence score is available.",
                "frequently_used_language": {"ch_sim": "Simplified Chinese", "ch_tra": "Traditional Chinese", "de": "German",
                                             "en": "English", "es": "Spanish", "fr": "French", "hi": "Hindi", "ja": "Japanese"},
            },
            model_string=model_string,
        )

    def execute(self, image: str, languages: Optional[List[str]] = None, detail: int = 1) -> Any:
        if not image or not os.path.isfile(image):
            return "Error: Invalid image file path."
        languages = languages or ["en"]
        prompt = (
            "Transcribe all text visible in this image, as an OCR engine would. Return one block per line or "
            "label, in reading order, copying the text exactly (keep numbers, symbols and capitalization). "
            f"Expected languages: {', '.join(languages)}. For each block give box_2d as [x1, y1, x2, y2] on a "
            "0-1000 grid relative to the image width and height (0,0 = top-left). If there is no text, return "
            "an empty list."
        )
        response = create_llm_engine(self.model_string, is_multimodal=True)([prompt, _read_image(image)],
                                                                            response_format=TextDetection)
        if not isinstance(response, TextDetection):
            return {"error": "The model did not return text blocks.", "raw_response": str(response)[:2000]}
        if int(detail) == 0:
            return [block.text for block in response.blocks]
        with Image.open(image) as img:
            width, height = img.size
        output = []
        for block in response.blocks:
            box = _to_pixels(block.box_2d, width, height) if len(block.box_2d) >= 4 else None
            corners = [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]] if box else None
            output.append([corners, block.text])
        return output


# --------------------------------------------------------------------------- #
class Detection(BaseModel):
    label: str
    confidence: float
    box_2d: List[float]


class DetectionList(BaseModel):
    detections: List[Detection]


class Object_Detector_Tool(BaseTool):
    tool_category = "Vision"
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Object_Detector_Tool",
            tool_description="A tool that detects objects in an image using OpenAI's multimodal model and saves individual object images with empty padding.",
            tool_version="1.0.0",
            input_types={
                "image": "str - The path to the image file.",
                "labels": "list - A list of object labels to detect.",
                "threshold": "float - The confidence threshold for detection (default: 0.35).",
                "padding": "int - The number of pixels to add as empty padding around detected objects (default: 20).",
            },
            output_type="list - A list of detected objects with their scores, bounding boxes, and saved image paths.",
            demo_commands=[
                {"command": 'execution = tool.execute(image="path/to/image.png", labels=["baseball", "basket"])',
                 "description": "Detect baseball and basket in an image, save the detected objects with default empty padding, and return their paths."},
                {"command": 'execution = tool.execute(image="path/to/image.png", labels=["car", "person"], threshold=0.5, padding=15)',
                 "description": "Detect car and person in an image, save the detected objects with 15 pixels of empty padding, and return their paths."},
            ],
            user_metadata={
                "limitation": "Detection is done by a vision-language model rather than a dedicated detector such as Grounding DINO: bounding boxes are approximate, confidence scores are the model's own estimates, and it can miss or double-count small, overlapping, or numerous objects. Verify counts with other tools (for example by zooming into regions with Relevant_Patch_Zoomer_Tool or describing crops with Image_Captioner_Tool).",
            },
            model_string=model_string,
        )

    def execute(self, image: str, labels: List[str], threshold: float = 0.35, padding: int = 20) -> Any:
        if not image or not os.path.isfile(image):
            return "Error: Invalid image file path."
        if isinstance(labels, str):
            labels = [labels]
        prompt = (
            f"Detect every instance of these objects in the image: {labels}. Return one detection per object "
            "instance (count carefully; do not merge separate objects and do not list the same object twice). "
            "For each give the label (one of the requested labels), a confidence between 0 and 1, and box_2d as "
            "[x1, y1, x2, y2] on a 0-1000 grid relative to the image width and height (0,0 = top-left). If none "
            "are present, return an empty list."
        )
        response = create_llm_engine(self.model_string, is_multimodal=True)([prompt, _read_image(image)],
                                                                            response_format=DetectionList)
        if not isinstance(response, DetectionList):
            return {"error": "The model did not return detections.", "raw_response": str(response)[:2000]}
        name = os.path.splitext(os.path.basename(image))[0]
        out_dir = self.ensure_output_dir()
        results: List[Dict[str, Any]] = []
        with Image.open(image) as img:
            img = img.convert("RGB")
            width, height = img.size
            for i, det in enumerate(d for d in response.detections if d.confidence >= float(threshold)):
                if len(det.box_2d) < 4:
                    continue
                box = _to_pixels(det.box_2d, width, height)
                if box[2] - box[0] < 2 or box[3] - box[1] < 2:
                    continue
                crop = img.crop(box)
                padded = Image.new("RGB", (crop.width + 2 * padding, crop.height + 2 * padding), (255, 255, 255))
                padded.paste(crop, (padding, padding))
                label_slug = "".join(c if c.isalnum() else "_" for c in det.label)[:40]
                save_path = os.path.abspath(os.path.join(out_dir, f"{name}_{label_slug}_{i + 1}.png"))
                padded.save(save_path)
                results.append({"label": det.label, "confidence_score": round(det.confidence, 2), "box": box,
                                "saved_image_path": save_path})
        return results
