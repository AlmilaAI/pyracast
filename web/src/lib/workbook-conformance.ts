import type {
    Feature,
    FileContent,
    SheetOptions,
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

const escapeXml = (text: string) =>
    text
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&apos;");

const printTitle = (sheetName: string, index: number) => {
    const quoted = `'${sheetName.replaceAll("'", "''")}'!$1:$1`;
    return `<definedName name="_xlnm.Print_Titles" localSheetId="${index}">${escapeXml(quoted)}</definedName>`;
};

function workbook(
    xml: string,
    sheetsOptions: SheetOptions<FileContent | string>[],
): string {
    const titles = sheetsOptions
        .map((option, index) =>
            option.sheet ? printTitle(option.sheet, index) : "",
        )
        .join("");
    return xml.replace(
        "<definedNames/>",
        titles ? `<definedNames>${titles}</definedNames>` : "",
    );
}

const SHEET_PR = '<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>';
const PAGE_MARGINS =
    '<pageMargins left="0.5" right="0.5" top="0.7" bottom="0.7" header="0.3" footer="0.3"/>';
const PORTRAIT_A4 =
    '<pageSetup paperSize="9" orientation="portrait" fitToWidth="1" fitToHeight="0"/>';

// write-excel-file names a pane that a frozen row alone does not have; Excel for Android then asks to repair the file.
function worksheet(xml: string): string {
    let fixed = xml.replace(
        /<pane [^>]*\/>/,
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/><selection pane="bottomLeft" activeCell="A2" sqref="A2"/>',
    );
    if (!fixed.includes("<sheetPr")) {
        fixed = fixed.replace("<dimension ", `${SHEET_PR}<dimension `);
    }
    if (fixed.includes("<pageSetup ")) {
        fixed = fixed.replace(
            /<pageSetup ([^>]*)\/>/,
            '<pageSetup $1 fitToWidth="1" fitToHeight="0"/>',
        );
    } else {
        fixed = fixed.replace(
            "</worksheet>",
            `${PAGE_MARGINS}${PORTRAIT_A4}</worksheet>`,
        );
    }
    return fixed;
}

export const conformance: Feature<FileContent | string> = {
    files: {
        transform: {
            "xl/styles.xml": { transform: styles },
            "xl/workbook.xml": { transform: workbook },
            "xl/worksheets/sheet{id}.xml": { transform: worksheet },
        },
    },
};
