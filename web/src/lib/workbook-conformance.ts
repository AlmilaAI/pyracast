import type {
    Feature,
    FileContent,
    SheetOptions,
} from "write-excel-file/universal-single-thread";

// The order Excel expects inside a font.
const FONT_PARTS = ["b", "i", "strike", "u", "sz", "color", "name", "family"];
const NORMAL_STYLE =
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>';
const STYLE_NAMES =
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>';
const SHEET_PR = '<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>';
const PORTRAIT_A4 =
    '<pageMargins left="0.5" right="0.5" top="0.7" bottom="0.7" header="0.3" footer="0.3"/>' +
    '<pageSetup paperSize="9" orientation="portrait" fitToWidth="1" fitToHeight="0"/>';

const partName = (part: string) => /^<(\w+)/.exec(part)?.[1] ?? "";

function selfClosingTags(parts: string): string[] {
    const tags: string[] = [];
    let pos = 0;
    while (pos < parts.length) {
        const open = parts.indexOf("<", pos);
        if (open === -1) break;
        const close = parts.indexOf(">", open + 1);
        if (close === -1) break;
        if (close > open + 2 && parts[close - 1] === "/") {
            tags.push(parts.slice(open, close + 1));
        }
        pos = close + 1;
    }
    return tags;
}

const orderedFont = (parts: string) =>
    selfClosingTags(parts)
        .filter((part) => !part.startsWith("<color theme"))
        .toSorted(
            (a, b) =>
                FONT_PARTS.indexOf(partName(a)) -
                FONT_PARTS.indexOf(partName(b)),
        )
        .join("");

const styles = (xml: string) =>
    xml
        .replace(
            /<font>(.*?)<\/font>/g,
            (_, parts: string) => `<font>${orderedFont(parts)}</font>`,
        )
        .replace("<cellXfs", `${NORMAL_STYLE}<cellXfs`)
        .replace("</cellXfs>", `</cellXfs>${STYLE_NAMES}`);

const escapeXml = (text: string) =>
    text
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&apos;");

function workbook(
    xml: string,
    sheetsOptions: SheetOptions<FileContent | string>[],
): string {
    const titles = sheetsOptions
        .map((option, index) =>
            option.sheet
                ? `<definedName name="_xlnm.Print_Titles" localSheetId="${index}">${escapeXml(`'${option.sheet.replaceAll("'", "''")}'!$1:$1`)}</definedName>`
                : "",
        )
        .join("");
    return xml.replace(
        "<definedNames/>",
        titles ? `<definedNames>${titles}</definedNames>` : "",
    );
}

// write-excel-file names a pane that a frozen row alone does not have; Excel for Android then asks to repair the file.
function worksheet(xml: string): string {
    const base = xml
        .replace(
            /<pane [^>]*\/>/,
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/><selection pane="bottomLeft" activeCell="A2" sqref="A2"/>',
        )
        .replace("<dimension ", `${SHEET_PR}<dimension `);
    return base.includes("<pageSetup ")
        ? base.replace(
              /<pageSetup ([^>]*)\/>/,
              '<pageSetup $1 fitToWidth="1" fitToHeight="0"/>',
          )
        : base.replace("</worksheet>", `${PORTRAIT_A4}</worksheet>`);
}

export const conformance = {
    files: {
        transform: {
            "xl/styles.xml": { transform: styles },
            "xl/workbook.xml": { transform: workbook },
            "xl/worksheets/sheet{id}.xml": { transform: worksheet },
        },
    },
} satisfies Feature<FileContent | string>;
