"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
import type { Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, displayMessage } from "@/lib/api/errors";
import { useApiList, useRefresh } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import {
    submission,
    useLeaveGuard,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import {
    CheckboxField,
    Field,
    FieldErrors,
    formText,
    UnconfirmedTitle,
    useFieldError,
    useWriteErrorMessage,
} from "@/ui/form";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useForgetDeletion } from "@/features/trash/recent-deletion";
import {
    onboardingSteps,
    refusalTarget,
    unplacedFields,
} from "./onboarding-steps";
import {
    EicField,
    MountingField,
    mountingInput,
} from "./plant-configuration-fields";
import {
    CapacityValueFields,
    decimalValue,
    type CapacityValues,
} from "./capacity-value-fields";
import { CoordinateField } from "./coordinate-field";
import { binnedAt, coordinateValue } from "./site-location";

type Schemas = components["schemas"];
type Trashed = Schemas["TrashedRegionOutput"];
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
type Found = { row: Trashed; others: number };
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

function coordinates(data: FormData): Schemas["LocationInput"] {
    return {
        latitude: coordinateValue("latitude", formText(data, "latitude")),
        longitude: coordinateValue("longitude", formText(data, "longitude")),
    };
}

type LicenceKind = Schemas["LicenceKindEnum"];
type SellerKind = Schemas["SellerKindEnum"];
const licenceKinds: readonly LicenceKind[] = ["licensed", "unlicensed"];
const sellersByLicence: Record<LicenceKind, readonly SellerKind[]> = {
    licensed: ["self", "aggregator", "other"],
    unlicensed: ["incumbent_supplier", "aggregator", "none", "other"],
};

function declarationInput(data: FormData): Schemas["NewPlantInput"] {
    const eic = formText(data, "eic");
    const capacitiesFrom = formText(data, "capacities_from");
    // Blank required figures go to server validation as omitted fields.
    return {
        name: formText(data, "name"),
        mounting_type: mountingInput(data),
        dc_capacity_mw: decimalValue(
            formText(data, "dc_capacity_mw"),
        ) as number,
        export_limit_mw: decimalValue(
            formText(data, "export_limit_mw"),
        ) as number,
        production_start: formText(data, "production_start"),
        licence_kind: formText(data, "licence_kind") as LicenceKind,
        seller: formText(data, "seller") as SellerKind,
        ...(eic && { eic }),
        ...(capacitiesFrom && { capacities_from: capacitiesFrom }),
    };
}

export function PlantOnboarding({
    existing,
    ...props
}: WizardProps & { existing?: Site }) {
    return existing ? (
        <Wizard {...props} existing={existing} />
    ) : (
        <NewPlant {...props} />
    );
}

type WizardProps = {
    tenant: number;
    onCreated: (site: Site) => void;
    onCancel: () => void;
    onOpen: (site: number) => void;
};

function NewPlant(props: WizardProps) {
    const trash = useApiList("/api/tenants/{tenant_id}/trash/regions/", {
        path: { tenant_id: props.tenant },
    });
    return (
        <Wizard
            {...props}
            readTrash={async () => (await trash.reload()).results}
        />
    );
}

