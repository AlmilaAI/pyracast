import { CoordinateFields, PlantNameField } from "./onboarding-step-fields";
import type { DraftAnswers } from "./registration-draft";

export function PlantWhereStep({
    answers,
    updateAnswers,
}: {
    answers: DraftAnswers;
    updateAnswers: (patch: Partial<DraftAnswers>) => void;
}) {
    return (
        <div className="onboarding-fields">
            <CoordinateFields
                latitude={answers.latitude}
                longitude={answers.longitude}
                onChange={(axis, value) => updateAnswers({ [axis]: value })}
            />
            <PlantNameField
                value={answers.name}
                onChange={(name) => updateAnswers({ name })}
            />
        </div>
    );
}
