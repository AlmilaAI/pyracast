"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { Field } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { ChoiceCards } from "./choice-cards";
import { CoordinateField, CoordinateMapLink } from "./coordinate-field";
import { NumberWithUnit, PowerAnswer, PowerUnitSwitch } from "./power-answer";
import type {
    DraftAnswers,
    MountCardValue,
    PanelDirectionValue,
    PowerUnit,
    RegistrationSchemeValue,
    RegistrationSellerValue,
    SiteEquipmentValue,
} from "./registration-draft";
import { coordinateValue } from "./site-location";

const MOUNT_CARDS: readonly MountCardValue[] = [
    "roof",
    "ground_fixed",
    "tracker",
    "dual_axis",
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
const LICENSED_SELLERS: readonly Exclude<
    RegistrationSellerValue,
    "not_sure"
>[] = ["self", "aggregator", "other"];
const EQUIPMENT_OPTIONS: readonly SiteEquipmentValue[] = [
    "none",
    "storage",
    "other_generation",
    "both",
];
export const SCHEME_OPTIONS: readonly RegistrationSchemeValue[] = [
    "yekdem",
    "yeka",
    "market",
    "other",
];
export const ENDING_SCHEMES: ReadonlySet<string> = new Set([
    "yekdem",
    "yeka",
    "other",
]);

export function CoordinateFields({
    latitude,
    longitude,
    resetKey,
    onChange,
}: {
    latitude: string;
    longitude: string;
    resetKey?: number;
    onChange: (axis: "latitude" | "longitude", value: string) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <div
            key={resetKey}
            className="form-grid"
            onInput={(event) => {
                const target = event.target;
                if (!(target instanceof HTMLInputElement)) return;
                if (target.name === "latitude" || target.name === "longitude") {
                    onChange(target.name, target.value);
                }
            }}
        >
            {(["latitude", "longitude"] as const).map((axis) => {
                const raw = axis === "latitude" ? latitude : longitude;
                const parsed = raw ? coordinateValue(axis, raw) : Number.NaN;
                return (
                    <CoordinateField
                        key={axis}
                        axis={axis}
                        label={t(axis)}
                        defaultValue={Number.isNaN(parsed) ? undefined : parsed}
                    />
                );
            })}
            <CoordinateMapLink latitude={latitude} longitude={longitude} />
        </div>
    );
}

export function DirectionChoiceField({
    value,
    error,
    onChange,
}: {
    value: PanelDirectionValue | "";
    error?: string;
    onChange: (next: PanelDirectionValue) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <ChoiceCards
            name="direction"
            legend={t("directionQuestion")}
            value={value}
            onChange={onChange}
            error={error}
            columns={2}
            options={DIRECTIONS.map((dir) => ({
                value: dir,
                label: t(`directionOption.${dir}`),
            }))}
        />
    );
}

export function MountFields({
    mountCard,
    direction,
    mountOther,
    mountError,
    directionError,
    hideMountLegend = false,
    showOtherNotice = false,
    onChangeMountCard,
    onChangeDirection,
    onChangeMountOther,
}: {
    mountCard: MountCardValue | "";
    direction: PanelDirectionValue | "";
    mountOther: string;
    mountError?: string;
    directionError?: string;
    hideMountLegend?: boolean;
    showOtherNotice?: boolean;
    onChangeMountCard: (next: MountCardValue) => void;
    onChangeDirection: (next: PanelDirectionValue) => void;
    onChangeMountOther: (next: string) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <>
            <ChoiceCards
                name="mount_card"
                legend={t("stepHeading.mount")}
                hideLegend={hideMountLegend}
                value={mountCard}
                onChange={onChangeMountCard}
                error={mountError}
                options={MOUNT_CARDS.map((card) => ({
                    value: card,
                    label: t(`mountCard.${card}`),
                    description:
                        card === "ground_fixed"
                            ? t("mountCardHelp.ground_fixed")
                            : undefined,
                }))}
            />
            {mountCard === "other" && (
                <Field
                    name="mount_other"
                    label={t("mountOtherLabel")}
                    maxLength={300}
                    value={mountOther}
                    onChange={(event) =>
                        onChangeMountOther(event.currentTarget.value)
                    }
                />
            )}
            {showOtherNotice && mountCard === "other" && (
                <Notice>{t("otherMountForecastNotice")}</Notice>
            )}
            {(mountCard === "roof" || mountCard === "ground_fixed") && (
                <DirectionChoiceField
                    value={direction}
                    error={directionError}
                    onChange={onChangeDirection}
                />
            )}
        </>
    );
}

export function SellerFields({
    seller,
    sellerOther,
    error,
    onChangeSeller,
    onChangeSellerOther,
}: {
    seller: DraftAnswers["seller"];
    sellerOther: string;
    error?: string;
    onChangeSeller: (next: RegistrationSellerValue) => void;
    onChangeSellerOther: (next: string) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    const label = useLabel();
    return (
        <>
            <ChoiceCards
                name="seller"
                legend={t("sellerQuestion")}
                value={seller}
                onChange={onChangeSeller}
                error={error}
                options={[
                    ...LICENSED_SELLERS.map((option) => ({
                        value: option,
                        label: label("SellerKind", option),
                    })),
                    { value: "not_sure", label: t("notSure") },
                ]}
            />
            {seller === "other" && (
                <Field
                    name="seller_other"
                    label={t("sellerOtherLabel")}
                    maxLength={200}
                    value={sellerOther}
                    onChange={(event) =>
                        onChangeSellerOther(event.currentTarget.value)
                    }
                />
            )}
        </>
    );
}

export function DcPowerFields({
    powerUnit,
    value,
    equivalent,
    warning,
    error,
    readings,
    onChangeUnit,
    onChangeValue,
}: {
    powerUnit: PowerUnit;
    value: string;
    equivalent?: string;
    warning?: string;
    error?: string;
    readings?: ReactNode;
    onChangeUnit: (next: PowerUnit) => void;
    onChangeValue: (next: string) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
    return (
        <>
            <PowerUnitSwitch unit={powerUnit} onChange={onChangeUnit} />
            <NumberWithUnit
                name="dc_capacity_mw"
                label={t("dcPowerLabel")}
                unit={dcUnit}
                value={value}
                onChange={onChangeValue}
                equivalent={equivalent}
                hint={t("dcPowerHint")}
                warning={warning}
                error={error}
                readings={readings}
            />
        </>
    );
}

export function PermittedPowerFields({
    licensed,
    powerUnit,
    mode,
    text,
    equivalent,
    warning,
    error,
    readings,
    notSureNotice,
    onModeChange,
    onTextChange,
}: {
    licensed: boolean;
    powerUnit: PowerUnit;
    mode: DraftAnswers["permitted_power_mode"];
    text: string;
    equivalent?: string;
    warning?: string;
    error?: string;
    readings?: ReactNode;
    notSureNotice?: ReactNode;
    onModeChange: (next: "enter" | "not_sure") => void;
    onTextChange: (next: string) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <PowerAnswer
            legend={
                licensed
                    ? t("licensedPowerQuestion")
                    : t("unlicensedPowerQuestion")
            }
            unit={powerUnit}
            mode={mode}
            text={text}
            onModeChange={onModeChange}
            onTextChange={onTextChange}
            equivalent={equivalent}
            warning={warning}
            error={error}
            readings={readings}
            notSureNotice={notSureNotice}
        />
    );
}

export function EquipmentFields({
    value,
    error,
    onChange,
}: {
    value: SiteEquipmentValue | "";
    error?: string;
    onChange: (next: SiteEquipmentValue) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <ChoiceCards
            name="site_equipment"
            legend={t("equipmentQuestion")}
            value={value}
            onChange={onChange}
            error={error}
            options={EQUIPMENT_OPTIONS.map((option) => ({
                value: option,
                label: t(`equipmentOption.${option}`),
            }))}
        />
    );
}

export function PlantNameField({
    value,
    onChange,
}: {
    value: string;
    onChange: (name: string) => void;
}) {
    const config = useTranslations("PlantConfiguration");
    return (
        <Field
            name="name"
            label={config("plantName")}
            maxLength={200}
            value={value}
            onChange={(event) => onChange(event.currentTarget.value)}
        />
    );
}
