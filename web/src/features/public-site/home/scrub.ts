import { useRef, type PointerEvent } from "react";

type Press = {
    x: number;
    y: number;
    box: DOMRect;
    /** Null until the press becomes a sideways drag. */
    share: number | null;
};

/**
 * Presses and sideways drags over an element, as a share of its width from 0 to 1. A vertical
 * move is left to the page's scrolling. Every drag ends with one call that is no longer dragging.
 */
export function useScrub(select: (share: number, dragging: boolean) => void) {
    const press = useRef<Press | null>(null);
    const shareAt = (x: number, { box }: Press) =>
        Math.min(1, Math.max(0, (x - box.left) / box.width));
    return {
        onPointerDown(event: PointerEvent<HTMLElement>) {
            if (!event.isPrimary || event.button !== 0) return;
            event.currentTarget.setPointerCapture(event.pointerId);
            press.current = {
                x: event.clientX,
                y: event.clientY,
                box: event.currentTarget.getBoundingClientRect(),
                share: null,
            };
        },
        onPointerMove(event: PointerEvent<HTMLElement>) {
            const at = press.current;
            if (!at || !event.isPrimary) return;
            if (at.share === null) {
                const across = Math.abs(event.clientX - at.x);
                const along = Math.abs(event.clientY - at.y);
                if (along > 5 && along >= across) {
                    press.current = null;
                    event.currentTarget.releasePointerCapture(event.pointerId);
                    return;
                }
                if (across < 6) return;
            }
            at.share = shareAt(event.clientX, at);
            select(at.share, true);
        },
        onPointerUp(event: PointerEvent<HTMLElement>) {
            const at = press.current;
            if (!at || !event.isPrimary) return;
            press.current = null;
            select(shareAt(event.clientX, at), false);
        },
        /** The browser may end a drag by itself; it then stays where it was. */
        onLostPointerCapture() {
            const share = press.current?.share ?? null;
            press.current = null;
            if (share !== null) select(share, false);
        },
    };
}
