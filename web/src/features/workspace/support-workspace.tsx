"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { ApiError, displayMessage, readFailure } from "@/lib/api/errors";
import { send } from "@/lib/api/lane";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { unsavedWork } from "@/lib/leave-guard";
import { routes } from "@/lib/routes";
import {
    adoptSession,
    forgetSupportRefusal,
    leaveSupportVisit,
    loadSession,
    useSessionState,
    type Session,
    type SupportVisit,
} from "@/lib/session-client";
import { ConfirmAction } from "@/ui/action";
import {
    StepUpPrompt,
    useStepUp,
    type StepUp,
} from "@/features/account/step-up";

type Phase =
    | { status: "looking" | "asking" | "hidden" }
    | { status: "leaving"; failure?: string }
    | { status: "leaveFailed"; failure: string };

const EDITING = "/api/session/support/editing/";
const END = "/api/session/support/end/";

// The switch answers allauth's step-up refusal when no passkey confirmed the operator lately.
function asksForPasskey(error: unknown) {
    return (
        error instanceof ApiError &&
        error.status === 401 &&
        typeof error.body === "object" &&
        error.body !== null &&
        "flows" in ((error.body as { data?: object }).data ?? {})
    );
}

async function switchEditing(editing: boolean) {
    const sentAt = Date.now();
    try {
        const session = await send<Session>({
            method: "POST",
            url: EDITING,
            body: { editing },
        });
        if ((await adoptSession(session, sentAt)) === "superseded")
            await loadSession();
    } catch (error) {
        if (asksForPasskey(error)) throw error;
        // An answer can be lost after the switch was made; the session tells which holds.
        const read = await loadSession().catch(() => undefined);
        if (read?.support?.editing !== editing) throw error;
    }
    forgetSupportRefusal();
}

function endVisit() {
    return send({ method: "POST", url: END, body: {} });
}

function EditingSwitch({
    editing,
    stepUp,
    setMessage,
}: {
    editing: boolean;
    stepUp: StepUp;
    setMessage: (message: string | undefined) => void;
}) {
    const t = useTranslations("Support");
    const errors = useTranslations("Errors");
    const { supportRefusal } = useSessionState();
    const [busy, setBusy] = useState(false);
    const toggle = useRef<HTMLButtonElement>(null);
    const asked = useRef(false);

    useEffect(() => {
        if (supportRefusal) toggle.current?.focus();
    }, [supportRefusal]);

    useEffect(() => {
        if (stepUp.pending) asked.current = true;
        else if (asked.current) {
            asked.current = false;
            toggle.current?.focus();
        }
    }, [stepUp.pending]);

    async function flip() {
        const next = !editing;
        setBusy(true);
        setMessage(undefined);
        try {
            await switchEditing(next);
        } catch (error) {
            // Only a passkey turns editing on, so the prompt offers the passkey alone.
            if (next && asksForPasskey(error))
                stepUp.ask("passkey", () => switchEditing(next));
            else setMessage(displayMessage(error, errors("network")));
        } finally {
            setBusy(false);
        }
    }

    return (
        <button
            ref={toggle}
            type="button"
            role="switch"
            className="support-switch"
            aria-checked={editing}
            disabled={busy}
            onClick={() => void flip()}
        >
            {t("editing")}
        </button>
    );
}

