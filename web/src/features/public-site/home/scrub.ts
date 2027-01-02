import { useRef, type PointerEvent } from "react";

type Press = { x: number; y: number; box: DOMRect; moving: boolean };

/**
 * Sideways drags over an element, as a share of its width from 0 to 1. A vertical move is left
 * to the page's scrolling; `tap` also takes a press that does not move.
 */
export function useScrub(
    select: (share: number, dragging: boolean) => void,
    tap = false,
) {
    const press = useRef<Press | null>(null);
    const choose = (x: number, { box, moving }: Press) =>
        select(Math.min(1, Math.max(0, (x - box.left) / box.width)), moving);
    return {
        onPointerDown(event: PointerEvent<HTMLElement>) {
            if (!event.isPrimary || event.button !== 0) return;
            event.currentTarget.setPointerCapture(event.pointerId);
            press.current = {
                x: event.clientX,
                y: event.clientY,
                box: event.currentTarget.getBoundingClientRect(),
                moving: false,
            };
        },
        onPointerMove(event: PointerEvent<HTMLElement>) {
            const at = press.current;
            if (!at || !event.isPrimary) return;
            if (!at.moving) {
                const across = Math.abs(event.clientX - at.x);
                const along = Math.abs(event.clientY - at.y);
                if (along > 5 && along >= across) {
                    event.currentTarget.releasePointerCapture(event.pointerId);
                    press.current = null;
                }
                if (across < 6 || !press.current) return;
                at.moving = true;
            }
            choose(event.clientX, at);
        },
        onPointerUp(event: PointerEvent<HTMLElement>) {
            const at = press.current;
            if (!at || !event.isPrimary) return;
            press.current = null;
            if (tap && !at.moving) choose(event.clientX, at);
        },
        onPointerCancel() {
            press.current = null;
        },
    };
}
