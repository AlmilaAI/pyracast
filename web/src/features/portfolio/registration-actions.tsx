import { useTranslations } from "next-intl";

export function RegistrationActions({
    back,
    backDisabled,
    submit,
}: {
    back?: () => void;
    backDisabled: boolean;
    submit: { label: string; disabled: boolean };
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <div className="button-group onboarding-actions">
            {back && (
                <button
                    type="button"
                    className="button secondary"
                    disabled={backDisabled}
                    onClick={back}
                >
                    {t("back")}
                </button>
            )}
            <button type="submit" className="button" disabled={submit.disabled}>
                {submit.label}
            </button>
        </div>
    );
}
