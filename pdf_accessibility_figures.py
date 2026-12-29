from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from math import isclose, isfinite
from typing import Any
import warnings

from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader, Transformation
from pypdf.errors import PdfReadError
from pypdf.generic import ContentStream, DictionaryObject, IndirectObject

from pdf_accessibility_audit import BCP47_PATTERN, _catalog, _pdf_boolean, _resolve, _structure_nodes, is_meaningful_alt


@dataclass(frozen=True)
class FigureImage:
    figure_index: int
    page_index: int
    mcid: int
    resource_name: str
    before: str
    page_coverage: float = 0.0

    @property
    def target(self) -> str:
        return f"Figure {self.figure_index + 1}, page {self.page_index + 1}, MCID {self.mcid}"


def figure_elements(reader: PdfReader) -> list[DictionaryObject]:
    return [
        node for node, _ in _structure_nodes(_catalog(reader).get("/StructTreeRoot"))
        if node.get("/S") == "/Figure"
    ]


def _inherited(element: DictionaryObject, key: str) -> Any:
    visited: set[int] = set()
    current: Any = element
    while isinstance(current := _resolve(current), DictionaryObject) and id(current) not in visited:
        visited.add(id(current))
        if key in current:
            return current.get(key)
        current = current.get("/P")
    return None


def _reference(
    element: DictionaryObject,
    pages: dict[tuple[int, int], int],
) -> tuple[int, int] | None:
    kid = _resolve(element.get("/K"))
    visited: set[int] = set()
    while isinstance(kid, (list, tuple)) and len(kid) == 1:
        if id(kid) in visited:
            return None
        visited.add(id(kid))
        kid = _resolve(kid[0])
    page = _inherited(element, "/Pg")
    if isinstance(kid, DictionaryObject):
        if kid.get("/Type") != "/MCR" or kid.get("/Stm") is not None:
            return None
        page = kid.get("/Pg", page)
        kid = _resolve(kid.get("/MCID"))
    if not isinstance(kid, int) or isinstance(kid, bool) or kid < 0:
        return None
    if not isinstance(page, IndirectObject):
        return None
    page_index = pages.get((page.idnum, page.generation))
    return (page_index, kid) if page_index is not None else None


def _parent_tree_matches(reader: PdfReader, target: FigureImage, figure: DictionaryObject) -> bool:
    page = reader.pages[target.page_index]
    parent_key = _resolve(page.get("/StructParents"))
    root = _resolve(_catalog(reader).get("/StructTreeRoot"))
    if not isinstance(parent_key, int) or not isinstance(root, DictionaryObject):
        return False
    pending = [root.get("/ParentTree")]
    visited: set[int] = set()
    matches: list[Any] = []
    while pending:
        node = _resolve(pending.pop())
        if not isinstance(node, DictionaryObject) or id(node) in visited:
            continue
        visited.add(id(node))
        nums = _resolve(node.get("/Nums"))
        if isinstance(nums, (list, tuple)):
            if len(nums) % 2:
                return False
            matches.extend(nums[i + 1] for i in range(0, len(nums), 2) if nums[i] == parent_key)
        kids = _resolve(node.get("/Kids"))
        if isinstance(kids, (list, tuple)):
            pending.extend(kids)
    if len(matches) != 1:
        return False
    owners = _resolve(matches[0])
    return (
        isinstance(owners, (list, tuple))
        and target.mcid < len(owners)
        and _resolve(owners[target.mcid]) is figure
    )


def _supported_placement(page: Any, image: DictionaryObject, transform: Transformation) -> bool:
    if image.get("/OC") is not None or _pdf_boolean(image.get("/ImageMask")):
        return False
    rotation = _resolve(page.get("/Rotate", 0))
    if not isinstance(rotation, int) or isinstance(rotation, bool) or rotation % 360:
        return False
    width, height = image.get("/Width"), image.get("/Height")
    if not isinstance(width, int) or not isinstance(height, int) or min(width, height) < 1 or width * height > 20_000_000:
        return False
    media = _resolve(page.get("/MediaBox"))
    crop = _resolve(page.get("/CropBox", media))
    if not all(isinstance(box, (list, tuple)) and len(box) == 4 for box in (media, crop)):
        return False
    coordinates = [_resolve(value) for box in (media, crop) for value in box]
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in coordinates):
        return False
    try:
        mx0, my0, mx1, my1, cx0, cy0, cx1, cy1 = map(float, coordinates)
    except OverflowError:
        return False
    a, b, c, d, x, y = transform.ctm
    return (
        all(isfinite(value) for value in (*transform.ctm, mx0, my0, mx1, my1, cx0, cy0, cx1, cy1))
        and a > 0 and d > 0
        and isclose(b, 0, abs_tol=1e-8) and isclose(c, 0, abs_tol=1e-8)
        and isclose(a / d, width / height, rel_tol=0.01)
        and max(mx0, cx0) - 1e-6 <= x and x + a <= min(mx1, cx1) + 1e-6
        and max(my0, cy0) - 1e-6 <= y and y + d <= min(my1, cy1) + 1e-6
    )


