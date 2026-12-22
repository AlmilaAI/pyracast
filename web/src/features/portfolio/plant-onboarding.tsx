"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    useCallback,
    useEffect,
    useId,
    useMemo,
    useRef,
    useState,
} from "react";
import type { Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, displayMessage } from "@/lib/api/errors";
import { useRefresh } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { BinEntry, useTrash } from "@/features/trash/bin";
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
    ThousandsDotChoices,
    thousandsDotText,
} from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { useKeptFiguresPreference } from "@/features/saved/saved-figures";
import { useForgetDeletion } from "@/features/trash/recent-deletion";
import { ChoiceCards } from "./choice-cards";
import { CoordinateField } from "./coordinate-field";
import { checkEic, normalizeEic } from "./eic";
import {
    ambiguousPower,
    decimalPowerText,
    onboardingSteps,
    otherUnitPower,
    powerToMw,
    refusalTarget,
    unplacedFields,
    type OnboardingStep,
} from "./onboarding-steps";
import { EicField } from "./plant-configuration-fields";
import { NumberWithUnit, PowerAnswer, PowerUnitSwitch } from "./power-answer";
import {
    clearCreatedPlantArrivalFor,
    markCreatedPlantArrival,
} from "./power-unit-memory";
import {
    canKeepDraft,
    clearDraft,
    readDraft,
    writeDraft,
    type DraftAnswers,
    type DraftOverride,
    type DraftPolicy,
    type DraftScope,
    type MountCardValue,
    type PanelDirectionValue,
    type PowerUnit,
    type RegistrationLicenceValue,
    type RegistrationSellerValue,
    type SiteEquipmentValue,
    type SurplusToGridValue,
} from "./registration-draft";
import { ReviewSummary, type PreviewState } from "./review-summary";
import {
    binnedAt,
    canonicalCoordinate,
    coordinateValue,
    sameLocation,
} from "./site-location";

type Schemas = components["schemas"];
type Trashed = Schemas["TrashedRegionOutput"];
type PreviewBody = Schemas["SitePreviewInput"];
type PlantBody = Schemas["PlantRegistrationInput"];
type FieldErrorMap = Record<string, string>;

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

type Found = { row: Trashed; others: number; label: string };
type Offer =
    | { kind: "none" }
    | ({ kind: "offered" } & Found)
    | ({ kind: "restoring"; submission: Submission } & Found)
    | ({ kind: "failed"; message: string } & Found);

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

