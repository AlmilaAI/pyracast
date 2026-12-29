# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "brotli==1.2.1",
#   "fonttools==4.69.1",
# ]
# ///
"""Rebuild web/public/solar/dm.woff2 from upstream DM Sans with tnum and Euro."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from fontTools import subset
from fontTools.ttLib import TTFont
from fontTools.ttLib.tables import _g_l_y_f as glyf_mod
from fontTools.ttLib.tables import otTables
from fontTools.ttLib.tables._g_v_a_r import TupleVariation
from fontTools.varLib.hvar import add_HVAR
from fontTools.varLib.instancer import instantiateVariableFont

TABULAR_CELL = 700
DIGITS = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
)
# Exact 140 codepoints from the original subset plus U+20AC (Euro sign).
CODEPOINTS = [
    *range(0x0020, 0x007F),
    0x00A0,
    0x00AB,
    0x00B0,
    0x00B1,
    0x00B7,
    0x00BB,
    0x00BD,
    0x00C2,
    0x00C7,
    0x00CE,
    0x00D6,
    0x00D7,
    0x00DB,
    0x00DC,
    0x00E2,
    0x00E7,
    0x00EE,
    0x00F6,
    0x00F7,
    0x00FB,
    0x00FC,
    0x011E,
    0x011F,
    0x0130,
    0x0131,
    0x015E,
    0x015F,
    0x2013,
    0x2014,
    0x2018,
    0x2019,
    0x201C,
    0x201D,
    0x2026,
    0x20AC,
    0x20BA,
    0x2190,
    0x2191,
    0x2192,
    0x2193,
    0x2194,
    0x2197,
    0x2212,
    0x221A,
    0x2264,
    0x2265,
]


def _append_tnum_feature(font: TTFont) -> None:
    gsub = font["GSUB"].table
    subtable = otTables.SingleSubst()
    subtable.mapping = {name: f"{name}.tnum" for name in DIGITS}

    lookup = otTables.Lookup()
    lookup.LookupType = 1
    lookup.LookupFlag = 0
    lookup.SubTable = [subtable]
    lookup.SubTableCount = 1

    lookup_index = len(gsub.LookupList.Lookup)
    gsub.LookupList.Lookup.append(lookup)
    gsub.LookupList.LookupCount = len(gsub.LookupList.Lookup)

    feature = otTables.Feature()
    feature.FeatureParams = None
    feature.LookupListIndex = [lookup_index]
    feature.LookupCount = 1

    record = otTables.FeatureRecord()
    record.FeatureTag = "tnum"
    record.Feature = feature

    feature_index = len(gsub.FeatureList.FeatureRecord)
    gsub.FeatureList.FeatureRecord.append(record)
    gsub.FeatureList.FeatureCount = len(gsub.FeatureList.FeatureRecord)

    for script_record in gsub.ScriptList.ScriptRecord:
        script = script_record.Script
        lang_systems = []
        if script.DefaultLangSys is not None:
            lang_systems.append(script.DefaultLangSys)
        lang_systems.extend(lr.LangSys for lr in script.LangSysRecord)
        for lang_sys in lang_systems:
            lang_sys.FeatureIndex.append(feature_index)
            lang_sys.FeatureCount = len(lang_sys.FeatureIndex)


def _add_tabular_digits(font: TTFont) -> None:
    bold = instantiateVariableFont(font, {"wght": 700}, inplace=False)
    glyph_order = list(font.getGlyphOrder())
    glyf: Any = font["glyf"]
    hmtx: Any = font["hmtx"]
    gvar: Any = font["gvar"]
    gdef_classes: dict[str, int] | None = None
    if "GDEF" in font and font["GDEF"].table.GlyphClassDef is not None:
        gdef_classes = font["GDEF"].table.GlyphClassDef.classDefs

    for name in DIGITS:
        tnum_name = f"{name}.tnum"
        adv_400, lsb_400 = hmtx[name]
        adv_700 = bold["hmtx"][name][0]
        dx_400 = round((TABULAR_CELL - adv_400) / 2)
        dx_700 = round((TABULAR_CELL - adv_700) / 2)
        delta_dx = dx_700 - dx_400

        glyph = glyf_mod.Glyph()
        glyph.numberOfContours = -1
        comp = glyf_mod.GlyphComponent()
        comp.glyphName = name
        comp.x = dx_400
        comp.y = 0
        comp.flags = 0x0002
        glyph.components = [comp]
        glyf[tnum_name] = glyph
        glyph.recalcBounds(glyf)

        hmtx[tnum_name] = (TABULAR_CELL, lsb_400 + dx_400)
        gvar.variations[tnum_name] = [
            TupleVariation(
                {"wght": (0.0, 1.0, 1.0)},
                [(delta_dx, 0), (0, 0), (0, 0), (0, 0), (0, 0)],
            )
        ]
        if gdef_classes is not None and name in gdef_classes:
            gdef_classes[tnum_name] = gdef_classes[name]
        glyph_order.append(tnum_name)

    font.setGlyphOrder(glyph_order)
    font["maxp"].numGlyphs = len(glyph_order)
    if "HVAR" in font:
        del font["HVAR"]
    add_HVAR(font)
    _append_tnum_feature(font)


def build_font(source: Path, output: Path) -> None:
    font = TTFont(source)
    instantiateVariableFont(font, {"opsz": 14, "wght": (400, 700)}, inplace=True)

    options = subset.Options()
    options.layout_features = ["liga", "kern"]
    options.glyph_names = True
    options.notdef_outline = True
    subsetter = subset.Subsetter(options=options)
    subsetter.populate(unicodes=CODEPOINTS)
    subsetter.subset(font)

    _add_tabular_digits(font)

    font.flavor = "woff2"
    output.parent.mkdir(parents=True, exist_ok=True)
    font.save(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Path to upstream DMSans[opsz,wght].ttf")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("web/public/solar/dm.woff2"),
        help="Destination WOFF2 path",
    )
    args = parser.parse_args()
    build_font(args.source, args.output)


if __name__ == "__main__":
    main()
