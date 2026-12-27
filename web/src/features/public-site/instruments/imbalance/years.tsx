"use client";

import { ruleOn } from "@/lib/market-rules";
import { useCase } from "./case";

export function Years() {
    const { book } = useCase();
    const row = ruleOn(book, "imbalance.formula", "2027-01-01");
    if (!row) return <p>Bu dönemin oranı henüz açıklanmadı.</p>;
    return (
        <p>
            2027 için{" "}
            {row.formula === "stepped"
                ? "eşik ve tavan artışıyla"
                : "eşik ve tavan artışı olmadan"}{" "}
            hesaplıyoruz. {!row.isFinal && "Dengesizlik hesabı kesinleşmedi. "}
            <a href={row.source.url}>
                {row.source.title} · {row.article}
            </a>
        </p>
    );
}
