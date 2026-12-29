import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { enSolarHubs, loadProvinces, trQuickHubs } from "./places";
import { normalizeTurkishSearch } from "./turkish-search";
import type { Place } from "./solar";
import styles from "./home.module.css";

const samePlace = (a: Place, b: Place) =>
    a.name === b.name && a.zone === b.zone;

export default function CityPicker({
    p: [id, tr, place, visitor, anchorRef, onSelect, onClose],
}: {
    p: readonly [
        string,
        boolean,
        Place,
        Place,
        React.RefObject<HTMLButtonElement | null>,
        (next: Place) => void,
        () => void,
    ];
}) {
    const panelRef = useRef<HTMLDivElement>(null);
    const inputRef = useRef<HTMLInputElement>(null);
    const [query, setQuery] = useState("");
    const [provinces, setProvinces] = useState<readonly Place[]>(trQuickHubs);
    const [loadErr, setLoadErr] = useState(false);
    const [retry, setRetry] = useState(0);
    const [box, setBox] = useState<
        readonly [left: number, y: number, up: boolean, maxH: number]
    >([16, 160, true, 360]);

    useEffect(() => {
        let active = true;
        void loadProvinces()
            .then((all) => {
                if (active) {
                    setProvinces(all);
                    setLoadErr(false);
                }
            })
            .catch(() => {
                if (active) setLoadErr(true);
            });
        return () => {
            active = false;
        };
    }, [retry]);

    useLayoutEffect(() => {
        const panel = panelRef.current;
        panel?.showPopover?.();
        inputRef.current?.focus({ preventScroll: true });
        const placePanel = () => {
            const btn = anchorRef.current;
            if (!btn) return;
            const r = btn.getBoundingClientRect();
            const above = r.top - 16;
            const below = innerHeight - r.bottom - 16;
            const up = above >= 220 || above >= below;
            setBox([
                Math.max(12, Math.min(r.left, Math.max(12, innerWidth - 352))),
                Math.max(
                    8,
                    Math.round(up ? innerHeight - r.top + 8 : r.bottom + 8),
                ),
                up,
                Math.max(120, Math.min(396, Math.floor(up ? above : below))),
            ]);
        };
        placePanel();
        addEventListener("resize", placePanel);
        addEventListener("scroll", placePanel, { passive: true });
        return () => {
            removeEventListener("resize", placePanel);
            removeEventListener("scroll", placePanel);
        };
    }, [anchorRef]);

    const q = normalizeTurkishSearch(query);
    const hubs = tr ? trQuickHubs : enSolarHubs;
    const showVisitor =
        !hubs.some((item) => samePlace(item, visitor)) ||
        !samePlace(place, visitor);

    const catalog = useMemo(() => {
        if (tr) return provinces;
        const seen = new Set<string>();
        return [visitor, ...enSolarHubs, ...provinces].filter((item) => {
            const k = `${item.name}|${item.zone}`;
            if (seen.has(k)) return false;
            seen.add(k);
            return true;
        });
    }, [tr, visitor, provinces]);

    const list = q
        ? catalog.filter((item) =>
              normalizeTurkishSearch(item.name).includes(q),
          )
        : catalog;
    const button = (item: Place) => (
        <button
            key={item.name + item.zone}
            type="button"
            aria-pressed={samePlace(place, item)}
            onClick={() => onSelect(item)}
        >
            {item.name}
        </button>
    );

    const title = tr ? "Örnek santralin ili" : "Example plant location";
    const searchLabel = tr ? "İl ara" : "Search cities";

    return (
        <div
            ref={panelRef}
            id={id}
            popover="auto"
            onToggle={(e) => {
                if (e.newState === "closed") onClose();
            }}
            role="dialog"
            aria-label={title}
            className={styles.pop}
            style={{
                left: box[0] + "px",
                top: box[2] ? "auto" : box[1] + "px",
                bottom: box[2] ? box[1] + "px" : "auto",
                maxHeight: box[3] + "px",
            }}
        >
            <div data-head="">
                <strong>{title}</strong>
                <button
                    type="button"
                    onClick={() => {
                        onClose();
                        anchorRef.current?.focus();
                    }}
                >
                    {tr ? "Kapat" : "Close"}
                </button>
            </div>
            <input
                ref={inputRef}
                name="city"
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={searchLabel}
                aria-label={searchLabel}
            />
            {loadErr && (
                <div data-err="">
                    <span>
                        {tr
                            ? "İl listesi yüklenemedi."
                            : "Could not load city list."}
                    </span>
                    <button
                        type="button"
                        onClick={() => {
                            setLoadErr(false);
                            setRetry((n) => n + 1);
                        }}
                    >
                        {tr ? "Tekrar dene" : "Retry"}
                    </button>
                </div>
            )}
            {!q && (
                <div data-hubs="">
                    {showVisitor && button(visitor)}
                    {hubs
                        .filter((h) => !samePlace(h, visitor))
                        .slice(0, 6)
                        .map(button)}
                </div>
            )}
            <div data-list="">
                {list.length === 0 ? (
                    <p data-empty="">
                        {tr ? "Eşleşen il yok." : "No matching city."}
                    </p>
                ) : (
                    list.map(button)
                )}
            </div>
        </div>
    );
}
