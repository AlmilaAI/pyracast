"use client";
import { useTranslations } from "next-intl";
import { DecisionTarget } from "@/features/plant/decision-target";
import { cleanLabel } from "@/lib/identity";
import { useEffect, useId, useRef, useState } from "react";
import type { RegionScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { useErrorMessage } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { useRememberDeletion } from "./recent-deletion";

type Step =
    | { kind: "idle" }
    | { kind: "confirming" }
    | { kind: "working" }
    | { kind: "failed"; message: string };

export function MoveToRecycleBin({
    name,
    scope,
    onDeleted,
}: {
    name: string;
    scope: RegionScope;
    onDeleted: () => void;
}) {
    const t = useTranslations("RecycleBin");
    const column = useTranslations("ExportFile.columns");
    const headingId = useId();
    const descId = useId();
    const errorMessage = useErrorMessage();
    const remember = useRememberDeletion();
    const [step, setStep] = useState<Step>({ kind: "idle" });
    const heading = useRef<HTMLHeadingElement>(null);
    const opener = useRef<HTMLButtonElement>(null);
    const returning = useRef(false);
    const confirming = step.kind === "confirming";
    const idle = step.kind === "idle";
    useEffect(() => {
        if (confirming) heading.current?.focus();
    }, [confirming]);
    useEffect(() => {
        if (!idle || !returning.current) return;
        returning.current = false;
        opener.current?.focus();
    }, [idle]);
    if (idle)
        return (
            <button
                ref={opener}
                className="button secondary"
                onClick={() => setStep({ kind: "confirming" })}
            >
                {t("deletePlant")}
            </button>
        );
    const working = step.kind === "working";
    return (
        <section
            className="notice"
            aria-labelledby={headingId}
            aria-describedby={descId}
        >
            <h2
                id={headingId}
                ref={heading}
                tabIndex={-1}
                style={{ overflowWrap: "anywhere" }}
            >
                {t("confirmMove", { name: cleanLabel(name, column("plant")) })}
            </h2>
            <div id={descId}>
                <DecisionTarget name={name} region={scope.region_id} />
                <p>{t("deletionHelp")}</p>
            </div>
            {step.kind === "failed" && (
                <Notice error focus>
                    {step.message}
                </Notice>
            )}
            <div className="button-group">
                <button
                    className="button secondary"
                    disabled={working}
                    onClick={() => {
                        returning.current = true;
                        setStep({ kind: "idle" });
                    }}
                >
                    {t("cancel")}
                </button>
                <button
                    className="button danger"
                    aria-describedby={descId}
                    disabled={working}
                    onClick={() =>
                        void (async () => {
                            setStep({ kind: "working" });
                            try {
                                await api.delete(
                                    "/api/tenants/{tenant_id}/regions/{region_id}/",
                                    { path: scope },
                                );
                            } catch (failure) {
                                setStep({
                                    kind: "failed",
                                    message: errorMessage(failure),
                                });
                                return;
                            }
                            remember({
                                tenant: scope.tenant_id,
                                region: scope.region_id,
                                name,
                            });
                            onDeleted();
                        })()
                    }
                >
                    {working ? t("moving") : t("movePlantToRecycleBin")}
                </button>
            </div>
        </section>
    );
}