function Wizard({
    tenant,
    existing,
    readTrash,
    onCreated,
    onCancel,
    onOpen,
}: WizardProps & { existing?: Site; readTrash?: () => Promise<Trashed[]> }) {
    const t = useTranslations("PlantOnboarding");
    const decision = useTranslations("PlantWorkspace");
    const common = useTranslations("Common");
    const writeErrorMessage = useWriteErrorMessage();
    const format = useFormat();
    const refresh = useRefresh();
    const forget = useForgetDeletion();
    const rejected = existing?.status === "rejected";
    const savesDetails = !!existing && existing.status !== "pending";
    const steps = onboardingSteps(!!existing);
    const [step, setStep] = useState(0);
    const [status, setStatus] = useState<Status>({ kind: "idle" });
    const [offer, setOffer] = useState<Offer>({ kind: "none" });
    const running = useRef(false);
    const open = useRef(true);
    useEffect(() => {
        open.current = true;
        return () => {
            open.current = false;
        };
    }, []);
    const title = useRef<HTMLHeadingElement>(null);
    const Heading = existing ? "h1" : "h2";
    const form = useRef<HTMLFormElement>(null);
    const restoreButton = useRef<HTMLButtonElement>(null);
    const existingButton = useRef<HTMLButtonElement>(null);
    const errorAlert = useRef<HTMLDivElement>(null);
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
    const checking = status.kind === "checking";
    const saving = status.kind === "saving";
    const busy =
        saving || status.kind === "saved" || offer.kind === "restoring";
    const [entered, setEntered] = useState(false);
    useSubmissionGuard(
        status.kind === "saving"
            ? status.submission
            : offer.kind === "restoring"
              ? offer.submission
              : null,
    );
    useLeaveGuard(!busy && entered);
    const fields = status.kind === "error" ? status.fields : {};
    const holder = status.kind === "error" ? status.holder : null;
    const failure =
        status.kind === "error"
            ? status.stage === "check"
                ? Object.keys(fields).length && holder === null
                    ? ""
                    : holder === null
                      ? t("unableToCheck")
                      : displayMessage(status.error, t("unableToCheck"))
                : writeErrorMessage(status.error, {
                      fallback: t("unableToSaveThisPlant"),
                  })
            : "";
    const [focusRequest, setFocusRequest] = useState<{ field?: string }>();
    useEffect(() => {
        if (!focusRequest) return;
        const field = focusRequest.field
            ? form.current?.elements.namedItem(focusRequest.field)
            : null;
        const control =
            field instanceof RadioNodeList
                ? (Array.from(field).find(
                      (item): item is HTMLInputElement =>
                          item instanceof HTMLInputElement && item.checked,
                  ) ?? field[0])
                : field;
        (control instanceof HTMLElement ? control : title.current)?.focus();
    }, [focusRequest]);
    const move = (next: number, focus?: string) => {
        setStep(next);
        setFocusRequest({ field: focus });
    };
    const onLocation = steps[step] === "location";

    function refuse(error: unknown, stage: "check" | "save") {
        const refused = error instanceof ApiError ? error.fields : {};
        const holder = holderOf(error);
        setStatus({ kind: "error", stage, error, fields: refused, holder });
        const target = refusalTarget(Object.keys(refused), !!existing);
        if (holder !== null && !existing) setStep(0);
        else if (target) move(target.step, target.field);
    }

    async function checkLocation(data: FormData, declineRestore = false) {
        const place = coordinates(data);
        const stillHere = () => {
            if (!open.current || !form.current) return false;
            const current = coordinates(new FormData(form.current));
            return (
                current.latitude === place.latitude &&
                current.longitude === place.longitude
            );
        };
        running.current = true;
        setStatus({ kind: "checking" });
        setOffer({ kind: "none" });
        try {
            if (!declineRestore && readTrash) {
                const binned = binnedAt(await readTrash(), place);
                if (!stillHere()) return;
                if (binned) {
                    setOffer({ kind: "offered", ...binned });
                    return;
                }
            }
            await api.post("/api/tenants/{tenant_id}/sites/location-check/", {
                path: { tenant_id: tenant },
                body: place,
            });
            if (stillHere()) move(1);
        } catch (error) {
            if (stillHere()) refuse(error, "check");
        } finally {
            running.current = false;
            setStatus((current) =>
                current.kind === "checking" ? { kind: "idle" } : current,
            );
        }
    }

    async function restore(found: Found) {
        if (running.current) return;
        running.current = true;
        const restoring = submission();
        setOffer({ ...found, kind: "restoring", submission: restoring });
        try {
            await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/restore/",
                { path: { tenant_id: tenant, region_id: found.row.id } },
            );
            restoring.confirm();
        } catch (error) {
            running.current = false;
            setOffer({
                ...found,
                kind: "failed",
                message: displayMessage(error, t("unableToRestore")),
            });
            return;
        }
        forget(found.row.id);
        setStatus({ kind: "saved" });
        await refresh.workspace(tenant);
        running.current = false;
        if (open.current) onOpen(found.row.id);
    }

    async function submit(data: FormData) {
        running.current = true;
        const own = submission();
        setStatus({ kind: "saving", submission: own });
        try {
            const body = declarationInput(data);
            const site = existing
                ? {
                      ...existing,
                      reminder: null,
                      plant: await api.post(
                          "/api/tenants/{tenant_id}/regions/{region_id}/plants/",
                          {
                              path: {
                                  tenant_id: tenant,
                                  region_id: existing.id,
                              },
                              body,
                          },
                      ),
                  }
                : await api.post("/api/tenants/{tenant_id}/sites/", {
                      path: { tenant_id: tenant },
                      body: { ...body, ...coordinates(data) },
                  });
            own.confirm();
            setStatus({ kind: "saved" });
            if (open.current) onCreated(site);
        } catch (error) {
            refuse(error, "save");
        } finally {
            running.current = false;
        }
    }

    return (
        <section className="panel onboarding">
            <div className="section-heading">
                <div>
                    <Heading ref={title} tabIndex={-1}>
                        {existing
                            ? t("completePlantSetup")
                            : t("addASolarPlant")}
                    </Heading>
                    {rejected && (
                        <>
                            <p>{decision("rejectedNotice")}</p>
                            {existing.review_reason && (
                                <p>{existing.review_reason}</p>
                            )}
                            <p>{decision("resubmitHelp")}</p>
                        </>
                    )}
                    {existing && (
                        <p className="fine">
                            {t("keptLocation", {
                                latitude: format.recorded(existing.latitude),
                                longitude: format.recorded(existing.longitude),
                            })}
                        </p>
                    )}
                </div>
                <button
                    className="button secondary"
                    disabled={busy}
                    onClick={onCancel}
                >
                    {t("cancel")}
                </button>
            </div>
            {!existing && (
                <ol
                    className="onboarding-steps"
                    aria-label={t("plantSetupProgress")}
                >
                    {steps.map((name, index) => (
                        <li
                            key={name}
                            aria-current={step === index ? "step" : undefined}
                        >
                            {t(name)}
                        </li>
                    ))}
                </ol>
            )}
            <form
                ref={form}
                noValidate
                onChange={(event) => {
                    setEntered(true);
                    const field = event.target;
                    if (
                        field instanceof HTMLInputElement &&
                        (field.name === "latitude" ||
                            field.name === "longitude")
                    ) {
                        setOffer({ kind: "none" });
                        if (
                            status.kind === "error" &&
                            (status.stage === "check" || status.holder !== null)
                        )
                            setStatus({ kind: "idle" });
                    }
                }}
                onSubmit={(event) => {
                    event.preventDefault();
                    if (running.current || busy) return;
                    const invalid = Array.from(
                        event.currentTarget.querySelectorAll<HTMLInputElement>(
                            "[data-step]:not([hidden]) input",
                        ),
                    ).find((field) => !field.checkValidity());
                    if (invalid) {
                        invalid.reportValidity();
                        return;
                    }
                    const data = new FormData(event.currentTarget);
                    if (onLocation) void checkLocation(data);
                    else void submit(data);
                }}
            >
                <FieldErrors value={fields}>
                    <fieldset disabled={busy}>
                        {!existing && (
                            <div data-step hidden={!onLocation}>
                                <div className="form-grid">
                                    <div className="onboarding-name">
                                        <Field
                                            label={t("plantName")}
                                            name="name"
                                            maxLength={200}
                                            required
                                        />
                                    </div>
                                    <CoordinateField
                                        axis="latitude"
                                        label={t("latitude")}
                                    />
                                    <CoordinateField
                                        axis="longitude"
                                        label={t("longitude")}
                                    />
                                </div>
                                {offer.kind !== "none" && (
                                    <div
                                        className="notice"
                                        role="group"
                                        aria-labelledby="binned-plant"
                                    >
                                        <h3 id="binned-plant">
                                            {t("inBin", {
                                                name: offer.row.plant_name,
                                            })}
                                        </h3>
                                        <p>{t("inBinHelp")}</p>
                                        {offer.others > 0 && (
                                            <p>
                                                {t("inBinMore", {
                                                    count: offer.others,
                                                })}
                                            </p>
                                        )}
                                        {offer.kind === "failed" && (
                                            <Notice error>
                                                {offer.message}
                                            </Notice>
                                        )}
                                        <div className="button-group">
                                            <button
                                                ref={restoreButton}
                                                className="button"
                                                type="button"
                                                onClick={() =>
                                                    void restore(offer)
                                                }
                                            >
                                                {offer.kind === "restoring"
                                                    ? t("restoring")
                                                    : t("restore", {
                                                          name: offer.row
                                                              .plant_name,
                                                      })}
                                            </button>
                                            <button
                                                className="button secondary"
                                                type="button"
                                                onClick={() => {
                                                    if (
                                                        form.current &&
                                                        !running.current
                                                    )
                                                        void checkLocation(
                                                            new FormData(
                                                                form.current,
                                                            ),
                                                            true,
                                                        );
                                                }}
                                            >
                                                {t("addNewPlant")}
                                            </button>
                                        </div>
                                    </div>
                                )}
                            </div>
                        )}
                        <div data-step hidden={onLocation}>
                            <DeclarationFields name={existing?.name} />
                        </div>
                        <div className="form-footer onboarding-actions">
                            {!onLocation && !existing && (
                                <button
                                    className="button secondary"
                                    type="button"
                                    onClick={() => move(0)}
                                >
                                    {t("back")}
                                </button>
                            )}
                            {offer.kind === "none" && (
                                <button
                                    className="button"
                                    type="submit"
                                    disabled={checking}
                                >
                                    {onLocation
                                        ? checking
                                            ? t("checkingLocation")
                                            : t("continue")
                                        : savesDetails
                                          ? saving
                                              ? common("saving")
                                              : decision("saveConfiguration")
                                          : saving
                                            ? t("submitting")
                                            : t("submitPlantForApproval")}
                                </button>
                            )}
                        </div>
                        {rejected && (
                            <p className="fine">{t("resubmitAfterSave")}</p>
                        )}
                    </fieldset>
                </FieldErrors>
                {status.kind === "error" && (failure || holder !== null) && (
                    <div
                        className="notice error"
                        role="alert"
                        tabIndex={-1}
                        ref={errorAlert}
                    >
                        {status.stage === "save" && (
                            <UnconfirmedTitle error={status.error} />
                        )}
                        {failure && <p>{failure}</p>}
                        {unplacedFields(fields, !!existing, failure).map(
                            ([field, message]) => (
                                <p key={field}>{message}</p>
                            ),
                        )}
                        {holder !== null && (
                            <button
                                ref={existingButton}
                                className="button secondary"
                                type="button"
                                onClick={() => onOpen(holder)}
                            >
                                {t("openExisting")}
                            </button>
                        )}
                    </div>
                )}
            </form>
        </section>
    );
}

