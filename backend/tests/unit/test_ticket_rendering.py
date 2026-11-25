from __future__ import annotations

import builtins
import errno
import os
import struct
from dataclasses import FrozenInstanceError, replace
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from utils import ticket_rendering as rendering
from utils.ticket_rendering import (
    FALLBACK_FONT_PATH,
    RenderError,
    RenderLimits,
    TicketRenderBatch,
    TicketRenderData,
    TicketRenderResources,
    render_ticket_png,
    ticket_render_fingerprint,
)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    """Rendering has no application or database dependency."""
    return None


@pytest.fixture
def ticket() -> TicketRenderData:
    return TicketRenderData(
        7, "099-191126-42-01-0007", person_name="Иванова Мария Ёжикова", person_link="https://never-fetch.invalid/person",
        promocode="ОСЕНЬ_2026", price=1200, event_name="Фестиваль", type_name="Полный билет", valid_dates=("2026-11-20",),
    )


@pytest.fixture
def design(tmp_path: Path) -> TicketRenderResources:
    path = tmp_path / "background.png"
    with Image.new("RGB", (1280, 720), (244, 247, 251)) as background:
        draw = ImageDraw.Draw(background)
        draw.rectangle((28, 28, 1252, 52), fill=(33, 60, 98))
        draw.rectangle((824, 164, 1260, 600), fill="white")
        background.save(path)
    return TicketRenderResources(image_path=path, allowed_roots=(tmp_path,), pattern={
        "width": 42, "height": 42, "objects": [
            {"type": "name", "x": 52, "y": 112, "w": 708, "h": 56, "c": "#17243a", "f": -1},
            {"type": "promo", "x": 52, "y": 254, "w": 680, "h": 38, "c": "#234", "f": -1},
            {"type": "code", "x": 52, "y": 370, "w": 708, "h": 32, "c": "#17243aff", "f": -1},
            {"type": "price", "x": 52, "y": 490, "w": 330, "h": 54, "c": "#17243a", "f": -1},
            {"type": "qr", "x": 842, "y": 182, "w": 400, "h": 400, "c": "#000000", "f": -1},
        ],
    })


def png_size(png: bytes) -> tuple[int, int]:
    with Image.open(BytesIO(png)) as image:
        image.verify()
        return image.size


def test_standard_ticket_is_readable_png_and_does_not_expose_sensitive_repr(ticket: TicketRenderData):
    result = render_ticket_png(ticket, TicketRenderResources())
    assert result.ticket_id == 7
    assert png_size(result.png) == (1200, 700)
    assert result.fingerprint == ticket_render_fingerprint(ticket, TicketRenderResources())
    assert len(result.fingerprint) == 64
    assert ticket.person_name not in repr(ticket)
    assert ticket.person_link not in repr(ticket)
    assert ticket.code not in repr(result)
    assert "png=" not in repr(result)
    with pytest.raises(FrozenInstanceError):
        result.ticket_id = 8


@pytest.mark.parametrize("label_field", ["event_name", "type_name"])
def test_standard_service_labels_flatten_c0_del_but_preserve_raw_fingerprint(ticket, label_field):
    controls = "".join(chr(value) for value in range(32)) + "\x7f"
    raw = replace(ticket, **{label_field: f"  До{controls}  После  "})
    clean = replace(ticket, **{label_field: "До После"})
    resources = TicketRenderResources()

    result = render_ticket_png(raw, resources)
    assert png_size(result.png) == (1200, 700)
    assert result.png == render_ticket_png(clean, resources).png
    assert result.fingerprint == ticket_render_fingerprint(raw, resources)
    assert result.fingerprint != ticket_render_fingerprint(clean, resources)
    assert getattr(raw, label_field) == f"  До{controls}  После  "


def test_visitor_name_controls_still_require_supported_glyphs(ticket):
    with pytest.raises(RenderError, match="unsupported_glyph"):
        render_ticket_png(replace(ticket, person_name="До\x1bПосле"), TicketRenderResources())


def test_current_geometry_uses_actual_background_and_preserves_canvas_baseline(ticket, design, monkeypatch):
    operations = []
    original = TicketRenderBatch._draw_text

    def capture(batch, image, text, obj, snapshot):
        operations.append((obj.type, text, obj.x, obj.y + obj.h * 0.8, obj.w, obj.h))
        return original(batch, image, text, obj, snapshot)

    monkeypatch.setattr(TicketRenderBatch, "_draw_text", capture)
    result = render_ticket_png(ticket, design)
    assert png_size(result.png) == (1280, 720)
    assert ("name", ticket.person_name, 52, 156.8, 708, 56) in operations
    assert ("price", "1200P", 52, 533.2, 330, 54) in operations
    with Image.open(BytesIO(result.png)) as image:
        assert image.getpixel((40, 40)) == (33, 60, 98)


