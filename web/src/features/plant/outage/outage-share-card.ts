import { saveFile } from "@/lib/save-file";
import { brand, brandProperties, workbookColours } from "@/styles/tokens";

export type ShareCardContent = {
    plantName: string;
    title: string;
    period: string;
    deadline: string | null;
    impact: string;
    receipt: string;
    boundary: string;
    filename: string;
};

function wrapLines(
    ctx: CanvasRenderingContext2D,
    text: string,
    maxWidth: number,
    maxLines: number,
): string[] {
    const words = text.split(/\s+/).filter(Boolean);
    const lines: string[] = [];
    let current = "";
    const pushPart = (part: string) => {
        if (!current) {
            current = part;
            return true;
        }
        const candidate = `${current} ${part}`;
        if (ctx.measureText(candidate).width <= maxWidth) {
            current = candidate;
            return true;
        }
        if (lines.length >= maxLines - 1) {
            let trimmed = current;
            while (
                trimmed.length > 1 &&
                ctx.measureText(`${trimmed}…`).width > maxWidth
            ) {
                trimmed = trimmed.slice(0, -1);
            }
            lines.push(`${trimmed}…`);
            current = "";
            return false;
        }
        lines.push(current);
        current = part;
        return true;
    };
    for (const word of words) {
        if (ctx.measureText(word).width <= maxWidth) {
            if (!pushPart(word)) return lines;
            continue;
        }
        // Break unbroken long tokens (e.g. very long names without spaces) so nothing clips past maxWidth.
        let rest = word;
        while (rest.length > 0) {
            let take = rest.length;
            while (
                take > 1 &&
                ctx.measureText(rest.slice(0, take)).width > maxWidth
            ) {
                take -= 1;
            }
            const chunk = rest.slice(0, take);
            rest = rest.slice(take);
            if (!pushPart(chunk)) return lines;
        }
    }
    if (current) lines.push(current);
    return lines;
}

function drawLines(
    ctx: CanvasRenderingContext2D,
    text: string,
    x: number,
    y: number,
    maxWidth: number,
    lineHeight: number,
    maxLines: number,
): number {
    const lines = wrapLines(ctx, text, maxWidth, maxLines);
    for (const [row, line] of lines.entries()) {
        ctx.fillText(line, x, y + row * lineHeight);
    }
    return y + lines.length * lineHeight;
}

export async function downloadOutageShareCard(
    content: ShareCardContent,
): Promise<void> {
    const width = 880;
    const minHeight = 480;
    const measureCanvas = document.createElement("canvas");
    const mctx = measureCanvas.getContext("2d");
    if (!mctx) throw new Error("Canvas 2D unavailable.");

    mctx.font = "700 28px system-ui, -apple-system, sans-serif";
    const titleLines = wrapLines(mctx, content.title, width - 80, 2);
    mctx.font = "500 20px system-ui, -apple-system, sans-serif";
    const periodLines = wrapLines(mctx, content.period, width - 80, 2);
    const deadlineLines = content.deadline
        ? wrapLines(mctx, content.deadline, width - 80, 2)
        : [];
    const impactLines = wrapLines(mctx, content.impact, width - 80, 2);
    mctx.font = "600 20px system-ui, -apple-system, sans-serif";
    const receiptLines = wrapLines(mctx, content.receipt, width - 112, 3);
    mctx.font = "400 16px system-ui, -apple-system, sans-serif";
    const boundaryLines = wrapLines(mctx, content.boundary, width - 80, 3);

    const receiptBoxHeight = Math.max(54, receiptLines.length * 28 + 24);
    const contentBottom =
        134 +
        titleLines.length * 36 +
        14 +
        periodLines.length * 30 +
        (deadlineLines.length ? 8 + deadlineLines.length * 30 : 0) +
        12 +
        impactLines.length * 30 +
        8 +
        receiptBoxHeight +
        24 +
        boundaryLines.length * 22 +
        20;
    const height = Math.max(minHeight, contentBottom);

    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Canvas 2D unavailable.");

    ctx.fillStyle = brandProperties["--cream-39"];
    ctx.fillRect(0, 0, width, height);

    ctx.fillStyle = brand.forest;
    ctx.fillRect(0, 0, width, 84);

    ctx.fillStyle = workbookColours.headerText;
    ctx.font = "600 22px system-ui, -apple-system, sans-serif";
    drawLines(ctx, content.plantName, 40, 52, width - 80, 28, 1);

    ctx.fillStyle = brand.forest;
    ctx.font = "700 28px system-ui, -apple-system, sans-serif";
    let y = drawLines(ctx, content.title, 40, 134, width - 80, 36, 2);

    ctx.font = "500 20px system-ui, -apple-system, sans-serif";
    y += 14;
    y = drawLines(ctx, content.period, 40, y, width - 80, 30, 2);

    if (content.deadline) {
        ctx.fillStyle = brandProperties["--amber-755"];
        y += 8;
        y = drawLines(ctx, content.deadline, 40, y, width - 80, 30, 2);
    }

    ctx.fillStyle = brand.forest;
    y += 12;
    y = drawLines(ctx, content.impact, 40, y, width - 80, 30, 2);

    ctx.fillStyle = brandProperties["--teal-65"];
    ctx.fillRect(40, y + 8, width - 80, receiptBoxHeight);
    ctx.fillStyle = brandProperties["--teal-824"];
    ctx.font = "600 20px system-ui, -apple-system, sans-serif";
    drawLines(ctx, content.receipt, 56, y + 40, width - 112, 28, 3);

    ctx.fillStyle = brandProperties["--forest-822"];
    ctx.font = "400 16px system-ui, -apple-system, sans-serif";
    const boundaryStartY = height - 20 - (boundaryLines.length - 1) * 22;
    drawLines(ctx, content.boundary, 40, boundaryStartY, width - 80, 22, 3);

    const blob = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob(resolve, "image/png"),
    );
    if (!blob) throw new Error("PNG encoding failed.");
    saveFile(blob, content.filename);
}
