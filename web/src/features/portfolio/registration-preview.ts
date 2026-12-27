import { useEffect, useMemo, type Dispatch } from "react";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import type { components } from "@/lib/schema";
import type {
    PreviewState,
    RegistrationEvent,
    RegistrationState,
} from "./registration-state";

export function useRegistrationPreview({
    tenant,
    plantBody,
    location,
    state,
    dispatch,
    refuse,
}: {
    tenant: number;
    plantBody: components["schemas"]["PlantRegistrationInput"] | null;
    location: { latitude: number; longitude: number } | null;
    state: RegistrationState;
    dispatch: Dispatch<RegistrationEvent>;
    refuse: (error: unknown, stage: "preview") => void;
}): PreviewState {
    const {
        draft: { step },
        status,
        preview,
    } = state;
    const reviewing = step === "review" || step === "found";
    const body = useMemo(
        () =>
            reviewing && location && plantBody
                ? { ...plantBody, ...location }
                : null,
        [reviewing, location, plantBody],
    );
    const key = useMemo(() => body && JSON.stringify(body), [body]);
    const current = preview.kind !== "idle" && preview.key === key;
    const waiting =
        !current && status.kind !== "saving" && status.kind !== "saved";
    useEffect(() => {
        if (!waiting || !body || !key) return;
        let active = true;
        void api
            .post("/api/tenants/{tenant_id}/sites/preview/", {
                path: { tenant_id: tenant },
                body,
            })
            .then((data) => {
                if (active) dispatch({ type: "previewReceived", key, data });
            })
            .catch((error: unknown) => {
                if (!active) return;
                if (
                    error instanceof ApiError &&
                    Object.keys(error.fields).length > 0
                ) {
                    refuse(error, "preview");
                    return;
                }
                dispatch({ type: "previewFailed", key, error });
            });
        return () => {
            active = false;
        };
    }, [waiting, body, key, tenant, dispatch, refuse]);

    if (!key) return { kind: "idle" };
    if (current) return preview;
    return { kind: "loading", data: preview.data };
}
