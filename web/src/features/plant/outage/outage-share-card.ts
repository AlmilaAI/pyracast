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

function drawMeasuredLines(
    ctx: CanvasRenderingContext2D,
    lines: readonly string[],
    x: number,
    y: number,
    lineHeight: number,
): number {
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

    mctx.font = "600 22px system-ui, -apple-system, sans-serif";
    const plantLines = wrapLines(mctx, content.plantName, width - 80, 1);
    mctx.font = "700 28px system-ui, -apple-system, sans-serif";
    const titleLines = wrapLines(mctx, content.title, width - 80, 2);
    mctx.font = "500 20px system-ui, -apple-system, sans-serif";
    const periodLines = wrapLines(mctx, content.period, width - 80, 2);
    const deadlineLines = content.deadline
        ? wrapLines(mctx, content.deadline, width - 80, 2)
        : [];
    const impactLines = wrapLines(mctx, content.impact, width - 80, 2);
    // Never truncate receipt status, name, author marker, timestamp, or filing boundary warning.
    mctx.font = "600 20px system-ui, -apple-system, sans-serif";
    const receiptLines = wrapLines(
        mctx,
        content.receipt,
        width - 112,
        Number.POSITIVE_INFINITY,
    );
    mctx.font = "400 16px system-ui, -apple-system, sans-serif";
    const boundaryLines = wrapLines(
        mctx,
        content.boundary,
        width - 80,
        Number.POSITIVE_INFINITY,
    );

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
    drawMeasuredLines(ctx, plantLines, 40, 52, 28);

    ctx.fillStyle = brand.forest;
    ctx.font = "700 28px system-ui, -apple-system, sans-serif";
    let y = drawMeasuredLines(ctx, titleLines, 40, 134, 36);

    ctx.font = "500 20px system-ui, -apple-system, sans-serif";
    y += 14;
    y = drawMeasuredLines(ctx, periodLines, 40, y, 30);

    if (deadlineLines.length) {
        ctx.fillStyle = brandProperties["--amber-755"];
        y += 8;
        y = drawMeasuredLines(ctx, deadlineLines, 40, y, 30);
    }

    ctx.fillStyle = brand.forest;
    y += 12;
    y = drawMeasuredLines(ctx, impactLines, 40, y, 30);

    ctx.fillStyle = brandProperties["--teal-65"];
    ctx.fillRect(40, y + 8, width - 80, receiptBoxHeight);
    ctx.fillStyle = brandProperties["--teal-824"];
    ctx.font = "600 20px system-ui, -apple-system, sans-serif";
    drawMeasuredLines(ctx, receiptLines, 56, y + 40, 28);

    ctx.fillStyle = brandProperties["--forest-822"];
    ctx.font = "400 16px system-ui, -apple-system, sans-serif";
    const boundaryStartY = height - 20 - (boundaryLines.length - 1) * 22;
    drawMeasuredLines(ctx, boundaryLines, 40, boundaryStartY, 22);

    const blob = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob(resolve, "image/png"),
    );
    if (!blob) throw new Error("PNG encoding failed.");
    saveFile(blob, content.filename);
}
