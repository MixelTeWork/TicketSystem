from __future__ import annotations

import builtins
import errno
import os
import struct
from dataclasses import FrozenInstanceError, replace
from io import BytesIO
from pathlib import Path

import pytest
from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw

from utils import ticket_rendering as rendering
from utils.ticket_rendering import (
    FALLBACK_FONT_PATH,
    RenderError,
    RenderLimits,
    TicketRenderBatch,
    TicketRenderData,
    TicketRenderResources,
    preview_ticket_png,
    render_ticket_png,
    ticket_render_fingerprint,
    validate_font_bytes,
    validate_ticket_pattern,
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


def test_missing_visitor_glyph_does_not_prevent_ticket_generation(ticket):
    result = render_ticket_png(replace(ticket, person_name="До\x1bПосле 太陽 🐾"), TicketRenderResources())
    assert png_size(result.png) == (1200, 700)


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


@pytest.mark.parametrize("pattern", [None, {}, "{", {"objects": [{"type": "unknown"}]}])
def test_missing_or_malformed_design_uses_standard_ticket(ticket, design, pattern):
    assert png_size(render_ticket_png(ticket, replace(design, pattern=pattern)).png) == (1200, 700)


@pytest.mark.parametrize("geometry", [
    {"w": -1}, {"h": -10}, {"x": float("nan")}, {"x": float("inf")},
    {"w": 1_000_000},
])
def test_structurally_invalid_qr_uses_standard_ticket_for_legacy_design(ticket, design, geometry):
    pattern = {**design.pattern, "objects": [dict(obj) for obj in design.pattern["objects"]]}
    pattern["objects"][-1].update(geometry)
    assert png_size(render_ticket_png(ticket, replace(design, pattern=pattern)).png) == (1200, 700)


@pytest.mark.parametrize("geometry", [{"x": -1000}, {"x": 2000}, {"h": 200}, {"c": "#ffffff"}, {"c": "#0000"}, {"w": 0.1}])
def test_cosmetic_qr_problems_preserve_custom_design(ticket, design, geometry):
    pattern = {**design.pattern, "objects": [dict(obj) for obj in design.pattern["objects"]]}
    pattern["objects"][-1].update(geometry)
    validate_ticket_pattern(pattern)
    changed = replace(design, pattern=pattern)
    assert png_size(render_ticket_png(ticket, changed).png) == (1280, 720)
    _, messages = preview_ticket_png(ticket, changed)
    assert messages


@pytest.mark.parametrize("missing", ["all", "qr", "name", "code", "promo", "price", "zero_sized"])
def test_missing_elements_preserve_custom_design_and_warn(ticket, design, missing):
    if missing == "all":
        objects = []
    elif missing == "zero_sized":
        objects = [dict(obj, w=0, h=0) for obj in design.pattern["objects"]]
    else:
        objects = [obj for obj in design.pattern["objects"] if obj["type"] != missing]
    pattern = {**design.pattern, "objects": objects}
    validate_ticket_pattern(pattern)
    resources = replace(design, pattern=pattern)
    rendered, messages = preview_ticket_png(ticket, resources)
    assert png_size(rendered.png) == (1280, 720)
    assert render_ticket_png(ticket, resources).png == rendered.png
    assert messages and not any("стандартный" in message for message in messages)
    if missing in ("all", "qr", "zero_sized"):
        assert any("QR-код не размещён" in message for message in messages)
    if missing in ("all", "zero_sized"):
        with Image.open(BytesIO(rendered.png)) as image, Image.open(design.image_path) as original:
            assert image.convert("RGB").tobytes() == original.convert("RGB").tobytes()


def test_low_contrast_background_preserves_custom_design_and_warns_on_preview(ticket, design):
    with Image.new("RGB", (1280, 720), "black") as image:
        image.save(design.image_path)
    assert png_size(render_ticket_png(ticket, design).png) == (1280, 720)
    _, messages = preview_ticket_png(ticket, design)
    assert any("контраст" in message for message in messages)


def test_white_qr_on_dark_background_is_drawn_without_inverting_ticket(ticket, design):
    with Image.new("RGB", (1280, 720), "black") as image:
        ImageDraw.Draw(image).rectangle((0, 0, 50, 50), fill=(255, 0, 0))
        image.save(design.image_path)
    pattern = {**design.pattern, "objects": [dict(obj) for obj in design.pattern["objects"]]}
    pattern["objects"][-1]["c"] = "#fff"
    result, messages = preview_ticket_png(ticket, replace(design, pattern=pattern))
    with Image.open(BytesIO(result.png)) as image:
        assert image.size == (1280, 720)
        assert image.getpixel((10, 10)) == (255, 0, 0)
        assert image.getpixel((800, 700)) == (0, 0, 0)
    assert not messages


def test_overlapping_objects_follow_the_saved_canvas_order(ticket, design):
    objects = [
        {"type": "qr", "x": 20, "y": 20, "w": 240, "h": 240, "c": "#000"},
        {"type": "name", "x": 50, "y": 50, "w": 150, "h": 100, "c": "#f00"},
    ]
    first = render_ticket_png(ticket, replace(design, pattern={"objects": objects})).png
    second = render_ticket_png(ticket, replace(design, pattern={"objects": list(reversed(objects))})).png
    assert first != second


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


def test_preview_warns_when_loaded_custom_font_needs_fallback_glyphs(ticket, design, tmp_path):
    path = tmp_path / "latin-only.ttf"
    with TTFont(FALLBACK_FONT_PATH) as font:
        for table in font["cmap"].tables:
            table.cmap = {codepoint: glyph for codepoint, glyph in table.cmap.items() if codepoint < 128}
        font.save(path)
    pattern = {**design.pattern, "objects": [dict(obj, f=3) if obj["type"] == "name" else obj for obj in design.pattern["objects"]]}
    changed = replace(design, pattern=pattern, font_paths={3: path})

    preview, messages = preview_ticket_png(ticket, changed)

    assert messages == ["Для части текста используется запасной шрифт: выбранный шрифт недоступен или не содержит нужных символов."]
    assert preview.png == render_ticket_png(ticket, changed).png
    assert preview.fingerprint == ticket_render_fingerprint(ticket, changed)
    assert ticket.person_name == "Иванова Мария Ёжикова"


def test_preview_warns_about_tofu_without_changing_the_rendered_ticket(ticket, design):
    changed = replace(ticket, person_name="Иван 太陽")

    preview, messages = preview_ticket_png(changed, design)

    assert messages == ["Часть символов не поддерживается выбранным и запасным шрифтом и показана квадратиками."]
    assert preview.png == render_ticket_png(changed, design).png
    assert preview.fingerprint == ticket_render_fingerprint(changed, design)
    assert changed.person_name == "Иван 太陽" and changed.code == ticket.code


def test_preview_checks_glyphs_only_for_text_present_in_the_saved_design(ticket, design):
    changed = replace(ticket, person_name="太陽")
    pattern = {"objects": [obj for obj in design.pattern["objects"] if obj["type"] == "qr"]}
    resources = replace(design, pattern=pattern)

    preview, messages = preview_ticket_png(changed, resources)

    assert messages == ["Не размещены: имя посетителя, номер билета, промокод, цена. Эти данные не будут напечатаны на билете."]
    assert preview.png == render_ticket_png(changed, resources).png


def test_unsupported_unicode_uses_drawn_tofu_without_changing_ticket_payload(ticket, monkeypatch):
    observed = []
    original = TicketRenderBatch._qr_matrix

    def capture(batch, code):
        observed.append(code)
        return original(batch, code)

    monkeypatch.setattr(TicketRenderBatch, "_qr_matrix", capture)
    changed = replace(ticket, person_name="Иван 太陽")
    result = render_ticket_png(changed, TicketRenderResources())
    assert png_size(result.png) == (1200, 700)
    assert observed == [ticket.code]
    assert changed.person_name == "Иван 太陽"
    assert result.png != render_ticket_png(replace(ticket, person_name="Иван"), TicketRenderResources()).png


def test_pattern_validation_accepts_negative_coordinates_and_rejects_unsafe_structure(design):
    pattern = {**design.pattern, "objects": [dict(obj) for obj in design.pattern["objects"]]}
    pattern["objects"][0]["x"] = -100
    pattern["objects"][0]["y"] = -20
    validate_ticket_pattern(pattern)
    pattern["objects"][0]["w"] = float("nan")
    with pytest.raises(RenderError, match="invalid_ticket_pattern"):
        validate_ticket_pattern(pattern)


def test_upload_font_validation_agrees_with_server_formats_and_limits():
    data = FALLBACK_FONT_PATH.read_bytes()
    validate_font_bytes(data)
    for malformed in (b"wOFF" + data[4:], b"wOF2" + data[4:], b"not a font", data[:16]):
        with pytest.raises(RenderError, match="invalid_font"):
            validate_font_bytes(malformed)
    with pytest.raises(RenderError, match="invalid_font"):
        validate_font_bytes(data, maximum=len(data) - 1)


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


def test_delivery_reuses_only_one_template_per_pass_and_always_hashes_ticket_data(ticket, design, monkeypatch):
    reads = []
    read = rendering._read_file

    def track(path, *args):
        reads.append(path)
        return read(path, *args)

    monkeypatch.setattr(rendering, "_read_file", track)
    with TicketRenderBatch(reuse_resources=True) as batch:
        first = batch.fingerprint(ticket, design)
        assert batch.fingerprint(replace(ticket, person_name="Другой"), design) != first
        assert reads == [design.image_path, FALLBACK_FONT_PATH]
        batch.fingerprint(ticket, TicketRenderResources())
        assert batch.fingerprint(ticket, design) == first
        assert reads.count(design.image_path) == 2

    with Image.new("RGB", (1280, 720), "white") as image:
        image.save(design.image_path)
    with TicketRenderBatch(reuse_resources=True) as batch:
        assert batch.fingerprint(ticket, design) != first
        assert reads.count(design.image_path) == 3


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
