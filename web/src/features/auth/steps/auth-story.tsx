"use client";
import { useTranslations } from "next-intl";
import { Brand } from "@/ui/brand";

const STEP_KEYS = ["step1", "step2", "step3", "step4"] as const;

export function AuthStory({
    homeHref,
    registration = false,
}: {
    homeHref: string;
    registration?: boolean;
}) {
    const t = useTranslations("Auth");
    return (
        <section
            className="auth-story"
            aria-label="Pyracast"
            data-registration={registration ? "" : undefined}
        >
            <a href={homeHref}>
                <Brand surface="dark" />
            </a>
            {registration ? (
                <div className="auth-steps-wrap">
                    <h2 className="auth-steps-heading">
                        {t("registerSteps.heading")}
                    </h2>
                    <ol className="auth-steps">
                        {STEP_KEYS.map((key) => (
                            <li key={key}>{t(`registerSteps.${key}`)}</li>
                        ))}
                    </ol>
                </div>
            ) : (
                <>
                    <div>
                        <p className="auth-story-headline">
                            {t("portfolio")}
                            <br />

                            {t("oneView")}
                        </p>
                        <p>{t("intro")}</p>
                    </div>
                    <div className="auth-story-footer">
                        {t("builtForEnergy")}
                    </div>
                </>
            )}
        </section>
    );
}