@pytest.mark.parametrize("price,text", [(None, ""), (0, "0P"), (1, "1P"), (1500, "1500P")])
def test_null_zero_and_one_prices_use_latin_p(ticket, design, monkeypatch, price, text):
    actual = []
    original = TicketRenderBatch._draw_text

    def capture(batch, image, value, obj, snapshot):
        if obj.type == "price":
            actual.append(value)
        return original(batch, image, value, obj, snapshot)

    monkeypatch.setattr(TicketRenderBatch, "_draw_text", capture)
    render_ticket_png(replace(ticket, price=price), design)
    assert actual == [text]


def test_long_name_is_horizontally_compressed_without_changing_font_height(ticket, design):
    long = replace(ticket, person_name="Длинное имя посетителя " * 12)
    assert png_size(render_ticket_png(long, design).png) == (1280, 720)


@pytest.mark.parametrize("change", [
    {"person_name": "Другое имя"}, {"person_link": "https://never-fetch.invalid/changed"},
    {"promocode": "OTHER"}, {"price": 0}, {"event_name": "Новое мероприятие"},
    {"type_name": "Новый вид"}, {"valid_dates": ("2026-11-21",)}, {"code": "099-191126-42-01-0008"},
])
def test_fingerprint_tracks_current_values(ticket, design, change):
    assert ticket_render_fingerprint(ticket, design) != ticket_render_fingerprint(replace(ticket, **change), design)


def test_fingerprint_reads_actual_bytes_even_when_size_and_mtime_are_unchanged(ticket, design):
    path = Path(design.image_path)
    initial = ticket_render_fingerprint(ticket, design)
    info = path.stat()
    data = path.read_bytes()
    path.write_bytes(data[:-1] + bytes((data[-1] ^ 1,)))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert path.stat().st_size == info.st_size
    assert ticket_render_fingerprint(ticket, design) != initial


def test_fingerprint_imports_no_imaging_or_orm_libraries(ticket, design, monkeypatch):
    original = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name.split(".")[0] in {"PIL", "qrcode", "fontTools", "sqlalchemy", "flask", "bafser"}:
            pytest.fail(f"Unexpected dependency: {name}")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded)
    assert len(ticket_render_fingerprint(ticket, design)) == 64


@pytest.mark.parametrize("pattern", [None, {}, "{", {"objects": []}, {"objects": [{"type": "unknown"}]}])
def test_missing_or_malformed_design_uses_standard_ticket(ticket, design, pattern):
    assert png_size(render_ticket_png(ticket, replace(design, pattern=pattern)).png) == (1200, 700)


@pytest.mark.parametrize("geometry", [
    {"w": 0}, {"h": -10}, {"x": float("nan")}, {"x": float("inf")},
    {"w": 1_000_000}, {"x": -1000}, {"x": 2000}, {"h": 200}, {"c": "#ffffff"}, {"c": "#0000"},
])
def test_invalid_or_unscannable_qr_uses_standard_ticket(ticket, design, geometry):
    pattern = {**design.pattern, "objects": [dict(obj) for obj in design.pattern["objects"]]}
    pattern["objects"][-1].update(geometry)
    assert png_size(render_ticket_png(ticket, replace(design, pattern=pattern)).png) == (1200, 700)


def test_low_contrast_background_uses_standard_ticket(ticket, design):
    with Image.new("RGB", (1280, 720), "black") as image:
        image.save(design.image_path)
    assert png_size(render_ticket_png(ticket, design).png) == (1200, 700)


@pytest.mark.parametrize("kind", ["missing", "malformed", "oversized", "unsafe", "url"])
def test_unusable_background_uses_standard_without_external_fetch(ticket, design, tmp_path, kind):
    if kind == "missing":
        Path(design.image_path).unlink()
    elif kind == "malformed":
        Path(design.image_path).write_bytes(b"not an image")
    elif kind == "unsafe":
        design = replace(design, allowed_roots=())
    elif kind == "url":
        design = replace(design, image_path="https://never-fetch.invalid/background.png")
    limits = RenderLimits(max_image_bytes=32) if kind == "oversized" else RenderLimits()
    assert png_size(render_ticket_png(ticket, design, limits=limits).png) == (1200, 700)


def test_dimensions_are_checked_before_decoding(ticket, design, monkeypatch):
    original_load = Image.Image.load

    def forbid_large(image, *args, **kwargs):
        if image.size == (1280, 720):
            pytest.fail("Oversized source decoded before its dimensions were checked")
        return original_load(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "load", forbid_large)
    assert png_size(render_ticket_png(ticket, design, limits=RenderLimits(max_image_pixels=850_000)).png) == (1200, 700)


