"use client";

import { useCase } from "./case";
import { lossOn } from "./model";
import { lira } from "./texts";

const endOf2026 = "2026-12-31";
const startOf2027 = "2027-01-01";

export function Years() {
    const { book, view } = useCase();
    const { settlement, priced, seller } = view;
    if (!priced || !seller || settlement.kind === "balanced") return null;
    const before = lossOn(book, endOf2026, view);
    const after = lossOn(book, startOf2027, view);
    return (
        <p>
            Yukarıdaki saat{" "}
            {before === after ? (
                <>
                    iki yılda da <strong>{lira(before)}</strong>.
                </>
            ) : (
                <>
                    2026 kurallarıyla <strong>{lira(before)}</strong>, 2027 için
                    yayımlanan kurallarla <strong>{lira(after)}</strong>.
                </>
            )}
        </p>
    );
}
