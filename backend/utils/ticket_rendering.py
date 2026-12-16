"""Bounded, local ticket rendering without ORM, HTTP or eager imaging imports."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import stat
import struct
import warnings
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from _typeshed import ReadableBuffer


RENDERER_VERSION = "ticket-png-v1"
FALLBACK_FONT_PATH = Path(__file__).resolve().parent.parent / "resources" / "fonts" / "PTSans-Regular.ttf"
TEXT_TYPES = frozenset(("name", "promo", "code", "price"))
IMAGE_EXTENSIONS = frozenset((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"))
FONT_EXTENSIONS = frozenset((".ttf", ".otf"))
COLOR = re.compile(r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\Z")
MAX_CMAP_ENTRIES = 65_536


@dataclass(frozen=True)
class TicketRenderData:
    ticket_id: int
    code: str = field(repr=False)
    person_name: str | None = field(default=None, repr=False)
    person_link: str | None = field(default=None, repr=False)
    promocode: str | None = field(default=None, repr=False)
    price: int | None = None
    event_name: str = ""
    type_name: str = ""
    valid_dates: tuple[str, ...] = ()


@dataclass(frozen=True)
class TicketRenderResources:
    image_path: str | Path | None = field(default=None, repr=False)
    pattern: Mapping[str, object] | str | None = field(default=None, repr=False)
    font_paths: Mapping[int, str | Path] = field(default_factory=dict, repr=False)
    fallback_font_path: str | Path | None = field(default=None, repr=False)
    allowed_roots: tuple[str | Path, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class RenderLimits:
    max_image_bytes: int = 20 * 1024 * 1024
    max_image_dimension: int = 8192
    max_image_pixels: int = 16_000_000
    max_font_bytes: int = 7 * 1024 * 1024
    max_resource_bytes: int = 32 * 1024 * 1024
    max_fonts: int = 8
    max_objects: int = 64
    max_pattern_chars: int = 65_536
    max_text_chars: int = 4096
    max_font_size: int = 1024
    max_text_pixels: int = 4_000_000
    max_png_bytes: int = 64 * 1024 * 1024
    max_font_cache_entries: int = 16
    max_font_cache_bytes: int = 32 * 1024 * 1024

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 1 for value in asdict(self).values()):
            raise ValueError("Render limits must be positive integers")


@dataclass(frozen=True)
class RenderedTicket:
    ticket_id: int
    fingerprint: str
    png: bytes = field(repr=False)


class RenderError(Exception):
    """Only a stable, non-sensitive code may cross the worker boundary."""

    def __init__(self, code: str, retryable: bool = False):
        self.code = code
        self.retryable = retryable
        super().__init__(code)


@dataclass(frozen=True)
class _FileData:
    status: str
    digest: str = ""
    data: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class _Object:
    type: str
    x: float
    y: float
    w: float
    h: float
    color: tuple[int, int, int, int]
    font: int = -1


@dataclass(frozen=True)
class _Template:
    objects: tuple[_Object, ...] | None
    image: _FileData
    fonts: dict[int, _FileData]
    fallback: _FileData


@dataclass(frozen=True)
class _Snapshot:
    ticket: TicketRenderData
    template: _Template
    fingerprint: str


def _validate_ticket(ticket: TicketRenderData, limits: RenderLimits) -> None:
    if not isinstance(ticket, TicketRenderData) or type(ticket.ticket_id) is not int or ticket.ticket_id < 1:
        raise RenderError("invalid_ticket_data")
    if not isinstance(ticket.code, str) or not ticket.code or len(ticket.code) > 256:
        raise RenderError("invalid_ticket_data")
    if ticket.price is not None and (type(ticket.price) is not int or not 0 <= ticket.price <= 2_147_483_647):
        raise RenderError("invalid_ticket_data")
    values = (ticket.person_name, ticket.person_link, ticket.promocode, ticket.event_name, ticket.type_name)
    if any(value is not None and (not isinstance(value, str) or len(value) > limits.max_text_chars) for value in values):
        raise RenderError("invalid_ticket_data")
    if not isinstance(ticket.valid_dates, tuple) or len(ticket.valid_dates) > 366:
        raise RenderError("invalid_ticket_data")
    if any(not isinstance(value, str) or len(value) > 64 for value in ticket.valid_dates):
        raise RenderError("invalid_ticket_data")
    if sum(len(value) for value in ticket.valid_dates) > limits.max_text_chars:
        raise RenderError("invalid_ticket_data")


def _color(value: object) -> tuple[int, int, int, int]:
    if not isinstance(value, str) or not COLOR.fullmatch(value):
        raise ValueError("color")
    value = value[1:]
    if len(value) in (3, 4):
        value = "".join(character * 2 for character in value)
    if len(value) == 6:
        value += "ff"
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16), int(value[6:8], 16)


def _display_label(value: str) -> str:
    """Flatten service-label controls for graphics; preserve the raw DTO hash."""
    return re.sub(r"[\x00-\x20\x7f]+", " ", value).strip(" ")


def _ticket_texts(ticket: TicketRenderData) -> dict[str, str]:
    return {
        "name": ticket.person_name or "",
        "promo": ticket.promocode or "",
        "code": ticket.code,
        "price": "" if ticket.price is None else f"{ticket.price}P",
        "event": _display_label(ticket.event_name or "") or "Билет",
        "variant": _display_label(ticket.type_name or ""),
        "dates": ", ".join(ticket.valid_dates),
    }


def _normalize_pattern(pattern: Mapping[str, object] | str | None, limits: RenderLimits) -> tuple[_Object, ...] | None:
    try:
        if isinstance(pattern, str):
            if len(pattern) > limits.max_pattern_chars:
                return None
            pattern = json.loads(pattern)
        if not isinstance(pattern, Mapping):
            return None
        objects = pattern.get("objects")
        if not isinstance(objects, (list, tuple)) or len(objects) > limits.max_objects:
            return None
        result = []
        for obj in objects:
            if not isinstance(obj, Mapping) or obj.get("type") not in TEXT_TYPES | {"qr"}:
                return None
            values = [obj[key] for key in ("x", "y", "w", "h")]
            if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
                return None
            x, y, width, height = map(float, values)
            if max(abs(x), abs(y), width, height) > limits.max_image_dimension or width < 0 or height < 0:
                return None
            if width * height > limits.max_image_pixels or obj["type"] in TEXT_TYPES and height > limits.max_font_size:
                return None
            font = obj.get("f", -1)
            if type(font) is not int or font < -1 or font > 2_147_483_647:
                return None
            color = _color(obj.get("c"))
            # The editor keeps zero-sized placeholders for elements not placed yet.
            if width > 0 and height > 0:
                result.append(_Object(obj["type"], x, y, width, height, color, font))
        if sum(obj.type == "qr" for obj in result) > 1:
            return None
        if len({obj.font for obj in result if obj.type in TEXT_TYPES and obj.font >= 0}) > limits.max_fonts:
            return None
        return tuple(result)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def validate_ticket_pattern(pattern: object, *, limits: RenderLimits = RenderLimits()) -> None:
    """Validate safe drawing instructions; missing elements and placement only warn."""
    try:
        if not isinstance(pattern, Mapping) or len(json.dumps(pattern, ensure_ascii=True, allow_nan=False)) > limits.max_pattern_chars:
            raise ValueError("Invalid pattern")
        if _normalize_pattern(pattern, limits) is None:
            raise ValueError("Invalid drawing instructions")
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise RenderError("invalid_ticket_pattern") from None


def validate_font_bytes(data: bytes, *, maximum: int = RenderLimits().max_font_bytes) -> None:
    """Accept bounded SFNT fonts that both the cmap reader and Pillow can load."""
    from fontTools.ttLib import TTFont, TTLibError
    from PIL import ImageFont

    try:
        if not isinstance(data, bytes) or not 12 <= len(data) <= maximum or data[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
            raise ValueError("Unsupported font")
        if not 1 <= struct.unpack_from(">H", data, 4)[0] <= 256:
            raise ValueError("Too many font tables")
        with TTFont(BytesIO(data), lazy=True) as parsed:
            if parsed.reader is None or not _bounded_cmap(parsed.reader["cmap"]):
                raise ValueError("Unsupported cmap")
            parsed.getBestCmap()
        ImageFont.truetype(BytesIO(data), size=24)
    except (OSError, ValueError, KeyError, IndexError, OverflowError, struct.error, AssertionError, TTLibError):
        raise RenderError("invalid_font") from None


def _safe_path(path: str | Path, roots: tuple[str | Path, ...], extensions: frozenset[str]) -> Path | None:
    value = str(path)
    # Reject URLs, UNC paths and traversal before resolve can access remote storage.
    if "://" in value or value.startswith(("\\\\", "//")) or ".." in Path(value).parts:
        return None
    candidate = Path(value)
    if not candidate.is_absolute() or candidate.suffix.lower() not in extensions:
        return None
    resolved = candidate.resolve(strict=False)
    for root in roots:
        root_path = Path(root)
        if not root_path.is_absolute():
            continue
        root_resolved = root_path.resolve(strict=False)
        try:
            relative = candidate.relative_to(root_path)
            resolved.relative_to(root_resolved)
        except ValueError:
            continue
        current = root_path
        if current.is_symlink():
            continue
        for component in relative.parts:
            current /= component
            if current.is_symlink():
                break
        else:
            return resolved
    return None


def _read_file(path: str | Path | None, roots: tuple[str | Path, ...], extensions: frozenset[str], maximum: int) -> _FileData:
    if path is None:
        return _FileData("missing")
    try:
        safe = _safe_path(path, roots, extensions)
        if safe is None:
            return _FileData("unsafe")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(safe, flags)
        with os.fdopen(descriptor, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                return _FileData("invalid")
            if info.st_size > maximum:
                return _FileData("oversized")
            data = source.read(maximum + 1)
            if len(data) > maximum:
                return _FileData("oversized")
        return _FileData("ok", hashlib.sha256(data).hexdigest(), data)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return _FileData("missing")
        if exc.errno in (errno.ELOOP, errno.ENAMETOOLONG, errno.EINVAL):
            return _FileData("invalid")
        raise RenderError("resource_io", retryable=True) from None
    except (ValueError, RuntimeError):
        return _FileData("unsafe")


def ticket_pattern_font_ids(pattern: object, max_objects: int) -> set[int]:
    objects = pattern.get("objects") if isinstance(pattern, dict) else None
    if not isinstance(objects, list) or len(objects) > max_objects:
        return set()
    return {
        obj["f"]
        for obj in objects
        if isinstance(obj, dict) and type(obj.get("f")) is int and 0 <= obj["f"] <= 2_147_483_647
    }


def _read_template(resources: TicketRenderResources, limits: RenderLimits) -> _Template:
    objects = _normalize_pattern(resources.pattern, limits)
    image = (
        _read_file(resources.image_path, resources.allowed_roots, IMAGE_EXTENSIONS, limits.max_image_bytes)
        if objects is not None
        else _FileData("unused")
    )
    fallback_path = resources.fallback_font_path if resources.fallback_font_path is not None else FALLBACK_FONT_PATH
    fallback_roots = resources.allowed_roots if resources.fallback_font_path is not None else (FALLBACK_FONT_PATH.parent,)
    fallback = _read_file(fallback_path, fallback_roots, FONT_EXTENSIONS, limits.max_font_bytes)
    used = len(image.data) + len(fallback.data)
    fonts = {}
    if objects:
        for font_id in sorted({obj.font for obj in objects if obj.type in TEXT_TYPES and obj.font >= 0}):
            remaining = max(0, limits.max_resource_bytes - used)
            font = _read_file(resources.font_paths.get(font_id), resources.allowed_roots, FONT_EXTENSIONS, min(limits.max_font_bytes, remaining))
            fonts[font_id] = font
            used += len(font.data)
    if used > limits.max_resource_bytes:
        raise RenderError("resource_limit")
    return _Template(objects, image, fonts, fallback)


def _snapshot(ticket: TicketRenderData, template: _Template, limits: RenderLimits) -> _Snapshot:
    document = {
        "version": RENDERER_VERSION,
        "ticket": asdict(ticket),
        "objects": [asdict(obj) for obj in template.objects] if template.objects is not None else None,
        "image": (template.image.status, template.image.digest),
        "fonts": {key: (value.status, value.digest) for key, value in template.fonts.items()},
        "fallback": (template.fallback.status, template.fallback.digest),
        "limits": asdict(limits),
    }
    fingerprint = hashlib.sha256(json.dumps(document, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
    return _Snapshot(ticket, template, fingerprint)


def ticket_render_fingerprint(
    ticket: TicketRenderData,
    resources: TicketRenderResources,
    *,
    limits: RenderLimits = RenderLimits(),
) -> str:
    """Hash current values and bounded file bytes, without importing imaging libraries."""
    with TicketRenderBatch(limits=limits) as batch:
        return batch.fingerprint(ticket, resources)


def _bounded_cmap(data: bytes) -> bool:
    """Check compressed cmap ranges before fontTools expands them into dictionaries.

    A small malicious format-12 table can describe billions of codepoints. Byte
    limits alone therefore do not bound getBestCmap's memory or CPU usage.
    """
    try:
        count = struct.unpack_from(">H", data, 2)[0]
        if count > 64 or 4 + count * 8 > len(data):
            return False
        seen = set()
        total = 0
        for index in range(count):
            offset = struct.unpack_from(">I", data, 8 + index * 8)[0]
            if offset in seen:
                continue
            seen.add(offset)
            format_number = struct.unpack_from(">H", data, offset)[0]
            if format_number == 4:
                segments = struct.unpack_from(">H", data, offset + 6)[0] // 2
                if segments > MAX_CMAP_ENTRIES or offset + 16 + segments * 8 > len(data):
                    return False
                for segment in range(segments):
                    end = struct.unpack_from(">H", data, offset + 14 + segment * 2)[0]
                    start = struct.unpack_from(">H", data, offset + 16 + segments * 2 + segment * 2)[0]
                    if end < start:
                        return False
                    total += end - start + 1
            elif format_number in (12, 13):
                groups = struct.unpack_from(">I", data, offset + 12)[0]
                if groups > MAX_CMAP_ENTRIES or offset + 16 + groups * 12 > len(data):
                    return False
                for group in range(groups):
                    start, end = struct.unpack_from(">II", data, offset + 16 + group * 12)
                    if end < start or end > 0x10FFFF:
                        return False
                    total += end - start + 1
            elif format_number == 0:
                total += 256
            elif format_number == 6:
                total += struct.unpack_from(">H", data, offset + 8)[0]
            elif format_number == 10:
                total += struct.unpack_from(">I", data, offset + 16)[0]
            else:
                # Rare legacy encodings and variation tables need qualification;
                # the explicit packaged fallback handles ordinary ticket text.
                return False
            if total > MAX_CMAP_ENTRIES:
                return False
        return True
    except (struct.error, OverflowError):
        return False


class _BoundedBuffer(BytesIO):
    def __init__(self, maximum: int):
        super().__init__()
        self.maximum = maximum

    def write(self, value: ReadableBuffer) -> int:
        with memoryview(value) as buffer:
            if self.tell() + buffer.nbytes > self.maximum:
                raise RenderError("png_too_large")
            return super().write(buffer)


class TicketRenderBatch:
    """One sequential renderer with one decoded background and bounded font reuse.

    Never share a batch between threads. Callers consume and discard PNGs one at a
    time; the batch retains neither results nor ticket values after each render.
    """

    def __init__(self, *, limits: RenderLimits = RenderLimits(), reuse_resources: bool = False):
        self.limits = limits
        self._reuse_resources = reuse_resources
        self._cached: tuple[TicketRenderResources, _Template] | None = None
        self._background: Any = None
        self._background_digest: str | None = None
        self._fonts: OrderedDict[tuple[str, int], tuple[Any, frozenset[int], int]] = OrderedDict()
        self._font_cache_bytes = 0
        self._closed = False

    def __enter__(self) -> TicketRenderBatch:
        self._ensure_open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RenderError("renderer_closed")

    def close(self) -> None:
        if self._background is not None:
            self._background.close()
        self._background = None
        self._fonts.clear()
        self._font_cache_bytes = 0
        self._cached = None
        self._closed = True

    def fingerprint(self, ticket: TicketRenderData, resources: TicketRenderResources) -> str:
        return self.prepare(ticket, resources).fingerprint

    def prepare(self, ticket: TicketRenderData, resources: TicketRenderResources) -> _Snapshot:
        """Read the bounded resources used by both the fingerprint and the PNG."""
        self._ensure_open()
        _validate_ticket(ticket, self.limits)
        # Delivery shares one immutable resource descriptor per variant within
        # a pass. Never keep multiple templates or reuse them across DB checks.
        if self._cached is not None and self._cached[0] is resources:
            template = self._cached[1]
        else:
            self._cached = None
            template = _read_template(resources, self.limits)
            if self._reuse_resources:
                self._cached = resources, template
        return _snapshot(ticket, template, self.limits)

    def render_many(self, tickets: Iterable[tuple[TicketRenderData, TicketRenderResources]]) -> Iterator[RenderedTicket]:
        for ticket, resources in tickets:
            yield self.render(ticket, resources)

    def _decode_background(self, resource: _FileData) -> Any:
        from PIL import Image, UnidentifiedImageError

        if resource.status != "ok":
            return None
        if resource.digest == self._background_digest and self._background is not None:
            return self._background
        if self._background is not None:
            self._background.close()
            self._background = None
            self._background_digest = None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(BytesIO(resource.data), formats=("PNG", "JPEG", "GIF", "WEBP", "BMP")) as source:
                    width, height = source.size
                    if min(width, height) < 1 or max(width, height) > self.limits.max_image_dimension:
                        return None
                    if width * height > self.limits.max_image_pixels:
                        return None
                    source.seek(0)
                    source.load()
                    background = Image.new("RGBA", source.size, "black")
                    with source.convert("RGBA") as converted:
                        background.alpha_composite(converted)
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombWarning, Image.DecompressionBombError):
            return None
        self._background, self._background_digest = background, resource.digest
        return background

    def _load_font(self, resource: _FileData, size: int) -> tuple[Any, frozenset[int]] | None:
        from fontTools.ttLib import TTFont, TTLibError
        from PIL import ImageFont

        if resource.status != "ok" or resource.data[:4] in (b"wOF2", b"wOFF"):
            return None
        key = (resource.digest, size)
        cached = self._fonts.get(key)
        if cached:
            self._fonts.move_to_end(key)
            return cached[0], cached[1]
        try:
            with TTFont(BytesIO(resource.data), lazy=True) as parsed:
                if parsed.reader is None or not _bounded_cmap(parsed.reader["cmap"]):
                    return None
                cmap = frozenset(codepoint for codepoint, glyph in (parsed.getBestCmap() or {}).items() if glyph != ".notdef")
            font = ImageFont.truetype(BytesIO(resource.data), size=size)
        except (OSError, ValueError, KeyError, IndexError, OverflowError, struct.error, AssertionError, TTLibError):
            return None
        cost = len(resource.data)
        while self._fonts and (
            len(self._fonts) >= self.limits.max_font_cache_entries or self._font_cache_bytes + cost > self.limits.max_font_cache_bytes
        ):
            _, removed = self._fonts.popitem(last=False)
            self._font_cache_bytes -= removed[2]
        if cost <= self.limits.max_font_cache_bytes:
            self._fonts[key] = (font, cmap, cost)
            self._font_cache_bytes += cost
        return font, cmap

    def _text_runs(self, text: str, obj: _Object, snapshot: _Snapshot) -> list[tuple[str, Any]]:
        candidates = (snapshot.template.fonts.get(obj.font, _FileData("missing")), snapshot.template.fallback)
        loaded = [font for resource in candidates if (font := self._load_font(resource, max(1, round(obj.h)))) is not None]
        required = {ord(character) for character in text}
        if loaded and required.issubset(loaded[0][1]):
            return [(text, loaded[0][0])]
        runs: list[tuple[str, Any]] = []
        for character in text:
            font = next((font for font, cmap in loaded if ord(character) in cmap), None)
            if runs and runs[-1][1] is font:
                runs[-1] = (runs[-1][0] + character, font)
            else:
                runs.append((character, font))
        return runs

    def _font_warning(self, texts: Mapping[str, str], objects: tuple[_Object, ...], snapshot: _Snapshot) -> str | None:
        """Inspect the same glyph choices only when preparing a design preview."""
        fallback_used = False
        missing_glyph = False
        for obj in objects:
            if obj.type == "qr":
                continue
            text = re.sub(r"[\t\n\v\f\r]", " ", texts[obj.type])
            if not text:
                continue
            selected = self._load_font(snapshot.template.fonts.get(obj.font, _FileData("missing")), max(1, round(obj.h))) if obj.font >= 0 else None
            for _, font in self._text_runs(text, obj, snapshot):
                if font is None:
                    missing_glyph = True
                elif obj.font >= 0 and (selected is None or font is not selected[0]):
                    fallback_used = True
        if missing_glyph and fallback_used:
            return "Для части текста используется запасной шрифт. Символы, которых нет в обоих шрифтах, показаны квадратиками."
        if missing_glyph:
            return "Часть символов не поддерживается выбранным и запасным шрифтом и показана квадратиками."
        if fallback_used:
            return "Для части текста используется запасной шрифт: выбранный шрифт недоступен или не содержит нужных символов."
        return None

    def _draw_text(self, image: Any, text: str, obj: _Object, snapshot: _Snapshot) -> None:
        from PIL import Image, ImageDraw

        if not text:
            return
        text = re.sub(r"[\t\n\v\f\r]", " ", text)
        if len(text) > self.limits.max_text_chars:
            raise RenderError("text_limit")
        runs = self._text_runs(text, obj, snapshot)
        draw = ImageDraw.Draw(image)
        advance = 0.0
        bounds: list[tuple[float, float, float, float]] = []
        for value, font in runs:
            if font is None:
                bounds.append((advance, -obj.h * 0.75, advance + len(value) * obj.h * 0.65, 0))
                advance += len(value) * obj.h * 0.65
            else:
                left, top, right, bottom = draw.textbbox((advance, 0), value, font=font, anchor="ls")
                bounds.append((left, top, right, bottom))
                advance += float(font.getlength(value))
        left = math.floor(min(box[0] for box in bounds))
        top = math.floor(min(box[1] for box in bounds))
        right = math.ceil(max(box[2] for box in bounds))
        bottom = math.ceil(max(box[3] for box in bounds))
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            return
        if width * height > self.limits.max_text_pixels or max(width, height) > self.limits.max_image_dimension * 16:
            raise RenderError("text_limit")
        scale = min(1.0, obj.w / advance) if advance else 1.0
        layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        try:
            painter = ImageDraw.Draw(layer)
            offset = 0.0
            for value, font in runs:
                if font is None:
                    for _ in value:
                        x = round(offset - left + obj.h * 0.08)
                        y = round(-top - obj.h * 0.7)
                        painter.rectangle(
                            (x, y, x + max(1, round(obj.h * 0.45)), y + max(1, round(obj.h * 0.65))),
                            outline=obj.color,
                            width=max(1, round(obj.h / 18)),
                        )
                        offset += obj.h * 0.65
                else:
                    painter.text((offset - left, -top), value, font=font, anchor="ls", fill=obj.color)
                    offset += float(font.getlength(value))
            if scale < 1:
                resized = layer.resize((max(1, round(width * scale)), height), Image.Resampling.LANCZOS)
                layer.close()
                layer = resized
            image.alpha_composite(layer, (round(obj.x + left * scale), round(obj.y + obj.h * 0.8 + top)))
        finally:
            layer.close()

    def _qr_matrix(self, code: str) -> list[list[bool]]:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_H
        from qrcode.exceptions import DataOverflowError

        try:
            qr = qrcode.QRCode(error_correction=ERROR_CORRECT_H, box_size=10, border=2)
            qr.add_data(code)
            qr.make(fit=True)
            return qr.get_matrix()
        except (ValueError, DataOverflowError):
            raise RenderError("invalid_ticket_code") from None

    def _qr_safe(self, background: Any, objects: tuple[_Object, ...], matrix: list[list[bool]]) -> bool:
        """A preview warning only; support light modules on a dark design too."""
        obj = next(obj for obj in objects if obj.type == "qr")
        x, y, width, height = map(round, (obj.x, obj.y, obj.w, obj.h))
        if width != height or width < len(matrix) * 3 or x < 0 or y < 0 or x + width > background.width or y + height > background.height:
            return False
        if obj.color[3] != 255:
            return False
        with background.crop((x, y, x + width, y + height)) as region:
            extrema = region.getextrema()[:3]
            foreground = sum(obj.color[:3]) / 3
            if foreground <= 96 and any(low < 200 for low, _ in extrema):
                return False
            if foreground >= 200 and any(high > 96 for _, high in extrema):
                return False
            if 96 < foreground < 200:
                return False
        return True

    @staticmethod
    def _draw_qr(image: Any, matrix: list[list[bool]], obj: _Object) -> None:
        from PIL import Image

        # Resize a module grid with nearest-neighbour, matching the existing Canvas QR.
        with Image.new("RGBA", (len(matrix), len(matrix)), (0, 0, 0, 0)) as grid:
            grid.putdata([obj.color if enabled else (0, 0, 0, 0) for row in matrix for enabled in row])
            with grid.resize((max(1, round(obj.w)), max(1, round(obj.h))), Image.Resampling.NEAREST) as qr:
                image.alpha_composite(qr, (round(obj.x), round(obj.y)))

    @staticmethod
    def _standard_objects() -> tuple[_Object, ...]:
        return (
            _Object("event", 50, 46, 1090, 48, (24, 44, 68, 255)),
            _Object("variant", 50, 128, 680, 32, (59, 81, 103, 255)),
            _Object("name", 50, 218, 680, 44, (24, 44, 68, 255)),
            _Object("dates", 50, 316, 680, 28, (59, 81, 103, 255)),
            _Object("promo", 50, 398, 680, 28, (59, 81, 103, 255)),
            _Object("price", 50, 464, 680, 40, (24, 44, 68, 255)),
            _Object("code", 50, 602, 1090, 30, (24, 44, 68, 255)),
            _Object("qr", 790, 164, 360, 360, (0, 0, 0, 255)),
        )

    def render(self, ticket: TicketRenderData, resources: TicketRenderResources) -> RenderedTicket:
        return self.render_prepared(self.prepare(ticket, resources))

    def render_prepared(self, snapshot: _Snapshot) -> RenderedTicket:
        self._ensure_open()
        try:
            return self._render(snapshot)
        except RenderError:
            raise
        except ImportError:
            raise RenderError("renderer_unavailable") from None
        except MemoryError:
            raise RenderError("resource_limit") from None
        except (OSError, ValueError, OverflowError):
            raise RenderError("rendering_failed") from None

    def _render(self, snapshot: _Snapshot) -> RenderedTicket:
        from PIL import Image

        ticket = snapshot.ticket
        matrix = self._qr_matrix(ticket.code)
        background = self._decode_background(snapshot.template.image)
        objects = snapshot.template.objects
        if background is not None and objects is not None:
            image = background.copy()
        else:
            if 1200 > self.limits.max_image_dimension or 1200 * 700 > self.limits.max_image_pixels:
                raise RenderError("resource_limit")
            image = Image.new("RGBA", (1200, 700), (244, 247, 251, 255))
            from PIL import ImageDraw

            draw = ImageDraw.Draw(image)
            draw.rectangle((0, 0, 1200, 12), fill=(39, 92, 144, 255))
            draw.rounded_rectangle((764, 138, 1174, 550), radius=22, fill="white")
            draw.line((50, 574, 1150, 574), fill=(203, 214, 226, 255), width=2)
            objects = self._standard_objects()
            if any(obj.h > self.limits.max_font_size for obj in objects if obj.type != "qr"):
                image.close()
                raise RenderError("resource_limit")
            if len(matrix) * 3 > 360:
                image.close()
                raise RenderError("invalid_ticket_code")
        texts = _ticket_texts(ticket)
        try:
            for obj in objects:
                if obj.type == "qr":
                    self._draw_qr(image, matrix, obj)
                else:
                    self._draw_text(image, texts[obj.type], obj, snapshot)
            with _BoundedBuffer(self.limits.max_png_bytes) as output:
                with image.convert("RGB") as rgb:
                    rgb.save(output, format="PNG", compress_level=6)
                return RenderedTicket(ticket.ticket_id, snapshot.fingerprint, output.getvalue())
        finally:
            image.close()


def render_ticket_png(
    ticket: TicketRenderData,
    resources: TicketRenderResources,
    *,
    limits: RenderLimits = RenderLimits(),
) -> RenderedTicket:
    """Render one PNG; use TicketRenderBatch for resource reuse across an order."""
    with TicketRenderBatch(limits=limits) as batch:
        return batch.render(ticket, resources)


def preview_ticket_png(ticket: TicketRenderData, resources: TicketRenderResources) -> tuple[RenderedTicket, list[str]]:
    """Render once at design changes; visual checks never replace the chosen design."""
    messages: list[str] = []
    with TicketRenderBatch() as batch:
        snapshot = batch.prepare(ticket, resources)
        background = batch._decode_background(snapshot.template.image)
        if background is None or snapshot.template.objects is None:
            messages.append("Фон или макет недоступен. Показан стандартный билет.")
            objects = batch._standard_objects()
        else:
            objects = snapshot.template.objects
            placed = {obj.type for obj in objects}
            if "qr" not in placed:
                messages.append("QR-код не размещён. Билет нельзя будет проверить сканером.")
            elif not batch._qr_safe(background, objects, batch._qr_matrix(ticket.code)):
                messages.append("Проверьте размер, положение и контраст QR-кода. Сделайте пробное сканирование с телефона.")
            labels = (("name", "имя посетителя"), ("code", "номер билета"), ("promo", "промокод"), ("price", "цена"))
            missing = [label for kind, label in labels if kind not in placed]
            if missing:
                messages.append("Не размещены: " + ", ".join(missing) + ". Эти данные не будут напечатаны на билете.")
            if any(obj.x < 0 or obj.y < 0 or obj.x + obj.w > background.width or obj.y + obj.h > background.height for obj in objects):
                messages.append("Часть элементов выходит за границы билета. Макет сохранён без изменения координат.")
        font_warning = batch._font_warning(_ticket_texts(ticket), objects, snapshot)
        if font_warning is not None:
            messages.append(font_warning)
        return batch.render_prepared(snapshot), messages
