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
FONT_EXTENSIONS = frozenset((".ttf", ".otf", ".woff", ".woff2"))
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
class _Snapshot:
    objects: tuple[_Object, ...] | None
    image: _FileData
    fonts: dict[int, _FileData]
    fallback: _FileData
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


def _normalize_pattern(pattern: Mapping[str, object] | str | None, limits: RenderLimits) -> tuple[_Object, ...] | None:
    try:
        if isinstance(pattern, str):
            if len(pattern) > limits.max_pattern_chars:
                return None
            pattern = json.loads(pattern)
        if not isinstance(pattern, Mapping):
            return None
        objects = pattern.get("objects")
        if not isinstance(objects, (list, tuple)) or not 1 <= len(objects) <= limits.max_objects:
            return None
        result = []
        for obj in objects:
            if not isinstance(obj, Mapping) or obj.get("type") not in TEXT_TYPES | {"qr"}:
                return None
            values = [obj[key] for key in ("x", "y", "w", "h")]
            if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
                return None
            x, y, width, height = map(float, values)
            if max(abs(x), abs(y), width, height) > limits.max_image_dimension or width <= 0 or height <= 0:
                return None
            if width * height > limits.max_image_pixels or obj["type"] in TEXT_TYPES and height > limits.max_font_size:
                return None
            font = obj.get("f", -1)
            if type(font) is not int or font < -1 or font > 2_147_483_647:
                return None
            result.append(_Object(obj["type"], x, y, width, height, _color(obj.get("c")), font))
        if sum(obj.type == "qr" for obj in result) != 1:
            return None
        if len({obj.font for obj in result if obj.type in TEXT_TYPES and obj.font >= 0}) > limits.max_fonts:
            return None
        return tuple(result)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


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