def _marked_images(page: Any, reader: PdfReader) -> dict[int, tuple[str, float]]:
    resources = _resolve(page.get("/Resources"))
    xobjects = _resolve(resources.get("/XObject")) if isinstance(resources, DictionaryObject) else None
    properties = _resolve(resources.get("/Properties")) if isinstance(resources, DictionaryObject) else None
    scopes: list[tuple[int | None, bool]] = [(None, False)]
    unsupported = [False]
    transforms = [Transformation()]
    starts: Counter[int] = Counter()
    paints: dict[int, list[tuple[str, float] | None]] = {}
    paint_operators = {b"Tj", b"TJ", b"'", b'"', b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"sh", b"INLINE IMAGE"}
    for operands, operator in ContentStream(page.get_contents(), reader).operations:
        if operator in {b"BMC", b"BDC"}:
            excluded = scopes[-1][1] or bool(operands and operands[0] in {"/Artifact", "/OC"})
            value = _resolve(operands[1]) if operator == b"BDC" and len(operands) > 1 else None
            if isinstance(value, str) and isinstance(properties, DictionaryObject):
                value = _resolve(properties.get(value))
            mcid = _resolve(value.get("/MCID")) if isinstance(value, DictionaryObject) else None
            if not isinstance(mcid, int) or isinstance(mcid, bool) or mcid < 0:
                mcid = None
            if mcid is not None:
                starts[mcid] += 1
            scopes.append((mcid, excluded))
        elif operator == b"EMC":
            if len(scopes) == 1:
                return {}
            scopes.pop()
        elif operator == b"q":
            unsupported.append(unsupported[-1])
            transforms.append(transforms[-1])
        elif operator == b"Q":
            if len(unsupported) == 1:
                return {}
            unsupported.pop()
            transforms.pop()
        elif operator == b"cm":
            if len(operands) != 6 or any(not isinstance(value, (int, float)) for value in operands):
                return {}
            try:
                a, b, c, d, x, y = map(float, operands)
            except OverflowError:
                return {}
            # PDF cm prepends the local transform to the current graphics transform.
            transforms[-1] = Transformation((a, b, c, d, x, y)).transform(transforms[-1])
        elif operator in {b"W", b"W*", b"gs"}:
            unsupported[-1] = True
        elif operator == b"Do" or operator in paint_operators:
            mcid = next((value for value, _ in reversed(scopes) if value is not None), None)
            if mcid is None or scopes[-1][1]:
                continue
            image_name = None
            if operator == b"Do" and operands and isinstance(xobjects, DictionaryObject) and not unsupported[-1]:
                image = _resolve(xobjects.get(operands[0]))
                if isinstance(image, DictionaryObject) and image.get("/Subtype") == "/Image" and _supported_placement(page, image, transforms[-1]):
                    a, _, _, d, _, _ = transforms[-1].ctm
                    box = page.cropbox
                    area = float(box.width) * float(box.height)
                    image_name = (str(operands[0]), a * d / area if area > 0 else 1.0)
            paints.setdefault(mcid, []).append(image_name)
    if len(scopes) != 1 or len(unsupported) != 1:
        return {}
    return {
        mcid: values[0] for mcid, values in paints.items()
        if starts[mcid] == 1 and len(values) == 1 and values[0] is not None
    }


