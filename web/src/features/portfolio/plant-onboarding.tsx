"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    useCallback,
    useEffect,
    useMemo,
    useReducer,
    useRef,
    useState,
} from "react";
import type { Site } from "@/lib/api";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { useLeaveGuard, useSubmissionGuard } from "@/lib/leave-guard";
import { useSessionState } from "@/lib/session-client";
import { FieldErrors } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { useKeptFiguresPreference } from "@/features/saved/saved-figures";
import { BinnedPlantOffer } from "./binned-plant-offer";
import { useDraftCopy } from "./draft-copy";
import { draftFromRegisteredPlant, emptyDraft } from "./found-plant-draft";
import { FoundPlantReview } from "./found-plant-review";
import {
    decimalPowerText,
    onboardingSteps,
    refusalTarget,
} from "./onboarding-steps";
import { PlantFindStep, type RegisteredPlantHit } from "./plant-find-step";
import { PlantWhereStep } from "./plant-where-step";
import { PlantMountStep } from "./plant-mount-step";
import { PlantLicenceStep } from "./plant-licence-step";
import { PlantSizeStep } from "./plant-size-step";
import { buildPlantBody } from "./registration-body";
import {
    readDraft,
    type DraftAnswers,
    type DraftPolicy,
    type DraftScope,
    type ReviewCorrections,
    type MountCardValue,
    type PanelDirectionValue,
    type PowerUnit,
} from "./registration-draft";
import { usePowerGuidance } from "./power-guidance";
import { useRegistrationPreview } from "./registration-preview";
import {
    typedLocation,
    useRegistrationRequests,
} from "./registration-requests";
import { RegistrationActions } from "./registration-actions";
import { RegistrationRefusal, useRefusalTexts } from "./registration-refusal";
import { registrationReducer, startRegistration } from "./registration-state";
import { ReviewSummary, type ReviewHandle } from "./review-summary";
import { sameLocation } from "./site-location";
import { stepErrors } from "./step-errors";

type WizardProps = {
    tenant: number;
    chosenEic?: string;
    station?: {
        name: string;
        capacity_kwp: number | null;
        location?: { latitude: number | null; longitude: number | null };
    };
    onCreated: (site: Site) => void;
    onCancel: () => void;
    onOpen: (site: number) => void;
};

