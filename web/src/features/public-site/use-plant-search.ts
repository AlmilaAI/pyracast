import { useState, type KeyboardEvent } from "react";
import { matchPlants, type Plant } from "./match-plant";

type Directory =
    | { status: "idle" | "loading" | "failed" }
    | { status: "ready"; plants: Plant[] };

/**
 * Search in the public list of licensed plants, which loads when the field is first used.
 * `browse` lists every plant while nothing is typed.
 */
export function usePlantSearch(
    id: string,
    browse: boolean,
    pick: (plant: Plant) => void,
) {
    const [directory, setDirectory] = useState<Directory>({ status: "idle" });
    const [query, setQuery] = useState("");
    const [open, setOpen] = useState(false);
    const [active, setActive] = useState(-1);
    const ready = directory.status === "ready";
    const matches =
        ready && (browse || query.trim())
            ? matchPlants(directory.plants, query)
            : [];
    const visible = open && ready;
    const expanded = visible && matches.length > 0;

    function show() {
        setOpen(true);
        if (ready || directory.status === "loading") return;
        setDirectory({ status: "loading" });
        void import("./licensed-plants.json").then(
            ({ default: plants }) => setDirectory({ status: "ready", plants }),
            () => setDirectory({ status: "failed" }),
        );
    }
    function search(text: string) {
        setQuery(text);
        setActive(-1);
        show();
    }
    function choose(plant: Plant) {
        setOpen(false);
        setActive(-1);
        setQuery("");
        pick(plant);
    }
    function onKeyDown(event: KeyboardEvent) {
        const { key } = event;
        if (key === "Escape") setOpen(false);
        if (key === "Enter" && expanded) {
            event.preventDefault();
            choose(matches[Math.max(active, 0)]!);
        }
        if (key !== "ArrowDown" && key !== "ArrowUp") return;
        event.preventDefault();
        show();
        const step = key === "ArrowDown" ? 1 : -1;
        const next = Math.min(matches.length - 1, Math.max(0, active + step));
        setActive(next);
        requestAnimationFrame(() =>
            document
                .getElementById(`${id}-${next}`)
                ?.scrollIntoView({ block: "nearest" }),
        );
    }
    return {
        query,
        matches,
        visible,
        expanded,
        loading: directory.status === "loading",
        show,
        search,
        choose,
        close: () => setOpen(false),
        input: {
            id,
            type: "text",
            role: "combobox",
            autoComplete: "off",
            "aria-expanded": expanded,
            "aria-controls": `${id}s`,
            "aria-autocomplete": "list",
            "aria-activedescendant":
                expanded && matches[active] ? `${id}-${active}` : undefined,
            onKeyDown,
        } as const,
        option: (index: number) => ({
            id: `${id}-${index}`,
            role: "option",
            "aria-selected": index === active,
        }),
    };
}
