"use client";
import { useLocale, useTranslations } from "next-intl";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, displayMessage } from "@/lib/api/errors";
import { useRefresh } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { unknownPowerText } from "@/features/plant/forecast-notice";
import { useTrash } from "@/features/trash/bin";
import { useFormat } from "@/lib/format/use-format";
import {
    submission,
    useLeaveGuard,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { useSessionState } from "@/lib/session-client";
import {
    Field,
    FieldErrors,
    UnconfirmedTitle,
    useWriteErrorMessage,
} from "@/ui/form";
import {
    ThousandsDotWarning,
    thousandsDotText,
} from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { useKeptFiguresPreference } from "@/features/saved/saved-figures";
import { useForgetDeletion } from "@/features/trash/recent-deletion";
import { BinnedPlantOffer, type BinOffer } from "./binned-plant-offer";
import { ChoiceCards } from "./choice-cards";
import { CoordinateField } from "./coordinate-field";
import { useDraftCopy } from "./draft-copy";
import { FoundPlantReview } from "./found-plant-review";
import {
    ambiguousPower,
    decimalPowerText,
    onboardingSteps,
    otherUnitPower,
    powerToMw,
    refusalTarget,
    unplacedFields,
    type WizardStep,
} from "./onboarding-steps";
import { normalizeEic } from "./eic";
import { PlantCodeEntry } from "./plant-code-entry";
import { PlantFindStep, type RegisteredPlantHit } from "./plant-find-step";
import { NumberWithUnit, PowerAnswer, PowerUnitSwitch } from "./power-answer";
import {
    clearCreatedPlantArrivalFor,
    markCreatedPlantArrival,
} from "./power-unit-memory";
import { buildPlantBody } from "./registration-body";
import {
    readDraft,
    type DraftAnswers,
    type DraftPolicy,
    type DraftScope,
    type MountCardValue,
    type PanelDirectionValue,
    type PowerUnit,
    type RegistrationDraft,
    type RegistrationLicenceValue,
    type RegistrationSellerValue,
    type ReviewCorrections,
    type SiteEquipmentValue,
    type ZeroExportDeviceValue,
} from "./registration-draft";
import {
    ReviewSummary,
    type PreviewState,
    type ReviewEditor,
    type ReviewHandle,
} from "./review-summary";
import {
    binnedAt,
    canonicalCoordinate,
    coordinateValue,
    sameLocation,
} from "./site-location";
import { stepErrors, type StepError, type StepErrors } from "./step-errors";

type Schemas = components["schemas"];
type PreviewBody = Schemas["SitePreviewInput"];

type Status =
    | { kind: "idle" | "checking" | "saved" }
    | { kind: "saving"; submission: Submission }
    | {
          kind: "error";
          stage: "check" | "save";
          error: unknown;
          fields: Record<string, string>;
          holder: number | null;
      };

// The server's review warns from the same sizes (HIGH_DC_MW).
const highDcMw = { licensed: 1000, unlicensed: 25 } as const;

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

function emptyDraft(existing?: Site): RegistrationDraft {
    return {
        step: existing ? "mount" : "find",
        checkedLocation: null,
        powerUnit: "MW",
        powerUnitExplicit: false,
        answers: {
            name: existing?.name ?? "",
            latitude: existing ? String(existing.latitude) : "",
            longitude: existing ? String(existing.longitude) : "",
            mount_card: "",
            direction: "",
            mount_other: "",
            licence_choice: "",
            seller: "",
            seller_other: "",
            eic: "",
            eic_registered_name: "",
            scheme: "",
            scheme_ends_on: "",
            dc_capacity_text: "",
            permitted_power_mode: "",
            permitted_power_text: "",
            zero_export_device: "",
            production_start: "",
            site_equipment: "none",
        },
        overrides: [],
    };
}

const MOUNT_CARDS: readonly MountCardValue[] = [
    "roof",
    "ground_fixed",
    "tracker",
    "other",
];

const DIRECTIONS: readonly PanelDirectionValue[] = [
    "south",
    "south_east",
    "south_west",
    "east",
    "west",
    "north_east",
    "north_west",
    "north",
    "east_west",
    "several_directions",
    "not_sure",
];

const LICENCE_CARDS: readonly RegistrationLicenceValue[] = [
    "licensed",
    "unlicensed_own_site",
    "unlicensed_all_grid",
];

const LICENSED_SELLERS: readonly Exclude<
    RegistrationSellerValue,
    "not_sure"
>[] = ["self", "aggregator", "other"];

const ZERO_EXPORT_OPTIONS: readonly ZeroExportDeviceValue[] = [
    "no",
    "yes",
    "not_sure",
];

const EQUIPMENT_OPTIONS: readonly SiteEquipmentValue[] = [
    "none",
    "storage",
    "other_generation",
    "both",
];

function typedLocation({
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

const NO_EDITOR: ReviewEditor = { kind: "none" };

type WizardProps = {
    tenant: number;
    onCreated: (site: Site) => void;
    onCancel: () => void;
    onOpen: (site: number) => void;
};

export function PlantOnboarding({
    tenant,
    existing,
    onCreated,
    onCancel,
    onOpen,
}: WizardProps & { existing?: Site }) {
    const t = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const dashboard = useTranslations("Dashboard");
    const { regions, plantLabel } = useTrash(tenant, !existing, false);
    const config = useTranslations("PlantConfiguration");
    const coord = useTranslations("CoordinateField");
    const decision = useTranslations("PlantWorkspace");
    const writeErrorMessage = useWriteErrorMessage();
    const format = useFormat();
    const label = useLabel();
    const refresh = useRefresh();
    const forget = useForgetDeletion();
    const { session } = useSessionState();
    const { keep } = useWorkspaceCapabilities();
    const keptPref = useKeptFiguresPreference();

    const draftPolicy = useMemo<DraftPolicy>(
        () => ({
            isPlatformAccount: Boolean(session?.user?.is_platform_account),
            keepAllowed: keep,
            deviceStorageOff: keptPref !== undefined && !keptPref.kept,
        }),
        [session?.user?.is_platform_account, keep, keptPref],
    );
    const draftScope = useMemo<DraftScope | null>(
        () =>
            session?.user
                ? {
                      userId: session.user.id,
                      tenantId: tenant,
                      ...(existing ? { siteId: existing.id } : {}),
                  }
                : null,
        [session?.user, tenant, existing],
    );
    const sessionTag = session?.session_tag ?? "";

    const steps = useMemo(() => onboardingSteps(!!existing), [existing]);
    const [initialDraft] = useState(() =>
        draftScope && sessionTag
            ? readDraft(draftScope, { sessionTag, policy: draftPolicy })
            : null,
    );

    const [draft, setDraft] = useState<RegistrationDraft>(
        () => initialDraft ?? emptyDraft(existing),
    );
    const {
        answers,
        checkedLocation,
        powerUnit,
        overrides,
        inverterCapacityMw,
    } = draft;
    const corrections = useMemo<ReviewCorrections>(
        () => ({ overrides, inverterCapacityMw }),
        [overrides, inverterCapacityMw],
    );
    const currentStep: WizardStep = draft.step;
    const step =
        currentStep === "find" || currentStep === "found"
            ? -1
            : steps.indexOf(currentStep);
    const [coordResetKey, setCoordResetKey] = useState(0);
    const [eicResetKey, setEicResetKey] = useState(0);
    const [entered, setEntered] = useState(() => Boolean(initialDraft));
    const [localErrors, setLocalErrors] = useState<StepErrors>({});
    const [focusRequest, setFocusRequest] = useState<{
        field?: string;
        seq: number;
    }>();
    const [status, setStatus] = useState<Status>({ kind: "idle" });
    const [offer, setOffer] = useState<BinOffer | { kind: "none" }>({
        kind: "none",
    });
    const [previewResult, setPreviewResult] = useState<{
        key: string;
        outcome:
            | {
                  kind: "ready";
                  data: Schemas["RegistrationPreviewOutput"];
              }
            | { kind: "error"; error: unknown };
    } | null>(null);
    const [lastPreview, setLastPreview] = useState<
        Schemas["RegistrationPreviewOutput"] | null
    >(null);
    const [returnToReview, setReturnToReview] = useState(false);
    // Kept here, so that a value still being typed on the review survives a visit to an earlier step.
    const [reviewEditor, setReviewEditor] = useState<ReviewEditor>(NO_EDITOR);
    const [clearedDraft, setClearedDraft] = useState<RegistrationDraft | null>(
        null,
    );

    const running = useRef(false);
    const open = useRef(true);
    const answersRef = useRef(answers);
    useEffect(() => {
        answersRef.current = answers;
    }, [answers]);
    const previewSeq = useRef(0);
    const stepHeadingRef = useRef<HTMLHeadingElement>(null);
    const formRef = useRef<HTMLFormElement>(null);
    const review = useRef<ReviewHandle>(null);
    const existingButton = useRef<HTMLButtonElement>(null);
    const errorAlert = useRef<HTMLDivElement>(null);

    useEffect(() => {
        open.current = true;
        return () => {
            open.current = false;
        };
    }, []);

    const plantBody = useMemo(
        () => buildPlantBody(answers, powerUnit, corrections, locale),
        [answers, powerUnit, corrections, locale],
    );
    const rejected = existing?.status === "rejected";
    const savesDetails = !!existing && existing.status !== "pending";
    const timezone = existing?.timezone ?? "Europe/Istanbul";
    const today = useMemo(() => plantDay(timezone), [timezone]);
    const answerContext = { existing: !!existing, powerUnit, locale, today };
    // A power typed in one language can have two readings in the other, so a stored draft or a language
    // change may leave the review without a plant to show.
    if (currentStep === "review" && !plantBody) {
        const errors = stepErrors("size", answers, answerContext);
        setDraft({ ...draft, step: "size" });
        setLocalErrors(errors);
        setFocusRequest({
            field: refusalTarget(Object.keys(errors), !!existing)?.field,
            seq: (focusRequest?.seq ?? 0) + 1,
        });
    }

    const draftCopy = useDraftCopy(draft, {
        restored: initialDraft,
        active: entered && status.kind !== "saving" && status.kind !== "saved",
        scope: draftScope,
        sessionTag,
        policy: draftPolicy,
    });

    const focusFormField = useCallback((field: string): boolean => {
        const resolved =
            field === "permitted_power_mw"
                ? answersRef.current.permitted_power_mode === "enter"
                    ? "permitted_power_text"
                    : "permitted_power_mode"
                : field;
        const target = formRef.current?.elements.namedItem(resolved);
        const control =
            target instanceof RadioNodeList
                ? (Array.from(target).find(
                      (item): item is HTMLInputElement =>
                          item instanceof HTMLInputElement && item.checked,
                  ) ?? target[0])
                : target;
        if (control instanceof HTMLElement) {
            control.focus();
            return true;
        }
        return false;
    }, []);

    useEffect(() => {
        if (!focusRequest) return;
        if (focusRequest.field && focusFormField(focusRequest.field)) return;
        stepHeadingRef.current?.focus();
    }, [focusRequest, focusFormField]);

    useEffect(() => {
        if (status.kind !== "error") return;
        if (status.holder !== null) existingButton.current?.focus();
        else if (!refusalTarget(Object.keys(status.fields), !!existing))
            errorAlert.current?.focus();
    }, [status, existing]);

    const moveStep = useCallback((target: WizardStep, field?: string) => {
        if (target !== "review" && target !== "found") {
            setPreviewResult(null);
            setLastPreview(null);
            setReviewEditor((editor) =>
                editor.kind !== "none" && editor.edited ? editor : NO_EDITOR,
            );
        }
        setDraft((current) => ({ ...current, step: target }));
        setLocalErrors({});
        setFocusRequest((prev) => ({ field, seq: (prev?.seq ?? 0) + 1 }));
    }, []);

    const move = useCallback(
        (next: number, field?: string) => {
            const target = steps[next];
            if (!target) return;
            moveStep(target, field);
        },
        [steps, moveStep],
    );

    const refuse = useCallback(
        (error: unknown, stage: "check" | "save") => {
            const refused = error instanceof ApiError ? error.fields : {};
            const holder = holderOf(error);
            setStatus({ kind: "error", stage, error, fields: refused, holder });
            if (draft.step === "found") return;
            const target = refusalTarget(Object.keys(refused), !!existing);
            if (holder !== null && !existing) move(0);
            else if (target) move(target.step, target.field);
        },
        [draft.step, existing, move],
    );

    const parsedLocation = useMemo(() => {
        if (existing) {
            return {
                latitude: existing.latitude,
                longitude: existing.longitude,
            };
        }
        return typedLocation({
            latitude: answers.latitude,
            longitude: answers.longitude,
        });
    }, [existing, answers.latitude, answers.longitude]);

    const previewBody = useMemo<PreviewBody | null>(() => {
        if (!parsedLocation || !plantBody) return null;
        return {
            ...plantBody,
            latitude: parsedLocation.latitude,
            longitude: parsedLocation.longitude,
        };
    }, [parsedLocation, plantBody]);

    const previewKey = useMemo(
        () => (previewBody ? JSON.stringify(previewBody) : null),
        [previewBody],
    );

    const awaitsPreview =
        (currentStep === "review" || currentStep === "found") &&
        status.kind !== "saving" &&
        status.kind !== "saved" &&
        previewBody !== null &&
        previewResult?.key !== previewKey;

    useEffect(() => {
        if (!awaitsPreview || !previewBody || !previewKey) return;
        const seq = ++previewSeq.current;
        void api
            .post("/api/tenants/{tenant_id}/sites/preview/", {
                path: { tenant_id: tenant },
                body: previewBody,
            })
            .then((data) => {
                if (!open.current || previewSeq.current !== seq) return;
                setLastPreview(data);
                setPreviewResult({
                    key: previewKey,
                    outcome: { kind: "ready", data },
                });
            })
            .catch((error: unknown) => {
                if (!open.current || previewSeq.current !== seq) return;
                if (
                    error instanceof ApiError &&
                    Object.keys(error.fields).length > 0
                ) {
                    setPreviewResult(null);
                    setLastPreview(null);
                    refuse(error, "check");
                    return;
                }
                setPreviewResult({
                    key: previewKey,
                    outcome: { kind: "error", error },
                });
            });
    }, [awaitsPreview, previewBody, previewKey, tenant, refuse]);

    const preview: PreviewState =
        (currentStep !== "review" && currentStep !== "found") || !previewKey
            ? { kind: "idle" }
            : previewResult?.key === previewKey
              ? previewResult.outcome.kind === "ready"
                  ? {
                        kind: "ready",
                        key: previewKey,
                        data: previewResult.outcome.data,
                    }
                  : {
                        kind: "error",
                        error: previewResult.outcome.error,
                        ...(lastPreview ? { previous: lastPreview } : {}),
                    }
              : {
                    kind: "loading",
                    ...(lastPreview ? { previous: lastPreview } : {}),
                };

    const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
    const checking = status.kind === "checking";
    const saving = status.kind === "saving";
    const busy =
        saving || status.kind === "saved" || offer.kind === "restoring";
    useSubmissionGuard(
        status.kind === "saving"
            ? status.submission
            : offer.kind === "restoring"
              ? offer.submission
              : null,
    );
    useLeaveGuard(!busy && entered && !draftCopy.held);

    const serverFields = status.kind === "error" ? status.fields : {};
    function errorText(field: string, error: StepError): string {
        if (error === "coordinate")
            return coord(field === "latitude" ? "latitude" : "longitude");
        if (typeof error === "string") return t(error);
        if (error.kind !== "eic")
            return thousandsDotText(
                error,
                field === "dc_capacity_mw" ? dcUnit : powerUnit,
                format,
                config,
            );
        if (error.reason === "characters") return config("eicCharacters");
        if (error.reason === "length") return config("eicLength");
        return config("eicMistyped", { contact: contactEmail });
    }

    const localErrorTexts = Object.fromEntries(
        Object.entries(localErrors).map(([field, error]) => [
            field,
            errorText(field, error),
        ]),
    );
    const fieldErrors =
        status.kind === "error"
            ? { ...status.fields, ...localErrorTexts }
            : localErrorTexts;
    const holder = status.kind === "error" ? status.holder : null;
    const failure =
        status.kind === "error"
            ? status.stage === "check"
                ? Object.keys(serverFields).length && holder === null
                    ? ""
                    : holder === null
                      ? t("unableToCheck")
                      : displayMessage(status.error, t("unableToCheck"))
                : writeErrorMessage(status.error, {
                      fallback: t("unableToSaveThisPlant"),
                  })
            : "";

    function changeDraft(
        change: (current: RegistrationDraft) => Partial<RegistrationDraft>,
    ) {
        setEntered(true);
        setClearedDraft(null);
        setDraft((current) => ({ ...current, ...change(current) }));
    }

    function clearErrors() {
        setLocalErrors({});
        if (status.kind === "error") setStatus({ kind: "idle" });
    }

    function updateAnswers(patch: Partial<DraftAnswers>, editedKey?: string) {
        changeDraft((current) => ({
            answers: { ...current.answers, ...patch },
            ...(patch.latitude !== undefined || patch.longitude !== undefined
                ? { checkedLocation: null }
                : {}),
            ...(editedKey && current.foundPlant
                ? {
                      foundPlant: {
                          ...current.foundPlant,
                          publicFields: current.foundPlant.publicFields.filter(
                              (key) => key !== editedKey,
                          ),
                      },
                  }
                : {}),
        }));
        clearErrors();
    }

    function changeMountCard(next: MountCardValue) {
        setReviewEditor(NO_EDITOR);
        changeDraft((current) => {
            const { answers, powerUnitExplicit } = current;
            const unitUndecided =
                !powerUnitExplicit &&
                !answers.dc_capacity_text.trim() &&
                !answers.permitted_power_text.trim();
            return {
                answers: {
                    ...answers,
                    mount_card: next,
                    direction:
                        next === "roof" || next === "ground_fixed"
                            ? answers.direction
                            : "",
                    mount_other: next === "other" ? answers.mount_other : "",
                },
                overrides: [],
                ...(current.foundPlant
                    ? {
                          foundPlant: {
                              ...current.foundPlant,
                              publicFields:
                                  current.foundPlant.publicFields.filter(
                                      (key) => key !== "mount",
                                  ),
                          },
                      }
                    : {}),
                ...(unitUndecided
                    ? { powerUnit: next === "roof" ? "kW" : "MW" }
                    : {}),
            };
        });
        clearErrors();
    }

    function changeDirection(direction: PanelDirectionValue) {
        setReviewEditor(NO_EDITOR);
        changeDraft((current) => ({
            answers: { ...current.answers, direction },
            overrides: [],
            ...(current.foundPlant
                ? {
                      foundPlant: {
                          ...current.foundPlant,
                          publicFields: current.foundPlant.publicFields.filter(
                              (key) => key !== "mount",
                          ),
                      },
                  }
                : {}),
        }));
        clearErrors();
    }

    function changeLicenceChoice(next: RegistrationLicenceValue) {
        const licensed = next === "licensed";
        updateAnswers({
            licence_choice: next,
            ...(licensed
                ? {}
                : {
                      seller: "",
                      seller_other: "",
                      eic: "",
                      eic_registered_name: "",
                      scheme: "",
                      scheme_ends_on: "",
                  }),
            ...(next === "unlicensed_own_site"
                ? {}
                : { zero_export_device: "" }),
        });
        if (!licensed) setEicResetKey((key) => key + 1);
    }

    async function checkLocationInPlace(
        place: { latitude: number; longitude: number },
        declineRestore = false,
    ): Promise<boolean> {
        if (running.current) return false;
        running.current = true;
        setStatus({ kind: "checking" });
        setOffer({ kind: "none" });
        try {
            if (!declineRestore && !existing) {
                const rows = (await regions.reload()).results;
                const binned = binnedAt(rows, place);
                if (!open.current) return false;
                if (binned) {
                    setStatus({ kind: "idle" });
                    setOffer({
                        kind: "offered",
                        ...binned,
                        label: plantLabel(rows, binned.row),
                    });
                    return false;
                }
            }
            if (checkedLocation && sameLocation(checkedLocation, place)) {
                setStatus({ kind: "idle" });
                return true;
            }
            await api.post("/api/tenants/{tenant_id}/sites/location-check/", {
                path: { tenant_id: tenant },
                body: place,
            });
            if (!open.current) return false;
            setDraft((current) => ({ ...current, checkedLocation: place }));
            setStatus({ kind: "idle" });
            return true;
        } catch (error) {
            if (!open.current) return false;
            refuse(error, "check");
            return false;
        } finally {
            running.current = false;
        }
    }

    function chooseRegisteredPlant(plant: RegisteredPlantHit) {
        clearErrors();
        setOffer({ kind: "none" });
        setPreviewResult(null);
        setLastPreview(null);
        const facts = plant.known_facts;
        if (!facts) {
            const base = emptyDraft(existing);
            setEntered(true);
            setClearedDraft(null);
            setDraft({
                ...base,
                step: "where",
                answers: {
                    ...base.answers,
                    name: plant.name,
                    licence_choice: "licensed",
                    eic: plant.code,
                    eic_registered_name: plant.name,
                },
            });
            setEicResetKey((key) => key + 1);
            setFocusRequest((prev) => ({ seq: (prev?.seq ?? 0) + 1 }));
            return;
        }

        const hasLocation = facts.latitude !== null && facts.longitude !== null;
        const mountCard: MountCardValue | "" = facts.mount_card ?? "";
        const direction: PanelDirectionValue | "" = facts.direction ?? "";
        const seller = (
            facts.seller === "self" ||
            facts.seller === "aggregator" ||
            facts.seller === "other"
                ? facts.seller
                : ""
        ) as RegistrationSellerValue | "";
        const scheme =
            facts.scheme === "market" ||
            facts.scheme === "yekdem" ||
            facts.scheme === "yeka" ||
            facts.scheme === "other"
                ? facts.scheme
                : "";

        const publicFields: string[] = ["eic"];
        if (facts.name) publicFields.push("name");
        if (hasLocation) publicFields.push("location");
        if (mountCard) publicFields.push("mount");
        if (seller) publicFields.push("seller");
        if (scheme) publicFields.push("scheme");
        if (facts.dc_capacity_mw !== null) publicFields.push("dc_capacity_mw");
        if (facts.permitted_power_mw !== null)
            publicFields.push("permitted_power_mw");
        if (facts.production_start) publicFields.push("production_start");

        const missingKeys: string[] = [];
        if (!hasLocation) missingKeys.push("location");
        if (!mountCard) missingKeys.push("mount");
        else if (
            (mountCard === "roof" || mountCard === "ground_fixed") &&
            !direction
        )
            missingKeys.push("direction");
        if (facts.dc_capacity_mw === null) missingKeys.push("dc_capacity_mw");
        if (facts.permitted_power_mw === null)
            missingKeys.push("permitted_power_mw");
        if (!facts.production_start) missingKeys.push("production_start");
        if (!seller) missingKeys.push("seller");

        const base = emptyDraft(existing);
        const nextAnswers: DraftAnswers = {
            ...base.answers,
            name: facts.name ?? plant.name,
            latitude: facts.latitude !== null ? String(facts.latitude) : "",
            longitude: facts.longitude !== null ? String(facts.longitude) : "",
            mount_card: mountCard,
            direction,
            licence_choice: "licensed",
            seller,
            eic: plant.code,
            eic_registered_name: plant.name,
            scheme,
            scheme_ends_on: facts.scheme_ends_on ?? "",
            dc_capacity_text:
                facts.dc_capacity_mw !== null
                    ? decimalPowerText(facts.dc_capacity_mw, "MW", locale)
                    : "",
            permitted_power_mode:
                facts.permitted_power_mw !== null ? "enter" : "",
            permitted_power_text:
                facts.permitted_power_mw !== null
                    ? decimalPowerText(facts.permitted_power_mw, "MW", locale)
                    : "",
            production_start: facts.production_start ?? "",
            site_equipment: "none",
        };
        setEntered(true);
        setClearedDraft(null);
        setDraft({
            step: "found",
            checkedLocation: null,
            powerUnit: "MW",
            powerUnitExplicit: false,
            answers: nextAnswers,
            overrides: [],
            foundPlant: {
                registeredName: plant.name,
                province: facts.province ?? "",
                publicFields,
                missingKeys,
            },
        });
        setFocusRequest((prev) => ({ seq: (prev?.seq ?? 0) + 1 }));
        if (
            hasLocation &&
            facts.latitude !== null &&
            facts.longitude !== null
        ) {
            void checkLocationInPlace({
                latitude: canonicalCoordinate(facts.latitude),
                longitude: canonicalCoordinate(facts.longitude),
            });
        }
    }

    function changePowerUnit(next: PowerUnit) {
        if (next === powerUnit) return;
        setReviewEditor((editor) =>
            editor.kind === "inverter" ? NO_EDITOR : editor,
        );
        changeDraft(() => ({ powerUnit: next, powerUnitExplicit: true }));
        setLocalErrors({});
    }

    function showDraft(next: RegistrationDraft) {
        setDraft(next);
        setReviewEditor(NO_EDITOR);
        setCoordResetKey((key) => key + 1);
        setEicResetKey((key) => key + 1);
        moveStep(next.step);
    }

    function startOver() {
        setClearedDraft(entered ? draft : null);
        draftCopy.clear();
        setEntered(false);
        setStatus({ kind: "idle" });
        setOffer({ kind: "none" });
        setPreviewResult(null);
        setLastPreview(null);
        setReturnToReview(false);
        showDraft(emptyDraft(existing));
    }

    function undoStartOver() {
        if (!clearedDraft) return;
        setEntered(true);
        setClearedDraft(null);
        showDraft(clearedDraft);
    }

    async function checkWhere(declineRestore = false) {
        if (!acceptStep()) return;
        const place = typedLocation(answers);
        if (!place) return;
        const stillSameCoords = () => {
            const current = typedLocation(answersRef.current);
            return current !== null && sameLocation(current, place);
        };
        if (running.current) return;
        running.current = true;
        setStatus({ kind: "checking" });
        setOffer({ kind: "none" });
        try {
            if (!declineRestore && !existing) {
                const rows = (await regions.reload()).results;
                const binned = binnedAt(rows, place);
                if (!open.current) return;
                if (!stillSameCoords()) {
                    setStatus({ kind: "idle" });
                    return;
                }
                if (binned) {
                    setStatus({ kind: "idle" });
                    setOffer({
                        kind: "offered",
                        ...binned,
                        label: plantLabel(rows, binned.row),
                    });
                    return;
                }
            }
            if (checkedLocation && sameLocation(checkedLocation, place)) {
                setStatus({ kind: "idle" });
                advanceFromStep();
                return;
            }
            await api.post("/api/tenants/{tenant_id}/sites/location-check/", {
                path: { tenant_id: tenant },
                body: place,
            });
            if (!open.current) return;
            if (!stillSameCoords()) {
                setStatus({ kind: "idle" });
                return;
            }
            setDraft((current) => ({ ...current, checkedLocation: place }));
            setStatus({ kind: "idle" });
            advanceFromStep();
        } catch (error) {
            if (!open.current) return;
            refuse(error, "check");
        } finally {
            running.current = false;
        }
    }

    function powerReadings(
        field: "dc_capacity_mw" | "permitted_power_mw",
        answer: "dc_capacity_text" | "permitted_power_text",
        unit: string,
    ) {
        const ambiguity = ambiguousPower(answers[answer], powerUnit, locale);
        if (!ambiguity || !fieldErrors[field]) return null;
        const choose = (text: string) => {
            updateAnswers({ [answer]: text });
            focusFormField(field);
        };
        return (
            <ThousandsDotWarning
                issue={ambiguity}
                unit={unit}
                onUseWhole={choose}
                onConfirm={(_typed, decimal) =>
                    choose(decimalPowerText(decimal, powerUnit, locale))
                }
            />
        );
    }

    function acceptStep(): boolean {
        const errors = stepErrors(currentStep, answers, answerContext);
        const target = refusalTarget(Object.keys(errors), !!existing);
        if (!target) return true;
        setLocalErrors(errors);
        focusFormField(target.field);
        return false;
    }

    function allAnswersComplete(): boolean {
        return steps.every(
            (name) =>
                Object.keys(stepErrors(name, answers, answerContext)).length ===
                0,
        );
    }

    function advanceFromStep() {
        const reviewIndex = steps.indexOf("review");
        if (returnToReview && reviewIndex >= 0 && allAnswersComplete()) {
            setReturnToReview(false);
            move(reviewIndex);
            return;
        }
        move(step + 1);
    }

    async function handleContinue() {
        if (busy || checking) return;
        if (currentStep === "where") {
            await checkWhere();
            return;
        }
        if (acceptStep()) advanceFromStep();
    }

    async function handleSend() {
        if (running.current || busy) return;
        if (currentStep === "found") {
            const errors = stepErrors("found", answers, answerContext);
            const firstField = Object.keys(errors)[0];
            if (firstField) {
                setLocalErrors(errors);
                focusFormField(firstField);
                return;
            }
            if (
                !existing &&
                parsedLocation &&
                (!checkedLocation ||
                    !sameLocation(checkedLocation, parsedLocation))
            ) {
                const ok = await checkLocationInPlace(parsedLocation);
                if (!ok) return;
            }
        } else if (preview.kind !== "ready" || preview.key !== previewKey) {
            return;
        }
        const sent =
            currentStep === "review"
                ? review.current?.saveOpenEditor()
                : corrections;
        if (!sent) return;
        const body = buildPlantBody(answers, powerUnit, sent, locale);
        if (!body) return;
        running.current = true;
        const own = submission();
        setStatus({ kind: "saving", submission: own });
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
                if (!parsedLocation) return;
                created = await api.post("/api/tenants/{tenant_id}/sites/", {
                    path: { tenant_id: tenant },
                    body: {
                        ...body,
                        latitude: parsedLocation.latitude,
                        longitude: parsedLocation.longitude,
                    },
                });
            }
            draftCopy.clear();
            if (!open.current) return;
            own.confirm();
            if (!existing) markCreatedPlantArrival(tenant, created.id);
            setStatus({ kind: "saved" });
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
        setOffer({ kind: "restoring", row, others, label, submission: own });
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
                setOffer({ kind: "none" });
                setStatus({
                    kind: "error",
                    stage: "check",
                    error,
                    fields: {},
                    holder: holderOf(error),
                });
                return;
            }
            setOffer({
                kind: "failed",
                row: currentRow ?? row,
                label:
                    rows && currentRow ? plantLabel(rows, currentRow) : label,
                others,
                message: writeErrorMessage(error, {
                    fallback: t("unableToRestore"),
                }),
            });
            return;
        }
        draftCopy.clear();
        forget(row.id);
        setStatus({ kind: "saved" });
        await refresh.workspace(tenant);
        running.current = false;
        if (open.current) onOpen(row.id);
    }

    const dcMw = powerToMw(answers.dc_capacity_text, powerUnit, locale);
    const permittedMw =
        answers.permitted_power_mode === "enter"
            ? powerToMw(answers.permitted_power_text, powerUnit, locale)
            : undefined;
    const dcOther = otherUnitPower(answers.dc_capacity_text, powerUnit, locale);
    const dcEquivalent = dcOther
        ? `= ${format.recorded(dcOther.value)}\u00a0${dcOther.unit}p`
        : undefined;
    const permittedOther =
        answers.permitted_power_mode === "enter"
            ? otherUnitPower(answers.permitted_power_text, powerUnit, locale)
            : null;
    const permittedEquivalent = permittedOther
        ? `= ${format.recorded(permittedOther.value)}\u00a0${permittedOther.unit}`
        : undefined;
    const licenceKind =
        answers.licence_choice === "licensed" ? "licensed" : "unlicensed";
    const powerWaits =
        answers.permitted_power_mode === "not_sure" &&
        (answers.licence_choice !== "unlicensed_own_site" ||
            inverterCapacityMw === undefined);
    const dcHighWarning =
        dcMw !== undefined &&
        !Number.isNaN(dcMw) &&
        dcMw > highDcMw[licenceKind]
            ? t("warningDcHigh", { kind: licenceKind })
            : undefined;
    const permittedAboveWarning =
        dcMw !== undefined &&
        !Number.isNaN(dcMw) &&
        permittedMw !== undefined &&
        !Number.isNaN(permittedMw) &&
        permittedMw > dcMw
            ? t("warningPermittedAbovePanels", { kind: licenceKind })
            : undefined;

    const TitleHeading = existing ? "h1" : "h2";
    const StepHeading = existing ? "h2" : "h3";
    const unplaced = unplacedFields(serverFields, !!existing, failure);
    const canSend =
        currentStep === "found"
            ? !busy &&
              !checking &&
              offer.kind === "none" &&
              holder === null &&
              !(previewBody !== null && preview.kind === "loading")
            : !busy &&
              preview.kind === "ready" &&
              preview.key === previewKey &&
              plantBody !== null;

    const stepHeadingText = t(`stepHeading.${currentStep}`);
    const locationDisplay = parsedLocation
        ? {
              latitude: format.recorded(parsedLocation.latitude),
              longitude: format.recorded(parsedLocation.longitude),
          }
        : { latitude: answers.latitude, longitude: answers.longitude };

    const nameField = (
        <Field
            name="name"
            label={config("plantName")}
            maxLength={200}
            value={answers.name}
            onChange={(event) =>
                updateAnswers({ name: event.currentTarget.value })
            }
        />
    );

    return (
        <section className="panel onboarding onboarding-panel">
            <div className="panel-heading">
                <TitleHeading>
                    {dashboard(existing ? "completeSetup" : "addPlant")}
                </TitleHeading>
                <div className="button-group">
                    {entered && (
                        <button
                            type="button"
                            className="text-button"
                            disabled={busy}
                            onClick={startOver}
                        >
                            {t("startOver")}
                        </button>
                    )}
                    <button
                        type="button"
                        className="text-button"
                        disabled={busy}
                        onClick={onCancel}
                    >
                        {t("cancel")}
                    </button>
                </div>
            </div>

            {clearedDraft && (
                <Notice>
                    <p>{t("draftCleared")}</p>
                    <div className="button-group">
                        <button
                            type="button"
                            className="button secondary"
                            onClick={undoStartOver}
                        >
                            {t("undo")}
                        </button>
                    </div>
                </Notice>
            )}

            {rejected && (
                <Notice error>
                    <p>
                        {existing?.review_reason
                            ? decision("rejectedResubmitWithReason", {
                                  reason: existing.review_reason,
                              })
                            : decision("rejectedResubmit")}
                    </p>
                </Notice>
            )}

            {step >= 0 && (
                <p className="eyebrow onboarding-step-count">
                    {t("stepOf", { step: step + 1, total: steps.length })}
                </p>
            )}

            <StepHeading
                ref={stepHeadingRef}
                tabIndex={-1}
                className="onboarding-step-heading"
            >
                {stepHeadingText}
            </StepHeading>

            {existing && currentStep === "mount" && (
                <p className="fine">
                    {`${t("location")}: ${t("coordinatePair", {
                        latitude: format.recorded(existing.latitude),
                        longitude: format.recorded(existing.longitude),
                    })}`}
                </p>
            )}

            {offer.kind !== "none" && (
                <BinnedPlantOffer
                    offer={offer}
                    onRestore={() => void restoreBinned()}
                    onAddNew={() => {
                        if (currentStep === "found" && parsedLocation) {
                            void checkLocationInPlace(parsedLocation, true);
                        } else {
                            void checkWhere(true);
                        }
                    }}
                />
            )}

            {status.kind === "error" && (failure || unplaced.length > 0) && (
                <div
                    ref={errorAlert}
                    role="alert"
                    tabIndex={-1}
                    className="notice error"
                >
                    <UnconfirmedTitle error={status.error} />
                    {failure && <p>{failure}</p>}
                    {unplaced.map(([field, message]) => (
                        <p key={field}>{message}</p>
                    ))}
                    {holder !== null && (
                        <button
                            ref={existingButton}
                            type="button"
                            className="button secondary"
                            onClick={() => onOpen(holder)}
                        >
                            {t("openExisting")}
                        </button>
                    )}
                </div>
            )}

            <FieldErrors value={fieldErrors}>
                <form
                    ref={formRef}
                    noValidate
                    onSubmit={(event) => {
                        event.preventDefault();
                        if (currentStep === "find") return;
                        if (
                            currentStep === "review" ||
                            currentStep === "found"
                        ) {
                            void handleSend();
                        } else {
                            void handleContinue();
                        }
                    }}
                >
                    <fieldset className="onboarding-fieldset" disabled={busy}>
                        {currentStep === "find" && (
                            <PlantFindStep
                                tenant={tenant}
                                onChoose={chooseRegisteredPlant}
                                onManual={() => {
                                    setClearedDraft(null);
                                    moveStep("where");
                                }}
                            />
                        )}

                        {currentStep === "found" && draft.foundPlant && (
                            <FoundPlantReview
                                answers={answers}
                                foundPlant={draft.foundPlant}
                                powerUnit={powerUnit}
                                preview={preview}
                                corrections={corrections}
                                fieldErrors={fieldErrors}
                                locationDisplay={locationDisplay}
                                today={today}
                                dcHighWarning={dcHighWarning}
                                permittedAboveWarning={permittedAboveWarning}
                                dcReadings={powerReadings(
                                    "dc_capacity_mw",
                                    "dc_capacity_text",
                                    dcUnit,
                                )}
                                permittedReadings={powerReadings(
                                    "permitted_power_mw",
                                    "permitted_power_text",
                                    powerUnit,
                                )}
                                onUpdateAnswers={updateAnswers}
                                onChangeMountCard={changeMountCard}
                                onChangeDirection={changeDirection}
                                onChangePowerUnit={changePowerUnit}
                                onChangeCorrections={(next) =>
                                    changeDraft(() => next)
                                }
                                onLocationDone={() => {
                                    const place = typedLocation(
                                        answersRef.current,
                                    );
                                    if (place) void checkLocationInPlace(place);
                                }}
                                onRetryPreview={() => setPreviewResult(null)}
                            />
                        )}
                        {currentStep === "where" && (
                            <div
                                key={coordResetKey}
                                className="onboarding-fields"
                                onInput={(event) => {
                                    const target = event.target;
                                    if (!(target instanceof HTMLInputElement))
                                        return;
                                    if (
                                        target.name === "latitude" ||
                                        target.name === "longitude"
                                    ) {
                                        updateAnswers({
                                            [target.name]: target.value,
                                        });
                                    }
                                }}
                            >
                                <div className="form-grid">
                                    {(["latitude", "longitude"] as const).map(
                                        (axis) => {
                                            const raw = answers[axis];
                                            const parsed = raw
                                                ? coordinateValue(axis, raw)
                                                : Number.NaN;
                                            return (
                                                <CoordinateField
                                                    key={axis}
                                                    axis={axis}
                                                    label={t(axis)}
                                                    defaultValue={
                                                        Number.isNaN(parsed)
                                                            ? undefined
                                                            : parsed
                                                    }
                                                />
                                            );
                                        },
                                    )}
                                </div>
                                {nameField}
                            </div>
                        )}

                        {currentStep === "mount" && (
                            <div className="onboarding-fields">
                                {existing && nameField}
                                <ChoiceCards
                                    name="mount_card"
                                    legend={t("stepHeading.mount")}
                                    hideLegend
                                    value={answers.mount_card}
                                    onChange={changeMountCard}
                                    error={fieldErrors.mount_card}
                                    options={MOUNT_CARDS.map((card) => ({
                                        value: card,
                                        label: t(`mountCard.${card}`),
                                        description:
                                            card === "ground_fixed"
                                                ? t(
                                                      "mountCardHelp.ground_fixed",
                                                  )
                                                : undefined,
                                    }))}
                                />
                                {answers.mount_card === "other" && (
                                    <Field
                                        name="mount_other"
                                        label={t("mountOtherLabel")}
                                        maxLength={300}
                                        value={answers.mount_other}
                                        onChange={(event) =>
                                            updateAnswers({
                                                mount_other:
                                                    event.currentTarget.value,
                                            })
                                        }
                                    />
                                )}
                                {answers.mount_card === "other" && (
                                    <Notice>
                                        {t("otherMountForecastNotice")}
                                    </Notice>
                                )}
                                {(answers.mount_card === "roof" ||
                                    answers.mount_card === "ground_fixed") && (
                                    <ChoiceCards
                                        name="direction"
                                        legend={t("directionQuestion")}
                                        value={answers.direction}
                                        onChange={changeDirection}
                                        error={fieldErrors.direction}
                                        columns={2}
                                        options={DIRECTIONS.map((dir) => ({
                                            value: dir,
                                            label: t(`directionOption.${dir}`),
                                        }))}
                                    />
                                )}
                            </div>
                        )}

                        {currentStep === "licence" && (
                            <div className="onboarding-fields">
                                <ChoiceCards
                                    name="licence_choice"
                                    legend={t("stepHeading.licence")}
                                    hideLegend
                                    value={answers.licence_choice}
                                    onChange={changeLicenceChoice}
                                    error={fieldErrors.licence_choice}
                                    options={LICENCE_CARDS.map((card) => ({
                                        value: card,
                                        label: t(`licenceCard.${card}`),
                                        description:
                                            card === "unlicensed_own_site"
                                                ? t(
                                                      "licenceCardHelp.unlicensed_own_site",
                                                  )
                                                : undefined,
                                    }))}
                                />
                                {answers.licence_choice === "licensed" && (
                                    <>
                                        <ChoiceCards
                                            name="seller"
                                            legend={t("sellerQuestion")}
                                            value={answers.seller}
                                            onChange={(seller) =>
                                                updateAnswers({
                                                    seller,
                                                    seller_other:
                                                        seller === "other"
                                                            ? answers.seller_other
                                                            : "",
                                                })
                                            }
                                            error={fieldErrors.seller}
                                            options={[
                                                ...LICENSED_SELLERS.map(
                                                    (seller) => ({
                                                        value: seller,
                                                        label: label(
                                                            "SellerKind",
                                                            seller,
                                                        ),
                                                    }),
                                                ),
                                                {
                                                    value: "not_sure",
                                                    label: t("notSure"),
                                                },
                                            ]}
                                        />
                                        {answers.seller === "other" && (
                                            <Field
                                                name="seller_other"
                                                label={t("sellerOtherLabel")}
                                                maxLength={200}
                                                value={answers.seller_other}
                                                onChange={(event) =>
                                                    updateAnswers({
                                                        seller_other:
                                                            event.currentTarget
                                                                .value,
                                                    })
                                                }
                                            />
                                        )}
                                        <PlantCodeEntry
                                            key={eicResetKey}
                                            tenant={tenant}
                                            initial={answers.eic}
                                            label={t("marketCodeLabel")}
                                            hint={t("marketCodeHint")}
                                            validateInitial
                                            onValueChange={(eic) =>
                                                updateAnswers({
                                                    eic,
                                                    ...(normalizeEic(eic) ===
                                                    normalizeEic(answers.eic)
                                                        ? {}
                                                        : {
                                                              eic_registered_name:
                                                                  "",
                                                          }),
                                                })
                                            }
                                            onSelectRegistered={(plant) =>
                                                updateAnswers({
                                                    eic_registered_name:
                                                        plant?.name ?? "",
                                                })
                                            }
                                        />
                                    </>
                                )}
                            </div>
                        )}

                        {currentStep === "size" && (
                            <div className="onboarding-fields">
                                <PowerUnitSwitch
                                    unit={powerUnit}
                                    onChange={changePowerUnit}
                                />
                                <NumberWithUnit
                                    name="dc_capacity_mw"
                                    label={t("dcPowerLabel")}
                                    unit={dcUnit}
                                    value={answers.dc_capacity_text}
                                    onChange={(dc_capacity_text) =>
                                        updateAnswers({ dc_capacity_text })
                                    }
                                    equivalent={dcEquivalent}
                                    hint={t("dcPowerHint")}
                                    warning={dcHighWarning}
                                    error={fieldErrors.dc_capacity_mw}
                                    readings={powerReadings(
                                        "dc_capacity_mw",
                                        "dc_capacity_text",
                                        dcUnit,
                                    )}
                                />
                                <PowerAnswer
                                    legend={
                                        answers.licence_choice === "licensed"
                                            ? t("licensedPowerQuestion")
                                            : t("unlicensedPowerQuestion")
                                    }
                                    unit={powerUnit}
                                    mode={answers.permitted_power_mode}
                                    text={answers.permitted_power_text}
                                    onModeChange={(permitted_power_mode) =>
                                        updateAnswers({
                                            permitted_power_mode,
                                            permitted_power_text:
                                                permitted_power_mode === "enter"
                                                    ? answers.permitted_power_text
                                                    : "",
                                        })
                                    }
                                    onTextChange={(permitted_power_text) =>
                                        updateAnswers({ permitted_power_text })
                                    }
                                    equivalent={permittedEquivalent}
                                    warning={permittedAboveWarning}
                                    error={fieldErrors.permitted_power_mw}
                                    readings={powerReadings(
                                        "permitted_power_mw",
                                        "permitted_power_text",
                                        powerUnit,
                                    )}
                                />
                                {powerWaits && (
                                    <Notice>
                                        {answers.licence_choice ===
                                        "unlicensed_own_site"
                                            ? t("unknownInverterNotice")
                                            : unknownPowerText(
                                                  t,
                                                  {
                                                      missing_field:
                                                          answers.licence_choice ===
                                                          "licensed"
                                                              ? "licence_power"
                                                              : "agreement_power",
                                                  },
                                                  {
                                                      locale,
                                                      surface: "registration",
                                                      canWrite: true,
                                                  },
                                              )}
                                    </Notice>
                                )}
                                {answers.licence_choice ===
                                    "unlicensed_own_site" && (
                                    <ChoiceCards
                                        name="zero_export_device"
                                        legend={t("zeroExportQuestion")}
                                        value={answers.zero_export_device}
                                        onChange={(zero_export_device) =>
                                            updateAnswers({
                                                zero_export_device,
                                            })
                                        }
                                        error={fieldErrors.zero_export_device}
                                        options={ZERO_EXPORT_OPTIONS.map(
                                            (option) => ({
                                                value: option,
                                                label: t(
                                                    `zeroExportOption.${option}`,
                                                ),
                                            }),
                                        )}
                                    />
                                )}
                                {answers.zero_export_device === "yes" && (
                                    <Notice>
                                        {t("zeroExportLimitForecastNotice")}
                                    </Notice>
                                )}
                                <Field
                                    type="date"
                                    name="production_start"
                                    label={t("productionStartLabel")}
                                    hint={t("productionStartHint")}
                                    max={today}
                                    value={answers.production_start}
                                    onChange={(event) =>
                                        updateAnswers({
                                            production_start:
                                                event.currentTarget.value,
                                        })
                                    }
                                />
                                <ChoiceCards
                                    name="site_equipment"
                                    legend={t("equipmentQuestion")}
                                    value={answers.site_equipment}
                                    onChange={(site_equipment) =>
                                        updateAnswers({ site_equipment })
                                    }
                                    error={fieldErrors.site_equipment}
                                    options={EQUIPMENT_OPTIONS.map(
                                        (option) => ({
                                            value: option,
                                            label: t(
                                                `equipmentOption.${option}`,
                                            ),
                                        }),
                                    )}
                                />
                            </div>
                        )}

                        {currentStep === "review" && (
                            <ReviewSummary
                                ref={review}
                                preview={preview}
                                answers={answers}
                                corrections={corrections}
                                permittedMw={permittedMw}
                                editor={reviewEditor}
                                setEditor={setReviewEditor}
                                existing={!!existing}
                                locationDisplay={locationDisplay}
                                powerUnit={powerUnit}
                                onRetryPreview={() => setPreviewResult(null)}
                                onEditStep={(targetStep, targetField) => {
                                    const index = steps.indexOf(targetStep);
                                    if (index >= 0) {
                                        setReturnToReview(true);
                                        move(index, targetField);
                                    }
                                }}
                                onChangeCorrections={(next) =>
                                    changeDraft(() => next)
                                }
                            />
                        )}

                        {currentStep !== "find" && (
                            <div className="button-group onboarding-actions">
                                {(step > 0 ||
                                    currentStep === "found" ||
                                    (!existing && currentStep === "where")) && (
                                    <button
                                        type="button"
                                        className="button secondary"
                                        disabled={busy || checking}
                                        onClick={() => {
                                            setReturnToReview(false);
                                            setOffer({ kind: "none" });
                                            clearErrors();
                                            if (
                                                currentStep === "found" ||
                                                (!existing &&
                                                    currentStep === "where")
                                            ) {
                                                moveStep("find");
                                            } else {
                                                move(step - 1);
                                            }
                                        }}
                                    >
                                        {t("back")}
                                    </button>
                                )}
                                {currentStep === "review" ||
                                currentStep === "found" ? (
                                    <button
                                        type="submit"
                                        className="button"
                                        disabled={!canSend}
                                    >
                                        {saving
                                            ? t("submitting")
                                            : savesDetails
                                              ? decision("saveConfiguration")
                                              : t("submitPlantForApproval")}
                                    </button>
                                ) : (
                                    <button
                                        type="submit"
                                        className="button"
                                        disabled={busy || checking}
                                    >
                                        {checking
                                            ? t("checkingLocation")
                                            : t("continue")}
                                    </button>
                                )}
                            </div>
                        )}
                    </fieldset>
                </form>
            </FieldErrors>
        </section>
    );
}