function emptyAnswers(existing?: Site): DraftAnswers {
    return {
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
        dc_capacity_text: "",
        permitted_power_mode: "",
        permitted_power_text: "",
        surplus_to_grid: "",
        production_start: "",
        site_equipment: "none",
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

const LICENSED_SELLERS: readonly RegistrationSellerValue[] = [
    "self",
    "aggregator",
    "other",
];

const SURPLUS_OPTIONS: readonly SurplusToGridValue[] = [
    "yes",
    "no",
    "not_sure",
];

const EQUIPMENT_OPTIONS: readonly SiteEquipmentValue[] = [
    "none",
    "storage",
    "other_generation",
    "both",
];

type WizardProps = {
    tenant: number;
    onCreated: (site: Site) => void;
    onCancel: () => void;
    onOpen: (site: number) => void;
};

function buildPlantBody(
    answers: DraftAnswers,
    powerUnit: PowerUnit,
    overrides: DraftOverride[],
    locale: string,
): PlantBody | null {
    if (!answers.mount_card || !answers.licence_choice) return null;
    const dcMw = powerToMw(answers.dc_capacity_text, powerUnit, locale);
    if (dcMw === undefined || Number.isNaN(dcMw)) return null;
    let permittedMw: number | null = null;
    if (answers.permitted_power_mode === "enter") {
        const parsed = powerToMw(
            answers.permitted_power_text,
            powerUnit,
            locale,
        );
        if (parsed === undefined || Number.isNaN(parsed)) return null;
        permittedMw = parsed;
    } else if (answers.permitted_power_mode !== "not_sure") {
        return null;
    }
    const normalizedEic =
        answers.licence_choice === "licensed" ? normalizeEic(answers.eic) : "";
    return {
        name: answers.name.trim(),
        mount_card: answers.mount_card,
        ...(answers.mount_card === "roof" ||
        answers.mount_card === "ground_fixed"
            ? { direction: answers.direction || null }
            : {}),
        ...(answers.mount_card === "other"
            ? { mount_other: answers.mount_other.trim() }
            : {}),
        licence_choice: answers.licence_choice,
        ...(answers.licence_choice === "licensed"
            ? {
                  seller: answers.seller || null,
                  ...(answers.seller === "other"
                      ? { seller_other: answers.seller_other.trim() }
                      : {}),
                  ...(normalizedEic ? { eic: normalizedEic } : {}),
              }
            : {}),
        dc_capacity_mw: dcMw,
        permitted_power_mw: permittedMw,
        ...(answers.licence_choice === "unlicensed_own_site"
            ? { surplus_to_grid: answers.surplus_to_grid || null }
            : {}),
        production_start: answers.production_start,
        site_equipment: answers.site_equipment,
        ...(overrides.length > 0 ? { array_overrides: overrides } : {}),
    };
}

export function PlantOnboarding({
    tenant,
    existing,
    onCreated,
    onCancel,
    onOpen,
}: WizardProps & { existing?: Site }) {
    const t = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const offerHeadingId = useId();
    const deadlineId = useId();
    const dashboard = useTranslations("Dashboard");
    const bin = useTranslations("RecycleBin");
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

    const [step, setStep] = useState(() => {
        if (!initialDraft) return 0;
        const found = steps.indexOf(initialDraft.step);
        return found >= 0 ? found : 0;
    });
    const [answers, setAnswers] = useState<DraftAnswers>(
        () => initialDraft?.answers ?? emptyAnswers(existing),
    );
    const [checkedLocation, setCheckedLocation] = useState<{
        latitude: number;
        longitude: number;
    } | null>(() => initialDraft?.checkedLocation ?? null);
    const [powerUnit, setPowerUnit] = useState<PowerUnit>(
        () => initialDraft?.powerUnit ?? "MW",
    );
    const [powerUnitExplicit, setPowerUnitExplicit] = useState<boolean>(
        () => initialDraft?.powerUnitExplicit ?? false,
    );
    const [overrides, setOverrides] = useState<DraftOverride[]>(
        () => initialDraft?.overrides ?? [],
    );
    const [coordResetKey, setCoordResetKey] = useState(0);
    const [eicResetKey, setEicResetKey] = useState(0);
    const [entered, setEntered] = useState(() => Boolean(initialDraft));
    const [localErrors, setLocalErrors] = useState<Record<string, string>>({});
    const [status, setStatus] = useState<Status>({ kind: "idle" });
    const [offer, setOffer] = useState<Offer>({ kind: "none" });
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
    const [previewAttempt, setPreviewAttempt] = useState(0);
    const [returnToReview, setReturnToReview] = useState(false);
    const [clearedSnapshot, setClearedSnapshot] = useState<{
        step: number;
        answers: DraftAnswers;
        checkedLocation: { latitude: number; longitude: number } | null;
        powerUnit: PowerUnit;
        powerUnitExplicit: boolean;
        overrides: DraftOverride[];
    } | null>(null);

    const running = useRef(false);
    const open = useRef(true);
    const answersRef = useRef(answers);
    useEffect(() => {
        answersRef.current = answers;
    }, [answers]);
    const previewSeq = useRef(0);
    const stepHeadingRef = useRef<HTMLHeadingElement>(null);
    const formRef = useRef<HTMLFormElement>(null);
    const restoreButton = useRef<HTMLButtonElement>(null);
    const existingButton = useRef<HTMLButtonElement>(null);
    const errorAlert = useRef<HTMLDivElement>(null);

    useEffect(() => {
        open.current = true;
        return () => {
            open.current = false;
        };
    }, []);

    const plantBody = useMemo(
        () => buildPlantBody(answers, powerUnit, overrides, locale),
        [answers, powerUnit, overrides, locale],
    );
    // A power typed in one language can have two readings in the other, so a stored draft or a language
    // change may leave the review without a plant to show.
    if (steps[step] === "review" && !plantBody) setStep(steps.indexOf("size"));
    const currentStep: OnboardingStep = steps[step] ?? steps[0]!;
    const rejected = existing?.status === "rejected";
    const savesDetails = !!existing && existing.status !== "pending";
    const timezone = existing?.timezone ?? "Europe/Istanbul";
    const today = useMemo(() => plantDay(timezone), [timezone]);

    // Persist browser draft whenever the user has entered data and policy permits.
    useEffect(() => {
        if (!entered || !draftScope || !sessionTag || status.kind === "saved")
            return;
        writeDraft(
            draftScope,
            {
                sessionTag,
                step: currentStep,
                checkedLocation,
                powerUnit,
                powerUnitExplicit,
                answers,
                overrides,
            },
            { policy: draftPolicy },
        );
    }, [
        entered,
        draftScope,
        sessionTag,
        draftPolicy,
        status.kind,
        currentStep,
        checkedLocation,
        powerUnit,
        powerUnitExplicit,
        answers,
        overrides,
    ]);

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

    const [focusRequest, setFocusRequest] = useState<{
        field?: string;
        seq: number;
    }>();
    useEffect(() => {
        if (!focusRequest) return;
        if (focusRequest.field && focusFormField(focusRequest.field)) return;
        stepHeadingRef.current?.focus();
    }, [focusRequest, focusFormField]);

    useEffect(() => {
        if (offer.kind === "offered" || offer.kind === "failed")
            restoreButton.current?.focus();
    }, [offer.kind]);

    useEffect(() => {
        if (status.kind !== "error") return;
        if (status.holder !== null) existingButton.current?.focus();
        else if (!refusalTarget(Object.keys(status.fields), !!existing))
            errorAlert.current?.focus();
    }, [status, existing]);

    const move = useCallback(
        (next: number, field?: string) => {
            if (steps[next] !== "review") setLastPreview(null);
            setStep(next);
            setLocalErrors({});
            setFocusRequest((prev) => ({ field, seq: (prev?.seq ?? 0) + 1 }));
        },
        [steps],
    );

    const refuse = useCallback(
        (error: unknown, stage: "check" | "save") => {
            const refused = error instanceof ApiError ? error.fields : {};
            const holder = holderOf(error);
            setStatus({ kind: "error", stage, error, fields: refused, holder });
            const target = refusalTarget(Object.keys(refused), !!existing);
            if (holder !== null && !existing) move(0);
            else if (target) move(target.step, target.field);
        },
        [existing, move],
    );

    const parsedLocation = useMemo(() => {
        if (existing) {
            return {
                latitude: existing.latitude,
                longitude: existing.longitude,
            };
        }
        const lat = coordinateValue("latitude", answers.latitude);
        const lon = coordinateValue("longitude", answers.longitude);
        if (Number.isNaN(lat) || Number.isNaN(lon)) return null;
        return {
            latitude: canonicalCoordinate(lat),
            longitude: canonicalCoordinate(lon),
        };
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

    useEffect(() => {
        if (currentStep !== "review" || !previewBody || !previewKey) return;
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
    }, [currentStep, previewBody, previewKey, previewAttempt, tenant, refuse]);

    const preview: PreviewState =
        currentStep !== "review" || !previewKey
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
    const draftStored = Boolean(
        entered && draftScope && sessionTag && canKeepDraft(draftPolicy),
    );
    useLeaveGuard(!busy && entered && !draftStored);

    const serverFields = status.kind === "error" ? status.fields : {};
    const fieldErrors =
        status.kind === "error"
            ? { ...status.fields, ...localErrors }
            : localErrors;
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

    function updateAnswers(
        patch: Partial<DraftAnswers> | ((cur: DraftAnswers) => DraftAnswers),
    ) {
        setEntered(true);
        setClearedSnapshot(null);
        setAnswers((cur) =>
            typeof patch === "function" ? patch(cur) : { ...cur, ...patch },
        );
        setLocalErrors({});
        if (status.kind === "error") setStatus({ kind: "idle" });
    }

    function changeMountCard(next: MountCardValue) {
        updateAnswers((cur) => ({
            ...cur,
            mount_card: next,
            direction:
                next === "roof" || next === "ground_fixed" ? cur.direction : "",
            mount_other: next === "other" ? cur.mount_other : "",
        }));
        setOverrides([]);
        if (
            !powerUnitExplicit &&
            !answers.dc_capacity_text.trim() &&
            !answers.permitted_power_text.trim()
        ) {
            setPowerUnit(next === "roof" ? "kW" : "MW");
        }
    }

    function changeDirection(next: PanelDirectionValue) {
        updateAnswers({ direction: next });
        setOverrides([]);
    }

    function changeLicenceChoice(next: RegistrationLicenceValue) {
        updateAnswers((cur) => ({
            ...cur,
            licence_choice: next,
            seller: next === "licensed" ? cur.seller : "",
            seller_other: next === "licensed" ? cur.seller_other : "",
            eic: next === "licensed" ? cur.eic : "",
            surplus_to_grid:
                next === "unlicensed_own_site" ? cur.surplus_to_grid : "",
        }));
        if (next !== "licensed") setEicResetKey((key) => key + 1);
    }

    function changePowerUnit(next: PowerUnit) {
        if (next === powerUnit) return;
        setEntered(true);
        setClearedSnapshot(null);
        setPowerUnitExplicit(true);
        setPowerUnit(next);
        setLocalErrors({});
    }

    function startOver() {
        setClearedSnapshot(
            entered
                ? {
                      step,
                      answers,
                      checkedLocation,
                      powerUnit,
                      powerUnitExplicit,
                      overrides,
                  }
                : null,
        );
        if (draftScope) clearDraft(draftScope);
        setAnswers(emptyAnswers(existing));
        setCheckedLocation(null);
        setPowerUnit("MW");
        setPowerUnitExplicit(false);
        setOverrides([]);
        setEntered(false);
        setLocalErrors({});
        setStatus({ kind: "idle" });
        setOffer({ kind: "none" });
        setPreviewResult(null);
        setLastPreview(null);
        setReturnToReview(false);
        setCoordResetKey((key) => key + 1);
        setEicResetKey((key) => key + 1);
        move(0);
    }

    function undoStartOver() {
        if (!clearedSnapshot) return;
        setAnswers(clearedSnapshot.answers);
        setCheckedLocation(clearedSnapshot.checkedLocation);
        setPowerUnit(clearedSnapshot.powerUnit);
        setPowerUnitExplicit(clearedSnapshot.powerUnitExplicit);
        setOverrides(clearedSnapshot.overrides);
        setEntered(true);
        setCoordResetKey((key) => key + 1);
        setEicResetKey((key) => key + 1);
        setClearedSnapshot(null);
        move(clearedSnapshot.step);
    }

    async function checkWhere(declineRestore = false) {
        const errors: FieldErrorMap = {};
        const lat = coordinateValue("latitude", answers.latitude);
        const lon = coordinateValue("longitude", answers.longitude);
        if (Number.isNaN(lat)) errors.latitude = coord("latitude");
        if (Number.isNaN(lon)) errors.longitude = coord("longitude");
        if (!answers.name.trim()) errors.name = t("enterPlantName");
        if (Object.keys(errors).length > 0) {
            setLocalErrors(errors);
            const firstField = (
                ["latitude", "longitude", "name"] as const
            ).find((field) => field in errors);
            if (firstField) focusFormField(firstField);
            return;
        }
        const place = {
            latitude: canonicalCoordinate(lat),
            longitude: canonicalCoordinate(lon),
        };
        const stillSameCoords = () => {
            const curLat = coordinateValue(
                "latitude",
                answersRef.current.latitude,
            );
            const curLon = coordinateValue(
                "longitude",
                answersRef.current.longitude,
            );
            if (Number.isNaN(curLat) || Number.isNaN(curLon)) return false;
            return sameLocation(
                {
                    latitude: canonicalCoordinate(curLat),
                    longitude: canonicalCoordinate(curLon),
                },
                place,
            );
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
            setCheckedLocation(place);
            setStatus({ kind: "idle" });
            advanceFromStep();
        } catch (error) {
            if (!open.current) return;
            refuse(error, "check");
        } finally {
            running.current = false;
        }
    }

    function validateMount(): boolean {
        const errors: FieldErrorMap = {};
        if (existing && !answers.name.trim()) {
            errors.name = t("enterPlantName");
        }
        if (!answers.mount_card) {
            errors.mount_card = t("chooseOne");
        } else if (
            (answers.mount_card === "roof" ||
                answers.mount_card === "ground_fixed") &&
            !answers.direction
        ) {
            errors.direction = t("chooseOne");
        } else if (
            answers.mount_card === "other" &&
            !answers.mount_other.trim()
        ) {
            errors.mount_other = t("writeOneSentence");
        }
        if (Object.keys(errors).length > 0) {
            setLocalErrors(errors);
            const firstField = (
                ["name", "mount_card", "direction", "mount_other"] as const
            ).find((field) => field in errors);
            if (firstField) focusFormField(firstField);
            return false;
        }
        return true;
    }

    function validateLicence(): boolean {
        const errors: FieldErrorMap = {};
        if (!answers.licence_choice) {
            errors.licence_choice = t("chooseOne");
        } else if (answers.licence_choice === "licensed") {
            if (!answers.seller) {
                errors.seller = t("chooseOne");
            } else if (
                answers.seller === "other" &&
                !answers.seller_other.trim()
            ) {
                errors.seller_other = t("writeOneSentence");
            }
            const trimmedEic = normalizeEic(answers.eic);
            if (trimmedEic) {
                const checked = checkEic(answers.eic);
                if (checked.kind === "refused") {
                    errors.eic =
                        checked.reason === "characters"
                            ? config("eicCharacters")
                            : checked.reason === "length"
                              ? config("eicLength")
                              : config("eicMistyped", {
                                    contact: contactEmail,
                                });
                }
            }
        }
        if (Object.keys(errors).length > 0) {
            setLocalErrors(errors);
            const firstField = (
                ["licence_choice", "seller", "seller_other", "eic"] as const
            ).find((field) => field in errors);
            if (firstField) focusFormField(firstField);
            return false;
        }
        return true;
    }

    function powerFieldError(text: string, unit: string): string | undefined {
        const ambiguity = ambiguousPower(text, powerUnit, locale);
        if (ambiguity) return thousandsDotText(ambiguity, unit, format, config);
        const mw = powerToMw(text, powerUnit, locale);
        return mw === undefined || Number.isNaN(mw)
            ? t("positiveNumberRequired")
            : undefined;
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
            <ThousandsDotChoices
                issue={ambiguity}
                unit={unit}
                onUseWhole={choose}
                onConfirm={(_typed, decimal) =>
                    choose(decimalPowerText(decimal, powerUnit, locale))
                }
            />
        );
    }

    function validateSize(): boolean {
        const errors: FieldErrorMap = {};
        const dcError = powerFieldError(answers.dc_capacity_text, dcUnit);
        if (dcError) errors.dc_capacity_mw = dcError;
        if (!answers.permitted_power_mode) {
            errors.permitted_power_mw = t("chooseOne");
        } else if (answers.permitted_power_mode === "enter") {
            const permittedError = powerFieldError(
                answers.permitted_power_text,
                powerUnit,
            );
            if (permittedError) errors.permitted_power_mw = permittedError;
        }
        if (
            answers.licence_choice === "unlicensed_own_site" &&
            !answers.surplus_to_grid
        ) {
            errors.surplus_to_grid = t("chooseOne");
        }
        if (!answers.production_start) {
            errors.production_start = t("chooseProductionStart");
        } else if (answers.production_start > today) {
            errors.production_start = t("productionStartNotFuture");
        }
        if (Object.keys(errors).length > 0) {
            setLocalErrors(errors);
            const firstField = (
                [
                    "dc_capacity_mw",
                    "permitted_power_mw",
                    "surplus_to_grid",
                    "production_start",
                    "site_equipment",
                ] as const
            ).find((field) => field in errors);
            if (firstField) focusFormField(firstField);
            return false;
        }
        return true;
    }

    function allAnswersComplete(): boolean {
        if (!plantBody) return false;
        if (answers.mount_card === "other" && !answers.mount_other.trim())
            return false;
        if (
            (answers.mount_card === "roof" ||
                answers.mount_card === "ground_fixed") &&
            !answers.direction
        )
            return false;
        if (answers.licence_choice === "licensed") {
            if (!answers.seller) return false;
            if (answers.seller === "other" && !answers.seller_other.trim())
                return false;
        }
        if (
            answers.licence_choice === "unlicensed_own_site" &&
            !answers.surplus_to_grid
        )
            return false;
        if (!answers.production_start || answers.production_start > today)
            return false;
        return true;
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
        if (currentStep === "mount") {
            if (validateMount()) advanceFromStep();
            return;
        }
        if (currentStep === "licence") {
            if (validateLicence()) advanceFromStep();
            return;
        }
        if (currentStep === "size") {
            if (validateSize()) advanceFromStep();
        }
    }

    async function handleSend() {
        if (running.current || busy || !plantBody) return;
        if (preview.kind !== "ready" || preview.key !== previewKey) return;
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
                        body: plantBody,
                    },
                );
                created = { ...existing, plant };
            } else {
                if (!parsedLocation) return;
                created = await api.post("/api/tenants/{tenant_id}/sites/", {
                    path: { tenant_id: tenant },
                    body: {
                        ...plantBody,
                        latitude: parsedLocation.latitude,
                        longitude: parsedLocation.longitude,
                    },
                });
            }
            if (draftScope) clearDraft(draftScope);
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
        if (draftScope) clearDraft(draftScope);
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
        !busy &&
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

            {clearedSnapshot && (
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

            <p className="eyebrow onboarding-step-count">
                {t("stepOf", { step: step + 1, total: steps.length })}
            </p>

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
                <div
                    role="group"
                    aria-labelledby={offerHeadingId}
                    className="notice"
                >
                    <BinEntry
                        plant={offer.label}
                        deadline={offer.row.purge_after}
                        headingId={offerHeadingId}
                        deadlineId={deadlineId}
                    />
                    {!offer.row.restore_blocker && <p>{bin("restoreHelp")}</p>}
                    {offer.others > 0 && <p>{t("inBinMore")}</p>}
                    {offer.kind === "failed" && (
                        <Notice error focus={!!offer.row.restore_blocker}>
                            {offer.row.restore_blocker
                                ? bin(`blockers.${offer.row.restore_blocker}`)
                                : offer.message}
                        </Notice>
                    )}
                    <div className="button-group">
                        {!offer.row.restore_blocker && (
                            <button
                                ref={restoreButton}
                                aria-label={
                                    offer.kind === "restoring"
                                        ? undefined
                                        : bin("restore", { name: offer.label })
                                }
                                aria-describedby={deadlineId}
                                type="button"
                                className="button"
                                disabled={offer.kind === "restoring"}
                                onClick={() => void restoreBinned()}
                            >
                                {offer.kind === "restoring"
                                    ? bin("restoring")
                                    : bin("restoreAction")}
                            </button>
                        )}
                        {offer.row.restore_blocker !==
                            "location_already_exists" && (
                            <button
                                type="button"
                                className="button secondary"
                                disabled={offer.kind === "restoring"}
                                onClick={() => void checkWhere(true)}
                            >
                                {t("addNewPlant")}
                            </button>
                        )}
                    </div>
                </div>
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
                        if (currentStep === "review") {
                            void handleSend();
                        } else {
                            void handleContinue();
                        }
                    }}
                >
                    <fieldset className="onboarding-fieldset" disabled={busy}>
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
                                            options={LICENSED_SELLERS.map(
                                                (seller) => ({
                                                    value: seller,
                                                    label: label(
                                                        "SellerKind",
                                                        seller,
                                                    ),
                                                }),
                                            )}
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
                                        <EicField
                                            key={eicResetKey}
                                            initial={answers.eic}
                                            label={t("marketCodeLabel")}
                                            hint={t("marketCodeHint")}
                                            validateInitial
                                            onValueChange={(eic) =>
                                                updateAnswers({ eic })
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
                                {answers.licence_choice ===
                                    "unlicensed_own_site" && (
                                    <ChoiceCards
                                        name="surplus_to_grid"
                                        legend={t("surplusQuestion")}
                                        value={answers.surplus_to_grid}
                                        onChange={(surplus_to_grid) =>
                                            updateAnswers({ surplus_to_grid })
                                        }
                                        error={fieldErrors.surplus_to_grid}
                                        options={SURPLUS_OPTIONS.map(
                                            (option) => ({
                                                value: option,
                                                label: t(
                                                    `surplusOption.${option}`,
                                                ),
                                            }),
                                        )}
                                    />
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
                                preview={preview}
                                answers={answers}
                                overrides={overrides}
                                existing={!!existing}
                                locationDisplay={locationDisplay}
                                powerUnit={powerUnit}
                                onRetryPreview={() => {
                                    setPreviewResult(null);
                                    setPreviewAttempt((n) => n + 1);
                                }}
                                onEditStep={(targetStep, targetField) => {
                                    const index = steps.indexOf(targetStep);
                                    if (index >= 0) {
                                        setReturnToReview(true);
                                        move(index, targetField);
                                    }
                                }}
                                onApplyOverride={(updater) => {
                                    setEntered(true);
                                    setClearedSnapshot(null);
                                    setOverrides(updater);
                                }}
                            />
                        )}

                        <div className="button-group onboarding-actions">
                            {step > 0 && (
                                <button
                                    type="button"
                                    className="button secondary"
                                    disabled={busy || checking}
                                    onClick={() => {
                                        setReturnToReview(false);
                                        move(step - 1);
                                    }}
                                >
                                    {t("back")}
                                </button>
                            )}
                            {currentStep === "review" ? (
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
                    </fieldset>
                </form>
            </FieldErrors>
        </section>
    );
}
