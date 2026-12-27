import type { Submission } from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import type { BinOffer } from "./binned-plant-offer";
import type { OnboardingStep, WizardStep } from "./onboarding-steps";
import type {
    DraftAnswers,
    MountCardValue,
    PanelDirectionValue,
    PowerUnit,
    RegistrationDraft,
    RegistrationLicenceValue,
    ReviewCorrections,
} from "./registration-draft";
import type { ReviewEditor } from "./review-summary";
import type { StepErrors } from "./step-errors";

type Preview = components["schemas"]["RegistrationPreviewOutput"];
type PreviewResult =
    | { kind: "idle"; data?: Preview }
    | { kind: "ready"; key: string; data: Preview }
    | { kind: "error"; key: string; error: unknown; data?: Preview };
export type PreviewState = PreviewResult | { kind: "loading"; data?: Preview };

type Refusal = {
    stage: "check" | "save";
    error: unknown;
    fields: Record<string, string>;
    holder: number | null;
};
type Status =
    | { kind: "idle" | "checking" | "saved" }
    | { kind: "saving"; submission: Submission }
    | ({ kind: "error" } & Refusal);

export type RegistrationState = {
    draft: RegistrationDraft;
    progress: { kind: "empty"; undo?: RegistrationDraft } | { kind: "entered" };
    searchEic?: string;
    status: Status;
    offer: BinOffer | { kind: "none" };
    focusRequest?: { field?: string };
    localErrors: StepErrors;
    preview: PreviewResult;
    reviewEditor: ReviewEditor;
    returnToReview: boolean;
};

export type RegistrationEvent =
    | {
          type:
              | "plantChosen"
              | "manualEntryStarted"
              | "searchReopened"
              | "startedOver";
          draft: RegistrationDraft;
      }
    | { type: "startOverUndone" }
    | {
          type: "answersChanged";
          patch: Partial<DraftAnswers>;
          editedKey?: string;
      }
    | { type: "mountChosen"; mount: MountCardValue }
    | { type: "directionChosen"; direction: PanelDirectionValue }
    | { type: "licenceChosen"; licence: RegistrationLicenceValue }
    | { type: "powerUnitChosen"; unit: PowerUnit }
    | { type: "answersIncomplete"; errors: StepErrors }
    | { type: "powerNeedsClarification"; errors: StepErrors; field?: string }
    | { type: "stepCompleted" | "wentBack"; step: OnboardingStep }
    | { type: "answerReopened"; step: OnboardingStep; field?: string }
    | { type: "reviewEditingChanged"; editor: ReviewEditor }
    | { type: "correctionsApplied"; corrections: ReviewCorrections }
    | { type: "previewReceived"; key: string; data: Preview }
    | { type: "previewFailed"; key: string; error: unknown }
    | { type: "previewRetried" }
    | { type: "locationCheckStarted" | "plantSaved" }
    | {
          type: "locationCheckFinished";
          place?: NonNullable<RegistrationDraft["checkedLocation"]>;
      }
    | {
          type: "binnedPlantFound";
          offer: Extract<BinOffer, { kind: "offered" }>;
      }
    | { type: "restoreStarted"; submission: Submission }
    | { type: "restoreFailed"; offer: Extract<BinOffer, { kind: "failed" }> }
    | { type: "plantSubmitted"; submission: Submission }
    | {
          type: "registrationRefused" | "previewRefused" | "restoreRefused";
          refusal: Refusal;
          step?: OnboardingStep;
          field?: string;
      };

export function startRegistration(draft: RegistrationDraft): RegistrationState {
    return {
        draft,
        progress: { kind: "empty" },
        status: { kind: "idle" },
        offer: { kind: "none" },
        localErrors: {},
        preview: { kind: "idle" },
        reviewEditor: { kind: "none" },
        returnToReview: false,
    };
}

function visit(
    state: RegistrationState,
    step: WizardStep,
    field?: string,
): RegistrationState {
    const { reviewEditor } = state;
    const reviewing = step === "review" || step === "found";
    return {
        ...state,
        draft: { ...state.draft, step },
        localErrors: {},
        focusRequest: { field },
        preview: reviewing ? state.preview : { kind: "idle" },
        reviewEditor:
            reviewing || (reviewEditor.kind !== "none" && reviewEditor.edited)
                ? reviewEditor
                : { kind: "none" },
    };
}

function changeAnswers(
    state: RegistrationState,
    patch: Partial<DraftAnswers>,
    editedKey?: string,
): RegistrationState {
    const { draft, status } = state;
    const { foundPlant } = draft;
    return {
        ...state,
        progress: { kind: "entered" },
        localErrors: {},
        status: status.kind === "error" ? { kind: "idle" } : status,
        draft: {
            ...draft,
            answers: { ...draft.answers, ...patch },
            ...(patch.latitude !== undefined || patch.longitude !== undefined
                ? { checkedLocation: null }
                : {}),
            ...(editedKey && foundPlant
                ? {
                      foundPlant: {
                          ...foundPlant,
                          publicFields: foundPlant.publicFields.filter(
                              (key) => key !== editedKey,
                          ),
                      },
                  }
                : {}),
        },
    };
}

