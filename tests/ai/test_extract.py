import base64
import io
import json

import pytest
from PIL import Image

from ocrwiki.ai.extract import (
    ExtractError,
    extract,
    model_image,
    pdf_page_images,
    pdf_text,
    sniff,
)
from ocrwiki.ai.provider import FakeProvider, ImageBlock, TextBlock
from ocrwiki.config import Settings
from ocrwiki.packs.loader import PackSet

FIELDS = {"document": {"kind": "invoice"}, "items": []}


@pytest.fixture
def settings(tmp_path):
    return Settings("k", None, "extract-m", "write-m", tmp_path, None, False)


def _decode(b64):
    return Image.open(io.BytesIO(base64.b64decode(b64)))


def _noop(*a):
    pass


def test_sniff():
    assert sniff(b"%PDF-1.7...") == "pdf" and sniff(b"PK\x03\x04") is None
    assert sniff(b"\xff\xd8\xff\xe0") == "jpg" and sniff(b"\x89PNG\r\n") == "png"
    assert sniff(b"\x00\x00\x00\x18ftypheic") == "heic"
    assert sniff(b"\x00\x00\x00\x18ftypmif1") == "heic"
    assert sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "webp"
    assert sniff(b"\x00\x00\x00\x18ftypmsf1") == "heic"
    assert sniff(b"\x00\x00\x00\x18ftyphevc") == "heic"
    assert sniff(b"\x00\x00\x00\x18ftypqt  ") is None
    assert sniff(b"") is None


def test_text_layer_pdf_skips_vision(settings, builtin_packs, docs):
    fake = FakeProvider([FIELDS])
    ex = extract(fake, settings, builtin_packs, docs / "text_invoice.pdf", "pdf", _noop)
    assert ex.method == "text-layer" and "Oil change" in ex.text
    assert len(fake.calls) == 1 and ex.fields == FIELDS
    assert fake.calls[0]["model"] == "extract-m"
    assert fake.calls[0]["schema"] == builtin_packs.extraction_schema()
    assert builtin_packs.prompt_text() in fake.calls[0]["system"]
    assert len(ex.hash) == 64


def test_scanned_pdf_has_no_text_layer(docs):
    assert pdf_text(docs / "scanned.pdf") == ""
    assert "Oil change" in pdf_text(docs / "text_invoice.pdf")


def test_scanned_pdf_uses_vision(settings, builtin_packs, docs):
    fake = FakeProvider([{"text": "Oil change 89.50"}, FIELDS])
    ex = extract(fake, settings, builtin_packs, docs / "scanned.pdf", "pdf", _noop)
    assert ex.method == "vision" and ex.text == "Oil change 89.50"
    assert "_warnings" not in ex.fields
    first = fake.calls[0]
    assert first["system"].startswith("Transcribe this document exactly")
    assert first["schema"]["required"] == ["text"]
    assert sum(isinstance(b, ImageBlock) for b in first["content"]) == 1
    assert fake.calls[1]["content"] == [TextBlock("Oil change 89.50")]


def test_usage_recorded_per_call(settings, builtin_packs, docs):
    fake = FakeProvider([{"text": "t"}, FIELDS])
    seen = []
    extract(fake, settings, builtin_packs, docs / "scanned.pdf", "pdf", lambda *a: seen.append(a))
    assert [(s[0], s[1]) for s in seen] == [("extract", "extract-m")] * 2
    assert seen[0][2].input_tokens == 1


def test_long_scan_is_capped_with_warning(settings, builtin_packs, docs):
    assert len(pdf_page_images(docs / "long_scan.pdf")) == 10
    fake = FakeProvider([{"text": "x"}, FIELDS])
    ex = extract(fake, settings, builtin_packs, docs / "long_scan.pdf", "pdf", _noop)
    assert len(fake.calls) == 2  # one batch of 10 pages + fields
    assert sum(isinstance(b, ImageBlock) for b in fake.calls[0]["content"]) == 10
    assert ex.fields["_warnings"] and "10 of 12" in ex.fields["_warnings"][0]


