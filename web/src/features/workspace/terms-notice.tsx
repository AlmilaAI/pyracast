"use client";
import { useLocale, useTranslations } from "next-intl";
import { formatDate } from "@/lib/format/time";
import { api } from "@/lib/api/client";
import { isLanguage } from "@/i18n/language";
import { publicPath } from "@/lib/public-metadata";
import { AsyncButton } from "@/ui/form";

const endpoint = "/api/tenants/{tenant_id}/terms/";

export function TermsNotice({
    tenantId,
    version,
    onAccepted,
}: {
    tenantId: number;
    version: string;
    onAccepted: () => Promise<unknown>;
}) {
    const t = useTranslations("TermsNotice");
    const locale = useLocale();
    return (
        <section className="notice" aria-label={t("message")}>
            <p>
                {t("message")}{" "}
                <time dateTime={version}>
                    {formatDate(locale, version, "UTC")}
                </time>
            </p>
            <div className="form-footer">
                <a
                    href={publicPath(
                        isLanguage(locale) ? locale : "en",
                        "terms",
                    )}
                    target="_blank"
                    rel="noopener"
                >
                    {t("read")}
                </a>
                <AsyncButton
                    key={version}
                    permitted
                    variant="secondary"
                    onClick={async () => {
                        await api.post(endpoint, {
                            path: { tenant_id: tenantId },
                            body: { version },
                        });
                        await onAccepted();
                    }}
                >
                    {t("accept")}
                </AsyncButton>
            </div>
        </section>
    );
}
