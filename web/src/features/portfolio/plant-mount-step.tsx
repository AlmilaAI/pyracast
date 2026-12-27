import { MountFields, PlantNameField } from "./onboarding-step-fields";
import type {
    DraftAnswers,
    MountCardValue,
    PanelDirectionValue,
} from "./registration-draft";

export function PlantMountStep({
    answers,
    updateAnswers,
    fieldErrors,
    existing,
    changeMountCard,
    changeDirection,
}: {
    answers: DraftAnswers;
    updateAnswers: (patch: Partial<DraftAnswers>) => void;
    fieldErrors: Readonly<Record<string, string>>;
    existing: boolean;
    changeMountCard: (mount: MountCardValue) => void;
    changeDirection: (direction: PanelDirectionValue) => void;
}) {
    return (
        <div className="onboarding-fields">
            {existing && (
                <PlantNameField
                    value={answers.name}
                    onChange={(name) => updateAnswers({ name })}
                />
            )}
            <MountFields
                mountCard={answers.mount_card}
                direction={answers.direction}
                mountOther={answers.mount_other}
                mountError={fieldErrors.mount_card}
                directionError={fieldErrors.direction}
                hideMountLegend
                showOtherNotice
                onChangeMountCard={changeMountCard}
                onChangeDirection={changeDirection}
                onChangeMountOther={(mount_other) =>
                    updateAnswers({ mount_other })
                }
            />
        </div>
    );
}