function OnboardingRegimeFields() {
    const t = useTranslations("PlantRegime");
    const label = useLabel();
    const licenceId = useId();
    const sellerId = useId();
    const [licence, setLicence] = useState<LicenceKind | "">("");
    const [seller, setSeller] = useState<SellerKind | "">("");
    const licenceError = useFieldError("licence_kind");
    const sellerError = useFieldError("seller");
    const licenceErrorId = licenceError ? `${licenceId}-error` : undefined;
    const sellerErrorId = sellerError ? `${sellerId}-error` : undefined;
    const allowedSellers = licence ? sellersByLicence[licence] : [];
    return (
        <>
            <fieldset
                className="mounting-field"
                aria-describedby={licenceErrorId}
            >
                <legend>{t("licenceQuestion")}</legend>
                <div className="mounting-options">
                    {licenceKinds.map((value) => (
                        <label key={value} className="check-field">
                            <input
                                type="radio"
                                name="licence_kind"
                                value={value}
                                checked={licence === value}
                                required
                                aria-describedby={licenceErrorId}
                                onChange={() => {
                                    setLicence(value);
                                    if (
                                        seller &&
                                        !sellersByLicence[value].includes(
                                            seller,
                                        )
                                    ) {
                                        setSeller("");
                                    }
                                }}
                            />
                            {label("LicenceKind", value)}
                        </label>
                    ))}
                </div>
                {licenceError && (
                    <span className="field-error" id={licenceErrorId}>
                        {licenceError}
                    </span>
                )}
            </fieldset>
            {licence && (
                <fieldset
                    className="mounting-field"
                    aria-describedby={sellerErrorId}
                >
                    <legend>{t("sellerQuestion")}</legend>
                    <div className="mounting-options">
                        {allowedSellers.map((value) => (
                            <label key={value} className="check-field">
                                <input
                                    type="radio"
                                    name="seller"
                                    value={value}
                                    checked={seller === value}
                                    required
                                    aria-describedby={sellerErrorId}
                                    onChange={() => setSeller(value)}
                                />
                                {label("SellerKind", value)}
                            </label>
                        ))}
                    </div>
                    {sellerError && (
                        <span className="field-error" id={sellerErrorId}>
                            {sellerError}
                        </span>
                    )}
                </fieldset>
            )}
        </>
    );
}

