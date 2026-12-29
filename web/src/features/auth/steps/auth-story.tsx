"use client";
import { useTranslations } from "next-intl";
import { Brand } from "@/ui/brand";

export function AuthStory({ homeHref }: { homeHref: string }) {
    const t = useTranslations("Auth");
    return (
        <section className="auth-story" aria-label="Pyracast">
            <a href={homeHref}>
                <Brand surface="dark" />
            </a>
            <div>
                <p className="auth-story-headline">
                    {t("portfolio")}
                    <br />

                    {t("oneView")}
                </p>
                <p>{t("intro")}</p>
            </div>
            <div className="auth-story-footer">{t("builtForEnergy")}</div>
        </section>
    );
}
