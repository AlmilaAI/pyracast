import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";

export const mediaFilenamePattern =
    /^[a-z0-9][a-z0-9._-]{0,120}\.(?:webp|png|jpe?g|svg)$/;

export type ImageSize = { width: number; height: number };

function pngSize(buf: Buffer): ImageSize | null {
    if (
        buf.length < 24 ||
        buf.readUInt32BE(0) !== 0x89504e47 ||
        buf.readUInt32BE(4) !== 0x0d0a1a0a
    )
        return null;
    const width = buf.readUInt32BE(16);
    const height = buf.readUInt32BE(20);
    return width > 0 && height > 0 ? { width, height } : null;
}

function jpegSize(buf: Buffer): ImageSize | null {
    if (buf.length < 4 || buf[0] !== 0xff || buf[1] !== 0xd8) return null;
    let offset = 2;
    while (offset + 4 <= buf.length) {
        while (offset < buf.length && buf[offset] === 0xff) offset++;
        if (offset >= buf.length) break;
        const marker = buf[offset++]!;
        if (marker === 0xd9 || marker === 0xda) break;
        if (marker === 0x01 || (marker >= 0xd0 && marker <= 0xd7)) continue;
        if (offset + 2 > buf.length) break;
        const length = buf.readUInt16BE(offset);
        if (length < 2 || offset + length > buf.length) break;
        const isSof =
            (marker >= 0xc0 && marker <= 0xc3) ||
            (marker >= 0xc5 && marker <= 0xc7) ||
            (marker >= 0xc9 && marker <= 0xcb) ||
            (marker >= 0xcd && marker <= 0xcf);
        if (isSof && length >= 7) {
            const height = buf.readUInt16BE(offset + 3);
            const width = buf.readUInt16BE(offset + 5);
            return width > 0 && height > 0 ? { width, height } : null;
        }
        offset += length;
    }
    return null;
}

function webpSize(buf: Buffer): ImageSize | null {
    if (
        buf.length < 30 ||
        buf.toString("ascii", 0, 4) !== "RIFF" ||
        buf.toString("ascii", 8, 12) !== "WEBP"
    )
        return null;
    const chunk = buf.toString("ascii", 12, 16);
    if (chunk === "VP8X") {
        const width = 1 + buf.readUIntLE(24, 3);
        const height = 1 + buf.readUIntLE(27, 3);
        return width > 0 && height > 0 ? { width, height } : null;
    }
    if (
        chunk === "VP8 " &&
        buf[23] === 0x9d &&
        buf[24] === 0x01 &&
        buf[25] === 0x2a
    ) {
        const width = buf.readUInt16LE(26) & 0x3fff;
        const height = buf.readUInt16LE(28) & 0x3fff;
        return width > 0 && height > 0 ? { width, height } : null;
    }
    if (chunk === "VP8L" && buf[20] === 0x2f) {
        const bits = buf.readUInt32LE(21);
        const width = (bits & 0x3fff) + 1;
        const height = ((bits >> 14) & 0x3fff) + 1;
        return width > 0 && height > 0 ? { width, height } : null;
    }
    return null;
}

function positiveSvgLength(raw: string | undefined): number | null {
    let value = raw?.trim() ?? "";
    if (value.slice(-2).toLowerCase() === "px")
        value = value.slice(0, -2).trimEnd();
    if (!/^\d+(?:\.\d+)?$/.test(value)) return null;
    const n = Math.round(Number(value));
    return Number.isFinite(n) && n > 0 ? n : null;
}

function svgSize(buf: Buffer): ImageSize | null {
    const head = buf.toString("utf8", 0, Math.min(buf.length, 4096));
    const tag = /<svg\b([^>]*)>/i.exec(head)?.[1];
    if (!tag) return null;
    const width = positiveSvgLength(
        /\bwidth\s*=\s*["']([^"']+)["']/i.exec(tag)?.[1],
    );
    const height = positiveSvgLength(
        /\bheight\s*=\s*["']([^"']+)["']/i.exec(tag)?.[1],
    );
    if (width && height) return { width, height };
    const viewBox = /\bviewBox\s*=\s*["']([^"']+)["']/i.exec(tag)?.[1];
    if (viewBox) {
        const parts = viewBox
            .trim()
            .split(/[\s,]+/)
            .map(Number);
        const vbW = Math.round(parts[2] ?? 0);
        const vbH = Math.round(parts[3] ?? 0);
        if (parts.length === 4 && vbW > 0 && vbH > 0)
            return { width: vbW, height: vbH };
    }
    return null;
}

function readImageSize(filePath: string): ImageSize | null {
    const ext = path.extname(filePath).toLowerCase();
    const buf = readFileSync(filePath);
    if (ext === ".png") return pngSize(buf);
    if (ext === ".jpg" || ext === ".jpeg") return jpegSize(buf);
    if (ext === ".webp") return webpSize(buf);
    if (ext === ".svg") return svgSize(buf);
    return null;
}

export function scanMediaDir(mediaDir: string): Map<string, ImageSize | null> {
    const entries = new Map<string, ImageSize | null>();
    if (!existsSync(mediaDir)) return entries;
    for (const item of readdirSync(mediaDir, { withFileTypes: true })) {
        if (!item.isFile()) continue;
        entries.set(item.name, readImageSize(path.join(mediaDir, item.name)));
    }
    return entries;
}
