"""Document extraction: text layer first, vision transcription as the fallback."""

from __future__ import annotations

import base64
import hashlib
import io
import subprocess
import tempfile
import warnings
from collections.abc import Callable
from pathlib import Path

import pillow_heif
from PIL import Image, ImageOps, UnidentifiedImageError

from ocrwiki.ai.provider import ImageBlock, Provider, TextBlock, Usage
from ocrwiki.config import Settings
from ocrwiki.packs.loader import NOTE_KIND, PackSet
from ocrwiki.proposals.changeset import Extracted

MAX_PAGES = 10
MAX_LONG_SIDE = 1568
MIN_CHARS_PER_PAGE = 40
SUBPROCESS_TIMEOUT = 60

pillow_heif.register_heif_opener()
Image.MAX_IMAGE_PIXELS = 100_000_000  # larger images raise DecompressionBombError

UsageCb = Callable[[str, str, Usage], None]

TRANSCRIBE_SYSTEM = (
    "Transcribe this document exactly. Reproduce all text, numbers, dates and "
    "amounts as written, in reading order, keeping table rows on one line each. "
    "Do not summarize, interpret or add anything. Return the transcription in `text`."
)
_TRANSCRIBE_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


class ExtractError(Exception):
    pass


def sniff(data: bytes) -> str | None:
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG"):
        return "png"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"):
        return "heic"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _run(cmd: list[str]) -> bytes:
    try:
        return subprocess.run(
            cmd, check=True, capture_output=True, timeout=SUBPROCESS_TIMEOUT
        ).stdout
    except subprocess.CalledProcessError as exc:
        err = exc.stderr.decode("utf-8", "replace").strip()
        raise ExtractError(f"{cmd[0]} failed: {err}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ExtractError(f"{cmd[0]} timed out after {SUBPROCESS_TIMEOUT}s") from exc
    except OSError as exc:
        raise ExtractError(f"could not run {cmd[0]}: {exc}") from exc


def pdf_pages(path: Path) -> int:
    out = _run(["pdfinfo", str(path)]).decode("utf-8", "replace")
    for line in out.splitlines():
        if line.startswith("Pages:"):
            try:
                return int(line.split(":", 1)[1])
            except ValueError:
                break
    return 0


def pdf_text(path: Path) -> str:
    """The PDF's text layer, or "" when it has none (under 40 characters a page)."""
    pages = pdf_pages(path)
    if pages == 0:
        return ""
    text = _run(["pdftotext", "-layout", str(path), "-"]).decode("utf-8", "replace")
    if sum(1 for c in text if not c.isspace()) < MIN_CHARS_PER_PAGE * pages:
        return ""
    return text


def pdf_page_images(path: Path, max_pages: int = MAX_PAGES) -> list[bytes]:
    with tempfile.TemporaryDirectory() as tmp:
        prefix = Path(tmp) / "page"
        _run(["pdftoppm", "-r", "150", "-png", "-l", str(max_pages), str(path), str(prefix)])
        return [f.read_bytes() for f in sorted(Path(tmp).glob("page*.png"))]


def model_image(data: bytes) -> tuple[str, str]:
    """Re-encode any supported image as a JPEG (long side <= 1568 px) for the model."""
    try:
        with warnings.catch_warnings():
            # Pillow only warns between 1x and 2x the pixel limit; reject that range too
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            jpeg = _to_jpeg(data)
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        ValueError,
    ) as exc:
        raise ExtractError(f"could not read image: {exc}") from exc
    return "image/jpeg", base64.b64encode(jpeg).decode("ascii")


def _to_jpeg(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as img:
        img.draft("RGB", (MAX_LONG_SIDE * 2, MAX_LONG_SIDE * 2))  # cheap JPEG downscale
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((MAX_LONG_SIDE, MAX_LONG_SIDE))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def _transcribe(
    provider: Provider, settings: Settings, images: list[bytes], usage_cb: UsageCb
) -> str:
    parts: list[str] = []
    for i in range(0, len(images), MAX_PAGES):
        content: list[TextBlock | ImageBlock] = [
            ImageBlock(*model_image(b)) for b in images[i : i + MAX_PAGES]
        ]
        content.append(TextBlock("Transcribe these pages in order."))
        data, usage = provider.json(
            model=settings.extract_model,
            system=TRANSCRIBE_SYSTEM,
            content=content,
            schema=_TRANSCRIBE_SCHEMA,
        )
        usage_cb("extract", settings.extract_model, usage)
        parts.append(str(data.get("text", "")))
    return "\n\n--- page break ---\n\n".join(parts)


def _system_prompt(packs: PackSet) -> str:
    kinds = ", ".join([*sorted(packs.event_kinds()), NOTE_KIND])
    cats = ", ".join(sorted(packs.categories())) or "(none)"
    return (
        "You extract structured records from the text of a receipt, invoice or similar "
        "document. Fill `document` with the overall facts, and add one entry in `items` "
        "for each distinct event worth recording. Use null when a value is not stated; "
        "never guess. Dates are YYYY-MM-DD; amounts are decimal strings. Put the event "
        "kind's own fields as a JSON object string in `fields_json` (\"{}\" if none).\n\n"
        f"Event kinds: {kinds}\nCategories: {cats}\n\n" + packs.prompt_text()
    )


def extract(
    provider: Provider,
    settings: Settings,
    packs: PackSet,
    path: Path,
    ext: str,
    usage_cb: UsageCb,
) -> Extracted:
    data = path.read_bytes()
    warnings: list[str] = []
    text = pdf_text(path) if ext == "pdf" else ""
    if text:
        method = "text-layer"
    else:
        method = "vision"
        if ext == "pdf":
            pages = pdf_pages(path)
            if pages > MAX_PAGES:
                warnings.append(f"only the first {MAX_PAGES} of {pages} pages were read")
            images = pdf_page_images(path, MAX_PAGES)
            if not images:
                raise ExtractError("could not render any pages from the PDF")
        else:
            images = [data]
        text = _transcribe(provider, settings, images, usage_cb)

    fields, usage = provider.json(
        model=settings.extract_model,
        system=_system_prompt(packs),
        content=[TextBlock(text)],
        schema=packs.extraction_schema(),
    )
    usage_cb("extract", settings.extract_model, usage)
    fields = dict(fields)
    if warnings:
        fields["_warnings"] = warnings
    return Extracted(
        hash=hashlib.sha256(data).hexdigest(), text=text, fields=fields, method=method
    )
