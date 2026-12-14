"""Document extraction: text layer first, vision transcription as the fallback."""

from __future__ import annotations

import base64
import hashlib
import io
import subprocess
import tempfile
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
MAX_PIXELS = 100_000_000
Image.MAX_IMAGE_PIXELS = 2 * MAX_PIXELS  # Pillow backstop; _to_jpeg enforces MAX_PIXELS

UsageCb = Callable[[str, str, Usage], None]

TRANSCRIBE_SYSTEM = (
    "Transcribe this document exactly. Reproduce all text, numbers, dates and "
    "amounts as written, in reading order. Keep the layout's line breaks: put each "
    "printed line, and each table row, on its own line, separated by newline characters. "
    "Do not summarize, interpret or add anything. Return the transcription in `text`."
)
_TRANSCRIBE_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


class ExtractError(Exception):
    """A file could not be read. ``str(exc)`` is the technical detail, for the log;
    ``plain`` is one or two sentences for the person who added the file."""

    def __init__(self, detail: str, plain: str = "It may be damaged, or in a format "
                 "this app can't open.") -> None:
        super().__init__(detail)
        self.plain = plain


_HEIC_BRANDS = {
    b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs", b"mif1", b"msf1",
}


def sniff(data: bytes) -> str | None:
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG"):
        return "png"
    if data[4:8] == b"ftyp" and data[8:12] in _HEIC_BRANDS:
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
        raise ExtractError(
            f"{cmd[0]} failed: {err}",
            "The PDF could not be opened. It may be damaged or password-protected.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ExtractError(
            f"{cmd[0]} timed out after {SUBPROCESS_TIMEOUT}s",
            f"Reading it took longer than {SUBPROCESS_TIMEOUT} seconds, so it was stopped.",
        ) from exc
    except OSError as exc:
        raise ExtractError(
            f"could not run {cmd[0]}: {exc}",
            f"The server is missing {cmd[0]}, which it needs to read PDFs.") from exc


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
        jpeg = _to_jpeg(data)
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as exc:
        raise ExtractError(f"could not read image: {exc}",
                           "It isn't an image this app can open. It may be damaged, "
                           "or saved in another format.") from exc
    return "image/jpeg", base64.b64encode(jpeg).decode("ascii")


def _to_jpeg(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as img:
        w, h = img.size
        if w * h > MAX_PIXELS:
            raise ExtractError(
                f"could not read image: too large ({w * h / 1e6:.0f} MP)",
                f"The image is too large: {w * h / 1e6:.0f} megapixels, and the most it "
                f"can read is {MAX_PIXELS / 1e6:.0f}.")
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


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def extract(
    provider: Provider,
    settings: Settings,
    packs: PackSet,
    path: Path,
    ext: str,
    usage_cb: UsageCb,
) -> Extracted:
    notes: list[str] = []
    text = pdf_text(path) if ext == "pdf" else ""
    if text:
        method = "text-layer"
    else:
        method = "vision"
        if ext == "pdf":
            pages = pdf_pages(path)
            if pages > MAX_PAGES:
                notes.append(f"only the first {MAX_PAGES} of {pages} pages were read")
            images = pdf_page_images(path, MAX_PAGES)
            if not images:
                raise ExtractError("could not render any pages from the PDF",
                                   "No pages could be read from the PDF.")
        else:
            images = [path.read_bytes()]
        text = _transcribe(provider, settings, images, usage_cb)

    fields, usage = provider.json(
        model=settings.extract_model,
        system=_system_prompt(packs),
        content=[TextBlock(text)],
        schema=packs.extraction_schema(),
    )
    usage_cb("extract", settings.extract_model, usage)
    fields = dict(fields)
    if notes:
        fields["_warnings"] = notes
    return Extracted(
        hash=_sha256(path), text=text, fields=fields, method=method
    )
