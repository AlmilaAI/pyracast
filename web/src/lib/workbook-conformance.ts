import type {
    Feature,
    FileContent,
} from "write-excel-file/universal-single-thread";

// The order Excel expects inside a font.
const FONT_PARTS = ["b", "i", "strike", "u", "sz", "color", "name", "family"];

const partName = (part: string) => /^<(\w+)/.exec(part)?.[1] ?? "";

function orderedFont(parts: string): string {
    const known = (parts.match(/<[^>]+\/>/g) ?? []).filter(
        (part) => !part.startsWith("<color theme"),
    );
    return known
        .toSorted(
            (a, b) =>
                FONT_PARTS.indexOf(partName(a)) -
                FONT_PARTS.indexOf(partName(b)),
        )
        .join("");
}

const NORMAL_STYLE =
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>';
const STYLE_NAMES =
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>';

const styles = (xml: string) =>
    xml
        .replace(
            /<font>(.*?)<\/font>/g,
            (_, parts: string) => `<font>${orderedFont(parts)}</font>`,
        )
        .replace("<cellXfs", `${NORMAL_STYLE}<cellXfs`)
        .replace("</cellXfs>", `</cellXfs>${STYLE_NAMES}`);

// write-excel-file names a pane that a frozen row alone does not have; Excel for Android then asks to repair the file.
const frozenHeader = (xml: string) =>
    xml.replace(
        /<pane [^>]*\/>/,
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/><selection pane="bottomLeft" activeCell="A2" sqref="A2"/>',
    );

export const conformance: Feature<FileContent | string> = {
    files: {
        transform: {
            "xl/styles.xml": { transform: styles },
            "xl/workbook.xml": {
                transform: (xml) => xml.replace("<definedNames/>", ""),
            },
            "xl/worksheets/sheet{id}.xml": { transform: frozenHeader },
        },
    },
};
