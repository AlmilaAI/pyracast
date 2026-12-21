"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef } from "react";
import {
    reloadForRelease,
    useReleaseReady,
    watchReleases,
} from "@/lib/release-update";
import { useAnnounce } from "@/ui/live-region";

export function ReleaseNotice() {
    const t = useTranslations("Bootstrap");
    const announce = useAnnounce();
    const ready = useReleaseReady();
    const announced = useRef(false);
    const labelId = useId();

    useEffect(() => watchReleases(), []);

    useEffect(() => {
        if (!ready) {
            announced.current = false;
            return;
        }
        if (announced.current) return;
        announced.current = true;
        announce(t("releaseReady"));
    }, [ready, announce, t]);

    if (!ready) return null;
    return (
        <div className="release-notice" role="region" aria-labelledby={labelId}>
            <p id={labelId}>{t("releaseReady")}</p>
            <button
                type="button"
                className="release-notice-action"
                onClick={reloadForRelease}
            >
                {t("releaseReload")}
            </button>
        </div>
    );
}
