"use client";
import { useTranslations } from "next-intl";
import { promptInstall, useInstallOption } from "@/lib/install-prompt";

export function InstallApp() {
    const t = useTranslations("InstallApp");
    const option = useInstallOption();
    if (option.kind === "unavailable") return null;
    if (option.kind === "prompt")
        return (
            <section className="panel narrow">
                <button
                    type="button"
                    className="button secondary install-app"
                    onClick={() =>
                        void promptInstall(option.event).catch(() => {})
                    }
                >
                    {t("install")}
                </button>
            </section>
        );
    const steps = {
        browserMenu: t("browserMenu"),
        homeScreen: t("homeScreen"),
        dock: t("dock"),
    };
    return (
        <section className="panel narrow">
            <details className="account-disclosure install-app">
                <summary>{t("install")}</summary>
                <p>{steps[option.steps]}</p>
            </details>
        </section>
    );
}
