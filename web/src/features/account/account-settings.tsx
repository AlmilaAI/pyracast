"use client";
import { useTranslations } from "next-intl";
import { useSessionState } from "@/lib/session-client";
import { InstallApp } from "@/features/workspace/install-app";
import { LanguageSelect } from "@/ui/language-select";
import { usePageTitle } from "@/ui/page-title";
import { AccountSecurity } from "./account-security";
import { EmailChange } from "./email-change";
import { KeptFiguresSetting } from "./kept-figures-setting";

export function AccountSettings() {
    const t = useTranslations("Dashboard");
    const language = useTranslations("Language");
    usePageTitle(t("accountSettings"));
    const user = useSessionState().session?.user;
    if (!user) return null;
    return (
        <>
            <div className="page-heading">
                <div>
                    <h1>{t("accountSettings")}</h1>
                </div>
            </div>
            <section className="panel narrow">
                <h2>{t("emailAddress")}</h2>
                <p className="account-email">{user.email}</p>
                <EmailChange
                    email={user.email}
                    isPlatformAccount={user.is_platform_account}
                />
            </section>
            <section className="panel narrow">
                <h2>{language("label")}</h2>
                <LanguageSelect />
            </section>
            <AccountSecurity
                key={`${user.id}:${user.mfa_required}`}
                mfaRequired={user.mfa_required}
                hasPassword={user.has_usable_password}
                email={user.email}
            />
            {!user.is_platform_account && <KeptFiguresSetting />}
            <InstallApp />
        </>
    );
}
