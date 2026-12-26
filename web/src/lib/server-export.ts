import { sendDownload } from "@/lib/api/lane";
import { XLSX } from "@/lib/export-file";
import { saveFile } from "@/lib/save-file";

const filenamePattern =
    /(?:^|;)\s*filename=("?)([a-z0-9_.-]+\.xlsx)\1(?=\s*(?:;|$))/i;

function workbookFilename(
    disposition: string | null,
    fallback: string,
): string {
    return filenamePattern.exec(disposition ?? "")?.[2] ?? fallback;
}

export async function downloadServerWorkbook(
    url: string,
    language: string,
    fallbackFilename: string,
): Promise<void> {
    const { blob, disposition } = await sendDownload(url, XLSX, language);
    saveFile(blob, workbookFilename(disposition, fallbackFilename));
}