def test_image_batches_of_ten(settings, builtin_packs, tmp_path, monkeypatch):
    from ocrwiki.ai import extract as mod

    monkeypatch.setattr(mod, "pdf_text", lambda p: "")
    monkeypatch.setattr(mod, "pdf_pages", lambda p: 25)
    monkeypatch.setattr(mod, "pdf_page_images", lambda p, n=10: [b"x"] * 25)
    monkeypatch.setattr(mod, "model_image", lambda b: ("image/jpeg", "eA=="))
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF-")
    fake = FakeProvider([{"text": "a"}, {"text": "b"}, {"text": "c"}, FIELDS])
    ex = mod.extract(fake, settings, builtin_packs, f, "pdf", _noop)
    counts = [sum(isinstance(b, ImageBlock) for b in c["content"]) for c in fake.calls[:3]]
    assert counts == [10, 10, 5] and ex.text.count("page break") == 2


def test_heic_is_converted_for_model(docs):
    data = (docs / "receipt.heic").read_bytes()
    assert sniff(data) == "heic"
    media, b64 = model_image(data)
    img = _decode(b64)
    assert media == "image/jpeg" and img.format == "JPEG" and max(img.size) <= 1568


def test_big_jpeg_unmodified_and_downscaled(settings, builtin_packs, docs):
    path = docs / "big.jpg"
    before = path.read_bytes()
    assert len(before) > 10 * 1024 * 1024
    fake = FakeProvider([{"text": "t"}, FIELDS])
    ex = extract(fake, settings, builtin_packs, path, "jpg", _noop)
    assert path.read_bytes() == before and ex.method == "vision"
    block = fake.calls[0]["content"][0]
    assert block.media_type == "image/jpeg" and max(_decode(block.data_b64).size) <= 1568


def test_unreadable_images_raise_extract_error(docs):
    with pytest.raises(ExtractError, match="could not read image") as info:
        model_image(b"not an image")
    assert info.value.plain.startswith("It isn't an image this app can open.")
    assert "BytesIO" not in info.value.plain
    with pytest.raises(ExtractError, match="could not read image"):
        model_image((docs / "bomb.png").read_bytes())


def test_broken_pdf_raises_extract_error(settings, builtin_packs, docs):
    with pytest.raises(ExtractError) as info:
        extract(FakeProvider([]), settings, builtin_packs, docs / "broken.pdf", "pdf", _noop)
    assert info.value.plain == ("The PDF could not be opened. It may be damaged or "
                                "password-protected.")


def _walk(node, path="$"):
    if isinstance(node, dict):
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False, path
            assert node["required"] == list(node["properties"]), path
        assert "pattern" not in node and "format" not in node, path
        for k, v in node.items():
            _walk(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _walk(v, f"{path}[{i}]")


def test_extraction_schema_is_strict(builtin_packs, garden_packs):
    for packs in (builtin_packs, garden_packs):
        s = packs.extraction_schema()
        _walk(s)
        item = s["properties"]["items"]["items"]["properties"]
        kinds = item["event_kind"]["enum"]
        assert "note" in kinds and set(kinds) - {"note"} == set(packs.event_kinds())
        assert item["category"]["anyOf"][0]["enum"] == sorted(packs.categories())
        json.dumps(s)


def test_schema_without_categories_and_hidden_packs(builtin_packs):
    s = PackSet().extraction_schema()
    _walk(s)
    item = s["properties"]["items"]["items"]["properties"]
    assert item["category"] == {"type": "null"} and item["event_kind"]["enum"] == ["note"]
    hidden = next(iter(builtin_packs.packs.values()))
    hidden.hidden = True
    props = builtin_packs.extraction_schema()["properties"]["items"]["items"]["properties"]
    assert not any(k.startswith(hidden.name + ".") for k in props["event_kind"]["enum"])


def test_image_over_pixel_limit_rejected_without_global_state(docs, monkeypatch):
    from ocrwiki.ai import extract as mod

    data = (docs / "receipt.heic").read_bytes()  # 6 MP
    monkeypatch.setattr(mod, "MAX_PIXELS", 4_000_000)  # image is between 1x and 2x the limit
    with pytest.raises(ExtractError, match=r"could not read image: too large \(6 MP\)") as info:
        model_image(data)
    assert info.value.plain == ("The image is too large: 6 megapixels, and the most it can "
                                "read is 4.")
