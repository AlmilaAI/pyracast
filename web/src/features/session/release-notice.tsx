"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useLayoutEffect, useRef } from "react";
import { allowUnload } from "@/lib/leave-guard";
import { reloadPage } from "@/lib/on-demand";
import {
    claimNoticeSlot,
    useReleasePhase,
    watchReleases,
} from "@/lib/release-update";
import { useAnnounce } from "@/ui/live-region";

function reload() {
    allowUnload();
    reloadPage();
}

export function ReleaseNotice({ host = false }: { host?: boolean }) {
    const t = useTranslations("Bootstrap");
    const announce = useAnnounce();
    const phase = useReleasePhase();
    const announced = useRef(false);
    const labelId = useId();

    useEffect(() => (host ? watchReleases() : undefined), [host]);
    useLayoutEffect(() => (host ? undefined : claimNoticeSlot()), [host]);

    useEffect(() => {
        if (!host) return;
        if (phase === 0) {
            announced.current = false;
            return;
        }
        if (phase < 2 || announced.current) return;
        announced.current = true;
        announce(t("releaseReady"));
    }, [host, phase, announce, t]);

    if (host ? phase !== 3 : phase !== 2) return null;
    return (
        <div className="release-notice" role="region" aria-labelledby={labelId}>
            <p id={labelId}>{t("releaseReady")}</p>
            <button
                type="button"
                className="release-notice-action"
                onClick={reload}
            >
                {t("releaseReload")}
            </button>
        </div>
    );
}