export function PlantOnboarding({
    tenant,
    chosenEic,
    station,
    existing,
    onCreated,
    onCancel,
    onOpen,
}: WizardProps & { existing?: Site }) {
    const t = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const dashboard = useTranslations("Dashboard");
    const decision = useTranslations("PlantWorkspace");
    const format = useFormat();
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
    const userId = session?.user?.id;
    const siteId = existing?.id;
    const draftScope = useMemo<DraftScope | null>(
        () =>
            userId === undefined
                ? null
                : {
                      userId,
                      tenantId: tenant,
                      ...(siteId === undefined ? {} : { siteId }),
                  },
        [userId, tenant, siteId],
    );
    const sessionTag = session?.session_tag ?? "";

    const steps = useMemo(() => onboardingSteps(!!existing), [existing]);
    const [storedDraft] = useState(() =>
        !station && draftScope && sessionTag
            ? readDraft(draftScope, { sessionTag, policy: draftPolicy })
            : null,
    );
    const restoredDraft = chosenEic || station ? null : storedDraft;
    function initialDraft() {
        if (restoredDraft) return restoredDraft;
        const base = emptyDraft(existing);
        if (station) {
            base.step = "where";
            base.answers.name = station.name;
            base.answers.latitude = String(station.location?.latitude ?? "");
            base.answers.longitude = String(station.location?.longitude ?? "");
            if (station.capacity_kwp && station.capacity_kwp > 0) {
                base.answers.dc_capacity_text = decimalPowerText(
                    station.capacity_kwp / 1000,
                    "MW",
                    locale,
                );
                base.powerUnitExplicit = true;
            }
        }
        return base;
    }
    const [state, dispatch] = useReducer(registrationReducer, null, () => ({
        ...startRegistration(initialDraft()),
        searchEic: chosenEic,
        ...(restoredDraft ? { progress: { kind: "entered" as const } } : {}),
    }));
    const {
        draft,
        progress,
        status,
        offer,
        localErrors,
        focusRequest,
        searchEic,
        reviewEditor,
        returnToReview,
    } = state;
    const entered = progress.kind === "entered";
    const clearedDraft = progress.kind === "empty" && progress.undo;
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
    const currentStep = draft.step;
    const step =
        currentStep === "find" || currentStep === "found"
            ? -1
            : steps.indexOf(currentStep);
    const stepHeadingRef = useRef<HTMLHeadingElement>(null);
    const formRef = useRef<HTMLFormElement>(null);
    const review = useRef<ReviewHandle>(null);
    const existingButton = useRef<HTMLButtonElement>(null);
    const errorAlert = useRef<HTMLDivElement>(null);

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
        dispatch({
            type: "powerNeedsClarification",
            errors,
            field: refusalTarget(Object.keys(errors), !!existing)?.field,
        });
    }

    const draftCopy = useDraftCopy(draft, {
        restored: restoredDraft,
        active: entered && status.kind !== "saving" && status.kind !== "saved",
        // A plant chosen elsewhere must not overwrite the answers kept for another one.
        scope: station || (chosenEic && storedDraft) ? null : draftScope,
        sessionTag,
        policy: draftPolicy,
    });

    const answersRef = useRef(answers);
    useEffect(() => {
        answersRef.current = answers;
    }, [answers]);
    const { running, checkLocation, restoreBinned, submitPlant, refuse } =
        useRegistrationRequests({
            tenant,
            existing,
            steps,
            state,
            dispatch,
            answersRef,
            clearDraft: draftCopy.clear,
            onCreated,
            onOpen,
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

    const preview = useRegistrationPreview({
        tenant,
        plantBody,
        location: parsedLocation,
        state,
        dispatch,
        refuse,
    });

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

    const { fieldErrors, holder, failure, unplaced } = useRefusalTexts({
        status,
        localErrors,
        powerUnit,
        existing: !!existing,
    });

    function updateAnswers(patch: Partial<DraftAnswers>, editedKey?: string) {
        dispatch({ type: "answersChanged", patch, editedKey });
    }
    function changeMountCard(mount: MountCardValue) {
        dispatch({ type: "mountChosen", mount });
    }
    function changeDirection(direction: PanelDirectionValue) {
        dispatch({ type: "directionChosen", direction });
    }
    function changePowerUnit(unit: PowerUnit) {
        dispatch({ type: "powerUnitChosen", unit });
    }
    function changeCorrections(corrections: ReviewCorrections) {
        dispatch({ type: "correctionsApplied", corrections });
    }
    function chooseRegisteredPlant(plant: RegisteredPlantHit) {
        const { draft, locationToCheck } = draftFromRegisteredPlant(
            plant,
            locale,
            existing,
        );
        dispatch({ type: "plantChosen", draft });
        if (locationToCheck) void checkLocation(locationToCheck, "found");
    }
    function restart(type: "startedOver" | "searchReopened") {
        draftCopy.clear();
        dispatch({ type, draft: emptyDraft(existing) });
    }

    function acceptStep(): boolean {
        const errors = stepErrors(currentStep, answers, answerContext);
        const target = refusalTarget(Object.keys(errors), !!existing);
        if (!target) return true;
        dispatch({ type: "answersIncomplete", errors });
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

    async function handleContinue(restore: "offer" | "declined" = "offer") {
        if (busy || checking || !acceptStep()) return;
        if (currentStep === "where") {
            const place = typedLocation(answers);
            if (!place || !(await checkLocation(place, "where", restore)))
                return;
        }
        const next =
            returnToReview && allAnswersComplete() ? "review" : steps[step + 1];
        if (next) dispatch({ type: "stepCompleted", step: next });
    }

    async function handleSend() {
        if (running.current || busy) return;
        if (currentStep === "found") {
            const errors = stepErrors("found", answers, answerContext);
            const firstField = Object.keys(errors)[0];
            if (firstField) {
                dispatch({ type: "answersIncomplete", errors });
                focusFormField(firstField);
                return;
            }
            if (
                !existing &&
                parsedLocation &&
                (!checkedLocation ||
                    !sameLocation(checkedLocation, parsedLocation))
            ) {
                const ok = await checkLocation(parsedLocation, "found");
                if (!ok) return;
            }
        } else if (preview.kind !== "ready") {
            return;
        }
        const sent =
            currentStep === "review"
                ? review.current?.saveOpenEditor()
                : corrections;
        if (!sent) return;
        const body = buildPlantBody(answers, powerUnit, sent, locale);
        if (body && parsedLocation) await submitPlant(body, parsedLocation);
    }

    function goBack() {
        if (station && backReturnsToFind) return onCancel();
        if (backReturnsToFind) return restart("searchReopened");
        const previous = steps[step - 1];
        if (previous) dispatch({ type: "wentBack", step: previous });
    }

    const guidance = usePowerGuidance(
        draft,
        fieldErrors,
        updateAnswers,
        focusFormField,
    );
    const backReturnsToFind =
        currentStep === "found" || (!existing && currentStep === "where");
    const showStartOver =
        !station && entered && currentStep !== "find" && !backReturnsToFind;
    const TitleHeading = existing ? "h1" : "h2";
    const StepHeading = existing ? "h2" : "h3";
    const canSend =
        currentStep === "found"
            ? !busy &&
              !checking &&
              offer.kind === "none" &&
              holder === null &&
              preview.kind !== "loading"
            : !busy && preview.kind === "ready" && plantBody !== null;

    const stepHeadingText = t(`stepHeading.${currentStep}`);
    const locationDisplay = parsedLocation
        ? {
              latitude: format.recorded(parsedLocation.latitude),
              longitude: format.recorded(parsedLocation.longitude),
          }
        : { latitude: answers.latitude, longitude: answers.longitude };

    return (
        <section className="panel onboarding onboarding-panel">
            <div className="panel-heading">
                <TitleHeading>
                    {dashboard(existing ? "completeSetup" : "addPlant")}
                </TitleHeading>
                <div className="button-group">
                    {showStartOver && (
                        <button
                            type="button"
                            className="text-button"
                            disabled={busy}
                            onClick={() => restart("startedOver")}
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
                            onClick={() =>
                                dispatch({ type: "startOverUndone" })
                            }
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
                            void checkLocation(
                                parsedLocation,
                                "found",
                                "declined",
                            );
                        } else {
                            void handleContinue("declined");
                        }
                    }}
                />
            )}

            {status.kind === "error" && (failure || unplaced.length > 0) && (
                <RegistrationRefusal
                    error={status.error}
                    failure={failure}
                    unplaced={unplaced}
                    holder={holder}
                    onOpen={onOpen}
                    alertRef={errorAlert}
                    buttonRef={existingButton}
                />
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
                                initialEic={searchEic}
                                onChoose={chooseRegisteredPlant}
                                onManual={() =>
                                    dispatch({
                                        type: "manualEntryStarted",
                                        draft: {
                                            ...emptyDraft(existing),
                                            step: "where",
                                        },
                                    })
                                }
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
                                {...guidance}
                                onUpdateAnswers={updateAnswers}
                                onChangeMountCard={changeMountCard}
                                onChangeDirection={changeDirection}
                                onChangePowerUnit={changePowerUnit}
                                onChangeCorrections={changeCorrections}
                                onLocationDone={() => {
                                    const place = typedLocation(
                                        answersRef.current,
                                    );
                                    if (place)
                                        void checkLocation(place, "found");
                                }}
                                onRetryPreview={() =>
                                    dispatch({ type: "previewRetried" })
                                }
                            />
                        )}
                        {currentStep === "where" && (
                            <PlantWhereStep
                                answers={answers}
                                updateAnswers={updateAnswers}
                            />
                        )}
                        {currentStep === "mount" && (
                            <PlantMountStep
                                answers={answers}
                                existing={!!existing}
                                fieldErrors={fieldErrors}
                                updateAnswers={updateAnswers}
                                changeMountCard={changeMountCard}
                                changeDirection={changeDirection}
                            />
                        )}
                        {currentStep === "licence" && (
                            <PlantLicenceStep
                                answers={answers}
                                fieldErrors={fieldErrors}
                                tenant={tenant}
                                updateAnswers={updateAnswers}
                                changeLicenceChoice={(licence) =>
                                    dispatch({ type: "licenceChosen", licence })
                                }
                            />
                        )}
                        {currentStep === "size" && (
                            <PlantSizeStep
                                answers={answers}
                                fieldErrors={fieldErrors}
                                today={today}
                                updateAnswers={updateAnswers}
                                powerUnit={powerUnit}
                                changePowerUnit={changePowerUnit}
                                guidance={guidance}
                            />
                        )}
                        {currentStep === "review" && (
                            <ReviewSummary
                                ref={review}
                                preview={preview}
                                answers={answers}
                                corrections={corrections}
                                permittedMw={
                                    plantBody?.permitted_power_mw ?? undefined
                                }
                                editor={reviewEditor}
                                setEditor={(editor) =>
                                    dispatch({
                                        type: "reviewEditingChanged",
                                        editor,
                                    })
                                }
                                existing={!!existing}
                                locationDisplay={locationDisplay}
                                powerUnit={powerUnit}
                                onRetryPreview={() =>
                                    dispatch({ type: "previewRetried" })
                                }
                                onEditStep={(targetStep, targetField) => {
                                    if (steps.includes(targetStep))
                                        dispatch({
                                            type: "answerReopened",
                                            step: targetStep,
                                            field: targetField,
                                        });
                                }}
                                onChangeCorrections={changeCorrections}
                            />
                        )}

                        {currentStep !== "find" && (
                            <RegistrationActions
                                back={
                                    step > 0 || backReturnsToFind
                                        ? goBack
                                        : undefined
                                }
                                backDisabled={busy || checking}
                                submit={
                                    currentStep === "review" ||
                                    currentStep === "found"
                                        ? {
                                              label: saving
                                                  ? t("submitting")
                                                  : savesDetails
                                                    ? decision(
                                                          "saveConfiguration",
                                                      )
                                                    : t(
                                                          "submitPlantForApproval",
                                                      ),
                                              disabled: !canSend,
                                          }
                                        : {
                                              label: checking
                                                  ? t("checkingLocation")
                                                  : t("continue"),
                                              disabled: busy || checking,
                                          }
                                }
                            />
                        )}
                    </fieldset>
                </form>
            </FieldErrors>
        </section>
    );
}
