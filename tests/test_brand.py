"""The brand folder only holds images Home Assistant uses, in the right sizes.

Hassfest checks this too, but only warns for a custom integration; the HACS
store refuses a repository on that warning. Checking it here as well catches
it before anything is uploaded.
"""

from __future__ import annotations

from pathlib import Path
import struct

BRAND = Path(__file__).parent.parent / "custom_components" / "nec_cinema" / "brand"

ALLOWED = {
    f"{dark}{kind}{size}.png"
    for dark in ("", "dark_")
    for kind in ("icon", "logo")
    for size in ("", "@2x")
}
ICON_SIZES = {"icon.png": 256, "icon@2x.png": 512}
LOGO_SHORTEST_SIDE = {"logo.png": (128, 256), "logo@2x.png": (256, 512)}


def _png_size(path: Path) -> tuple[int, int]:
    """Return the width and height from the PNG header."""
    header = path.read_bytes()[:24]
    if header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise AssertionError(f"{path.name} is not a PNG image")
    width, height = struct.unpack(">II", header[16:24])
    return width, height


def test_only_brand_images() -> None:
    """Nothing but the image files Home Assistant serves."""
    names = {path.name for path in BRAND.iterdir()}
    assert "icon.png" in names
    assert names <= ALLOWED, f"not a brand image: {sorted(names - ALLOWED)}"


def test_brand_image_sizes() -> None:
    """Icons are square at their exact size, logos within the allowed range."""
    for path in BRAND.iterdir():
        base = path.name.removeprefix("dark_")
        size = _png_size(path)
        if base in ICON_SIZES:
            assert size == (ICON_SIZES[base], ICON_SIZES[base]), path.name
        else:
            low, high = LOGO_SHORTEST_SIDE[base]
            assert low <= min(size) <= high, path.name
        if "@2x" in base:
            assert (BRAND / path.name.replace("@2x", "")).exists(), path.name


def test_retina_icon_differs_from_icon() -> None:
    """An @2x file identical to its fallback is pointless and reported."""
    icon = BRAND / "icon.png"
    retina = BRAND / "icon@2x.png"
    if retina.exists():
        assert retina.read_bytes() != icon.read_bytes()
