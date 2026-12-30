import type { ThousandsDotIssue } from "@/lib/format/number";
import { checkEic, normalizeEic, type EicRefusal } from "@/lib/eic";
import { ambiguousPower, powerToMw, type WizardStep } from "./onboarding-steps";
import type { DraftAnswers, PowerUnit } from "./registration-draft";
import { coordinateValue } from "./site-location";

export type StepError =
    | "coordinate"
    | "enterPlantName"
    | "chooseOne"
    | "writeOneSentence"
    | "positiveNumberRequired"
    | "chooseProductionStart"
    | "productionStartNotFuture"
    | { kind: "eic"; reason: EicRefusal }
    | ThousandsDotIssue;

export type StepErrors = Record<string, StepError>;

type AnswerContext = {
    existing: boolean;
    powerUnit: PowerUnit;
    locale: string;
    today: string;
};

function nameErrors({ name }: DraftAnswers): StepErrors {
    return name.trim() ? {} : { name: "enterPlantName" };
}

function whereErrors(answers: DraftAnswers): StepErrors {
    const errors = nameErrors(answers);
    for (const axis of ["latitude", "longitude"] as const)
        if (Number.isNaN(coordinateValue(axis, answers[axis])))
            errors[axis] = "coordinate";
    return errors;
}

function mountErrors(answers: DraftAnswers): StepErrors {
    switch (answers.mount_card) {
        case "":
            return { mount_card: "chooseOne" };
        case "roof":
        case "ground_fixed":
            return answers.direction ? {} : { direction: "chooseOne" };
        case "other":
            return answers.mount_other.trim()
                ? {}
                : { mount_other: "writeOneSentence" };
        case "tracker":
        case "dual_axis":
            return {};
    }
}

function licenceErrors(answers: DraftAnswers): StepErrors {
    if (!answers.licence_choice) return { licence_choice: "chooseOne" };
    if (answers.licence_choice !== "licensed") return {};
    const errors: StepErrors = {};
    if (!answers.seller) errors.seller = "chooseOne";
    else if (answers.seller === "other" && !answers.seller_other.trim())
        errors.seller_other = "writeOneSentence";
    if (normalizeEic(answers.eic)) {
        const checked = checkEic(answers.eic);
        if (checked.kind === "refused")
            errors.eic = { kind: "eic", reason: checked.reason };
    }
    return errors;
}

function powerError(
    text: string,
    { powerUnit, locale }: AnswerContext,
): StepError | null {
    const ambiguity = ambiguousPower(text, powerUnit, locale);
    if (ambiguity) return ambiguity;
    const mw = powerToMw(text, powerUnit, locale);
    return mw === undefined || Number.isNaN(mw)
        ? "positiveNumberRequired"
        : null;
}

function sizeErrors(answers: DraftAnswers, context: AnswerContext): StepErrors {
    const errors: StepErrors = {};
    const panels = powerError(answers.dc_capacity_text, context);
    if (panels) errors.dc_capacity_mw = panels;
    if (!answers.permitted_power_mode) errors.permitted_power_mw = "chooseOne";
    else if (answers.permitted_power_mode === "enter") {
        const permitted = powerError(answers.permitted_power_text, context);
        if (permitted) errors.permitted_power_mw = permitted;
    }
    if (
        answers.licence_choice === "unlicensed_own_site" &&
        !answers.zero_export_device
    )
        errors.zero_export_device = "chooseOne";
    if (!answers.production_start)
        errors.production_start = "chooseProductionStart";
    else if (answers.production_start > context.today)
        errors.production_start = "productionStartNotFuture";
    if (!answers.site_equipment) errors.site_equipment = "chooseOne";
    return errors;
}

export function stepErrors(
    step: WizardStep,
    answers: DraftAnswers,
    context: AnswerContext,
): StepErrors {
    switch (step) {
        case "find":
        case "review":
            return {};
        case "found":
            return {
                ...(context.existing
                    ? nameErrors(answers)
                    : whereErrors(answers)),
                ...mountErrors(answers),
                ...licenceErrors(answers),
                ...sizeErrors(answers, context),
            };
        case "where":
            return whereErrors(answers);
        case "mount":
            return {
                ...(context.existing ? nameErrors(answers) : {}),
                ...mountErrors(answers),
            };
        case "licence":
            return licenceErrors(answers);
        case "size":
            return sizeErrors(answers, context);
    }
}
