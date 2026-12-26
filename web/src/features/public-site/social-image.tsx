import { readFileSync } from "node:fs";
import { join } from "node:path";
import { ImageResponse } from "next/og";
import type { Language } from "@/i18n/language";
import { brand, socialImageSpacing } from "@/styles/tokens";
import { Brand } from "@/ui/brand";
import { homeCopy } from "./home-copy";

export function createSocialImage(language: Language) {
    const field = readFileSync(
        join(process.cwd(), "public/solar/field.jpg"),
    ).toString("base64");
    const copy = homeCopy[language];
    return new ImageResponse(
        <div
            style={{
                display: "flex",
                flexDirection: "column",
                width: "100%",
                height: "100%",
                backgroundImage: "url(data:image/jpeg;base64," + field + ")",
                backgroundSize: "1200px 630px",
                padding: socialImageSpacing.page,
                color: brand.forest,
            }}
        >
            <Brand surface="light" height={46} />
            <div
                style={{
                    display: "flex",
                    flexDirection: "column",
                    marginTop: socialImageSpacing.title,
                    fontSize: 60,
                    fontWeight: 700,
                    maxWidth: 620,
                    lineHeight: 1.08,
                    letterSpacing: -2,
                }}
            >
                {copy.title}
                <span>{copy.accent}</span>
            </div>
        </div>,
        { width: 1200, height: 630 },
    );
}