def _snapshot(ticket: TicketRenderData, resources: TicketRenderResources, limits: RenderLimits) -> _Snapshot:
    _validate_ticket(ticket, limits)
    objects = _normalize_pattern(resources.pattern, limits)
    image = _read_file(resources.image_path, resources.allowed_roots, IMAGE_EXTENSIONS, limits.max_image_bytes) if objects else _FileData("unused")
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
    document = {
        "version": RENDERER_VERSION,
        "ticket": asdict(ticket),
        "objects": [asdict(obj) for obj in objects] if objects else None,
        "image": (image.status, image.digest),
        "fonts": {key: (value.status, value.digest) for key, value in fonts.items()},
        "fallback": (fallback.status, fallback.digest),
        "limits": asdict(limits),
    }
    fingerprint = hashlib.sha256(json.dumps(document, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
    return _Snapshot(objects, image, fonts, fallback, fingerprint)


def ticket_render_fingerprint(
    ticket: TicketRenderData,
    resources: TicketRenderResources,
    *,
    limits: RenderLimits = RenderLimits(),
) -> str:
    """Hash current values and bounded file bytes, without importing imaging libraries."""
    return _snapshot(ticket, resources, limits).fingerprint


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

    def __init__(self, *, limits: RenderLimits = RenderLimits()):
        self.limits = limits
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
        self._closed = True

    def fingerprint(self, ticket: TicketRenderData, resources: TicketRenderResources) -> str:
        self._ensure_open()
        return ticket_render_fingerprint(ticket, resources, limits=self.limits)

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

    def _font_for_text(self, text: str, obj: _Object, snapshot: _Snapshot) -> Any:
        required = {ord(character) for character in text}
        candidates = (snapshot.fonts.get(obj.font, _FileData("missing")), snapshot.fallback)
        available = False
        for resource in candidates:
            loaded = self._load_font(resource, max(1, round(obj.h)))
            if loaded:
                available = True
                if required.issubset(loaded[1]):
                    return loaded[0]
        raise RenderError("unsupported_glyph" if available else "font_unavailable")

    def _draw_text(self, image: Any, text: str, obj: _Object, snapshot: _Snapshot) -> None:
        from PIL import Image, ImageDraw

        if not text:
            return
        text = re.sub(r"[\t\n\v\f\r]", " ", text)
        if len(text) > self.limits.max_text_chars:
            raise RenderError("text_limit")
        font = self._font_for_text(text, obj, snapshot)
        left, top, right, bottom = ImageDraw.Draw(image).textbbox((0, 0), text, font=font, anchor="ls")
        left, top, right, bottom = math.floor(left), math.floor(top), math.ceil(right), math.ceil(bottom)
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            return
        if width * height > self.limits.max_text_pixels or max(width, height) > self.limits.max_image_dimension * 16:
            raise RenderError("text_limit")
        advance = float(font.getlength(text))
        scale = min(1.0, obj.w / advance) if advance else 1.0
        layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        try:
            ImageDraw.Draw(layer).text((-left, -top), text, font=font, anchor="ls", fill=obj.color)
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
        obj = next(obj for obj in objects if obj.type == "qr")
        x, y, width, height = map(round, (obj.x, obj.y, obj.w, obj.h))
        if width != height or width < len(matrix) * 3 or x < 0 or y < 0 or x + width > background.width or y + height > background.height:
            return False
        if obj.color[3] != 255 or max(obj.color[:3]) > 96:
            return False
        with background.crop((x, y, x + width, y + height)) as region:
            if any(low < 200 for low, _ in region.getextrema()[:3]):
                return False
        # Later text must not paint across the scanner's code.
        for text in objects:
            if text.type in TEXT_TYPES and text.x < x + width and text.x + text.w > x and text.y < y + height and text.y + text.h > y:
                return False
        return True

    @staticmethod
    def _draw_qr(image: Any, matrix: list[list[bool]], obj: _Object) -> None:
        from PIL import Image

        # Resize a module grid with nearest-neighbour, matching the existing Canvas QR.
        with Image.new("RGBA", (len(matrix), len(matrix)), (0, 0, 0, 0)) as grid:
            grid.putdata([obj.color if enabled else (0, 0, 0, 0) for row in matrix for enabled in row])
            with grid.resize((round(obj.w), round(obj.h)), Image.Resampling.NEAREST) as qr:
                image.alpha_composite(qr, (round(obj.x), round(obj.y)))

    @staticmethod
    def _standard_objects() -> tuple[_Object, ...]:
        return (
            _Object("event", 44, 34, 1100, 48, (20, 28, 40, 255)),
            _Object("variant", 44, 108, 690, 36, (20, 28, 40, 255)),
            _Object("name", 44, 190, 690, 44, (0, 0, 0, 255)),
            _Object("dates", 44, 288, 690, 28, (40, 40, 40, 255)),
            _Object("promo", 44, 372, 690, 28, (40, 40, 40, 255)),
            _Object("price", 44, 448, 690, 40, (0, 0, 0, 255)),
            _Object("code", 44, 570, 1100, 30, (0, 0, 0, 255)),
            _Object("qr", 790, 164, 360, 360, (0, 0, 0, 255)),
        )

    def render(self, ticket: TicketRenderData, resources: TicketRenderResources) -> RenderedTicket:
        self._ensure_open()
        snapshot = _snapshot(ticket, resources, self.limits)
        try:
            return self._render(ticket, snapshot)
        except RenderError:
            raise
        except ImportError:
            raise RenderError("renderer_unavailable") from None
        except MemoryError:
            raise RenderError("resource_limit") from None
        except (OSError, ValueError, OverflowError):
            raise RenderError("rendering_failed") from None

    def _render(self, ticket: TicketRenderData, snapshot: _Snapshot) -> RenderedTicket:
        from PIL import Image

        matrix = self._qr_matrix(ticket.code)
        background = self._decode_background(snapshot.image)
        objects = snapshot.objects
        custom = False
        if background is not None and objects is not None and self._qr_safe(background, objects, matrix):
            custom = True
            image = background.copy()
        else:
            if 1200 > self.limits.max_image_dimension or 1200 * 700 > self.limits.max_image_pixels:
                raise RenderError("resource_limit")
            image = Image.new("RGBA", (1200, 700), "white")
            objects = self._standard_objects()
            if any(obj.h > self.limits.max_font_size for obj in objects if obj.type != "qr"):
                image.close()
                raise RenderError("resource_limit")
            if len(matrix) * 3 > 360:
                image.close()
                raise RenderError("invalid_ticket_code")
        texts = {
            "name": ticket.person_name or "",
            "promo": ticket.promocode or "",
            "code": ticket.code,
            "price": "" if ticket.price is None else f"{ticket.price}P",
            "event": _display_label(ticket.event_name or "") or "Билет",
            "variant": _display_label(ticket.type_name or ""),
            "dates": ", ".join(ticket.valid_dates),
        }
        try:
            for obj in objects:
                if obj.type != "qr":
                    self._draw_text(image, texts[obj.type], obj, snapshot)
            # Glyph bearings can exceed their nominal rectangles. Check the actual
            # text pixels as well before placing the QR over a clear light region.
            if custom and not self._qr_safe(image, objects, matrix):
                image.close()
                standard = _Snapshot(None, _FileData("unused"), snapshot.fonts, snapshot.fallback, snapshot.fingerprint)
                return self._render(ticket, standard)
            self._draw_qr(image, matrix, next(obj for obj in objects if obj.type == "qr"))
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
