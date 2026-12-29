"use client";
import { useState } from "react";
import { useTranslations } from "next-intl";
import type { Language } from "@/i18n/language";
import { publicPath } from "@/lib/public-metadata";
import { Field } from "@/ui/form";
import type { Mode } from "./modes";

export default function AuthFields({
    mode,
    language,
    invitationToken,
    socialEmail,
    showPassword,
    onShowPassword,
}: {
    mode: Mode;
    language: Language;
    invitationToken?: string | null;
    socialEmail: string;
    showPassword: boolean;
    onShowPassword: (shown: boolean) => void;
}) {
    const t = useTranslations("Auth");
    const [passwordLength, setPasswordLength] = useState(0);
    return (
        <>
            {(mode === "register" || mode === "socialSignup") &&
                !invitationToken && (
                    <Field
                        label={t("company")}
                        name="company_name"
                        autoComplete="organization"
                        maxLength={200}
                        required
                    />
                )}
            {(mode === "verify" || mode === "reset") && (
                <Field
                    label={t("emailCode")}
                    name="key"
                    autoComplete="one-time-code"
                    required
                />
            )}
            {(mode === "login" ||
                mode === "register" ||
                mode === "socialSignup" ||
                mode === "forgot") && (
                <Field
                    label={t("email")}
                    name="email"
                    defaultValue={
                        mode === "socialSignup" ? socialEmail : undefined
                    }
                    key={mode === "socialSignup" ? socialEmail : "email"}
                    type="email"
                    autoComplete={
                        mode === "login" ? "username webauthn" : "email"
                    }
                    maxLength={254}
                    required
                />
            )}
            {(mode === "login" || mode === "register" || mode === "reset") && (
                <Field
                    label={t("password")}
                    name="password"
                    type={showPassword ? "text" : "password"}
                    autoComplete={
                        mode === "login" ? "current-password" : "new-password"
                    }
                    hint={mode === "login" ? undefined : t("passwordHint")}
                    hintEnd={
                        mode === "login" ? undefined : (
                            <span
                                className="pw-count"
                                aria-hidden="true"
                                data-met={passwordLength >= 15 ? "" : undefined}
                            >
                                {t("passwordLength", { count: passwordLength })}
                            </span>
                        )
                    }
                    action={
                        <button
                            type="button"
                            className="pw-toggle"
                            aria-pressed={showPassword}
                            onClick={() => onShowPassword(!showPassword)}
                        >
                            {showPassword
                                ? t("hidePassword")
                                : t("showPassword")}
                        </button>
                    }
                    minLength={mode === "login" ? undefined : 15}
                    maxLength={1024}
                    required
                    onChange={(event) =>
                        setPasswordLength(Array.from(event.target.value).length)
                    }
                />
            )}
            {mode === "mfa" && (
                <Field
                    label={t("authenticatorCode")}
                    name="code"
                    autoComplete="one-time-code"
                    required
                />
            )}
            {(mode === "register" || mode === "socialSignup") && (
                <SignupTerms language={language} />
            )}
        </>
    );
}

function SignupTerms({ language }: { language: Language }) {
    const t = useTranslations("Auth");
    return (
        <div className="field-hint">
            <p>
                {t.rich("acceptTerms", {
                    terms: (label) => (
                        <a
                            href={publicPath(language, "terms")}
                            target="_blank"
                            rel="noopener"
                        >
                            {label}
                        </a>
                    ),
                })}
            </p>
            <p>
                <a
                    href={publicPath(language, "privacy")}
                    target="_blank"
                    rel="noopener"
                >
                    {t("privacyNotice")}
                </a>
            </p>
        </div>
    );
}
