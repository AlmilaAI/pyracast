import type { CSSProperties } from "react";
import styles from "./guide-cover.module.css";

const COVER_WIDTHS = [480, 960, 1344] as const;

export type GuideCoverStem =
    | "kgup-kapak"
    | "tahmin-dogruluk-kapak"
    | "toplayici-ges-kapak"
    | "lisanssiz-10-yil-kapak";

type CoverSpec = Readonly<{
    stem: GuideCoverStem;
    focalPoint: string;
}>;

const guideCovers: Readonly<Record<GuideCoverStem, CoverSpec>> = {
    "kgup-kapak": { stem: "kgup-kapak", focalPoint: "50% 42%" },
    "tahmin-dogruluk-kapak": {
        stem: "tahmin-dogruluk-kapak",
        focalPoint: "52% 62%",
    },
    "toplayici-ges-kapak": {
        stem: "toplayici-ges-kapak",
        focalPoint: "50% 38%",
    },
    "lisanssiz-10-yil-kapak": {
        stem: "lisanssiz-10-yil-kapak",
        focalPoint: "50% 50%",
    },
};

const GUIDE_COVER_URL =
    /^\/guides\/(kgup-kapak|tahmin-dogruluk-kapak|toplayici-ges-kapak|lisanssiz-10-yil-kapak)-\d+\.(?:avif|webp|jpg)$/;

export function guideCoverStemForUrl(url: string): GuideCoverStem | undefined {
    const match = GUIDE_COVER_URL.exec(url);
    return match ? (match[1] as GuideCoverStem) : undefined;
}

function srcSetFor(stem: GuideCoverStem, ext: "avif" | "webp" | "jpg") {
    return COVER_WIDTHS.map((w) => `/guides/${stem}-${w}.${ext} ${w}w`).join(
        ", ",
    );
}

export function GuideCover({
    stem,
    fallbackSrc,
    alt = "",
    sizes = "(min-width: 60rem) 672px, 100vw",
    priority = false,
    band = false,
    focalPoint,
    className,
}: {
    stem?: GuideCoverStem;
    fallbackSrc?: string;
    alt?: string;
    sizes?: string;
    priority?: boolean;
    band?: boolean;
    focalPoint?: string;
    className?: string;
}) {
    const spec = stem ? guideCovers[stem] : undefined;
    const objectPosition = focalPoint ?? spec?.focalPoint;
    const imageStyle: CSSProperties | undefined = objectPosition
        ? { objectPosition }
        : undefined;
    const frameClass = className
        ? `${styles.frame} ${className}`
        : styles.frame;

    if (spec) {
        return (
            <span className={frameClass} data-band={band ? "true" : undefined}>
                <picture>
                    <source
                        type="image/avif"
                        srcSet={srcSetFor(spec.stem, "avif")}
                        sizes={sizes}
                    />
                    <source
                        type="image/webp"
                        srcSet={srcSetFor(spec.stem, "webp")}
                        sizes={sizes}
                    />
                    <img
                        src={`/guides/${spec.stem}-960.jpg`}
                        srcSet={srcSetFor(spec.stem, "jpg")}
                        sizes={sizes}
                        alt={alt}
                        width={1344}
                        height={756}
                        loading={priority ? "eager" : "lazy"}
                        fetchPriority={priority ? "high" : undefined}
                        decoding="async"
                        className={styles.image}
                        style={imageStyle}
                    />
                </picture>
            </span>
        );
    }

    if (!fallbackSrc) return null;

    return (
        <span className={frameClass} data-band={band ? "true" : undefined}>
            <picture>
                <img
                    src={fallbackSrc}
                    alt={alt}
                    width={1344}
                    height={756}
                    loading={priority ? "eager" : "lazy"}
                    fetchPriority={priority ? "high" : undefined}
                    decoding="async"
                    className={styles.image}
                    style={imageStyle}
                />
            </picture>
        </span>
    );
}
