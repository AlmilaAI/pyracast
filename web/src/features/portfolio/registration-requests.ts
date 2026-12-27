import {
    useCallback,
    useEffect,
    useRef,
    type Dispatch,
    type RefObject,
} from "react";
import { useTranslations } from "next-intl";
import type { Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useRefresh } from "@/lib/api/query";
import { useTrash } from "@/features/trash/bin";
import { useForgetDeletion } from "@/features/trash/recent-deletion";
import { submission } from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import { useWriteErrorMessage } from "@/ui/form";
import { refusalTarget, type OnboardingStep } from "./onboarding-steps";
import {
    clearCreatedPlantArrivalFor,
    markCreatedPlantArrival,
} from "./power-unit-memory";
import type { DraftAnswers, RegistrationDraft } from "./registration-draft";
import type {
    RegistrationEvent,
    RegistrationState,
} from "./registration-state";
import {
    binnedAt,
    canonicalCoordinate,
    coordinateValue,
    sameLocation,
} from "./site-location";

type Schemas = components["schemas"];
type Location = NonNullable<RegistrationDraft["checkedLocation"]>;

function holderOf(error: unknown): number | null {
    if (
        !(error instanceof ApiError) ||
        error.code !== "location_already_exists" ||
        !error.body ||
        typeof error.body !== "object"
    )
        return null;
    const { region_id } = error.body as Partial<Schemas["LocationRefusal"]>;
    return typeof region_id === "number" ? region_id : null;
}

export function typedLocation({
    latitude,
    longitude,
}: Pick<DraftAnswers, "latitude" | "longitude">) {
    const lat = coordinateValue("latitude", latitude);
    const lon = coordinateValue("longitude", longitude);
    if (Number.isNaN(lat) || Number.isNaN(lon)) return null;
    return {
        latitude: canonicalCoordinate(lat),
        longitude: canonicalCoordinate(lon),
    };
}