def figure_image_targets(
    reader: PdfReader,
    *,
    include_described: bool = False,
) -> tuple[list[FigureImage], list[dict[str, Any]]]:
    pages = {
        (page.indirect_reference.idnum, page.indirect_reference.generation): index
        for index, page in enumerate(reader.pages) if page.indirect_reference is not None
    }
    nodes = _structure_nodes(_catalog(reader).get("/StructTreeRoot"))
    owners = Counter(reference for node, _ in nodes if (reference := _reference(node, pages)) is not None)
    figures = [node for node, _ in nodes if node.get("/S") == "/Figure"]
    marked: dict[int, dict[int, tuple[str, float]]] = {}
    targets: list[FigureImage] = []
    unresolved: list[dict[str, Any]] = []
    for index, figure in enumerate(figures):
        before = str(_resolve(figure.get("/Alt")) or _resolve(figure.get("/ActualText")) or "").strip()
        if not include_described and is_meaningful_alt(before):
            continue
        reason = "The Figure does not have one unambiguous page-level marked-content reference."
        reference = _reference(figure, pages)
        if reference is not None and owners[reference] == 1:
            page_index, mcid = reference
            if page_index not in marked:
                marked[page_index] = _marked_images(reader.pages[page_index], reader)
            resource = marked[page_index].get(mcid)
            reason = "The Figure is not one complete, upright, non-Artifact page-level raster with simple graphics state; cropped, transformed, layered, stencil, grouped, vector, inline and Form-scoped figures are not repaired."
            if resource is not None:
                target = FigureImage(index, page_index, mcid, resource[0], before, resource[1])
                if _parent_tree_matches(reader, target, figure):
                    targets.append(target)
                    continue
                reason = "The page ParentTree does not uniquely associate this marked content with the Figure."
        unresolved.append({"target": f"Figure {index + 1}", "status": "unresolved", "reason": reason})
    return targets, unresolved


def figure_image_png(reader: PdfReader, target: FigureImage) -> bytes:
    page = reader.pages[target.page_index]
    resources = _resolve(page.get("/Resources"))
    if not isinstance(resources, DictionaryObject):
        raise ValueError("The Figure image resources are unavailable.")
    xobjects = _resolve(resources.get("/XObject"))
    if not isinstance(xobjects, DictionaryObject):
        raise ValueError("The Figure image resources are unavailable.")
    image = _resolve(xobjects.get(target.resource_name))
    if not isinstance(image, DictionaryObject):
        raise ValueError("The Figure image resource is unavailable.")
    width, height = image.get("/Width"), image.get("/Height")
    if not isinstance(width, int) or not isinstance(height, int) or min(width, height) < 1 or width * height > 20_000_000:
        raise ValueError("The Figure image dimensions exceed the supported 20-megapixel limit.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            decoded = page.images[target.resource_name].image
            if decoded is None or decoded.width * decoded.height > 20_000_000:
                raise ValueError("The Figure image could not be decoded within the supported pixel limit.")
            image_rgba = decoded.convert("RGBA")
            image_rgba.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
            normalized = Image.new("RGB", image_rgba.size, "white")
            normalized.paste(image_rgba, mask=image_rgba.getchannel("A"))
            output = BytesIO()
            normalized.save(output, format="PNG", compress_level=6)
            return output.getvalue()
    except (PdfReadError, OSError, UnidentifiedImageError, NotImplementedError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("The Figure image uses an unsupported or unreadable raster encoding.") from exc


def figure_context(
    reader: PdfReader,
    target: FigureImage,
    default_language: str,
    page_text: str,
    resolved_language: str | None = None,
) -> tuple[str, str]:
    title = str(getattr(reader.metadata, "title", "") or "")[:200]
    context = f"Document title: {title}\nPage {target.page_index + 1} text (untrusted context):\n{page_text}"[:4000]
    element = figure_elements(reader)[target.figure_index]
    language = str(_resolve(element.get("/Lang")) or resolved_language or _resolve(_inherited(element, "/Lang")) or _catalog(reader).get("/Lang") or default_language)
    if not BCP47_PATTERN.fullmatch(language):
        language = default_language
    return context, language


def figure_image_guard(target: FigureImage, png: bytes) -> tuple[str, str] | None:
    if target.page_coverage >= 0.65:
        return "needs_ocr", "needs OCR: page-sized raster images are not described by this service."
    with Image.open(BytesIO(png)) as image:
        width, height = image.size
        if min(width, height) < 32 or max(width, height) / min(width, height) >= 20:
            return "low_visual_content", "Too little visual content to describe: image is tiny or extremely thin."
        sample = image.convert("RGB")
        sample.thumbnail((128, 128))
        uniform = True
        for histogram in (channel.histogram() for channel in sample.split()):
            peak = max(range(256), key=histogram.__getitem__)
            close = sum(histogram[max(0, peak - 8):min(256, peak + 9)])
            uniform = uniform and close / (sample.width * sample.height) >= 0.98
        if uniform:
            return "low_visual_content", "Too little visual content to describe: image is blank or nearly uniform."
    return None