export function SupportWorkspace({
    visit,
    children,
}: {
    visit: SupportVisit;
    children: ReactNode;
}) {
    const t = useTranslations("Support");
    const errors = useTranslations("Errors");
    const format = useFormat();
    const client = useQueryClient();
    const stepUp = useStepUp();
    const [message, setMessage] = useState<string>();
    const [phase, setPhase] = useState<Phase>({ status: "looking" });
    const leaveButton = useRef<HTMLButtonElement>(null);
    const consoleUrl = routes.consoleWorkspace(visit.tenant_id);
    const { session, supportEnd: end, supportRefusal } = useSessionState();
    const editing =
        session?.support?.visit_id === visit.visit_id &&
        session.support.editing;
    const shown = editing ? message : (message ?? supportRefusal?.message);
    const ended = end === "ended";
    const hidden = phase.status === "hidden";
    const leaving = phase.status === "leaving";
    const failure = "failure" in phase ? phase.failure : undefined;
    const retrying = leaving && failure !== undefined;
    const showWorkspace =
        end === undefined &&
        (phase.status === "looking" || phase.status === "asking");

    useEffect(() => {
        function hide() {
            flushSync(() => setPhase({ status: "hidden" }));
            client.clear();
        }
        window.addEventListener("pagehide", hide);
        return () => window.removeEventListener("pagehide", hide);
    }, [client]);

    function stay() {
        flushSync(() => setPhase({ status: "looking" }));
        leaveButton.current?.focus();
    }

    async function leave() {
        if (leaving) return;
        flushSync(() => {
            setPhase({ status: "leaving", failure });
            leaveSupportVisit();
        });
        try {
            await endVisit();
            window.location.assign(consoleUrl);
        } catch (error) {
            setPhase((previous) =>
                previous.status === "leaving"
                    ? {
                          status: "leaveFailed",
                          failure: displayMessage(
                              readFailure(error),
                              errors("network"),
                          ),
                      }
                    : previous,
            );
        }
    }

    return (
        <div className="support-shell">
            {!ended && !hidden && (
                <section
                    className="support-strip"
                    data-editing={editing}
                    aria-label={t("label")}
                >
                    <span>{t("label")}</span>
                    <span>
                        {t("ends", {
                            time: format.clock(visit.ends_at, deviceZone()),
                        })}
                    </span>
                    {showWorkspace && (
                        <EditingSwitch
                            editing={editing}
                            stepUp={stepUp}
                            setMessage={setMessage}
                        />
                    )}
                    <button
                        ref={leaveButton}
                        type="button"
                        disabled={leaving && !retrying}
                        aria-disabled={retrying || undefined}
                        onClick={() =>
                            showWorkspace && unsavedWork()
                                ? setPhase({ status: "asking" })
                                : void leave()
                        }
                    >
                        {t("leave")}
                    </button>
                    {showWorkspace && shown && (
                        <p className="support-strip-message" role="alert">
                            {shown}
                        </p>
                    )}
                </section>
            )}
            {showWorkspace && phase.status === "asking" && (
                <div className="support-confirmation">
                    <ConfirmAction
                        label={t("leaveQuestion")}
                        cancel={t("stay")}
                        confirm={t("leave")}
                        confirming={t("leave")}
                        pending={false}
                        onCancel={stay}
                        onConfirm={() => void leave()}
                    >
                        <p>{t("leaveQuestion")}</p>
                    </ConfirmAction>
                </div>
            )}
            {showWorkspace && stepUp.pending && (
                <section className="support-confirmation">
                    <StepUpPrompt
                        stepUp={stepUp}
                        email={session?.user?.email ?? ""}
                        onError={setMessage}
                    />
                </section>
            )}
            {hidden ? null : ended ? (
                <VisitRecovery key="ended" consoleUrl={consoleUrl} />
            ) : failure !== undefined ? (
                <VisitRecovery
                    key="leave-failed"
                    consoleUrl={consoleUrl}
                    failure={failure}
                    retrying={retrying}
                />
            ) : showWorkspace ? (
                children
            ) : null}
        </div>
    );
}

function VisitRecovery({
    consoleUrl,
    failure,
    retrying = false,
}: {
    consoleUrl: string;
    failure?: string;
    retrying?: boolean;
}) {
    const t = useTranslations("Support");
    const failed = failure !== undefined;
    const errorId = useId();
    const heading = useRef<HTMLHeadingElement>(null);
    useEffect(() => {
        if (!retrying) heading.current?.focus();
    }, [retrying]);
    return (
        <main id="main" tabIndex={-1}>
            <h1
                ref={heading}
                tabIndex={-1}
                aria-describedby={failed ? errorId : undefined}
            >
                {t(failed ? "leaveFailed" : "ended")}
            </h1>
            {failed && (
                <p id={errorId} className="notice error">
                    {failure}
                </p>
            )}
            <a
                className={failed ? "button secondary" : "button"}
                href={consoleUrl}
            >
                {t("console")}
            </a>
        </main>
    );
}
