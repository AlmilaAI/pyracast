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

function drawLines(
    ctx: CanvasRenderingContext2D,
    text: string,
    x: number,
    y: number,
    maxWidth: number,
    lineHeight: number,
    maxLines: number,
): number {
    const words = text.split(/\s+/);
    let current = "";
    let row = 0;
    for (const word of words) {
        const candidate = current ? `${current} ${word}` : word;
        if (ctx.measureText(candidate).width <= maxWidth) {
            current = candidate;
            continue;
        }
        if (row >= maxLines - 1) {
            ctx.fillText(`${current}…`, x, y + row * lineHeight);
            return y + (row + 1) * lineHeight;
        }
        ctx.fillText(current, x, y + row * lineHeight);
        current = word;
        row += 1;
    }
    if (current) {
        ctx.fillText(current, x, y + row * lineHeight);
        row += 1;
    }
    return y + row * lineHeight;
}

export async function downloadOutageShareCard(
    content: ShareCardContent,
): Promise<void> {
    const width = 880;
    const height = 480;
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
    ctx.fillText(content.plantName, 40, 52);

    ctx.fillStyle = brand.forest;
    ctx.font = "700 28px system-ui, -apple-system, sans-serif";
    let y = drawLines(ctx, content.title, 40, 134, width - 80, 36, 2);

    ctx.font = "500 20px system-ui, -apple-system, sans-serif";
    y += 14;
    y = drawLines(ctx, content.period, 40, y, width - 80, 30, 2);

    if (content.deadline) {
        ctx.fillStyle = brandProperties["--amber-755"];
        y += 8;
        y = drawLines(ctx, content.deadline, 40, y, width - 80, 30, 1);
    }

    ctx.fillStyle = brand.forest;
    y += 12;
    y = drawLines(ctx, content.impact, 40, y, width - 80, 30, 1);

    ctx.fillStyle = brandProperties["--teal-65"];
    ctx.fillRect(40, y + 8, width - 80, 54);
    ctx.fillStyle = brandProperties["--teal-824"];
    ctx.font = "600 20px system-ui, -apple-system, sans-serif";
    ctx.fillText(content.receipt, 56, y + 42);

    ctx.fillStyle = brandProperties["--forest-822"];
    ctx.font = "400 16px system-ui, -apple-system, sans-serif";
    ctx.fillText(content.boundary, 40, height - 32);

    const blob = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob(resolve, "image/png"),
    );
    if (!blob) throw new Error("PNG encoding failed.");
    saveFile(blob, content.filename);
}
