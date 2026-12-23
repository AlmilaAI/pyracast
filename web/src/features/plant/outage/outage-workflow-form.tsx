"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef, type ReactNode, type RefObject } from "react";
import { flushSync } from "react-dom";
import { ActionForm, type Submitted } from "@/ui/form";
import {
    LargeUpdateConfirmNotice,
    type LargeUpdateConfirmation,
} from "@/ui/forecast-update-feedback";
import { Notice } from "@/ui/ui";
import type { OutageChange, OutageControls, Stale } from "./model";
import { StaleChanges } from "./stale-changes";

type Repeats = (change: OutageChange) => boolean;

function repeatsWith(
    repeats: Repeats,
    changeOf: (data: FormData) => OutageChange,
) {
    return (data: FormData) => {
        try {
            return repeats(changeOf(data));
        } catch {
            return false;
        }
    };
}

// A held form is disabled, so a focus inside it, or one lost with a control it disabled, moves to the one control left.
export function useHeldFocus(
    hold: string | null,
    container: RefObject<HTMLElement | null>,
    control: RefObject<HTMLElement | null>,
) {
    useEffect(() => {
        const active = document.activeElement;
        if (
            hold &&
            (active === document.body || container.current?.contains(active))
        )
            control.current?.focus();
    }, [hold, container, control]);
}

// What the outage screen hands to whichever of its forms is open.
export type OutageFormState = {
    timezone: string;
    direct: boolean;
    controls: OutageControls;
    // Why the form cannot send any more; it can still be closed.
    hold: string | null;
    largeConfirm: LargeUpdateConfirmation | null;
    onConfirmLarge: () => void;
    onDismissConfirm: () => void;
    attempt: Repeats | null | undefined;
};

export function OutageWorkflowForm({
    timezone,
    direct,
    controls,
    hold,
    largeConfirm,
    onConfirmLarge,
    onDismissConfirm,
    attempt,
    stale,
    saveLabel,
    dateField,
    changeOf,
    onSubmit,
    onDiscard,
    close,
    children,
}: OutageFormState & {
    stale: Stale | null;
    saveLabel: string;
    // Selects the date that a large update may ask to correct; a form without one leaves it out.
    dateField?: string;
    changeOf: (data: FormData) => OutageChange;
    onSubmit: (data: FormData) => Promise<Submitted>;
    onDiscard: () => void;
    close?: { label: string; onClose: () => void };
    children: ReactNode;
}) {
    const proposals = useTranslations("ChangeRequests");
    const container = useRef<HTMLDivElement>(null);
    const closeButton = useRef<HTMLButtonElement>(null);
    useHeldFocus(hold, container, closeButton);
    const submitLabel = direct ? saveLabel : proposals("send");
    const closeAction = close && (
        <button
            ref={closeButton}
            className="button secondary"
            type="button"
            disabled={!controls.close}
            onClick={close.onClose}
        >
            {close.label}
        </button>
    );
    return (
        <div ref={container}>
            {stale && (
                <StaleChanges
                    stale={stale}
                    controls={controls}
                    timezone={timezone}
                    onDiscard={onDiscard}
                />
            )}
            {hold && <Notice>{hold}</Notice>}
            {largeConfirm && (
                <LargeUpdateConfirmNotice
                    impact={largeConfirm}
                    direct={direct}
                    submitLabel={submitLabel}
                    pending={!!controls.pending}
                    onConfirm={onConfirmLarge}
                    onEditDate={
                        dateField
                            ? () => {
                                  flushSync(onDismissConfirm);
                                  container.current
                                      ?.querySelector("form")
                                      ?.querySelector<HTMLElement>(dateField)
                                      ?.focus();
                              }
                            : undefined
                    }
                />
            )}
            <ActionForm
                permitted={controls.editable}
                pending={controls.pending}
                success={null}
                variant={largeConfirm ? "secondary" : "primary"}
                submitDisabled={Boolean(largeConfirm)}
                submit={submitLabel}
                attempt={attempt && { repeats: repeatsWith(attempt, changeOf) }}
                onEdit={onDismissConfirm}
                onSubmit={onSubmit}
                actions={closeAction}
            >
                {children}
            </ActionForm>
            {!controls.editable && closeAction && (
                <div className="button-group">{closeAction}</div>
            )}
        </div>
    );
}