function DeclarationFields({ name }: { name?: string }) {
    const t = useTranslations("PlantConfiguration");
    const [values, setValues] = useState<CapacityValues>({
        dc_capacity_mw: "",
        export_limit_mw: "",
    });
    const [dates, setDates] = useState({ start: "", changed: false });
    return (
        <div className="form-grid">
            {name !== undefined && (
                <Field
                    label={t("plantName")}
                    name="name"
                    defaultValue={name}
                    maxLength={200}
                    required
                />
            )}
            <OnboardingRegimeFields />
            <MountingField showFixedDirectionHint />
            <CapacityValueFields
                values={values}
                onChange={(field, value) =>
                    setValues({ ...values, [field]: value })
                }
            />
            <Field
                label={t("productionStart")}
                name="production_start"
                type="date"
                required
                onChange={(event) =>
                    setDates({ ...dates, start: event.currentTarget.value })
                }
            />
            <div>
                <CheckboxField
                    label={t("capacityChanged")}
                    checked={dates.changed}
                    onChange={(changed) => setDates({ ...dates, changed })}
                />
                {dates.changed && (
                    <Field
                        label={t("capacityFrom")}
                        name="capacities_from"
                        type="date"
                        min={dates.start || undefined}
                        required
                    />
                )}
            </div>
            <EicField />
        </div>
    );
}
