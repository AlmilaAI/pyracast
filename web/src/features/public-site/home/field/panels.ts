import { fieldPaint } from "@/styles/tokens";
import type { Sun } from "@/features/public-site/solar";
import { stage, type Layout } from "./layout";

const limit = (value: number) => Math.min(1, Math.max(0, value));
// The pictures stand side by side in the texture, in full size and for small screens.
const full = { width: 108, height: 60 };
const small = { width: 36, height: 20 };

function shadows(ctx: CanvasRenderingContext2D, layout: Layout, sun: Sun) {
    const width = (85 * 7) / layout.columns;
    const height = (39 * 7) / layout.rows;
    const lean = height * 0.425;
    const hinge = 37 * (7 / Math.max(layout.columns, layout.rows));
    const reach = 1 / Math.max(0.27, sun.up);
    const castX = (-sun.east + sun.north * 0.33) * reach;
    const castY = (sun.east * 0.17 + sun.north * 0.77) * reach;
    const drop = width * Math.sin(sun.tilt);
    const halfX = (Math.cos(sun.tilt) * width - castX * drop) / 2;
    const halfY = (-Math.cos(sun.tilt) * width * 0.17 - castY * drop) / 2;
    ctx.save();
    ctx.beginPath();
    ctx.moveTo(6, 241);
    ctx.lineTo(724, 119);
    ctx.lineTo(895, 519);
    ctx.lineTo(176, 641);
    ctx.closePath();
    ctx.clip();
    ctx.beginPath();
    for (const panel of layout.panels) {
        const x = panel.x - castX * hinge;
        const y = panel.y + hinge * 0.47 - castY * hinge;
        ctx.moveTo(x - halfX - lean / 2, y - halfY - height / 2);
        ctx.lineTo(x + halfX - lean / 2, y + halfY - height / 2);
        ctx.lineTo(x + halfX + lean / 2, y + halfY + height / 2);
        ctx.lineTo(x - halfX + lean / 2, y - halfY + height / 2);
        ctx.closePath();
    }
    ctx.globalAlpha = 0.235 * limit(sun.alt / 8);
    ctx.fillStyle = fieldPaint.shadow;
    ctx.fill();
    ctx.restore();
}

function faces(
    ctx: CanvasRenderingContext2D,
    layout: Layout,
    { alt, tilt, up }: Sun,
    zoom: number,
    texture: CanvasImageSource,
    picture: { width: number; height: number },
) {
    const width = (85 * 7) / layout.columns;
    const height = (39 * 7) / layout.rows;
    const lean = height * 0.425;
    const across = Math.cos(tilt) * width;
    const down = (-0.17 * Math.cos(tilt) - 0.32 * Math.sin(tilt)) * width;
    const glint = limit(1 - Math.abs(tilt * 2 + 1) * 0.9) * limit(up * 3);
    const shade = alt < -6 ? 0.86 : 1;
    for (const { x, y, face } of layout.panels) {
        // One unit square becomes one panel.
        ctx.setTransform(
            across * zoom,
            down * zoom,
            lean * zoom,
            height * zoom,
            (x - (across + lean) / 2) * zoom,
            (y - (down + height) / 2) * zoom,
        );
        ctx.globalAlpha = shade;
        ctx.drawImage(
            texture,
            face * picture.width,
            0,
            picture.width,
            picture.height,
            0,
            0,
            1,
            1,
        );
        if (face === 3) {
            ctx.strokeStyle = fieldPaint.frame;
            ctx.lineWidth = 0.038;
            ctx.strokeRect(0, 0, 1, 1);
        } else if (glint > 0.1 && zoom > 0.5) {
            ctx.globalAlpha = glint * 0.28;
            ctx.fillStyle = fieldPaint.glint;
            ctx.fillRect(0, 0, 1, 1);
        }
    }
    ctx.globalAlpha = 1;
}

function preview(texture: HTMLImageElement) {
    const canvas = document.createElement("canvas");
    canvas.width = small.width * 4;
    canvas.height = small.height;
    canvas
        .getContext("2d")
        ?.drawImage(texture, 0, 0, canvas.width, canvas.height);
    return canvas;
}

/** Draws the panels for a sun; on a small screen a moving field is drawn at a lower resolution. */
export function mountPanels(
    canvas: HTMLCanvasElement,
    texture: HTMLImageElement,
    layout: Layout,
) {
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    const thumbnail = preview(texture);
    let shown: Sun | null = null;
    let zoom = 0;
    let settle: ReturnType<typeof setTimeout> | undefined;

    function paint(next: number) {
        if (!shown || !ctx) return;
        if (zoom !== next) {
            zoom = next;
            canvas.width = Math.round(stage.width * zoom);
            canvas.height = Math.round(stage.height * zoom);
        }
        ctx.resetTransform();
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.setTransform(zoom, 0, 0, zoom, 0, 0);
        shadows(ctx, layout, shown);
        if (zoom < 0.56) faces(ctx, layout, shown, zoom, thumbnail, small);
        else faces(ctx, layout, shown, zoom, texture, full);
    }
    function sharp() {
        const width = canvas.clientWidth;
        const least = width < 520 ? 0.82 : 1.16;
        const wanted = (window.devicePixelRatio * width) / stage.width;
        paint(Math.min(2, Math.max(least, wanted)));
    }
    const size = new ResizeObserver(sharp);
    size.observe(canvas);
    return {
        show(sun: Sun, smooth: boolean) {
            shown = sun;
            clearTimeout(settle);
            const width = canvas.clientWidth;
            if (smooth || width >= 520) return sharp();
            paint(width / stage.width);
            settle = setTimeout(sharp, 130);
        },
        unmount() {
            clearTimeout(settle);
            size.disconnect();
        },
    };
}