export function useRegistrationRequests({
    tenant,
    existing,
    steps,
    state,
    dispatch,
    answersRef,
    clearDraft,
    onCreated,
    onOpen,
}: {
    tenant: number;
    existing?: Site;
    steps: readonly OnboardingStep[];
    state: RegistrationState;
    dispatch: Dispatch<RegistrationEvent>;
    answersRef: RefObject<DraftAnswers>;
    clearDraft: () => void;
    onCreated: (site: Site) => void;
    onOpen: (id: number) => void;
}) {
    const {
        draft: { checkedLocation },
        offer,
    } = state;
    const { regions, plantLabel } = useTrash(tenant, !existing, false);
    const t = useTranslations("PlantOnboarding");
    const refresh = useRefresh();
    const forget = useForgetDeletion();
    const writeErrorMessage = useWriteErrorMessage();
    const running = useRef(false);
    const open = useRef(true);
    useEffect(() => {
        open.current = true;
        return () => {
            open.current = false;
        };
    }, []);

    const refuse = useCallback(
        (error: unknown, stage: "check" | "save" | "preview") => {
            const fields = error instanceof ApiError ? error.fields : {};
            const holder = holderOf(error);
            const target = refusalTarget(Object.keys(fields), !!existing);
            const duplicate = holder !== null && !existing;
            dispatch({
                type:
                    stage === "preview"
                        ? "previewRefused"
                        : "registrationRefused",
                refusal: {
                    stage: stage === "save" ? "save" : "check",
                    error,
                    fields,
                    holder,
                },
                step: duplicate
                    ? "where"
                    : target
                      ? steps[target.step]
                      : undefined,
                field: duplicate ? undefined : target?.field,
            });
        },
        [existing, steps, dispatch],
    );

    // On the first step a place retyped while it is being checked is not accepted.
    async function checkLocation(
        place: Location,
        source: "where" | "found",
        restore: "offer" | "declined" = "offer",
    ): Promise<boolean> {
        if (running.current) return false;
        running.current = true;
        dispatch({ type: "locationCheckStarted" });
        function stillWanted() {
            if (!open.current) return false;
            if (source === "found") return true;
            const current = typedLocation(answersRef.current);
            return current !== null && sameLocation(current, place);
        }
        function dropAnswer() {
            dispatch({ type: "locationCheckFinished" });
            return false;
        }
        try {
            if (restore === "offer" && !existing) {
                const rows = (await regions.reload()).results;
                if (!stillWanted()) return dropAnswer();
                const binned = binnedAt(rows, place);
                if (binned) {
                    dispatch({
                        type: "binnedPlantFound",
                        offer: {
                            kind: "offered",
                            ...binned,
                            label: plantLabel(rows, binned.row),
                        },
                    });
                    return false;
                }
            }
            if (!checkedLocation || !sameLocation(checkedLocation, place)) {
                await api.post(
                    "/api/tenants/{tenant_id}/sites/location-check/",
                    {
                        path: { tenant_id: tenant },
                        body: place,
                    },
                );
                if (!stillWanted()) return dropAnswer();
                dispatch({ type: "locationCheckFinished", place });
            } else {
                dispatch({ type: "locationCheckFinished" });
            }
            return true;
        } catch (error) {
            if (open.current) refuse(error, "check");
            return false;
        } finally {
            running.current = false;
        }
    }

    async function submitPlant(
        body: Schemas["PlantRegistrationInput"],
        location: Location,
    ) {
        running.current = true;
        const own = submission();
        dispatch({ type: "plantSubmitted", submission: own });
        if (existing) markCreatedPlantArrival(tenant, existing.id);
        try {
            let created: Site;
            if (existing) {
                const plant = await api.post(
                    "/api/tenants/{tenant_id}/regions/{region_id}/plants/",
                    {
                        path: { tenant_id: tenant, region_id: existing.id },
                        body,
                    },
                );
                created = { ...existing, plant };
            } else {
                created = await api.post("/api/tenants/{tenant_id}/sites/", {
                    path: { tenant_id: tenant },
                    body: {
                        ...body,
                        latitude: location.latitude,
                        longitude: location.longitude,
                    },
                });
            }
            clearDraft();
            if (!open.current) return;
            own.confirm();
            if (!existing) markCreatedPlantArrival(tenant, created.id);
            dispatch({ type: "plantSaved" });
            onCreated(created);
        } catch (error) {
            if (existing) clearCreatedPlantArrivalFor(tenant, existing.id);
            if (!open.current) return;
            refuse(error, "save");
        } finally {
            running.current = false;
        }
    }

    async function restoreBinned() {
        if (offer.kind !== "offered" && offer.kind !== "failed") return;
        if (running.current) return;
        running.current = true;
        const { row, others, label } = offer;
        const own = submission();
        dispatch({ type: "restoreStarted", submission: own });
        try {
            await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/restore/",
                {
                    path: { tenant_id: tenant, region_id: row.id },
                },
            );
            own.confirm();
        } catch (error) {
            const rows = (await regions.reload().catch(() => undefined))
                ?.results;
            running.current = false;
            if (!open.current) return;
            const currentRow = rows?.find((item) => item.id === row.id);
            if (rows && !currentRow) {
                dispatch({
                    type: "restoreRefused",
                    refusal: {
                        stage: "check",
                        error,
                        fields: {},
                        holder: holderOf(error),
                    },
                });
                return;
            }
            dispatch({
                type: "restoreFailed",
                offer: {
                    kind: "failed",
                    row: currentRow ?? row,
                    label:
                        rows && currentRow
                            ? plantLabel(rows, currentRow)
                            : label,
                    others,
                    message: writeErrorMessage(error, {
                        fallback: t("unableToRestore"),
                    }),
                },
            });
            return;
        }
        clearDraft();
        forget(row.id);
        dispatch({ type: "plantSaved" });
        await refresh.workspace(tenant);
        running.current = false;
        if (open.current) onOpen(row.id);
    }

    return {
        running,
        checkLocation,
        restoreBinned,
        submitPlant,
        refuse,
    };
}
