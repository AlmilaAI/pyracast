# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pillow==13.0.0",
#   "pillow-avif-plugin==1.6.0",
# ]
# ///
"""Encode responsive 16:9 AVIF, WebP and JPEG guide covers into web/public/guides/."""

from __future__ import annotations

import argparse
from pathlib import Path

import pillow_avif  # noqa: F401
from PIL import Image

WIDTHS = (480, 960, 1344)
TURKISH_COVERS = (
    "kgup-kapak",
    "tahmin-dogruluk-kapak",
    "toplayici-ges-kapak",
    "lisanssiz-10-yil-kapak",
)


def encode_cover(source: Path, stem: str, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as raw:
        image = raw.convert("RGB")
        for width in WIDTHS:
            height = round(width * 9 / 16)
            resized = image.resize((width, height), Image.Resampling.LANCZOS)
            resized.save(
                out_dir / f"{stem}-{width}.avif",
                format="AVIF",
                quality=58,
                speed=4,
            )
            resized.save(
                out_dir / f"{stem}-{width}.webp",
                format="WEBP",
                quality=78,
                method=6,
            )
            resized.save(
                out_dir / f"{stem}-{width}.jpg",
                format="JPEG",
                quality=80,
                optimize=True,
                progressive=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", type=Path, help="Folder containing source 16:9 JPEGs")
    parser.add_argument(
        "-o",
        "--out-dir",
        type=Path,
        default=Path("web/public/guides"),
        help="Destination folder for responsive variants",
    )
    args = parser.parse_args()
    for stem in TURKISH_COVERS:
        source = args.source_dir / f"{stem}.jpg"
        if not source.exists():
            raise FileNotFoundError(source)
        encode_cover(source, stem, args.out_dir)


if __name__ == "__main__":
    main()