function changeMount(
    state: RegistrationState,
    patch: Partial<DraftAnswers>,
    unit: PowerUnit,
): RegistrationState {
    const next = changeAnswers(state, patch, "mount");
    return {
        ...next,
        reviewEditor: { kind: "none" },
        draft: { ...next.draft, overrides: [], powerUnit: unit },
    };
}

export function registrationReducer(
    state: RegistrationState,
    event: RegistrationEvent,
): RegistrationState {
    const { draft, progress, preview, reviewEditor } = state;
    const { answers } = draft;
    switch (event.type) {
        case "plantChosen":
        case "manualEntryStarted":
        case "searchReopened":
        case "startedOver":
        case "startOverUndone": {
            const undo =
                event.type === "startedOver" && progress.kind === "entered"
                    ? draft
                    : undefined;
            const next =
                event.type === "startOverUndone"
                    ? progress.kind === "empty" && progress.undo
                    : event.draft;
            if (!next) return state;
            const entered =
                event.type === "plantChosen" ||
                event.type === "startOverUndone";
            return {
                ...startRegistration(next),
                focusRequest: {},
                progress: entered
                    ? { kind: "entered" }
                    : { kind: "empty", undo },
            };
        }
        case "answersChanged":
            return changeAnswers(state, event.patch, event.editedKey);
        case "mountChosen": {
            const { mount } = event;
            const unitUndecided =
                !draft.powerUnitExplicit &&
                !answers.dc_capacity_text.trim() &&
                !answers.permitted_power_text.trim();
            return changeMount(
                state,
                {
                    mount_card: mount,
                    direction:
                        mount === "roof" || mount === "ground_fixed"
                            ? answers.direction
                            : "",
                    mount_other: mount === "other" ? answers.mount_other : "",
                },
                unitUndecided
                    ? mount === "roof"
                        ? "kW"
                        : "MW"
                    : draft.powerUnit,
            );
        }
        case "directionChosen":
            return changeMount(
                state,
                { direction: event.direction },
                draft.powerUnit,
            );
        case "licenceChosen": {
            const { licence } = event;
            return changeAnswers(state, {
                licence_choice: licence,
                ...(licence === "licensed"
                    ? {}
                    : {
                          seller: "",
                          seller_other: "",
                          eic: "",
                          eic_registered_name: "",
                          scheme: "",
                          scheme_ends_on: "",
                      }),
                ...(licence === "unlicensed_own_site"
                    ? {}
                    : { zero_export_device: "" }),
            });
        }
        case "powerUnitChosen":
            if (event.unit === draft.powerUnit) return state;
            return {
                ...state,
                progress: { kind: "entered" },
                localErrors: {},
                reviewEditor:
                    reviewEditor.kind === "inverter"
                        ? { kind: "none" }
                        : reviewEditor,
                draft: {
                    ...draft,
                    powerUnit: event.unit,
                    powerUnitExplicit: true,
                },
            };
        case "answersIncomplete":
            return { ...state, localErrors: event.errors };
        case "powerNeedsClarification":
            return {
                ...visit(state, "size", event.field),
                localErrors: event.errors,
            };
        case "stepCompleted":
            return {
                ...visit(state, event.step),
                returnToReview: state.returnToReview && event.step !== "review",
            };
        case "wentBack":
            return {
                ...visit(state, event.step),
                returnToReview: false,
                offer: { kind: "none" },
                status: { kind: "idle" },
            };
        case "answerReopened":
            return {
                ...visit(state, event.step, event.field),
                returnToReview: true,
            };
        case "reviewEditingChanged":
            return { ...state, reviewEditor: event.editor };
        case "correctionsApplied":
            return {
                ...state,
                progress: { kind: "entered" },
                draft: { ...draft, ...event.corrections },
            };
        case "previewReceived":
            return {
                ...state,
                preview: { kind: "ready", key: event.key, data: event.data },
            };
        case "previewFailed":
            return {
                ...state,
                preview: {
                    kind: "error",
                    key: event.key,
                    error: event.error,
                    data: preview.data,
                },
            };
        case "previewRetried":
            return { ...state, preview: { kind: "idle", data: preview.data } };
        case "locationCheckStarted":
            return {
                ...state,
                status: { kind: "checking" },
                offer: { kind: "none" },
            };
        case "locationCheckFinished":
            return {
                ...state,
                status: { kind: "idle" },
                draft: event.place
                    ? { ...draft, checkedLocation: event.place }
                    : draft,
            };
        case "binnedPlantFound":
        case "restoreFailed":
            return { ...state, status: { kind: "idle" }, offer: event.offer };
        case "restoreStarted":
            if (state.offer.kind === "none") return state;
            return {
                ...state,
                offer: {
                    ...state.offer,
                    kind: "restoring",
                    submission: event.submission,
                },
            };
        case "plantSubmitted":
            return {
                ...state,
                status: { kind: "saving", submission: event.submission },
            };
        case "plantSaved":
            return { ...state, status: { kind: "saved" } };
        case "registrationRefused":
        case "previewRefused":
        case "restoreRefused": {
            const next =
                event.step && draft.step !== "found"
                    ? visit(state, event.step, event.field)
                    : state;
            return {
                ...next,
                status: { kind: "error", ...event.refusal },
                preview:
                    event.type === "previewRefused"
                        ? { kind: "idle" }
                        : next.preview,
                offer:
                    event.type === "restoreRefused"
                        ? { kind: "none" }
                        : next.offer,
            };
        }
    }
}