def test_corrupt_custom_font_uses_packaged_fallback(ticket, design, tmp_path):
    path = tmp_path / "bad.ttf"
    path.write_bytes(b"not a font")
    pattern = {**design.pattern, "objects": [dict(obj, f=3) if obj["type"] == "name" else obj for obj in design.pattern["objects"]]}
    changed = replace(design, pattern=pattern, font_paths={3: path})
    assert png_size(render_ticket_png(ticket, changed).png) == (1280, 720)
    first = ticket_render_fingerprint(ticket, changed)
    path.write_bytes(b"another broken font")
    assert ticket_render_fingerprint(ticket, changed) != first


def test_unsupported_unicode_is_explicit_and_does_not_leak_text(ticket):
    private = "Иван 太陽"
    with pytest.raises(RenderError) as error:
        render_ticket_png(replace(ticket, person_name=private), TicketRenderResources())
    assert error.value.code == "unsupported_glyph"
    assert not error.value.retryable
    assert private not in str(error.value)


def test_temporary_storage_io_error_requires_retry(ticket, design, monkeypatch):
    original = rendering.os.open

    def unavailable(path, *args, **kwargs):
        if Path(path) == Path(design.image_path):
            raise OSError(errno.EIO, "private sensitive storage path")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(rendering.os, "open", unavailable)
    with pytest.raises(RenderError) as error:
        render_ticket_png(ticket, design)
    assert error.value.code == "resource_io"
    assert error.value.retryable
    assert str(error.value) == "resource_io"


def test_batch_yields_one_png_at_a_time_reuses_background_and_closes_resources(ticket, design, monkeypatch):
    decoded = []
    original = rendering.TicketRenderBatch._decode_background

    def capture(batch, resource):
        image = original(batch, resource)
        decoded.append(image)
        return image

    monkeypatch.setattr(TicketRenderBatch, "_decode_background", capture)
    consumed = []

    def inputs():
        for index in range(3):
            consumed.append(index)
            yield replace(ticket, ticket_id=index + 1), design

    with TicketRenderBatch() as batch:
        results = batch.render_many(inputs())
        first = next(results)
        assert consumed == [0]
        assert first.ticket_id == 1
        assert [result.ticket_id for result in results] == [2, 3]
        assert decoded[0] is decoded[1] is decoded[2]
        assert batch._fonts
    assert batch._background is None
    assert not batch._fonts
    with pytest.raises(RenderError, match="renderer_closed"):
        batch.render(ticket, design)


def test_batch_invalidates_cached_background_on_current_byte_change(ticket, design):
    with TicketRenderBatch() as batch:
        first = batch.render(ticket, design)
        with Image.new("RGB", (1280, 720), "white") as image:
            image.save(design.image_path)
        second = batch.render(ticket, design)
        assert first.fingerprint != second.fingerprint
        assert first.png != second.png


def test_render_fingerprint_matches_snapshot_bytes_when_storage_changes_mid_render(ticket, design, monkeypatch):
    expected = ticket_render_fingerprint(ticket, design)
    original = TicketRenderBatch._decode_background

    def change_after_snapshot(batch, resource):
        with Image.new("RGB", (1280, 720), "black") as image:
            image.save(design.image_path)
        return original(batch, resource)

    monkeypatch.setattr(TicketRenderBatch, "_decode_background", change_after_snapshot)
    result = render_ticket_png(ticket, design)
    assert result.fingerprint == expected
    assert result.fingerprint != ticket_render_fingerprint(ticket, design)
    assert png_size(result.png) == (1280, 720)


def test_output_text_and_font_cache_have_independent_bounds(ticket, design):
    with pytest.raises(RenderError, match="png_too_large"):
        render_ticket_png(ticket, design, limits=RenderLimits(max_png_bytes=100))
    with pytest.raises(RenderError, match="text_limit"):
        render_ticket_png(ticket, design, limits=RenderLimits(max_text_pixels=10))
    limits = RenderLimits(max_font_cache_entries=1, max_font_cache_bytes=FALLBACK_FONT_PATH.stat().st_size)
    with TicketRenderBatch(limits=limits) as batch:
        batch.render(ticket, design)
        assert len(batch._fonts) == 1
        assert batch._font_cache_bytes <= limits.max_font_cache_bytes


def test_compact_cmap_range_expansion_is_rejected_before_fonttools():
    table = struct.pack(">HHHHI", 0, 1, 3, 10, 12)
    table += struct.pack(">HHIII", 12, 0, 28, 0, 1) + struct.pack(">III", 0, 0xFFFFFFFF, 0)
    assert not rendering._bounded_cmap(table)
    valid = table[:-12] + struct.pack(">III", 65, 90, 1)
    assert rendering._bounded_cmap(valid)


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_invalid_limits_are_rejected(value):
    with pytest.raises(ValueError, match="positive integers"):
        RenderLimits(max_image_pixels=value)
