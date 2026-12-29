"use client";
import { useTranslations } from "next-intl";
import { AsyncButton } from "@/ui/form";
import type { Mode, PendingMode, Refusal } from "./modes";
import { ResendCode } from "./resend-code";

function StageGuide({ mode, address }: { mode: Mode; address: string }) {
    const t = useTranslations("Auth.guide");
    const social = useTranslations("SocialAuth");
    const text = {
        login: null,
        register: null,
        forgot: t("forgot"),
        verify: address ? t("verify", { address }) : t("verifyUnknown"),
        reset: address ? t("reset", { address }) : t("resetUnknown"),
        mfa: null,
        socialSignup: social("signupHint"),
    }[mode];
    return text ? <p>{text}</p> : null;
}

function LeaveStage({
    mode,
    onLeave,
}: {
    mode: PendingMode;
    onLeave: () => Promise<void>;
}) {
    const t = useTranslations("Auth");
    return (
        <AsyncButton
            permitted
            variant="secondary"
            errorTitle={t("leaveFailed")}
            onClick={onLeave}
        >
            {t(`leave.${mode}`)}
        </AsyncButton>
    );
}

function RefusalStage({
    refusal,
    mode,
    providerRegistration,
    onRetry,
    onLeave,
}: {
    refusal: Refusal;
    mode: PendingMode;
    providerRegistration?: boolean;
    onRetry: () => void;
    onLeave: () => Promise<void>;
}) {
    const t = useTranslations("Auth");
    if (refusal === "ended")
        return (
            <>
                <p>
                    {mode === "verify" && providerRegistration
                        ? t("ended.providerCode")
                        : mode === "verify" || mode === "reset"
                          ? t("ended.code")
                          : t("ended.step")}
                </p>
                <AsyncButton
                    permitted
                    errorTitle={t("leaveFailed")}
                    onClick={onLeave}
                >
                    {t("ended.action")}
                </AsyncButton>
            </>
        );
    return (
        <>
            <p>{t("limited.text")}</p>
            <div className="form-footer">
                <button className="button" type="button" onClick={onRetry}>
                    {t("limited.retry")}
                </button>
            </div>
            <LeaveStage mode={mode} onLeave={onLeave} />
        </>
    );
}

export default function StagePart(
    props:
        | { kind: "guide"; mode: Mode; address: string }
        | { kind: "leave"; mode: PendingMode; onLeave: () => Promise<void> }
        | {
              kind: "resend";
              sentAt: number;
              registrationId?: string | null;
              onSent: () => void;
          }
        | {
              kind: "refusal";
              refusal: Refusal;
              mode: PendingMode;
              providerRegistration?: boolean;
              onRetry: () => void;
              onLeave: () => Promise<void>;
          },
) {
    if (props.kind === "guide")
        return <StageGuide mode={props.mode} address={props.address} />;
    if (props.kind === "leave")
        return <LeaveStage mode={props.mode} onLeave={props.onLeave} />;
    if (props.kind === "resend")
        return (
            <ResendCode
                sentAt={props.sentAt}
                registrationId={props.registrationId}
                onSent={props.onSent}
            />
        );
    return (
        <RefusalStage
            refusal={props.refusal}
            mode={props.mode}
            providerRegistration={props.providerRegistration}
            onRetry={props.onRetry}
            onLeave={props.onLeave}
        />
    );
}
