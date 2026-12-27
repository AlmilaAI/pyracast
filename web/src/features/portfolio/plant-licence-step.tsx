import { useTranslations } from "next-intl";
import { normalizeEic } from "@/lib/eic";
import { ChoiceCards } from "./choice-cards";
import { PlantCodeEntry } from "./plant-code-entry";
import { SellerFields } from "./onboarding-step-fields";
import type {
    DraftAnswers,
    RegistrationLicenceValue,
} from "./registration-draft";

const LICENCE_CARDS: readonly RegistrationLicenceValue[] = [
    "licensed",
    "unlicensed_own_site",
    "unlicensed_all_grid",
];

export function PlantLicenceStep({
    answers,
    updateAnswers,
    fieldErrors,
    tenant,
    changeLicenceChoice,
}: {
    answers: DraftAnswers;
    updateAnswers: (patch: Partial<DraftAnswers>) => void;
    fieldErrors: Readonly<Record<string, string>>;
    tenant: number;
    changeLicenceChoice: (licence: RegistrationLicenceValue) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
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
                            ? t("licenceCardHelp.unlicensed_own_site")
                            : undefined,
                }))}
            />
            {answers.licence_choice === "licensed" && (
                <>
                    <SellerFields
                        seller={answers.seller}
                        sellerOther={answers.seller_other}
                        error={fieldErrors.seller}
                        onChangeSeller={(seller) =>
                            updateAnswers({
                                seller,
                                seller_other:
                                    seller === "other"
                                        ? answers.seller_other
                                        : "",
                            })
                        }
                        onChangeSellerOther={(seller_other) =>
                            updateAnswers({ seller_other })
                        }
                    />
                    <PlantCodeEntry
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
                                          eic_registered_name: "",
                                      }),
                            })
                        }
                        onSelectRegistered={(plant) =>
                            updateAnswers({
                                eic_registered_name: plant?.name ?? "",
                            })
                        }
                    />
                </>
            )}
        </div>
    );
}
