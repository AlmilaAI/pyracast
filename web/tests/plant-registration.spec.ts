import { reasonFor, previewDirections } from "./support/workspace";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    licensed100MwUnits,
    licensed1MwUnits,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    unlicensed30KwUnits,
    unlicensed800KwUnits,
} from "./support/workspace";

type Language = "en" | "tr";

const waitsForHistory = (tr: boolean) =>
    tr
        ? "İlk tahmin için piyasa sayacından en az 7 günlük üretim gerekir; geçmiş günler de sayılır."
        : "The first forecast needs at least 7 days of market meter readings; past days count too.";
const fileLength = (tr: boolean) =>
    tr
        ? "İlk tahmin için dosyada en az son 7 günün saatlik üretimi olsun (önerimiz 3 hafta). Üç ay ve daha uzun bir dosya geçmiş günlerinizi Karşılaştırma'da da gösterir."
        : "For a first forecast, include at least the last 7 days of hourly production (ideally 3 weeks). A file of three months or longer also shows your past days in Comparison.";

type PreviewPayload = {
    name: string;
    latitude: number;
    longitude: number;
    mount_card: "roof" | "ground_fixed" | "tracker" | "dual_axis" | "other";
    direction?: string | null;
    mount_other?: string | null;
    licence_choice: "licensed" | "unlicensed_own_site" | "unlicensed_all_grid";
    seller?: string | null;
    seller_other?: string | null;
    eic?: string;
    dc_capacity_mw: number;
    permitted_power_mw?: number | null;
    inverter_capacity_mw?: number | null;
    zero_export_device?: "no" | "yes" | "not_sure" | null;
    production_start: string;
    site_equipment: "none" | "storage" | "other_generation" | "both";
    array_overrides?: Array<{
        position: number;
        dc_share?: string;
        placement?: "ground" | "roof";
        tilt?: number;
        azimuth?: number;
        gamma_pdc?: number;
        thermal_class?: string;
    }>;
};

function buildMockPreview(body: PreviewPayload) {
    const isOwnSite = body.licence_choice === "unlicensed_own_site";
    const isLicensed = body.licence_choice === "licensed";
    const measurement_basis = isOwnSite ? "ac_generation" : "net_export";
    const permitted = body.permitted_power_mw ?? null;
    const declaredInverter = body.inverter_capacity_mw ?? null;
    const inverter_capacity_mw =
        declaredInverter ?? (isOwnSite ? permitted : null);
    const inverter_capacity_source =
        inverter_capacity_mw === null
            ? null
            : declaredInverter === null
              ? "assumed"
              : "declared";
    const blocksExport = body.zero_export_device === "yes";
    const export_limit_mw = isOwnSite ? (blocksExport ? 0 : null) : permitted;
    const seller = isLicensed
        ? (body.seller ?? "self")
        : isOwnSite && blocksExport
          ? "none"
          : "incumbent_supplier";
    const seller_source = isLicensed && body.seller ? "declared" : "assumed";
    const grid_level = isLicensed ? null : "distribution";
    const grid_level_source = isLicensed ? null : "assumed";

    const overrides = new Map(
        (body.array_overrides ?? []).map((item) => [item.position, item]),
    );

    const dual = body.mount_card === "dual_axis";
    const arrays =
        body.mount_card === "tracker" || dual
            ? [
                  {
                      position: 1,
                      dc_share: "1.000000",
                      placement: "ground" as const,
                      mount: dual
                          ? ("dual_axis" as const)
                          : ("single_axis" as const),
                      tilt: null,
                      azimuth: null,
                      axis_azimuth: dual ? null : 180,
                      gcr: dual ? null : 0.45,
                      max_angle: dual ? null : 55,
                      backtrack: dual ? null : true,
                      other_description: "",
                      bifacial: null,
                      bifaciality: null,
                      gamma_pdc: -0.0035,
                      thermal_class: "freestanding" as const,
                      field_sources: {
                          placement: "assumed" as const,
                          ...(dual
                              ? {}
                              : {
                                    axis_azimuth: "assumed" as const,
                                    gcr: "assumed" as const,
                                    max_angle: "assumed" as const,
                                    backtrack: "assumed" as const,
                                }),
                          gamma_pdc: "assumed" as const,
                          thermal_class: "assumed" as const,
                      },
                  },
              ]
            : body.mount_card === "other"
              ? [
                    {
                        position: 1,
                        dc_share: "1.000000",
                        placement: "ground" as const,
                        mount: "other" as const,
                        tilt: null,
                        azimuth: null,
                        axis_azimuth: null,
                        gcr: null,
                        max_angle: null,
                        backtrack: null,
                        other_description: (body.mount_other ?? "").trim(),
                        bifacial: null,
                        bifaciality: null,
                        gamma_pdc: null,
                        thermal_class: null,
                        field_sources: { placement: "assumed" as const },
                    },
                ]
              : body.direction === "east_west"
                ? [90, 270].map((azimuth, index) => {
                      const pos = index + 1;
                      const ov = overrides.get(pos);
                      const field_sources: Record<string, "assumed"> = {
                          dc_share: "assumed",
                          tilt: "assumed",
                          gamma_pdc: "assumed",
                          thermal_class: "assumed",
                      };
                      if (ov?.dc_share !== undefined)
                          delete field_sources.dc_share;
                      if (ov?.tilt !== undefined) delete field_sources.tilt;
                      return {
                          position: pos,
                          dc_share: ov?.dc_share ?? "0.500000",
                          placement:
                              body.mount_card === "roof"
                                  ? ("roof" as const)
                                  : ("ground" as const),
                          mount: "fixed" as const,
                          tilt: ov?.tilt ?? 10,
                          azimuth: ov?.azimuth ?? azimuth,
                          axis_azimuth: null,
                          gcr: null,
                          max_angle: null,
                          backtrack: null,
                          other_description: "",
                          bifacial: null,
                          bifaciality: null,
                          gamma_pdc: ov?.gamma_pdc ?? -0.0035,
                          thermal_class:
                              body.mount_card === "roof"
                                  ? ("semi_integrated" as const)
                                  : ("freestanding" as const),
                          field_sources,
                      };
                  })
                : (() => {
                      const ov = overrides.get(1);
                      const undeclared =
                          body.direction === "not_sure" ||
                          body.direction === "several_directions";
                      const field_sources: Record<string, "assumed"> = {
                          tilt: "assumed",
                          gamma_pdc: "assumed",
                          thermal_class: "assumed",
                      };
                      if (undeclared) field_sources.azimuth = "assumed";
                      if (ov?.tilt !== undefined) delete field_sources.tilt;
                      if (ov?.azimuth !== undefined)
                          delete field_sources.azimuth;
                      return [
                          {
                              position: 1,
                              dc_share: "1.000000",
                              placement:
                                  body.mount_card === "roof"
                                      ? ("roof" as const)
                                      : ("ground" as const),
                              mount: "fixed" as const,
                              tilt:
                                  ov?.tilt ??
                                  (body.mount_card === "roof" ? 10 : 30),
                              azimuth: ov?.azimuth ?? 180,
                              axis_azimuth: null,
                              gcr: null,
                              max_angle: null,
                              backtrack: null,
                              other_description: "",
                              bifacial: null,
                              bifaciality: null,
                              gamma_pdc: ov?.gamma_pdc ?? -0.0035,
                              thermal_class:
                                  body.mount_card === "roof"
                                      ? ("semi_integrated" as const)
                                      : ("freestanding" as const),
                              field_sources,
                          },
                      ];
                  })();

    const forecast_reasons = [];
    const start = body.production_start;
    if (isOwnSite && inverter_capacity_mw === null)
        forecast_reasons.push(
            reasonFor("missing_inverter_capacity", start, {
                actor: "workspace_admin",
                missing_field: "inverter_capacity",
            }),
        );
    if (!isOwnSite && export_limit_mw === null)
        forecast_reasons.push(
            reasonFor("export_limit_not_known", start, {
                actor: "workspace_admin",
                missing_field: isLicensed ? "licence_power" : "agreement_power",
            }),
        );
    if (
        arrays.some(
            (a) =>
                (a.field_sources as Record<string, string>).azimuth ===
                "assumed",
        )
    )
        forecast_reasons.push(
            reasonFor("undeclared_array_direction", start, {
                actor: "workspace_admin",
            }),
        );
    if (!isLicensed || !body.eic)
        forecast_reasons.push(
            reasonFor("no_production_data", null, {
                actor: "workspace_admin",
                remedy: isLicensed ? "market_code" : "production_file",
                after_approval: !isLicensed,
            }),
        );
    if (body.mount_card === "other")
        forecast_reasons.push(
            reasonFor("unsupported_mounting", start, { mount_kind: "other" }),
        );
    if (export_limit_mw === 0)
        forecast_reasons.push(reasonFor("export_limit_zero", start));
    if (
        body.site_equipment === "storage" ||
        body.site_equipment === "both" ||
        (!isOwnSite && body.site_equipment === "other_generation")
    )
        forecast_reasons.push(reasonFor("unsupported_site_equipment", start));
    const not_known: string[] = [];
    if (isOwnSite && inverter_capacity_mw === null)
        not_known.push("inverter_capacity");
    if (!isOwnSite && export_limit_mw === null) not_known.push("export_limit");
    if (isLicensed && !body.eic) not_known.push("market_code");

    return {
        timezone: "Europe/Istanbul",
        measurement_basis,
        measurement_basis_source: "assumed",
        directions: previewDirections,
        dual_axis_max_tilt: dual ? 60 : null,
        arrays,
        inverter_capacity_mw,
        inverter_capacity_source,
        assumed_inverter_capacity_mw: isOwnSite ? permitted : null,
        export_limit_mw,
        seller,
        seller_source,
        grid_level,
        grid_level_source,
        forecast_reasons,
        not_known,
        warnings: [],
    };
}

function buildCreatedSite(body: PreviewPayload, siteId = 42, plantId = 52) {
    const preview = buildMockPreview(body);
    const rowFieldSources: Record<string, "assumed"> = {};
    if (preview.inverter_capacity_source === "assumed")
        rowFieldSources.inverter_capacity_mw = "assumed";
    const displayUnits =
        body.licence_choice === "licensed"
            ? body.dc_capacity_mw < 5
                ? licensed1MwUnits
                : licensed100MwUnits
            : body.dc_capacity_mw < 0.05
              ? unlicensed30KwUnits
              : unlicensed800KwUnits;
    return {
        ...region,
        id: siteId,
        name: body.name,
        latitude: body.latitude,
        longitude: body.longitude,
        timezone: preview.timezone,
        status: "pending",
        reminder: null,
        attention: null,
        edit_blocked_reason: null,
        plant: {
            ...plant,
            id: plantId,
            region_id: siteId,
            name: body.name,
            display_units: displayUnits,
            current_configuration: null,
            parameters: {
                inverter_capacity_mw: preview.inverter_capacity_mw,
                measurement_basis: preview.measurement_basis,
                mounting_type:
                    body.mount_card === "tracker"
                        ? "tracking"
                        : body.mount_card === "dual_axis"
                          ? "dual_axis"
                          : null,
                forecast_reasons: [
                    ...preview.forecast_reasons.map((reason) =>
                        reason.remedy === "production_file"
                            ? { ...reason, after_approval: false }
                            : reason,
                    ),
                    reasonFor("in_review", null, { actor: "platform_admin" }),
                ],
                production_start: body.production_start,
            },
            market_code: null,
            parameters_revision: 1,
            forecast_interval_minutes: 60,
            capacity: {
                revision: 1,
                rows: [
                    {
                        entry: 1,
                        first_day: body.production_start,
                        export_limit_mw: preview.export_limit_mw,
                        dc_capacity_mw: body.dc_capacity_mw,
                        inverter_capacity_mw: preview.inverter_capacity_mw,
                        inverter_station_count: null,
                        state: "current",
                        arrays: preview.arrays,
                        stations: [],
                        storage: {
                            present:
                                body.site_equipment === "storage" ||
                                body.site_equipment === "both",
                            power_mw: null,
                            energy_mwh: null,
                            coupling: null,
                            charges_from_grid: null,
                            in_licence: null,
                            in_market_unit: null,
                        },
                        other_generation: {
                            present:
                                body.site_equipment === "other_generation" ||
                                body.site_equipment === "both",
                            kind: "",
                            power_mw: null,
                            in_licence: null,
                            in_market_unit: null,
                        },
                        field_sources: rowFieldSources,
                    },
                ],
            },
            regime: {
                revision: 1,
                rows: [
                    {
                        entry: 1,
                        first_day: body.production_start,
                        state: "current",
                        licence_kind:
                            body.licence_choice === "licensed"
                                ? "licensed"
                                : "unlicensed",
                        licence_power_mwe: null,
                        connection_power_mw:
                            body.licence_choice === "unlicensed_own_site"
                                ? (body.permitted_power_mw ?? null)
                                : null,
                        seller: preview.seller,
                        seller_other: body.seller_other || null,
                        scheme: null,
                        scheme_ends_on: null,
                        purchase_start: null,
                        grid_level: preview.grid_level,
                        feeds_consumer_at_connection_point:
                            body.licence_choice === "licensed"
                                ? null
                                : body.licence_choice === "unlicensed_own_site",
                        field_sources: {
                            licence_kind: "declared",
                            seller: preview.seller_source,
                            ...(preview.grid_level
                                ? { grid_level: "assumed" }
                                : {}),
                        },
                        warnings: [],
                    },
                ],
            },
        },
    };
}

async function setupRegistrationMock(
    page: Page,
    {
        language = "en",
        supportVisit = false,
        initialSites = [] as unknown[],
    }: {
        language?: Language;
        supportVisit?: boolean;
        initialSites?: unknown[];
    } = {},
) {
    const account = await mockApi(page);
    account.current = accountWith({
        language_preference: language,
        is_platform_account: supportVisit,
        can_admin: supportVisit,
    });
    let locationChecks = 0;
    const previews: PreviewPayload[] = [];
    const createdPayloads: PreviewPayload[] = [];
    const storedSites: unknown[] = [...initialSites];

    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language,
                session_tag: "reg-tag-1",
                ...(supportVisit
                    ? {
                          support: {
                              visit_id: 9,
                              tenant_id: 1,
                              workspace: "Sunfield Energy",
                              editing: true,
                              ends_at: "2099-01-01T00:00:00Z",
                          },
                      }
                    : {}),
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/trash/regions/", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    await page.route("**/api/tenants/1/sites/location-check/", (route) => {
        locationChecks += 1;
        return route.fulfill({ status: 204 });
    });
    await page.route("**/api/tenants/1/sites/preview/", (route) => {
        const body = route.request().postDataJSON() as PreviewPayload;
        previews.push(body);
        return route.fulfill({ json: buildMockPreview(body) });
    });
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({ json: paged(storedSites) });
        }
        const body = route.request().postDataJSON() as PreviewPayload;
        createdPayloads.push(body);
        const created = buildCreatedSite(body);
        storedSites.push(created);
        return route.fulfill({ status: 201, json: created });
    });

    return {
        get locationChecks() {
            return locationChecks;
        },
        previews,
        createdPayloads,
        storedSites,
    };
}

for (const [language, mount, width] of [
    ["en", "tracker", 390],
    ["tr", "tracker", 390],
    ["en", "dual_axis", 390],
    ["tr", "dual_axis", 390],
    ["en", "dual_axis", 1440],
    ["tr", "dual_axis", 1440],
] as const) {
    const tr = language === "tr";
    test(`licensed ${mount} completes in 9 answers with read-only tracker values (${language}, ${width})`, async ({
        page,
    }) => {
        const calls = await setupRegistrationMock(page, { language });
        await page.setViewportSize({ width, height: 844 });
        await page.goto("/app/");

        await page
            .getByRole("button", {
                name: tr ? "Santral ekle" : "Add plant",
            })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();

        // Screen 1: Where
        await expect(
            page.getByText(tr ? "Adım 1/5" : "Step 1 of 5"),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Harita uygulamasında panellerin ortasına basılı tutun; çıkan iki sayıyı kopyalayıp buraya yapıştırın."
                    : "In a map app, press and hold the middle of the panels, then copy the two numbers and paste them here.",
            ),
        ).toBeVisible();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("38.5");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("32.5");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Konya Tracker");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect.poll(() => calls.locationChecks).toBe(1);

        // Going back to edit name without changing coordinates does NOT re-call location-check.
        await page
            .getByRole("button", {
                name: tr ? "Geri" : "Back",
                exact: true,
            })
            .click();
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Konya Tracker One");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        expect(calls.locationChecks).toBe(1);

        // Screen 2: Mount cards in plain land-first-after-roof order.
        await expect(
            page.getByText(tr ? "Adım 2/5" : "Step 2 of 5"),
        ).toBeVisible();
        const mountRadios = page.locator('input[name="mount_card"]');
        await expect(mountRadios).toHaveCount(5);
        await expect(mountRadios.nth(0)).toHaveValue("roof");
        await expect(mountRadios.nth(1)).toHaveValue("ground_fixed");
        await expect(mountRadios.nth(2)).toHaveValue("tracker");
        await expect(mountRadios.nth(3)).toHaveValue("dual_axis");
        await expect(mountRadios.nth(4)).toHaveValue("other");
        await expect(
            page.getByLabel(tr ? /Çatıda/ : /On a roof/),
        ).toBeVisible();
        await expect(
            page.getByLabel(tr ? /Arazide, sabit/ : /On land, fixed/),
        ).toBeVisible();
        await page
            .getByLabel(
                mount === "dual_axis"
                    ? tr
                        ? /Çift eksenli takip/
                        : /Dual-axis tracker/
                    : tr
                      ? /Tek eksenli takip/
                      : /Single-axis tracker/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        // Screen 3: Licence and sales (seller first card names the plant's own company).
        await expect(
            page.getByText(tr ? "Adım 3/5" : "Step 3 of 5"),
        ).toBeVisible();
        await page.getByLabel(tr ? /^Lisanslı/ : /^Licensed/).check();
        await page
            .getByLabel(
                tr ? /Santralin kendi şirketi/ : /The plant's own company/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        // Screen 4: Size (MW default for tracker, licence power heading, "No" preselected, no "jeneratör").
        await expect(
            page.getByText(tr ? "Adım 4/5" : "Step 4 of 5"),
        ).toBeVisible();
        await expect(page.getByLabel("MW / MWp")).toBeChecked();
        await expect(page.locator("main")).not.toContainText("jeneratör");
        await expect(page.getByLabel(tr ? /^Yok$/ : /^No$/)).toBeChecked();
        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("12");
        await expect(
            page.getByText(tr ? "Lisans gücü" : "Licensed power"),
        ).toBeVisible();
        await page
            .getByLabel(tr ? "Güç girin (MW)" : "Enter power (MW)")
            .check();
        await page
            .getByLabel(tr ? "Lisans gücü (MW)" : "Licensed power (MW)")
            .fill("10");
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        // Screen 5: Review
        await expect(
            page.getByText(tr ? "Adım 5/5" : "Step 5 of 5"),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr ? "Şebekeye verilen enerji" : "Energy delivered to the grid",
            ),
        ).toBeVisible();
        await page
            .getByText(tr ? "Teknik varsayımlar" : "Technical assumptions")
            .click();
        if (mount === "dual_axis") {
            await expect(
                page.getByText(tr ? "Eğim aralığı 0–60°" : "Tilt range 0–60°"),
            ).toBeVisible();
            await expect(
                page.getByText(/Ground coverage ratio|Zemin kaplama oranı/),
            ).toHaveCount(0);
            await expect(
                page.getByText(/Axis: north-south|Eksen: kuzey-güney/),
            ).toHaveCount(0);
        } else {
            await expect(
                page.getByText(
                    tr
                        ? "Zemin kaplama oranı %45"
                        : "Ground coverage ratio 45%",
                ),
            ).toBeVisible();
            await expect(
                page.getByText(tr ? "Eksen: kuzey-güney" : "Axis: north-south"),
            ).toBeVisible();
        }
        await expect(
            page.getByText(
                tr
                    ? "Sizinkiler farklıysa Pyracast'e yazın: info@pyracast.app"
                    : "If yours differ, write to Pyracast: info@pyracast.app",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Her °C için üretim %0,35 düşer"
                    : "Output falls 0.35% per °C",
            ),
        ).toBeVisible();
        // Tracker technical assumptions are permanently read-only (zero inputs inside Technical assumptions).
        await expect(page.locator("details input, details select")).toHaveCount(
            0,
        );
        // Missing details lists only EIC code, with an Add button back to step 3's EIC field.
        await expect(
            page.getByText(
                tr
                    ? "Henüz üretim verisi yok. EIC kodunu ekleyin."
                    : "No production data yet. Add the EIC code.",
            ),
        ).toBeVisible();
        await page
            .getByRole("button", {
                name: tr ? "Ekle: EIC kodu" : "Add: EIC code",
            })
            .click();
        await expect(page.locator('input[name="eic"]')).toBeFocused();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect(
            page.getByText(tr ? "Adım 5/5" : "Step 5 of 5"),
        ).toBeVisible();
        await expect(page.getByText(waitsForHistory(tr))).toBeVisible();
        await expect(page.getByText(fileLength(tr))).toHaveCount(0);

        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect.poll(() => calls.createdPayloads).toHaveLength(1);
        expect(calls.createdPayloads[0]?.mount_card).toBe(mount);
        expect(calls.createdPayloads[0]?.direction).toBeUndefined();
        expect(calls.createdPayloads[0]?.array_overrides).toBeUndefined();
        expect(calls.createdPayloads[0]?.licence_choice).toBe("licensed");
        expect(calls.createdPayloads[0]?.seller).toBe("self");
    });
}
for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    test(`served unlicensed east-west roof with own site first completes in 10 answers with no refusal notice (${language})`, async ({
        page,
    }) => {
        const calls = await setupRegistrationMock(page, { language });
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/");

        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("40.9");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("29.1");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Factory Roof");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        // Screen 2: roof + east_west
        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page
            .getByLabel(
                tr ? /Doğu ve batı \(iki yöne\)/ : /East and west \(both\)/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        // Screen 3: unlicensed own site first (skips seller and EIC completely)
        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjiyi önce kendi tesisi kullanıyor/
                    : /Unlicensed, its own site uses the energy first/,
            )
            .check();
        await expect(page.locator('input[name="seller"]')).toHaveCount(0);
        await expect(page.locator('input[name="eic"]')).toHaveCount(0);
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        // Screen 4: kW default for roof, connection agreement power, no device against feeding in
        await expect(page.getByLabel("kW / kWp")).toBeChecked();
        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("1200");
        await expect(
            page.getByText(
                tr
                    ? "Bağlantı anlaşmasındaki güç"
                    : "Power in the connection agreement",
            ),
        ).toBeVisible();
        await page
            .getByLabel(tr ? "Güç girin (kW)" : "Enter power (kW)")
            .check();
        await page
            .getByLabel(
                tr
                    ? "Bağlantı anlaşmasındaki güç (kW)"
                    : "Power in the connection agreement (kW)",
            )
            .fill("1000");
        await page
            .getByRole("group", {
                name: tr
                    ? "Şebekeye enerji verilmesini engelleyen bir cihaz var mı?"
                    : "Is there a device that stops energy going to the grid?",
            })
            .getByLabel(tr ? "Yok" : "No", { exact: true })
            .check();
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        // Screen 5: Review — served plant (null reason) shows NO refusal notice, formatted numbers, locale coordinates, two 50% arrays, Inverter output, kW units, East/West sides.
        await expect(
            page.getByText(tr ? "40,9°; 29,1°" : "40.9°, 29.1°"),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "1.200\u00a0kWp" : "1,200\u00a0kWp"),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "1.000\u00a0kW" : "1,000\u00a0kW").first(),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr ? "İnverter çıkışındaki üretim" : "Inverter output",
            ),
        ).toBeVisible();
        await expect(page.locator("main")).not.toContainText(
            tr ? "henüz tahmin" : "No forecast",
        );
        await expect(
            page.getByText(tr ? "Doğu tarafı · Eğim" : "East side · Tilt"),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "Batı tarafı · Eğim" : "West side · Tilt"),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Batarya veya başka üretim yok"
                    : "No battery or other generation",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "1 Ekim 2025" : "1 October 2025"),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr ? "Görevli tedarik şirketi" : "Incumbent supplier",
            ),
        ).toBeHidden();
        await expect(
            page.getByText(tr ? "Dağıtım" : "Distribution"),
        ).toBeHidden();

        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect.poll(() => calls.createdPayloads).toHaveLength(1);
        expect(calls.createdPayloads[0]?.dc_capacity_mw).toBe(1.2);
        expect(calls.createdPayloads[0]?.permitted_power_mw).toBe(1);

        // Pending plant page shows full read-only record (licence, seller row, share, locale coordinates), no refusal notice, and Complete the record with served-only line.
        await expect(
            page.getByText(tr ? "40,9°; 29,1°" : "40.9°, 29.1°"),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Lisanssız, enerjiyi önce kendi tesisi kullanıyor"
                    : "Unlicensed, its own site uses the energy first",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr ? "Görevli tedarik şirketi" : "Incumbent supplier",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "Doğu / batı payı" : "East / west share"),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", {
                name: tr ? "Kaydı tamamlayın" : "Complete the record",
            }),
        ).toHaveCount(0);
        await expect(
            page.getByText(
                tr
                    ? "Tahminler bunları beklemez."
                    : "Forecasts do not wait for them.",
            ),
        ).toHaveCount(0);
        await expect(
            page.getByText(
                tr
                    ? "Henüz üretim verisi yok. İnceleme sürerken üretim dosyanızı yükleyebilirsiniz."
                    : "No production data yet. You can upload your production file while the plant is under review.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("link", {
                name: tr ? "Üretim dosyası yükle" : "Upload production file",
            }),
        ).toBeVisible();
        await expect(page.getByText(fileLength(tr))).toBeVisible();
        await expect(page.getByText(waitsForHistory(tr))).toHaveCount(0);
    });

    test(`a power with two readings asks which one is meant, a device against feeding in or an unknown one, and Something else mount refusal (${language})`, async ({
        page,
    }) => {
        await setupRegistrationMock(page, { language });
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/");

        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("40.8");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("29.2");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Roof Dot Guard");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page.getByLabel(tr ? /^Güney$/ : /^South$/).check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjiyi önce kendi tesisi kullanıyor/
                    : /Unlicensed, its own site uses the energy first/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        const dcInput = page.getByLabel(
            tr ? "Panel gücü (DC)" : "Panel power (DC)",
        );
        const typed = tr ? "1.200" : "1,200";
        await dcInput.fill(typed);
        await page
            .getByLabel(tr ? "Güç girin (kW)" : "Enter power (kW)")
            .check();
        await page
            .getByLabel(
                tr
                    ? "Bağlantı anlaşmasındaki güç (kW)"
                    : "Power in the connection agreement (kW)",
            )
            .fill("1000");
        await page
            .locator('input[name="zero_export_device"][value="yes"]')
            .check();
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect(
            page.getByText(
                tr
                    ? "1.200 içindeki noktayı kontrol edin: 1200 kWp için noktayı kaldırın ya da 1,2 kWp olarak onaylayın."
                    : "Check the comma in 1,200: remove it for 1200 kWp, or confirm 1.2 kWp.",
            ),
        ).toBeVisible();
        await expect(dcInput).toBeFocused();
        await page
            .getByRole("button", {
                name: tr ? "1,2 kWp kullan" : "Use 1.2 kWp",
            })
            .click();
        await expect(dcInput).toHaveValue(tr ? "1,2" : "1.2");
        await expect(dcInput).toBeFocused();
        await dcInput.fill(typed);
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByRole("button", {
                name: tr ? "1200 kWp kullan" : "Use 1200 kWp",
            })
            .click();
        await expect(dcInput).toHaveValue("1200");
        await dcInput.fill("1.200.000");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect(
            page.getByText(
                tr
                    ? "1.200.000 içindeki noktaları kaldırın (1200000 yazın)."
                    : "Remove the dots from 1.200.000 (write 1200000).",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr ? "0'dan büyük bir değer girin." : "Enter a value above 0.",
            ),
        ).toHaveCount(0);

        await dcInput.fill("1200");
        await page.getByLabel("MW / MWp").check();
        await expect(dcInput).toHaveValue("1200");
        await page.getByLabel("kW / kWp").check();
        await expect(dcInput).toHaveValue("1200");

        // (b) A device that lets nothing out records 0 MW and does NOT list export_limit under Missing details.
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect(
            page.getByText(tr ? "Adım 5/5" : "Step 5 of 5"),
        ).toBeVisible();
        await expect(page.locator("main")).not.toContainText(
            tr
                ? "Şebekeye veriş sınırı — Ayarlar → Teknik bilgiler"
                : "Grid export limit — Settings → Technical details",
        );

        // (c) An unknown device is served: no refusal and nothing left to fill in.
        await page
            .getByRole("button", { name: tr ? "Geri" : "Back", exact: true })
            .click();
        await page
            .locator('input[name="zero_export_device"][value="not_sure"]')
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect(
            page.getByText(tr ? "Adım 5/5" : "Step 5 of 5"),
        ).toBeVisible();
        await expect(page.locator("main")).not.toContainText(
            tr ? "Şebekeye veriş sınırı" : "Grid export limit",
        );

        // (d) Something else mount shows plain refusal on Review and pending page, omitting "Forecasts do not wait for them."
        await page
            .getByRole("button", { name: tr ? "Geri" : "Back", exact: true })
            .click();
        await page
            .getByRole("button", { name: tr ? "Geri" : "Back", exact: true })
            .click();
        await page
            .getByRole("button", { name: tr ? "Geri" : "Back", exact: true })
            .click();
        await page.getByLabel(tr ? /Başka/ : /Something else/).check();
        await page
            .getByLabel(
                tr
                    ? "Panellerin nasıl kurulu olduğunu bir cümleyle yazın."
                    : "Describe in one sentence how the panels are mounted.",
            )
            .fill("Floating bifacial array");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect(
            page.getByText(
                tr
                    ? "Bu kurulum şekli için tahmin yapılmıyor; açıklamanızı Pyracast inceler."
                    : "No forecast is made for this mounting; Pyracast reviews your description.",
            ),
        ).toBeVisible();
        // V1: Review footer does NOT contradict a non-forecast notice.
        await expect(page.getByText(waitsForHistory(tr))).toHaveCount(0);
        await expect(page.getByText(fileLength(tr))).toHaveCount(0);
        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect(
            page.getByText(
                tr
                    ? "Bu kurulum şekli için tahmin yapılmıyor; açıklamanızı Pyracast inceler."
                    : "No forecast is made for this mounting; Pyracast reviews your description.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Tahminler bunları beklemez."
                    : "Forecasts do not wait for them.",
            ),
        ).toHaveCount(0);
    });
}

test("Review preview gating, compass-word direction correction, tilt override and direction-change override clearing", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    let previewFail = true;
    await page.route("**/api/tenants/1/sites/preview/", (route) => {
        const body = route.request().postDataJSON() as PreviewPayload;
        calls.previews.push(body);
        if (previewFail) {
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Preview temporarily unavailable."),
            });
        }
        return route.fulfill({ json: buildMockPreview(body) });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("32.5");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Review Overrides");
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^Several directions$/).check();
    await page.getByRole("button", { name: "Continue" }).click();

    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel("Panel power (DC)").fill("500");
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("400");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    // Preview error keeps Send disabled and offers Try again.
    const send = page.getByRole("button", { name: "Send for approval" });
    await expect(send).toBeDisabled();
    await expect(page.locator("main").getByRole("alert")).toContainText(
        "Preview temporarily unavailable.",
    );

    previewFail = false;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(send).toBeEnabled();

    // V1/V2: Several-directions notice asks for main direction or explains waiting for Pyracast, and Set direction focuses the select.
    await expect(
        page.getByText(
            "This plant faces several directions. Choose the main direction below so forecasts do not wait for it. If you send as-is, forecasts wait until you write to Pyracast with the direction.",
        ),
    ).toBeVisible();
    await page.getByRole("button", { name: "Set direction" }).click();
    await expect(
        page.locator('select[name="override_direction"]'),
    ).toBeFocused();
    await page.getByRole("button", { name: "Cancel: Direction" }).click();

    // Edit assumed direction with 8 compass words (no degree input!) and tilt with degree input.
    await page.getByRole("button", { name: /Change.*tilt/i }).click();
    await expect(page.locator('input[name="override_tilt"]')).toBeFocused();
    await page.locator('input[name="override_tilt"]').fill("18");
    await page.getByRole("button", { name: "Save", exact: true }).click();

    await page.getByRole("button", { name: /Change.*direction/i }).click();
    await expect(page.locator('input[name="override_azimuth"]')).toHaveCount(0);
    await page
        .locator('select[name="override_direction"]')
        .selectOption("south_east");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    // V11: Your answers updates to show the corrected direction instead of Several directions.
    await expect(page.getByText("On a roof · South-east")).toBeVisible();

    const lastPreview = calls.previews.at(-1);
    expect(lastPreview?.array_overrides).toEqual([
        { position: 1, tilt: 18, azimuth: 135 },
    ]);

    // Switching direction on Screen 2 clears array_overrides; submitting undeclared direction shows Pyracast support action and assumed direction mark on Pending page.
    await page
        .getByRole("button", { name: /Change.*How is the plant built/i })
        .click();
    await page.getByLabel(/^Not sure$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    const afterSwitch = calls.previews.at(-1);
    expect(afterSwitch?.array_overrides ?? []).toEqual([]);
    await send.click();
    await expect(
        page.getByText(
            "Write to Pyracast (info@pyracast.app) with the direction your panels face.",
        ),
    ).toBeVisible();
    const pendingMountRow = page
        .locator(".pending-plant-summary .review-row")
        .filter({
            has: page.locator("dt", {
                hasText: /^How is the plant built\?$/,
            }),
        });
    await expect(pendingMountRow).toContainText("Direction not known yet");
    await expect(pendingMountRow).not.toContainText(/south/i);
});

test("draft survives reload, clears on Start over and sign-out, and never writes during a support visit", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("32.5");
    await page.getByLabel("Plant name", { exact: true }).fill("Draft Plant");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();

    // Reload shows resume banner with Discard + Undo, and Continue restores answers.
    await page.reload();
    await expect(
        page.getByText("You started adding a plant: Draft Plant."),
    ).toBeVisible();
    await page.getByRole("button", { name: "Discard" }).click();
    await expect(page.getByText("Answers cleared.")).toBeVisible();
    await page.getByRole("button", { name: "Undo" }).click();
    await expect(
        page.getByText("You started adding a plant: Draft Plant."),
    ).toBeVisible();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Step 3 of 5")).toBeVisible();

    // Start over clears localStorage immediately and offers Undo.
    await page.getByRole("button", { name: "Start over" }).click();
    const keysAfterReset = await page.evaluate(() =>
        Object.keys(window.localStorage).filter((k) =>
            k.startsWith("pyracast.plantDraft."),
        ),
    );
    expect(keysAfterReset).toEqual([]);
    await expect(page.getByText("Answers cleared.")).toBeVisible();
    await page.getByRole("button", { name: "Undo" }).click();
    await expect(page.getByText("Step 3 of 5")).toBeVisible();
    await page.getByRole("button", { name: "Start over" }).click();

    // Support visit writes zero plantDraft keys.
    await setupRegistrationMock(page, { supportVisit: true });
    await page.goto("/app/w/1/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("32.5");
    await page.getByLabel("Plant name", { exact: true }).fill("Visit Plant");
    const visitKeys = await page.evaluate(() =>
        Object.keys(window.localStorage).filter((k) =>
            k.startsWith("pyracast.plantDraft."),
        ),
    );
    expect(visitKeys).toEqual([]);
});

test("refused field opens its step, failed send keeps answers, and stored site enters at Mount with name first", async ({
    page,
}) => {
    const storedRegion = {
        ...region,
        id: 13,
        name: "Stored Ridge",
        status: "pending",
        plant: null,
        reminder: null,
        attention: "setup_incomplete",
        edit_blocked_reason: null,
    };
    await setupRegistrationMock(page, { initialSites: [storedRegion] });
    let failSend: "refuse" | "network" | null = "refuse";
    const storedPosts: PreviewPayload[] = [];
    await page.route("**/api/tenants/1/regions/13/plants/", (route) => {
        if (failSend === "refuse") {
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "invalid_request",
                    "Check the highlighted values.",
                    { fields: { dc_capacity_mw: "Panel power is too small." } },
                ),
            });
        }
        if (failSend === "network") {
            return route.abort("failed");
        }
        const body = route.request().postDataJSON() as PreviewPayload;
        storedPosts.push(body);
        return route.fulfill({
            status: 201,
            json: buildCreatedSite(
                { ...body, latitude: 38.5, longitude: 32.5 },
                13,
                91,
            ).plant,
        });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/w/1/plants/13/");
    await expect(page.getByText("Step 1 of 4")).toBeVisible();
    await expect(page.getByLabel("Plant name", { exact: true })).toHaveValue(
        "Stored Ridge",
    );

    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("5");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("4");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    // Server 400 refusing dc_capacity_mw opens Size (Step 3 of 4) and shows the field error.
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page.getByText("Step 3 of 4")).toBeVisible();
    await expect(page.getByText("Panel power is too small.")).toBeVisible();

    // Network failure keeps answers and allows retry.
    failSend = "network";
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page.locator("main").getByRole("alert")).toBeVisible();

    failSend = null;
    await page.getByRole("button", { name: "Send for approval" }).click();
    expect(storedPosts).toHaveLength(1);
    expect(storedPosts[0]?.name).toBe("Stored Ridge");
});

test("keyboard-only full flow, 320 px reflow, 200 % text resize, 44 px targets and zero axe violations", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.setViewportSize({ width: 320, height: 700 });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();

    const checkReflowAndA11y = async () => {
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(320);
        expect(await accessibilityViolations(page)).toEqual([]);
        const sheet = await page.evaluateHandle(() => {
            const style = new CSSStyleSheet();
            style.replaceSync("html { font-size: 200% !important; }");
            document.adoptedStyleSheets = [
                ...document.adoptedStyleSheets,
                style,
            ];
            return style;
        });
        try {
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(320);
        } finally {
            await page.evaluate((adopted) => {
                document.adoptedStyleSheets =
                    document.adoptedStyleSheets.filter(
                        (item) => item !== adopted,
                    );
            }, sheet);
            await sheet.dispose();
        }
    };

    // Screen 1
    await checkReflowAndA11y();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("32.5");
    await page.getByLabel("Plant name", { exact: true }).fill("A11y Solar");
    await page.getByRole("button", { name: "Continue" }).click();

    // Screen 2: heading receives focus, cards >= 44 px, keyboard arrow selection.
    await expect(
        page.getByRole("heading", { name: "How is the plant built?" }),
    ).toBeFocused();
    const cardHeight = await page
        .locator(".choice-card")
        .first()
        .evaluate((el) => el.getBoundingClientRect().height);
    expect(cardHeight).toBeGreaterThanOrEqual(44);
    await checkReflowAndA11y();
    await page.locator('input[name="mount_card"]').first().focus();
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowDown");
    await expect(
        page.locator('input[name="mount_card"][value="tracker"]'),
    ).toBeChecked();
    await page.getByRole("button", { name: "Continue" }).click();

    // Screen 3
    await expect(
        page.getByRole("heading", {
            name: "Does the plant hold a generation licence?",
        }),
    ).toBeFocused();
    await checkReflowAndA11y();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();

    // Screen 4
    await expect(
        page.getByRole("heading", { name: "How big is the plant?" }),
    ).toBeFocused();
    await checkReflowAndA11y();
    await page.getByLabel("Panel power (DC)").fill("10");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("8");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    // Screen 5
    await expect(
        page.getByRole("heading", { name: "Check and send" }),
    ).toBeFocused();
    await expect(page.locator(".review-summary .assumed-badge")).toHaveCount(0);
    await checkReflowAndA11y();
});

test("V1, V3, V7, V8, V11: honest several-directions notice, inline refresh keeps details open and restores focus, export-limit review link, capitalised direction and distinct editor cancel", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    let delayNextPreview = false;
    let failNextPreview = false;
    let releasePreview!: () => void;
    let previewHeld!: () => void;
    await page.route("**/api/tenants/1/sites/preview/", async (route) => {
        const body = route.request().postDataJSON() as PreviewPayload;
        calls.previews.push(body);
        if (delayNextPreview) {
            delayNextPreview = false;
            const gate = new Promise<void>((resolve) => {
                releasePreview = resolve;
            });
            previewHeld();
            await gate;
        }
        if (failNextPreview) {
            failNextPreview = false;
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Temporary preview error."),
            });
        }
        return route.fulfill({ json: buildMockPreview(body) });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("32.5");
    await page.getByLabel("Plant name", { exact: true }).fill("Review Polish");
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^Several directions$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel("Panel power (DC)").fill("500");
    await page.getByLabel("Not sure").check();
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    // V1: honest notice explaining forecasts wait until you write to Pyracast.
    await expect(
        page.getByText(
            "This plant faces several directions. Choose the main direction below so forecasts do not wait for it. If you send as-is, forecasts wait until you write to Pyracast with the direction.",
        ),
    ).toBeVisible();

    // V7: unknown export limit on Review links straight to Step 4 field without sending user to Settings.
    const agreementNotice =
        "No forecasts until we know the power in the connection agreement (grid export limit).";
    await expect(page.getByText(agreementNotice)).toBeVisible();
    await page
        .locator(".review-notice-row")
        .filter({
            hasText: agreementNotice,
        })
        .getByRole("button", { name: /Change/ })
        .click();
    await expect(page.getByText("Step 4 of 5")).toBeVisible();
    await expect(
        page.locator('input[name="permitted_power_mode"]:checked'),
    ).toBeFocused();
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("400");
    await page.getByRole("button", { name: "Continue" }).click();

    // Undeclared direction appears under "Missing details" instead of assumed "South" under "Values we filled in for you".
    await expect(
        page.getByText(
            "The panels face several directions. The main direction is not known yet.",
        ),
    ).toBeVisible();
    await expect(
        page.locator(".review-block").filter({
            has: page.getByRole("heading", {
                name: "Values we filled in for you",
            }),
        }),
    ).not.toContainText(/south/i);

    // V11: inline editor Cancel button has a distinct accessible name including the field.
    const tiltChange = page.getByRole("button", { name: "Change: Tilt" });
    await tiltChange.click();
    const cancelTilt = page.getByRole("button", { name: "Cancel: Tilt" });
    await expect(cancelTilt).toBeVisible();
    await cancelTilt.click();
    await expect(tiltChange).toBeFocused();

    // V3: saving tilt while preview reloads keeps "Values we filled in for you" and open Technical assumptions mounted,
    // shows "Updating…", returns focus to Change: Tilt, and shows inline error next to the row on failure.
    const details = page.locator("details.review-technical-details");
    await details.locator("summary").click();
    await expect(details).toHaveAttribute("open", "");

    const heldPromise = new Promise<void>((resolve) => {
        previewHeld = resolve;
    });
    delayNextPreview = true;
    await tiltChange.click();
    await page.locator('input[name="override_tilt"]').fill("15");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await heldPromise;
    await expect(page.getByText("Updating…")).toBeVisible();
    await expect(details).toHaveAttribute("open", "");
    await expect(tiltChange).toBeFocused();
    await expect(
        page.getByRole("button", { name: "Send for approval" }),
    ).toBeDisabled();
    releasePreview();
    await expect(page.getByText("Updating…")).toHaveCount(0);
    await expect(details).toHaveAttribute("open", "");

    failNextPreview = true;
    await tiltChange.click();
    await page.locator('input[name="override_tilt"]').fill("20");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    const tiltRow = page
        .locator(".review-row")
        .filter({ has: page.locator("dt", { hasText: /^Tilt$/ }) });
    await expect(tiltRow).toContainText("20°");
    await expect(tiltRow.getByRole("alert")).toContainText(
        "Temporary preview error. Your change is kept.",
    );
    await tiltRow.getByRole("button", { name: "Try again" }).click();
    await expect(tiltRow.getByRole("alert")).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Send for approval" }),
    ).toBeEnabled();
});

test("pending page distinguishes the agreement from the assumed inverter and meter point", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.setViewportSize({ width: 1280, height: 844 });

    // 1. Unlicensed own-site plant: V2 + V8 badge consistency on Pending page.
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("40.9");
    await page.getByLabel("Longitude (°)").fill("29.1");
    await page.getByLabel("Plant name", { exact: true }).fill("Own Site Badge");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, its own site uses the energy first/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("1200");
    await page.getByLabel("Enter power (kW)").check();
    await page
        .getByLabel("Power in the connection agreement (kW)")
        .fill("1000");
    await page.locator('input[name="zero_export_device"][value="no"]').check();
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    await expect(
        page.getByRole("heading", { level: 1, name: "Own Site Badge" }),
    ).toBeVisible();

    const agreementRow = page
        .locator(".pending-plant-summary .review-row")
        .filter({
            has: page.locator("dt", {
                hasText: /^Power in the connection agreement$/,
            }),
        });
    await expect(agreementRow).toContainText("1,000\u00a0kW");
    await expect(agreementRow).not.toContainText("AC");
    await expect(agreementRow.locator(".assumed-badge")).toHaveCount(0);

    const inverterRow = page
        .locator(".pending-plant-summary .review-row")
        .filter({
            has: page.locator("dt", { hasText: /^Inverter capacity$/ }),
        });
    await expect(inverterRow).toContainText("1,000\u00a0kW AC");
    await expect(inverterRow.locator(".assumed-badge")).toHaveText("Assumed");

    const meterRow = page.locator(".pending-plant-summary .review-row").filter({
        has: page.locator("dt", { hasText: /^Meter point$/ }),
    });
    await expect(meterRow).toContainText("Inverter output");
    await expect(meterRow.locator(".assumed-badge")).toHaveText("Assumed");

    // V8: no inline "(assumed)" text on PendingPlantSummary; uses .assumed-badge everywhere.
    await expect(page.locator(".pending-plant-summary")).not.toContainText(
        "(assumed)",
    );
});

test("a missing market code has one Add action after sending", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("39.1");
    await page.getByLabel("Longitude (°)").fill("33.1");
    await page.getByLabel("Plant name", { exact: true }).fill("Licensed NoEIC");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/^Licensed/).check();
    await page.getByLabel(/The plant's own company/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("10");
    await page.getByLabel("Enter power (MW)").check();
    await page.getByLabel("Licensed power (MW)").fill("8");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    await expect(
        page.getByRole("heading", { level: 1, name: "Licensed NoEIC" }),
    ).toBeVisible();

    await expect(
        page
            .locator(".pending-plant-summary")
            .getByText("No production data yet. Add the EIC code."),
    ).toBeVisible();
    await expect(page.getByText("Forecasts do not wait for them.")).toHaveCount(
        0,
    );

    await expect(
        page.getByRole("button", { name: "Add: EIC code" }),
    ).toHaveText("Add");
});

test("a stored power with two readings returns to its step and sends the one chosen", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("39.1");
    await page.getByLabel("Longitude (°)").fill("33.1");
    await page.getByLabel("Plant name", { exact: true }).fill("Two Readings");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/^Licensed/).check();
    await page.getByLabel(/The plant's own company/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    const panels = page.getByLabel("Panel power (DC)");
    await panels.fill("1,300.5");
    await page.getByLabel("Enter power (MW)").check();
    const licence = page.getByLabel("Licensed power (MW)");
    await licence.fill("1.1");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Step 5 of 5")).toBeVisible();
    await expect(page.getByText("1,300.5\u00a0MWp")).toBeVisible();

    await page.evaluate(() => {
        for (const [key, text] of Object.entries(localStorage))
            if (key.startsWith("pyracast.plantDraft."))
                localStorage.setItem(
                    key,
                    String(text)
                        .replace('"1,300.5"', '"1.3"')
                        .replace('"1.1"', '"1,125"'),
                );
    });
    await page.reload();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Step 4 of 5")).toBeVisible();
    await expect(
        page.getByText(
            "Check the comma in 1,125: remove it for 1125 MW, or confirm 1.125 MW.",
        ),
    ).toBeVisible();
    await expect(licence).toBeFocused();
    await page.getByRole("button", { name: "Use 1.125 MW" }).click();
    await expect(licence).toHaveValue("1.125");
    await expect(licence).toBeFocused();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect.poll(() => calls.createdPayloads.length).toBe(1);
    expect(calls.createdPayloads[0]).toMatchObject({
        dc_capacity_mw: 1.3,
        permitted_power_mw: 1.125,
    });
});

test("pending mounting and power refusals both identify their date", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("37.4");
    await page.getByLabel("Longitude (°)").fill("30.4");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Other And Unknown Limit");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/Something else/).check();
    await page
        .getByLabel("Describe in one sentence how the panels are mounted.")
        .fill("Dual-axis pole");
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("5");
    await page.getByLabel("Not sure").check();
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    await expect(
        page.getByRole("heading", {
            level: 1,
            name: "Other And Unknown Limit",
        }),
    ).toBeVisible();

    await expect(
        page.getByText(
            "From 1 October 2025: No forecast is made for this mounting; Pyracast reviews your description.",
        ),
    ).toBeVisible();
    await expect(
        page.getByText(
            "From 1 October 2025: No forecasts until you enter the power in the connection agreement (grid export limit).",
        ),
    ).toBeVisible();
});

test("wizard validation, warnings, east-west share override, preview 400 jump, seller-other, equipment summaries, and pending settings links", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    let preview400 = false;
    let customAxis: number | null = null;
    await page.route("**/api/tenants/1/sites/preview/", (route) => {
        const body = route.request().postDataJSON() as PreviewPayload;
        calls.previews.push(body);
        if (preview400) {
            preview400 = false;
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "invalid_request",
                    "Check the highlighted values.",
                    {
                        fields: {
                            production_start: "Choose today or an earlier day.",
                        },
                    },
                ),
            });
        }
        const res = buildMockPreview(body);
        const warnings: string[] = [];
        if (
            body.dc_capacity_mw >
            (body.licence_choice === "licensed" ? 1000 : 25)
        )
            warnings.push("dc_capacity_high");
        if (
            body.permitted_power_mw != null &&
            body.permitted_power_mw > body.dc_capacity_mw
        ) {
            warnings.push("permitted_above_panels");
        }
        if (customAxis !== null && res.arrays[0]) {
            res.arrays[0] = {
                ...res.arrays[0],
                axis_azimuth: customAxis,
            } as (typeof res.arrays)[number];
        }
        return route.fulfill({ json: { ...res, warnings } });
    });

    await page.setViewportSize({ width: 1280, height: 844 });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();

    // Step 1 empty validation.
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Enter the plant name.")).toBeVisible();
    await page.getByLabel("Latitude (°)").fill("39.5");
    await page.getByLabel("Longitude (°)").fill("33.5");
    await page.getByLabel("Plant name", { exact: true }).fill("Coverage Plant");
    await page.getByRole("button", { name: "Continue" }).click();

    // Step 2 validation: missing mount, missing direction, blank mount_other.
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Choose one.")).toBeVisible();
    await page.getByLabel(/On a roof/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Choose one.")).toBeVisible();
    await page.getByLabel(/Something else/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Write one sentence.")).toBeVisible();
    await expect(
        page.getByText(
            "No forecast is made for this mounting; Pyracast reviews your description.",
        ),
    ).toBeVisible();

    await page.getByLabel(/On land, fixed/).check();
    await page.getByLabel(/East and west \(both\)/).check();
    await page.getByRole("button", { name: "Continue" }).click();

    // Step 3 validation: missing licence, missing seller, blank seller_other, bad EIC.
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Choose one.")).toBeVisible();
    await page.getByLabel(/^Licensed/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Choose one.")).toBeVisible();
    await page.getByLabel(/^Other$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Write one sentence.")).toBeVisible();
    await page
        .getByLabel("Describe in one sentence who sells the energy.")
        .fill("Partner Energy");
    const eicInput = page.locator('input[name="eic"]');
    await eicInput.fill("40W!");
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(
        page.getByText("Use only letters A-Z, digits or hyphens."),
    ).toBeVisible();
    await eicInput.fill("40W123");
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Enter 16 characters.")).toBeVisible();
    await eicInput.fill("40W0000000000014");
    await page.getByRole("button", { name: "Continue" }).click();

    // Step 4 validation and warnings.
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Enter a value above 0.")).toBeVisible();
    await expect(page.getByText("Choose one.")).toBeVisible();
    await expect(
        page.getByText("Choose the production start date."),
    ).toBeVisible();
    await page.getByLabel("Panel power (DC)").fill("1500");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("2000");
    await expect(
        page.getByText(
            "Very high for a licensed plant: did you mix up kW and MW?",
        ),
    ).toBeVisible();
    await expect(
        page.getByText(
            "The power in the licence is above the panel power. Check both values.",
        ),
    ).toBeVisible();
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2099-01-01");
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(
        page.getByText("Choose today or an earlier day."),
    ).toBeVisible();
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByLabel(/^Both$/).check();

    // Preview 400 field refusal jumps back to Step 4.
    preview400 = true;
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Step 4 of 5")).toBeVisible();
    await expect(
        page.getByText("Choose today or an earlier day."),
    ).toBeVisible();
    await page.getByRole("button", { name: "Continue" }).click();

    // Review: warnings, seller_other, EIC, invalid tilt, invalid/valid east-west share override.
    await expect(
        page.getByText(
            "Very high for a licensed plant: did you mix up kW and MW?",
        ),
    ).toBeVisible();
    await expect(
        page.getByText(
            "The power in the licence is above the panel power. Check both values.",
        ),
    ).toBeVisible();
    await expect(page.getByText(/Other \(Partner Energy\)/)).toBeVisible();
    await expect(page.getByText(/40W0000000000014/)).toBeVisible();

    await page
        .getByRole("button", { name: /Change.*East side · Tilt/i })
        .click();
    await page.locator('input[name="override_tilt"]').fill("95");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Enter a tilt angle from 0 to 90."),
    ).toBeVisible();
    await page
        .getByRole("button", { name: /Cancel.*East side · Tilt/i })
        .click();

    const shareChange = page.getByRole("button", {
        name: "Change: East / west share",
    });
    await shareChange.click();
    await page.locator('input[name="override_share"]').fill("0");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Enter a percentage between 1 and 99."),
    ).toBeVisible();
    await page
        .getByRole("button", { name: "Cancel: East / west share" })
        .click();
    await expect(shareChange).toBeFocused();

    await shareChange.click();
    await page.locator('input[name="override_share"]').fill("60");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("60% / 40%")).toBeVisible();

    // Switch to tracker with non-0/180 axis and own-site-first with Not sure power to cover trackerAxisFromNorth and notKnown.inverter_capacity.
    await page
        .getByRole("button", { name: "Change: How is the plant built?" })
        .click();
    customAxis = 90;
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.locator("details.review-technical-details summary").click();
    await expect(page.getByText("Axis: 90° from north")).toBeVisible();
    customAxis = null;

    await page
        .getByRole("button", {
            name: "Change: Does the plant hold a generation licence?",
        })
        .click();
    await page
        .getByLabel(/Unlicensed, its own site uses the energy first/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    // The device question left open on Size.
    await page
        .locator('input[name="permitted_power_mode"][value="not_sure"]')
        .check();
    await expect(
        page.getByText(
            "No forecasts until we know the inverter capacity; you can enter it before sending.",
        ),
    ).toBeVisible();
    await page.getByLabel(/^A battery$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("Choose one.")).toBeVisible();
    await page.locator('input[name="zero_export_device"][value="yes"]').check();
    await expect(
        page.getByText(
            "No forecast is made when a device stops energy going to the grid.",
        ),
    ).toBeVisible();
    await page
        .locator('input[name="zero_export_device"][value="not_sure"]')
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(
        page.getByText(
            "No forecasts until we know the inverter capacity; you can enter it before sending.",
        ),
    ).toBeVisible();

    // Submit and exercise PendingPlantSummary missing-fact Add navigation to Technical details.
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(
        page.getByText(
            "Enter the inverter capacity in Settings → Technical details to get forecasts.",
        ),
    ).toBeVisible();
    await expect(page.getByText("A battery")).toBeVisible();
    await page
        .getByRole("button", {
            name: "Add: Inverter capacity",
        })
        .click();
    await expect(page).toHaveURL(/\/settings\/\?view=configuration$/);
});

for (const lang of ["en", "tr"] as const) {
    const tr = lang === "tr";
    const width = tr ? 1280 : 390;

    test(`creating a plant scrolls to top, focuses heading, announces submission and shows forecast start (${lang}, ${width}px)`, async ({
        page,
    }) => {
        await setupRegistrationMock(page, { language: lang });
        await page.setViewportSize({ width, height: 844 });
        await page.goto("/app/");

        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("39.5");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("33.5");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Top Landing Plant");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page.getByLabel(tr ? /^Güney$/ : /^South$/).check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjiyi önce kendi tesisi kullanıyor/
                    : /Unlicensed, its own site uses the energy first/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("500");
        await page
            .getByLabel(tr ? "Güç girin (kW)" : "Enter power (kW)")
            .check();
        await page.locator('input[name="permitted_power_text"]').fill("400");
        await page
            .locator('input[name="zero_export_device"][value="no"]')
            .check();
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        const send = page.getByRole("button", {
            name: tr ? "Onaya gönder" : "Send for approval",
        });
        await expect(send).toBeEnabled();
        await expect(page.getByText(fileLength(tr))).toBeVisible();
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= innerWidth,
            ),
        ).toBe(true);
        await send.scrollIntoViewIfNeeded();
        expect(await page.evaluate(() => window.scrollY)).toBeGreaterThan(0);

        await send.click();
        await expect(
            page.locator(".plant-identity .tag", {
                hasText: tr ? "İncelemede" : "In review",
            }),
        ).toBeVisible();

        expect(await page.evaluate(() => window.scrollY)).toBe(0);
        await expect(
            page.getByRole("heading", { level: 1, name: "Top Landing Plant" }),
        ).toBeFocused();
        await expect(page.locator("[data-live-region]")).toContainText(
            tr ? "Onaya gönderildi." : "Sent for approval.",
        );
        await expect(
            page.getByText(
                tr
                    ? "Henüz üretim verisi yok. İnceleme sürerken üretim dosyanızı yükleyebilirsiniz."
                    : "No production data yet. You can upload your production file while the plant is under review.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("link", {
                name: tr ? "Üretim dosyası yükle" : "Upload production file",
            }),
        ).toBeVisible();
    });
}

test("undeclared direction shows not known yet instead of assumed South on review and pending pages", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");

    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("32.5");
    await page.getByLabel("Plant name", { exact: true }).fill("Multi Face");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^Several directions$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("500");
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("400");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    const assumedSection = page.locator(".review-block").filter({
        has: page.getByRole("heading", { name: "Values we filled in for you" }),
    });
    await expect(assumedSection).not.toContainText("South");
    await expect(
        assumedSection.locator("dt", { hasText: /^Direction$/ }),
    ).toHaveCount(0);

    const notKnownSection = page.locator(".review-block").filter({
        has: page.getByRole("heading", { name: "Missing details" }),
    });
    await expect(notKnownSection).toContainText(
        "The panels face several directions. The main direction is not known yet.",
    );
    await page.getByRole("button", { name: "Set direction" }).click();
    await expect(
        page.locator('select[name="override_direction"]'),
    ).toBeFocused();
    await page.getByRole("button", { name: "Cancel: Direction" }).click();
    await expect(
        page.getByRole("button", { name: "Change: Direction" }),
    ).toBeFocused();

    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    await expect(
        page.getByRole("heading", { level: 1, name: "Multi Face" }),
    ).toBeVisible();
    const mountRow = page.locator(".pending-plant-summary .review-row").filter({
        has: page.locator("dt", {
            hasText: /^How is the plant built\?$/,
        }),
    });
    await expect(mountRow).toContainText("Direction not known yet");
    await expect(mountRow).not.toContainText(/south/i);
    await expect(
        page.getByText(
            "The first forecast needs at least 7 days of market meter readings; past days count too.",
        ),
    ).toHaveCount(0);
    await page.reload();
    await expect(mountRow).toContainText("Direction not known yet");
    await expect(mountRow).not.toContainText(/south/i);
});

test("unknown agreement or licence power names the administrator's question once on review and pending pages", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");

    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.6");
    await page.getByLabel("Longitude (°)").fill("32.6");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Unknown Agreement");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("5");
    await page.getByLabel("Not sure").check();
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(
        page.getByText(
            "No forecasts until we know the power in the connection agreement (grid export limit).",
        ),
    ).toBeVisible();
    await expect(page.locator(".review-not-known-list")).toHaveCount(0);

    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(
        page.getByText(
            "No forecasts until you enter the power in the connection agreement (grid export limit).",
        ),
    ).toBeVisible();
    await expect(
        page.locator(".pending-plant-summary .review-not-known-list"),
    ).toHaveCount(0);
});

test("failed inline override refresh keeps the entered value on the row and explains it is kept", async ({
    page,
}) => {
    let failRefresh = false;
    await setupRegistrationMock(page);
    await page.route("**/api/tenants/1/sites/preview/", (route) => {
        const body = route.request().postDataJSON() as PreviewPayload;
        if (failRefresh) {
            failRefresh = false;
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Something went wrong."),
            });
        }
        return route.fulfill({ json: buildMockPreview(body) });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.7");
    await page.getByLabel("Longitude (°)").fill("32.7");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Keep Entered Tilt");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("500");
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("400");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    failRefresh = true;
    await page.getByRole("button", { name: "Change: Tilt" }).click();
    await page.locator('input[name="override_tilt"]').fill("20");
    await page.getByRole("button", { name: "Save", exact: true }).click();

    const tiltRow = page
        .locator(".review-row")
        .filter({ has: page.locator("dt", { hasText: /^Tilt$/ }) });
    await expect(tiltRow).toContainText("20°");
    await expect(tiltRow).not.toContainText("10°");
    await expect(tiltRow.locator(".assumed-badge")).toHaveCount(0);
    await expect(tiltRow.getByRole("alert")).toHaveText(
        "Something went wrong. Your change is kept.",
    );

    await tiltRow.getByRole("button", { name: "Try again" }).click();
    await expect(tiltRow.getByRole("alert")).toHaveCount(0);
    await expect(tiltRow).toContainText("20°");
});

test("changing mount card from land to roof from Review keeps MW and sends megawatts", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");

    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.8");
    await page.getByLabel("Longitude (°)").fill("32.8");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Unit Lock Land First");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On land, fixed/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("14");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("12");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByText("14\u00a0MWp")).toBeVisible();
    await expect(page.getByText("12\u00a0MW", { exact: true })).toBeVisible();

    // Change Mount to Roof and send while still on the roof: unit stays MW and request holds 14 and 12 MW.
    await page
        .getByRole("button", { name: "Change: How is the plant built?" })
        .click();
    await page.getByLabel(/On a roof/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("14\u00a0MWp")).toBeVisible();
    await expect(page.getByText("12\u00a0MW", { exact: true })).toBeVisible();

    const send = page.getByRole("button", { name: "Send for approval" });
    await expect(send).toBeEnabled();
    await send.click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    await expect(
        page.getByRole("heading", { level: 1, name: "Unit Lock Land First" }),
    ).toBeVisible();
    await expect.poll(() => calls.createdPayloads).toHaveLength(1);
    expect(calls.createdPayloads[0]?.mount_card).toBe("roof");
    expect(calls.createdPayloads[0]?.dc_capacity_mw).toBe(14);
    expect(calls.createdPayloads[0]?.permitted_power_mw).toBe(12);
});

test("changing mount card from roof to tracker from Review keeps kW and sends megawatts", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");

    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.9");
    await page.getByLabel("Longitude (°)").fill("32.9");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Unit Lock Roof First");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("800");
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("600");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByText("800\u00a0kWp")).toBeVisible();
    await expect(page.getByText("600\u00a0kW", { exact: true })).toBeVisible();

    // Change Mount to Land (tracker): unit must stay kW and request holds 0.8 and 0.6 MW.
    await page
        .getByRole("button", { name: "Change: How is the plant built?" })
        .click();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("800\u00a0kWp")).toBeVisible();
    await expect(page.getByText("600\u00a0kW", { exact: true })).toBeVisible();

    const send = page.getByRole("button", { name: "Send for approval" });
    await expect(send).toBeEnabled();
    await send.click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    await expect(
        page.getByRole("heading", { level: 1, name: "Unit Lock Roof First" }),
    ).toBeVisible();
    await expect.poll(() => calls.createdPayloads).toHaveLength(1);
    expect(calls.createdPayloads[0]?.mount_card).toBe("tracker");
    expect(calls.createdPayloads[0]?.dc_capacity_mw).toBe(0.8);
    expect(calls.createdPayloads[0]?.permitted_power_mw).toBe(0.6);
});

test("reloading a draft after changing mount card from Review keeps the power unit and figures", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");

    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.8");
    await page.getByLabel("Longitude (°)").fill("32.8");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Unit Lock Restored Draft");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On land, fixed/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("14");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("12");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByText("14\u00a0MWp")).toBeVisible();
    await expect(page.getByText("12\u00a0MW", { exact: true })).toBeVisible();

    await page
        .getByRole("button", { name: "Change: How is the plant built?" })
        .click();
    await page.getByLabel(/On a roof/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("14\u00a0MWp")).toBeVisible();
    await expect(page.getByText("12\u00a0MW", { exact: true })).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Send for approval" }),
    ).toBeEnabled();

    // Reload restored draft: Review keeps MW and figures, and switching back to Land changes neither.
    await page.reload();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("14\u00a0MWp")).toBeVisible();
    await expect(page.getByText("12\u00a0MW", { exact: true })).toBeVisible();

    await page
        .getByRole("button", { name: "Change: How is the plant built?" })
        .click();
    await page.getByLabel(/On land, fixed/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("14\u00a0MWp")).toBeVisible();
    await expect(page.getByText("12\u00a0MW", { exact: true })).toBeVisible();
});

test("starting over resets power fields so choosing roof preselects kW again", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");

    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("39.0");
    await page.getByLabel("Longitude (°)").fill("33.0");
    await page.getByLabel("Plant name", { exact: true }).fill("Reset Check");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("5");
    await page.getByRole("button", { name: "Start over" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("39.0");
    await page.getByLabel("Longitude (°)").fill("33.0");
    await page.getByLabel("Plant name", { exact: true }).fill("After Reset");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByLabel("Enter power (kW)")).toBeVisible();
});

for (const lang of ["en", "tr"] as const) {
    const tr = lang === "tr";

    test(`own-site plant with unknown agreement power is asked for its inverter capacity (${lang})`, async ({
        page,
    }) => {
        await setupRegistrationMock(page, { language: lang });
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/");

        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("38.6");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("32.6");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Own Site Unknown");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page.getByLabel(tr ? /^Güney$/ : /^South$/).check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjiyi önce kendi tesisi kullanıyor/
                    : /Unlicensed, its own site uses the energy first/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("500");
        await page
            .locator('input[name="permitted_power_mode"][value="not_sure"]')
            .check();
        await page
            .locator('input[name="zero_export_device"][value="no"]')
            .check();
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await expect(
            page.getByText(
                tr
                    ? "İnverter gücü bilinmeden tahmin yapılamaz; onaya göndermeden önce girebilirsiniz."
                    : "No forecasts until we know the inverter capacity; you can enter it before sending.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Tahmin için Ayarlar → Teknik bilgiler bölümünden inverter gücünü girin."
                    : "Enter the inverter capacity in Settings → Technical details to get forecasts.",
            ),
        ).toHaveCount(0);
        await expect(page.locator(".review-not-known-list")).toHaveCount(0);

        await expect(
            page.getByText(
                tr
                    ? "Henüz üretim verisi yok. Üretim dosyasını, onaya gönderdikten hemen sonra yüklersiniz."
                    : "No production data yet. You upload the production file right after sending this for approval.",
            ),
        ).toBeVisible();
        // The notice opens the inverter capacity on the same step.
        await page
            .locator(".notice")
            .getByRole("button", {
                name: tr ? "Ekle: İnverter gücü" : "Add: Inverter capacity",
            })
            .click();
        await expect(
            page.locator('input[name="inverter_capacity"]'),
        ).toBeFocused();

        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect(
            page.getByText(
                tr
                    ? "Tahmin için Ayarlar → Teknik bilgiler bölümünden inverter gücünü girin."
                    : "Enter the inverter capacity in Settings → Technical details to get forecasts.",
            ),
        ).toBeVisible();
        await expect(
            page.locator(".pending-plant-summary .review-not-known-list"),
        ).toHaveCount(0);
    });
}

test("stored site arrival survives a slow POST overtaken by a background sites read", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    const existingSite = {
        ...region,
        id: 77,
        name: "Stored Site Race",
        status: "pending",
        plant: null,
        reminder: null,
    };
    const calls = await setupRegistrationMock(page, {
        initialSites: [existingSite],
    });
    const postGate: { release: (() => void) | null } = { release: null };
    await page.route("**/api/tenants/1/regions/77/plants/", async (route) => {
        const body = route.request().postDataJSON() as PreviewPayload;
        const created = buildCreatedSite(
            {
                ...body,
                latitude: existingSite.latitude,
                longitude: existingSite.longitude,
            },
            77,
            770,
        );
        // Server committed; background sites GET will now see the plant before POST responds.
        calls.storedSites.splice(0, calls.storedSites.length, created);
        await new Promise<void>((resolve) => {
            postGate.release = resolve;
        });
        return route.fulfill({ status: 201, json: created.plant });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/w/1/plants/77/");
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("10");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("8");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    const send = page.getByRole("button", { name: "Send for approval" });
    await expect(send).toBeEnabled();
    await send.scrollIntoViewIfNeeded();
    expect(await page.evaluate(() => window.scrollY)).toBeGreaterThan(0);

    await send.click();
    await expect.poll(() => postGate.release !== null).toBe(true);

    // Trigger background sites refresh while POST is still held.
    await page.clock.fastForward(3_000);
    await page.evaluate(() => {
        window.dispatchEvent(new Event("visibilitychange"));
    });

    await expect(
        page.locator(".plant-identity .tag", { hasText: "In review" }),
    ).toBeVisible();
    expect(await page.evaluate(() => window.scrollY)).toBe(0);
    await expect(
        page.getByRole("heading", { level: 1, name: "Stored Site Race" }),
    ).toBeFocused();
    await expect(page.locator("[data-live-region]")).toContainText(
        "Sent for approval.",
    );

    postGate.release?.();
});

test("new plant arrival survives a full-document navigation after a dismissed leave confirmation", async ({
    page,
}) => {
    // Support visit disables draft storage so useLeaveGuard registers beforeunload.
    await setupRegistrationMock(page, { supportVisit: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/w/1/");

    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("39.4");
    await page.getByLabel("Longitude (°)").fill("33.4");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Full Document Arrival");
    await page.getByRole("button", { name: "Continue" }).click();

    // Simulate a dismissed beforeunload confirmation so useNavigate takes location.assign.
    const prevented = await page.evaluate(() => {
        const event = new Event("beforeunload", { cancelable: true });
        window.dispatchEvent(event);
        return event.defaultPrevented;
    });
    expect(prevented).toBe(true);

    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("10");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("8");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    const send = page.getByRole("button", { name: "Send for approval" });
    await expect(send).toBeEnabled();
    await page.evaluate(() => {
        (window as unknown as Record<string, boolean>).__sameDocument = true;
    });
    await Promise.all([page.waitForURL(/\/plants\/\d+\//), send.click()]);
    await expect(
        page.locator(".plant-identity .tag", { hasText: "In review" }),
    ).toBeVisible();
    // Full document load cleared the window marker.
    expect(
        await page.evaluate(
            () => (window as unknown as Record<string, boolean>).__sameDocument,
        ),
    ).toBeUndefined();
    expect(await page.evaluate(() => window.scrollY)).toBe(0);
    await expect(
        page.getByRole("heading", { level: 1, name: "Full Document Arrival" }),
    ).toBeFocused();
    await expect(page.locator("[data-live-region]")).toContainText(
        "Sent for approval.",
    );

    // A subsequent reload does not replay the one-shot arrival announcement.
    await page.reload();
    await expect(
        page.locator(".plant-identity .tag", { hasText: "In review" }),
    ).toBeVisible();
    await expect(page.locator("[data-live-region]")).not.toContainText(
        "Sent for approval.",
    );
});

test("failed compass direction correction keeps entered direction across row, Set direction and Your answers through retry", async ({
    page,
}) => {
    let failRefresh = false;
    await setupRegistrationMock(page);
    await page.route("**/api/tenants/1/sites/preview/", (route) => {
        const body = route.request().postDataJSON() as PreviewPayload;
        if (failRefresh) {
            failRefresh = false;
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Something went wrong."),
            });
        }
        return route.fulfill({ json: buildMockPreview(body) });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.7");
    await page.getByLabel("Longitude (°)").fill("32.7");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Keep Entered Direction");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^Not sure$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("500");
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("400");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    const mountAnswerRow = page.locator(".review-row").filter({
        has: page.locator("dt", { hasText: /^How is the plant built\?$/ }),
    });

    // First failed compass correction: Not sure -> West.
    failRefresh = true;
    await page.getByRole("button", { name: "Set direction" }).click();
    await page
        .locator('select[name="override_direction"]')
        .selectOption("west");
    await page.getByRole("button", { name: "Save", exact: true }).click();

    const notKnownList = page.locator(".review-not-known-list");
    await expect(notKnownList).toContainText("West");
    await expect(mountAnswerRow).toContainText("West");
    await expect(notKnownList.getByRole("alert")).toHaveText(
        "Something went wrong. Your change is kept.",
    );

    // Reopening from "Set direction" selects the pending value ("west"), not the old azimuth.
    await page.getByRole("button", { name: "Set direction" }).click();
    await expect(page.locator('select[name="override_direction"]')).toHaveValue(
        "west",
    );
    await page.getByRole("button", { name: "Cancel: Direction" }).click();

    // Retry succeeds and moves West into Values we filled in for you.
    await notKnownList.getByRole("button", { name: "Try again" }).click();
    await expect(
        page.getByRole("button", { name: "Set direction" }),
    ).toHaveCount(0);
    await expect(mountAnswerRow).toContainText("West");

    // Second failed compass correction: West -> East.
    failRefresh = true;
    await page.getByRole("button", { name: "Change: Direction" }).click();
    await page
        .locator('select[name="override_direction"]')
        .selectOption("east");
    await page.getByRole("button", { name: "Save", exact: true }).click();

    const directionRow = page
        .locator(".review-row")
        .filter({ has: page.locator("dt", { hasText: /^Direction$/ }) });
    await expect(directionRow).toContainText("East");
    await expect(mountAnswerRow).toContainText("East");
    await directionRow.getByRole("button", { name: "Try again" }).click();
    await expect(directionRow.getByRole("alert")).toHaveCount(0);
    await expect(directionRow).toContainText("East");
    await expect(mountAnswerRow).toContainText("East");
});

test("abandoned arrival marker clears after failed refresh navigation and does not replay later", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    let failSitesGet = false;
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (route.request().method() === "GET") {
            if (failSitesGet) {
                return route.fulfill({
                    status: 500,
                    json: errorBody("server_error", "Sites unavailable."),
                });
            }
            return route.fulfill({ json: paged(calls.storedSites) });
        }
        const body = route.request().postDataJSON() as PreviewPayload;
        const created = buildCreatedSite(body, 42, 52);
        calls.storedSites.push(created);
        failSitesGet = true;
        return route.fulfill({ status: 201, json: created });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/w/1/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.6");
    await page.getByLabel("Longitude (°)").fill("32.6");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Abandoned Arrival");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("10");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("8");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page).toHaveURL(/\/app\/w\/1\/plants\/42\/forecast\/$/);
    await expect(
        page.getByRole("button", { name: "All plants" }),
    ).toBeVisible();
    await expect(page.getByText("Sites unavailable.")).toBeVisible();

    failSitesGet = false;
    await page.getByRole("button", { name: "All plants" }).click();
    await expect(page).toHaveURL(/\/app\/w\/1\/$/);
    const plantCard = page.getByRole("link", { name: /Abandoned Arrival/ });
    await expect(plantCard).toBeVisible();
    await plantCard.click();

    await expect(
        page.locator(".plant-identity .tag", { hasText: "In review" }),
    ).toBeVisible();
    await expect(page.locator("[data-live-region]")).not.toContainText(
        "Sent for approval.",
    );
    await expect(
        page.getByRole("heading", { level: 1, name: "Abandoned Arrival" }),
    ).not.toBeFocused();
});

test("armed arrival marker is discarded without announcing on a non-landing plant section", async ({
    page,
}) => {
    const existingPlant = buildCreatedSite(
        {
            name: "Settings Direct Plant",
            latitude: 39.2,
            longitude: 32.2,
            mount_card: "tracker",
            licence_choice: "unlicensed_all_grid",
            dc_capacity_mw: 10,
            permitted_power_mw: 8,
            production_start: "2025-10-01",
            site_equipment: "none",
        },
        11,
        21,
    );
    await setupRegistrationMock(page, { initialSites: [existingPlant] });
    await page.addInitScript(() => {
        if (!window.sessionStorage.getItem("__test_armed")) {
            window.sessionStorage.setItem("__test_armed", "1");
            window.sessionStorage.setItem("pyracast.arrival", "1:11");
        }
    });

    await page.goto("/app/w/1/plants/11/settings/");
    const heading = page.getByRole("heading", {
        level: 1,
        name: "Settings Direct Plant",
    });
    await expect(heading).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Settings" }),
    ).toHaveAttribute("aria-current", "page");

    expect(
        await page.evaluate(() =>
            window.sessionStorage.getItem("pyracast.arrival"),
        ),
    ).toBeNull();
    await expect(page.locator("[data-live-region]")).not.toContainText(
        "Sent for approval.",
    );
    await expect(page.locator("[data-live-region]")).not.toContainText(
        "Saved.",
    );
    await expect(heading).not.toBeFocused();
});

test("refused stored-site submission clears its arrival marker", async ({
    page,
}) => {
    const existingSite = {
        ...region,
        id: 77,
        name: "Refused Stored Site",
        status: "pending",
        plant: null,
        reminder: null,
    };
    await setupRegistrationMock(page, { initialSites: [existingSite] });
    await page.route("**/api/tenants/1/regions/77/plants/", (route) =>
        route.fulfill({
            status: 500,
            json: errorBody("server_error", "Submission refused."),
        }),
    );

    await page.goto("/app/w/1/plants/77/");
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("10");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("8");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page.getByText("Submission refused.")).toBeVisible();
    expect(
        await page.evaluate(() =>
            window.sessionStorage.getItem("pyracast.arrival"),
        ),
    ).toBeNull();
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`neither the review nor the pending page asks a factory for a grid limit (${language})`, async ({
        page,
    }) => {
        await setupRegistrationMock(page, { language });
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/w/1/");

        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("40.8");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("29.2");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Own Site Unknown Limit");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page.getByLabel(tr ? /^Güney$/ : /^South$/).check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjiyi önce kendi tesisi kullanıyor/
                    : /Unlicensed, its own site uses the energy first/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("1200");
        await page
            .getByLabel(tr ? "Güç girin (kW)" : "Enter power (kW)")
            .check();
        await page.locator('input[name="permitted_power_text"]').fill("1000");
        await page
            .locator('input[name="zero_export_device"][value="not_sure"]')
            .check();
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await expect(
            page.getByText(tr ? "Adım 5/5" : "Step 5 of 5"),
        ).toBeVisible();
        await expect(page.locator(".review-summary")).not.toContainText(
            tr ? "Şebekeye veriş sınırı" : "Grid export limit",
        );

        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect(page).toHaveURL(/\/plants\/\d+\//);
        await expect(
            page.getByRole("heading", {
                level: 1,
                name: "Own Site Unknown Limit",
            }),
        ).toBeVisible();

        await expect(
            page.locator(".pending-plant-summary .review-grid"),
        ).toBeVisible();
        await expect(page.locator(".pending-plant-summary")).not.toContainText(
            tr ? /Şebekeye veriş sınırı/ : /export limit/i,
        );
    });

    test(`failed inline review refresh shows the server reason followed by kept sentence (${language})`, async ({
        page,
    }) => {
        let failRefresh = false;
        const reason = tr ? "Özet servisi meşgul." : "Preview service is busy.";
        await setupRegistrationMock(page, { language });
        await page.route("**/api/tenants/1/sites/preview/", (route) => {
            const body = route.request().postDataJSON() as PreviewPayload;
            if (failRefresh) {
                failRefresh = false;
                return route.fulfill({
                    status: 503,
                    json: errorBody("busy", reason),
                });
            }
            return route.fulfill({ json: buildMockPreview(body) });
        });

        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/w/1/");
        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("38.9");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("32.9");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Inline Reason Test");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page.getByLabel(tr ? /^Güney$/ : /^South$/).check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjinin tamamı şebekeye veriliyor/
                    : /Unlicensed, all its energy goes to the grid/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("500");
        await page
            .getByLabel(tr ? "Güç girin (kW)" : "Enter power (kW)")
            .check();
        await page.locator('input[name="permitted_power_text"]').fill("400");
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        failRefresh = true;
        await page
            .getByRole("button", {
                name: tr ? "Değiştir: Eğim" : "Change: Tilt",
            })
            .click();
        await page.locator('input[name="override_tilt"]').fill("22");
        await page
            .getByRole("button", { name: tr ? "Kaydet" : "Save", exact: true })
            .click();

        const tiltRow = page.locator(".review-row").filter({
            has: page.locator("dt", { hasText: tr ? /^Eğim$/ : /^Tilt$/ }),
        });
        await expect(tiltRow).toContainText("22°");
        await expect(tiltRow.getByRole("alert")).toHaveText(
            tr
                ? `${reason} Değişikliğiniz korundu.`
                : `${reason} Your change is kept.`,
        );
    });

    test(`size step power inputs show equivalent-unit line and keep typed digits on unit switches (${language})`, async ({
        page,
    }) => {
        await setupRegistrationMock(page, { language });
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/w/1/");
        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("38.4");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("32.4");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Power Equivalent Plant");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(tr ? /Tek eksenli takip/ : /Single-axis tracker/)
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjinin tamamı şebekeye veriliyor/
                    : /Unlicensed, all its energy goes to the grid/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        const dcInput = page.locator('input[name="dc_capacity_mw"]');
        await dcInput.fill("900");
        await page
            .getByLabel(tr ? "Güç girin (MW)" : "Enter power (MW)")
            .check();
        const permittedInput = page.locator(
            'input[name="permitted_power_text"]',
        );
        await permittedInput.fill("800");

        await expect(
            page.getByText(tr ? "= 900.000\u00a0kWp" : "= 900,000\u00a0kWp", {
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "= 800.000\u00a0kW" : "= 800,000\u00a0kW", {
                exact: true,
            }),
        ).toBeVisible();

        await page.getByLabel("kW / kWp").check();
        await expect(dcInput).toHaveValue("900");
        await expect(permittedInput).toHaveValue("800");
        await expect(
            page.getByText(tr ? "= 0,9\u00a0MWp" : "= 0.9\u00a0MWp", {
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "= 0,8\u00a0MW" : "= 0.8\u00a0MW", {
                exact: true,
            }),
        ).toBeVisible();

        await page.getByLabel("MW / MWp").check();
        await expect(dcInput).toHaveValue("900");
        await expect(permittedInput).toHaveValue("800");
        await expect(
            page.getByText(tr ? "= 900.000\u00a0kWp" : "= 900,000\u00a0kWp", {
                exact: true,
            }),
        ).toBeVisible();

        await page
            .getByRole("button", { name: tr ? "Geri" : "Back", exact: true })
            .click();
        await page
            .getByRole("button", { name: tr ? "Geri" : "Back", exact: true })
            .click();
        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page.locator('input[name="direction"][value="south"]').check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect(page.getByLabel("MW / MWp")).toBeChecked();
        await expect(dcInput).toHaveValue("900");

        await page.getByLabel("kW / kWp").check();
        await dcInput.fill("1.200");
        await permittedInput.fill("2.500");
        await expect(page.getByText(/^= .*MWp$/)).toHaveCount(0);
        await expect(page.getByText(/^= .*MW$/)).toHaveCount(0);
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await expect(
            page.getByText(
                tr
                    ? "1.200 içindeki noktayı kontrol edin: 1200 kWp için noktayı kaldırın ya da 1,2 kWp olarak onaylayın."
                    : "Check the dot in 1.200: remove it for 1200 kWp, or confirm 1.2 kWp.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "2.500 içindeki noktayı kontrol edin: 2500 kW için noktayı kaldırın ya da 2,5 kW olarak onaylayın."
                    : "Check the dot in 2.500: remove it for 2500 kW, or confirm 2.5 kW.",
            ),
        ).toBeVisible();
    });

    test(`review and pending pages share the same row labels in the same order (${language})`, async ({
        page,
    }) => {
        await setupRegistrationMock(page, { language });
        await page.setViewportSize({ width: 1280, height: 844 });
        await page.goto("/app/w/1/");
        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("40.9");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("29.1");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Shared Order Roof");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page
            .locator('input[name="direction"][value="east_west"]')
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjiyi önce kendi tesisi kullanıyor/
                    : /Unlicensed, its own site uses the energy first/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("1200");
        await page
            .getByLabel(tr ? "Güç girin (kW)" : "Enter power (kW)")
            .check();
        await page.locator('input[name="permitted_power_text"]').fill("1000");
        await page
            .locator(
                `input[name="zero_export_device"][value="${tr ? "yes" : "no"}"]`,
            )
            .check();
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        const technicalLabels = tr
            ? ["Satıcı", "Şebeke seviyesi"]
            : ["Seller", "Grid level"];
        const expectedLabels = tr
            ? [
                  "Konum",
                  "Santral nasıl kurulu?",
                  "Santralin üretim lisansı var mı?",
                  "Panel gücü (DC)",
                  "Bağlantı anlaşmasındaki güç",
                  "Şebekeye enerji verilmesini engelleyen bir cihaz var mı?",
                  "Üretime başlama tarihi",
                  "Depolama veya başka üretim",
                  "Ölçüm noktası",
                  "Satıcı",
                  "Şebeke seviyesi",
                  "İnverter gücü",
                  "Doğu tarafı · Eğim",
                  "Batı tarafı · Eğim",
                  "Doğu / batı payı",
              ]
            : [
                  "Location",
                  "How is the plant built?",
                  "Does the plant hold a generation licence?",
                  "Panel power (DC)",
                  "Power in the connection agreement",
                  "Is there a device that stops energy going to the grid?",
                  "Production start date",
                  "Storage or other generation",
                  "Meter point",
                  "Seller",
                  "Grid level",
                  "Inverter capacity",
                  "East side · Tilt",
                  "West side · Tilt",
                  "East / west share",
              ];

        await expect(
            page.getByText(tr ? "Adım 5/5" : "Step 5 of 5"),
        ).toBeVisible();
        await expect(
            page.locator(".review-summary .review-row > dt"),
        ).toHaveText(
            expectedLabels.filter((name) => !technicalLabels.includes(name)),
        );
        const technical = page.locator(".review-technical-details");
        await expect(technical).not.toHaveAttribute("open");
        await expect(
            technical.locator("li", { hasText: `${technicalLabels[0]}: ` }),
        ).toHaveCount(1);
        await expect(
            technical.locator("li", { hasText: `${technicalLabels[1]}: ` }),
        ).toHaveCount(1);

        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect(page).toHaveURL(/\/plants\/\d+\//);
        await expect(
            page.getByRole("heading", { level: 1, name: "Shared Order Roof" }),
        ).toBeVisible();

        await expect(
            page.locator(".pending-plant-summary .review-row > dt"),
        ).toHaveText(
            // Without such a device the record holds nothing to show.
            expectedLabels.filter(
                (name) =>
                    tr ||
                    name !==
                        "Is there a device that stops energy going to the grid?",
            ),
        );
    });

    test(`inline review update shows Updating next to edited row outside aria-busy (${language})`, async ({
        page,
    }) => {
        let holdNext = false;
        let releasePreview!: () => void;
        let previewHeld!: () => void;
        await setupRegistrationMock(page, { language });
        await page.route("**/api/tenants/1/sites/preview/", async (route) => {
            const body = route.request().postDataJSON() as PreviewPayload;
            if (holdNext) {
                holdNext = false;
                const gate = new Promise<void>((resolve) => {
                    releasePreview = resolve;
                });
                previewHeld();
                await gate;
            }
            return route.fulfill({ json: buildMockPreview(body) });
        });

        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/w/1/");
        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("40.9");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("29.1");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Inline Status Roof");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page
            .locator('input[name="direction"][value="east_west"]')
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjiyi önce kendi tesisi kullanıyor/
                    : /Unlicensed, its own site uses the energy first/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("1200");
        await page
            .getByLabel(tr ? "Güç girin (kW)" : "Enter power (kW)")
            .check();
        await page.locator('input[name="permitted_power_text"]').fill("1000");
        await page
            .locator('input[name="zero_export_device"][value="no"]')
            .check();
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        const updating = tr ? "Güncelleniyor…" : "Updating…";
        const shareRow = page.locator(".review-row").filter({
            has: page.locator("dt", {
                hasText: tr ? /^Doğu \/ batı payı$/ : /^East \/ west share$/,
            }),
        });
        await shareRow.scrollIntoViewIfNeeded();

        const shareStatus = shareRow.getByRole("status");
        await expect(shareStatus).toBeAttached();
        await expect(shareStatus).toHaveText("");
        await shareStatus.evaluate((el) =>
            el.setAttribute("data-status-identity", "share"),
        );

        const heldShare = new Promise<void>((resolve) => {
            previewHeld = resolve;
        });
        holdNext = true;
        await page
            .getByRole("button", {
                name: tr
                    ? "Değiştir: Doğu / batı payı"
                    : "Change: East / west share",
            })
            .click();
        await expect(
            shareRow.locator('[role="status"][data-status-identity="share"]'),
        ).toHaveCount(1);
        await page.locator('input[name="override_share"]').fill("60");
        await page
            .getByRole("button", { name: tr ? "Kaydet" : "Save", exact: true })
            .click();
        await heldShare;

        const sameShareStatus = shareRow.locator(
            '[role="status"][data-status-identity="share"]',
        );
        await expect(sameShareStatus).toBeVisible();
        await expect(sameShareStatus).toBeInViewport();
        await expect(sameShareStatus).toHaveText(updating);
        await expect(page.getByText(updating)).toHaveCount(1);
        expect(
            await sameShareStatus.evaluate(
                (el) => el.closest('[aria-busy="true"]') === null,
            ),
        ).toBe(true);
        releasePreview();
        await expect(page.getByText(updating)).toHaveCount(0);

        const westTiltLabel = tr ? "Batı tarafı · Eğim" : "West side · Tilt";
        const westTiltRow = page.locator(".review-row").filter({
            has: page.locator("dt", { hasText: westTiltLabel }),
        });
        await westTiltRow.scrollIntoViewIfNeeded();
        const westTiltStatus = westTiltRow.getByRole("status");
        await expect(westTiltStatus).toBeAttached();
        await expect(westTiltStatus).toHaveText("");
        await westTiltStatus.evaluate((el) =>
            el.setAttribute("data-status-identity", "west-tilt"),
        );
        const heldTilt = new Promise<void>((resolve) => {
            previewHeld = resolve;
        });
        holdNext = true;
        await page
            .getByRole("button", {
                name: tr
                    ? `Değiştir: ${westTiltLabel}`
                    : `Change: ${westTiltLabel}`,
            })
            .click();
        await expect(
            westTiltRow.locator(
                '[role="status"][data-status-identity="west-tilt"]',
            ),
        ).toHaveCount(1);
        await page.locator('input[name="override_tilt"]').fill("15");
        await page
            .getByRole("button", { name: tr ? "Kaydet" : "Save", exact: true })
            .click();
        await heldTilt;

        const sameWestTiltStatus = westTiltRow.locator(
            '[role="status"][data-status-identity="west-tilt"]',
        );
        await expect(sameWestTiltStatus).toBeVisible();
        await expect(sameWestTiltStatus).toBeInViewport();
        await expect(sameWestTiltStatus).toHaveText(updating);
        await expect(page.getByText(updating)).toHaveCount(1);
        expect(
            await sameWestTiltStatus.evaluate(
                (el) => el.closest('[aria-busy="true"]') === null,
            ),
        ).toBe(true);
        releasePreview();
        await expect(page.getByText(updating)).toHaveCount(0);
    });

    for (const width of [390, 1280])
        test(`the review corrects an assumed inverter capacity in place and says when it is low (${language}, ${width})`, async ({
            page,
        }) => {
            await setupRegistrationMock(page, { language });
            await page.setViewportSize({ width, height: 844 });
            await page.goto("/app/w/1/");
            await page
                .getByRole("button", {
                    name: tr ? "Santral ekle" : "Add plant",
                })
                .click();
            await page
                .getByRole("button", {
                    name: tr
                        ? "Santralim listede yok veya lisanssız"
                        : "My plant is not listed or has no licence",
                })
                .click();
            await page
                .getByLabel(tr ? "Enlem (°)" : "Latitude (°)")
                .fill("40.9");
            await page
                .getByLabel(tr ? "Boylam (°)" : "Longitude (°)")
                .fill("29.1");
            await page
                .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
                .fill("Assumed Change Roof");
            await page
                .getByRole("button", { name: tr ? "Devam et" : "Continue" })
                .click();
            await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
            await page.getByLabel(tr ? /^Güney$/ : /^South$/).check();
            await page
                .getByRole("button", { name: tr ? "Devam et" : "Continue" })
                .click();
            await page
                .getByLabel(
                    tr
                        ? /Lisanssız, enerjiyi önce kendi tesisi kullanıyor/
                        : /Unlicensed, its own site uses the energy first/,
                )
                .check();
            await page
                .getByRole("button", { name: tr ? "Devam et" : "Continue" })
                .click();
            await page
                .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
                .fill("1200");
            await page
                .getByLabel(tr ? "Güç girin (kW)" : "Enter power (kW)")
                .check();
            await page
                .locator('input[name="permitted_power_text"]')
                .fill("1000");
            await page
                .locator('input[name="zero_export_device"][value="no"]')
                .check();
            await page
                .getByLabel(
                    tr
                        ? "Santral ne zaman üretime başladı?"
                        : "When did the plant start producing?",
                )
                .fill("2025-10-01");
            await page
                .getByRole("button", { name: tr ? "Devam et" : "Continue" })
                .click();

            const inverterRow = page.locator(".review-row").filter({
                has: page.locator("dt", {
                    hasText: tr ? /^İnverter gücü$/ : /^Inverter capacity$/,
                }),
            });
            const change = tr ? "Değiştir" : "Change";
            const inverterName = tr ? "İnverter gücü" : "Inverter capacity";
            await expect(inverterRow).toContainText(
                tr ? "1.000\u00a0kW AC" : "1,000\u00a0kW AC",
            );
            await expect(inverterRow).toContainText(
                tr ? "tek hat şemasında yazar" : "on the single-line diagram",
            );
            expect(
                await page.evaluate(
                    () => document.documentElement.scrollWidth <= innerWidth,
                ),
            ).toBe(true);
            await inverterRow
                .getByRole("button", { name: `${change}: ${inverterName}` })
                .click();
            const inverterInput = page.getByLabel(inverterName, {
                exact: true,
            });
            await expect(inverterInput).toBeFocused();
            await expect(inverterInput).toHaveValue("1000");
            expect(await accessibilityViolations(page, "main")).toEqual([]);
            await inverterInput.fill("800");
            await inverterInput.press("Enter");
            await expect(inverterRow).toContainText("800\u00a0kW AC");
            await expect(inverterRow).toContainText(
                tr
                    ? "Bağlantı anlaşmasındaki güçten küçük: tüm inverterlerin toplamı mı?"
                    : "Below the power in the connection agreement: is this the total of all inverters?",
            );
            expect(
                await page.evaluate(
                    () => document.documentElement.scrollWidth <= innerWidth,
                ),
            ).toBe(true);
        });

    test(`review and pending unify percent style, capitalised values and spaced assumed badges (${language})`, async ({
        page,
    }) => {
        await setupRegistrationMock(page, { language });
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/w/1/");
        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)").fill("38.5");
        await page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)").fill("32.5");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Style Check Plant");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(tr ? /Tek eksenli takip/ : /Single-axis tracker/)
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(
                tr
                    ? /Lisanssız, enerjinin tamamı şebekeye veriliyor/
                    : /Unlicensed, all its energy goes to the grid/,
            )
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();
        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("10");
        await page
            .getByLabel(tr ? "Güç girin (MW)" : "Enter power (MW)")
            .check();
        await page.locator('input[name="permitted_power_text"]').fill("8");
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page
            .getByText(tr ? "Teknik varsayımlar" : "Technical assumptions")
            .click();
        await expect(
            page.getByText(
                tr ? "Zemin kaplama oranı %45" : "Ground coverage ratio 45%",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Her °C için üretim %0,35 düşer"
                    : "Output falls 0.35% per °C",
                { exact: true },
            ),
        ).toBeVisible();

        await page
            .getByRole("button", {
                name: tr
                    ? "Değiştir: Santral nasıl kurulu?"
                    : "Change: How is the plant built?",
            })
            .click();
        await page.getByLabel(tr ? /Çatıda/ : /On a roof/).check();
        await page.getByLabel(tr ? /^Güney$/ : /^South$/).check();
        await page
            .getByRole("button", { name: tr ? "Devam et" : "Continue" })
            .click();

        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect(page).toHaveURL(/\/plants\/\d+\//);
        await expect(
            page.getByRole("heading", { level: 1, name: "Style Check Plant" }),
        ).toBeVisible();

        const mountRow = page
            .locator(".pending-plant-summary .review-row")
            .filter({
                has: page.locator("dt", {
                    hasText: tr
                        ? /^Santral nasıl kurulu\?$/
                        : /^How is the plant built\?$/,
                }),
            });
        await expect(mountRow.locator("dd")).toContainText(
            tr ? "Güneye dönük" : "Facing south",
        );

        const tiltRow = page
            .locator(".pending-plant-summary .review-row")
            .filter({
                has: page.locator("dt", {
                    hasText: tr ? /^Eğim$/ : /^Tilt$/,
                }),
            });
        const tiltText = await tiltRow.locator("dd").textContent();
        expect(tiltText).toContain(tr ? "10° Varsayılan" : "10° Assumed");
        expect(tiltText).not.toContain(tr ? "10°Varsayılan" : "10°Assumed");
    });
}

test("unlicensed 14 MW land plant typed in MW keeps MWp on Review and switches to kWp on Pending", async ({
    page,
}) => {
    await setupRegistrationMock(page, { language: "en" });
    await page.goto("/app/w/1/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("33.2");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Konya Unlicensed Land");
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();

    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();

    const mixedUnits = page.getByText(
        "Very high for an unlicensed plant: did you mix up kW and MW?",
    );
    await page.getByLabel("Panel power (DC)").fill("900");
    await expect(mixedUnits).toBeVisible();
    await page.getByLabel("Panel power (DC)").fill("14");
    await expect(mixedUnits).toHaveCount(0);
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("12");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByText("14 MWp")).toBeVisible();
    await expect(page.getByText("12 MW")).toBeVisible();

    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    await expect(
        page.getByRole("heading", { level: 1, name: "Konya Unlicensed Land" }),
    ).toBeVisible();

    const summary = page.locator(".pending-plant-summary");
    await expect(summary).toContainText("14,000\u00a0kWp");
    await expect(summary).toContainText("12,000\u00a0kW");
    await expect(summary).not.toContainText("MWp");
});

test("licensed 1 MW roof plant typed in kW keeps kWp on Review and switches to MWp on Pending", async ({
    page,
}) => {
    await setupRegistrationMock(page, { language: "en" });
    await page.goto("/app/w/1/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("40.9");
    await page.getByLabel("Longitude (°)").fill("29.3");
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("Licensed Roof Plant");
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel(/^Licensed/).check();
    await page.getByLabel(/The plant's own company/).check();
    await page.getByRole("button", { name: "Continue" }).click();

    await page.getByLabel("Panel power (DC)").fill("1000");
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("800");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByText("1,000 kWp")).toBeVisible();
    await expect(page.getByText("800 kW")).toBeVisible();

    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    await expect(
        page.getByRole("heading", { level: 1, name: "Licensed Roof Plant" }),
    ).toBeVisible();

    const summary = page.locator(".pending-plant-summary");
    await expect(summary).toContainText("1\u00a0MWp");
    await expect(summary).toContainText("0.8\u00a0MW");
    await expect(summary).not.toContainText("kWp");
});

async function openReview(page: Page, direction: RegExp) {
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("32.5");
    await page.getByLabel("Plant name", { exact: true }).fill("Typed value");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(direction).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("500");
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("400");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(
        page.getByRole("button", { name: "Send for approval" }),
    ).toBeEnabled();
}

const typedAnswers = [
    {
        name: "tilt",
        direction: /^South$/,
        change: /Change.*tilt/i,
        field: "override_tilt",
        typed: "18.5",
        invalid: "95",
        error: "Enter a tilt angle from 0 to 90.",
        sent: { array_overrides: [{ position: 1, tilt: 18.5 }] },
    },
    {
        name: "east share",
        direction: /East and west \(both\)/,
        change: /Change.*share/i,
        field: "override_share",
        typed: "60",
        invalid: "0",
        error: "Enter a percentage between 1 and 99.",
        sent: {
            array_overrides: [
                { position: 1, dc_share: "0.600000" },
                { position: 2, dc_share: "0.400000" },
            ],
        },
    },
    {
        name: "inverter power",
        direction: /^South$/,
        change: /(Add|Change): Inverter capacity/,
        field: "inverter_capacity",
        typed: "450",
        invalid: "0",
        error: "Enter a value above 0.",
        sent: { inverter_capacity_mw: 0.45 },
    },
];

for (const answer of typedAnswers) {
    test(`Enter saves the ${answer.name} typed on the last step and sends nothing`, async ({
        page,
    }) => {
        const calls = await setupRegistrationMock(page);
        await openReview(page, answer.direction);
        await page.getByRole("button", { name: answer.change }).click();
        const input = page.locator(`input[name="${answer.field}"]`);
        await input.fill(answer.typed);
        await input.press("Enter");
        await expect(input).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: answer.change }),
        ).toBeFocused();
        expect(calls.createdPayloads).toEqual([]);

        await page.getByRole("button", { name: "Send for approval" }).click();
        await expect.poll(() => calls.createdPayloads).toHaveLength(1);
        expect(calls.createdPayloads[0]).toMatchObject(answer.sent);
    });

    test.describe("on a phone", () => {
        test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

        test(`Send takes the ${answer.name} still being typed, once it is valid`, async ({
            page,
        }) => {
            const calls = await setupRegistrationMock(page);
            await openReview(page, answer.direction);
            await page.getByRole("button", { name: answer.change }).tap();
            const input = page.locator(`input[name="${answer.field}"]`);
            const send = page.getByRole("button", {
                name: "Send for approval",
            });
            await input.fill(answer.invalid);
            await send.tap();
            await expect(page.getByText(answer.error)).toBeVisible();
            await expect(input).toBeFocused();
            await expect(input).toHaveValue(answer.invalid);
            expect(calls.createdPayloads).toEqual([]);

            await input.fill(answer.typed);
            await send.tap();
            await expect.poll(() => calls.createdPayloads).toHaveLength(1);
            expect(calls.createdPayloads[0]).toMatchObject(answer.sent);
        });
    });
}

for (const answer of typedAnswers)
    test(`the ${answer.name} being typed on the last step stays through an earlier step`, async ({
        page,
    }) => {
        const calls = await setupRegistrationMock(page);
        await openReview(page, answer.direction);
        const change = page.getByRole("button", { name: answer.change });
        const input = page.locator(`input[name="${answer.field}"]`);
        const back = page.getByRole("button", { name: "Back", exact: true });
        const next = page.getByRole("button", { name: "Continue" });
        await change.click();
        await input.fill(answer.typed);
        await back.click();
        await next.click();
        await expect(input).toHaveValue(answer.typed);
        await page.getByRole("button", { name: "Send for approval" }).click();
        await expect.poll(() => calls.createdPayloads).toHaveLength(1);
        expect(calls.createdPayloads[0]).toMatchObject(answer.sent);
    });

test("a tilt being typed goes with the panel direction it was typed for", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    await openReview(page, /^South$/);
    await page.getByRole("button", { name: /Change.*tilt/i }).click();
    const tilt = page.locator('input[name="override_tilt"]');
    await tilt.fill("18");
    const back = page.getByRole("button", { name: "Back", exact: true });
    for (let step = 0; step < 3; step++) await back.click();
    await page.getByLabel(/^West$/).check();
    const next = page.getByRole("button", { name: "Continue" });
    for (let step = 0; step < 3; step++) await next.click();
    const send = page.getByRole("button", { name: "Send for approval" });
    await expect(send).toBeEnabled();
    await expect(tilt).toHaveCount(0);
    await send.click();
    await expect.poll(() => calls.createdPayloads).toHaveLength(1);
    expect(calls.createdPayloads[0]!.array_overrides).toBeUndefined();
});

test("a typed tilt stays when another answer is opened and when sending fails", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await openReview(page, /East and west \(both\)/);
    await page
        .getByRole("button", { name: /Change.*tilt/i })
        .first()
        .click();
    const tilt = page.locator('input[name="override_tilt"]');
    await tilt.fill("95");
    await page.getByRole("button", { name: /Change.*share/i }).click();
    await expect(tilt).toBeFocused();
    await expect(tilt).toHaveValue("95");
    await tilt.fill("18");
    await page.getByRole("button", { name: /Change.*share/i }).click();
    await expect(page.locator('input[name="override_share"]')).toBeFocused();
    const review = page.locator(".onboarding");
    await expect(review.getByText("18°")).toBeVisible();

    await page.locator('input[name="override_share"]').fill("60");
    const sent: Pick<PreviewPayload, "array_overrides">[] = [];
    await page.route("**/api/tenants/1/sites/", async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        sent.push(route.request().postDataJSON());
        await route.fulfill({ status: 503, json: { detail: "Try later." } });
    });
    const send = page.getByRole("button", { name: "Send for approval" });
    await expect(send).toBeEnabled();
    await send.click();
    await expect.poll(() => sent).toHaveLength(1);
    await expect(send).toBeEnabled();
    await send.click();
    await expect.poll(() => sent).toHaveLength(2);
    expect(sent[0]!.array_overrides).toEqual([
        { position: 1, tilt: 18, dc_share: "0.600000" },
        { position: 2, dc_share: "0.400000" },
    ]);
    expect(sent[1]).toEqual(sent[0]);
});

test("sending one plant keeps the plant being registered in another tab", async ({
    page,
    context,
}) => {
    const other = await context.newPage();
    for (const tab of [page, other]) {
        await setupRegistrationMock(tab);
        await tab.goto("/app/w/1/");
    }
    const start = async (tab: Page, name: string) => {
        await tab
            .getByRole("button", {
                name: "My plant is not listed or has no licence",
            })
            .click();
        await tab.getByLabel("Latitude (°)").fill("38.5");
        await tab.getByLabel("Longitude (°)").fill("32.5");
        await tab.getByLabel("Plant name", { exact: true }).fill(name);
        await tab.getByRole("button", { name: "Continue" }).click();
        await tab.getByLabel(/On a roof/).check();
        await tab.getByLabel(/^South$/).check();
        await tab.getByRole("button", { name: "Continue" }).click();
    };
    await page.getByRole("button", { name: "Add plant" }).click();
    await start(page, "Plant A");
    await page
        .getByLabel(/Unlicensed, all its energy goes to the grid/)
        .check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("500");
    await page.getByLabel("Enter power (kW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("400");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();
    const send = page.getByRole("button", { name: /^Send/ });
    await expect(send).toBeEnabled();

    await other.getByRole("button", { name: "Add plant" }).click();
    await other
        .getByRole("button", { name: /Start over|Discard/ })
        .first()
        .click();
    await start(other, "Plant B");
    await expect(other.getByText("Step 3 of 5")).toBeVisible();

    // The browser now keeps plant B, so leaving plant A asks first.
    const asksBeforeLeaving = (tab: Page) =>
        tab.evaluate(() => {
            const leaving = new Event("beforeunload", { cancelable: true });
            window.dispatchEvent(leaving);
            return leaving.defaultPrevented;
        });
    await expect.poll(() => asksBeforeLeaving(page)).toBe(true);
    expect(await asksBeforeLeaving(other)).toBe(false);

    await page.getByRole("button", { name: /Change.*tilt/i }).click();
    await page.locator('input[name="override_tilt"]').fill("18");
    await send.click();
    await expect(send).toHaveCount(0);

    await other.reload();
    await expect(
        other.getByText("You started adding a plant: Plant B."),
    ).toBeVisible();
});

test("discarding a draft another tab replaced keeps the newer one", async ({
    page,
    context,
}) => {
    const other = await context.newPage();
    for (const tab of [page, other]) await setupRegistrationMock(tab);
    const type = async (name: string) => {
        await other.getByLabel("Latitude (°)").fill("38.5");
        await other.getByLabel("Longitude (°)").fill("32.5");
        await other.getByLabel("Plant name", { exact: true }).fill(name);
    };
    await other.goto("/app/w/1/");
    await other.getByRole("button", { name: "Add plant" }).click();
    await other
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await type("Plant A");

    await page.goto("/app/w/1/");
    await expect(
        page.getByText("You started adding a plant: Plant A."),
    ).toBeVisible();
    await type("Plant B");
    await page.getByRole("button", { name: "Discard" }).click();
    await expect(
        page.getByText("You started adding a plant: Plant B."),
    ).toBeVisible();

    await page.getByRole("button", { name: "Discard" }).click();
    await page.getByRole("button", { name: "Undo" }).click();
    await expect(
        page.getByText("You started adding a plant: Plant B."),
    ).toBeVisible();
});

async function openOwnSiteReview(page: Page, agreementKw: string | null) {
    await page.goto("/app/w/1/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Latitude (°)").fill("38.5");
    await page.getByLabel("Longitude (°)").fill("32.5");
    await page.getByLabel("Plant name", { exact: true }).fill("Factory roof");
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/On a roof/).check();
    await page.getByLabel(/^South$/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel(/its own site uses the energy first/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByLabel("Panel power (DC)").fill("1500");
    if (agreementKw === null)
        await page
            .locator('input[name="permitted_power_mode"][value="not_sure"]')
            .check();
    else {
        await page.getByLabel("Enter power (kW)").check();
        await page
            .locator('input[name="permitted_power_text"]')
            .fill(agreementKw);
    }
    await page
        .locator('input[name="zero_export_device"][value="not_sure"]')
        .check();
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(
        page.getByRole("button", { name: "Send for approval" }),
    ).toBeEnabled();
}

test("a looked at or emptied inverter power stays the assumption", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    await openOwnSiteReview(page, "1000");
    const review = page.locator(".review-summary");
    const change = page.getByRole("button", {
        name: "Change: Inverter capacity",
    });
    const input = page.locator('input[name="inverter_capacity"]');
    await change.click();
    await input.fill("1.200");
    await input.press("Enter");
    await expect(review.getByText(/Check the dot in 1\.200/)).toBeVisible();
    await page.getByRole("button", { name: /1200\skW/ }).click();
    await expect(input).toHaveValue("1200");
    await input.press("Enter");
    await expect(review.getByText("1,200\u00a0kW AC")).toBeVisible();

    await change.click();
    await input.fill("");
    await input.press("Enter");
    await expect(review.getByText("1,000\u00a0kW AC")).toBeVisible();

    await change.click();
    await expect(input).toHaveValue("1000");
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect.poll(() => calls.createdPayloads).toHaveLength(1);
    expect(calls.createdPayloads[0]).not.toHaveProperty("inverter_capacity_mw");
});

test("an emptied inverter power shows the assumption while the summary cannot refresh", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await openOwnSiteReview(page, "1000");
    const review = page.locator(".review-summary");
    const change = page.getByRole("button", {
        name: "Change: Inverter capacity",
    });
    const input = page.locator('input[name="inverter_capacity"]');
    await change.click();
    await input.fill("1200");
    await input.press("Enter");
    await expect(review.getByText("1,200\u00a0kW AC")).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Send for approval" }),
    ).toBeEnabled();

    await page.route("**/api/tenants/1/sites/preview/", (route) =>
        route.fulfill({ status: 500, json: {} }),
    );
    await change.click();
    await input.fill("");
    await input.press("Enter");
    await expect(review.getByText(/Your change is kept/)).toBeVisible();
    await expect(review.getByText("1,000\u00a0kW AC")).toBeVisible();
    await expect(review.getByText("1,200\u00a0kW AC")).toHaveCount(0);
});

test("an inverter power being typed goes with the unit it was typed in", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    await openOwnSiteReview(page, "1000");
    await page
        .getByRole("button", { name: "Change: Inverter capacity" })
        .click();
    const input = page.locator('input[name="inverter_capacity"]');
    await input.fill("1200");
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.getByRole("radio", { name: "MW / MWp" }).check();
    await page.getByLabel("Panel power (DC)").fill("1.5");
    await page.locator('input[name="permitted_power_text"]').fill("1");
    await page.getByRole("button", { name: "Continue" }).click();
    const send = page.getByRole("button", { name: "Send for approval" });
    await expect(send).toBeEnabled();
    await expect(input).toHaveCount(0);
    await send.click();
    await expect.poll(() => calls.createdPayloads).toHaveLength(1);
    expect(calls.createdPayloads[0]).not.toHaveProperty("inverter_capacity_mw");
});

test("an inverter power answers for an unknown agreement power and survives a reload", async ({
    page,
}) => {
    const calls = await setupRegistrationMock(page);
    await openOwnSiteReview(page, null);
    const waits = page.getByText(
        /^No forecasts until we know the inverter capacity/,
    );
    await expect(waits).toBeVisible();
    await page
        .locator(".review-row")
        .getByRole("button", { name: "Add: Inverter capacity" })
        .click();
    await page.locator('input[name="inverter_capacity"]').fill("1200");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(waits).toHaveCount(0);
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await expect(waits).toHaveCount(0);
    await page.reload();
    const next = page.getByRole("button", { name: "Continue", exact: true });
    await next.click();
    await expect(page.getByText("Step 4 of 5")).toBeVisible();
    await next.click();
    await expect(
        page.locator(".review-summary").getByText("1,200\u00a0kW AC"),
    ).toBeVisible();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect.poll(() => calls.createdPayloads).toHaveLength(1);
    expect(calls.createdPayloads[0]!.inverter_capacity_mw).toBe(1.2);
});

test("the pending page shows a corrected inverter power beside the agreement power", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await openOwnSiteReview(page, "1000");
    await page
        .getByRole("button", { name: "Change: Inverter capacity" })
        .click();
    await page.locator('input[name="inverter_capacity"]').fill("1200");
    await page.getByRole("button", { name: "Send for approval" }).click();
    const row = (label: string) =>
        page.locator(".pending-plant-summary .review-row").filter({
            has: page.locator("dt", { hasText: label }),
        });
    await expect(row("Power in the connection agreement")).toContainText(
        /1,000/,
    );
    await expect(row("Inverter capacity")).toContainText(/1,200/);
    await expect(
        row("Inverter capacity").locator(".assumed-badge"),
    ).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    test(`licensed plant allows unknown seller and shows the usual case as assumed (${language})`, async ({
        page,
    }) => {
        const tr = language === "tr";
        const calls = await setupRegistrationMock(page, { language });
        await page.goto("/app/w/1/");
        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .first()
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
            })
            .click();

        await page
            .getByLabel(tr ? "Santral adı" : "Plant name")
            .fill("Boztepe 2 GES");
        await page.getByLabel(tr ? "Enlem" : "Latitude").fill("39.5");
        await page.getByLabel(tr ? "Boylam" : "Longitude").fill("32.5");
        await page
            .getByRole("button", { name: tr ? "Devam" : "Continue" })
            .click();

        await page
            .getByLabel(tr ? "Tek eksenli takip" : "Single-axis tracker", {
                exact: true,
            })
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam" : "Continue" })
            .click();

        await page
            .getByLabel(tr ? "Lisanslı" : "Licensed", { exact: true })
            .check();
        await page
            .getByRole("group", {
                name: tr
                    ? "Şebekeye verdiği enerjiyi kim satıyor?"
                    : "Who sells the energy it gives to the grid?",
            })
            .getByLabel(tr ? "Bilmiyorum" : "Not sure", { exact: true })
            .check();
        await page
            .getByRole("button", { name: tr ? "Devam" : "Continue" })
            .click();

        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill("60");
        await page
            .getByLabel(tr ? "Güç girin (MW)" : "Enter power (MW)")
            .check();
        await page
            .getByLabel(tr ? "Lisans gücü (MW)" : "Licensed power (MW)")
            .fill("50");
        await page
            .getByLabel(
                tr
                    ? "Santral ne zaman üretime başladı?"
                    : "When did the plant start producing?",
            )
            .fill("2025-01-01");
        await page
            .getByRole("button", { name: tr ? "Devam" : "Continue" })
            .click();

        const assumedBlock = page.locator(".review-block").filter({
            has: page.getByRole("heading", {
                name: tr
                    ? "Sizin için doldurduğumuz değerler"
                    : "Values we filled in for you",
            }),
        });
        await expect(
            assumedBlock.locator(".review-row").filter({
                has: page.locator("dt", {
                    hasText: tr ? "Satıcı" : "Seller",
                }),
            }),
        ).toContainText(
            tr ? "Santralin kendi şirketi" : "The plant's own company",
        );

        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect.poll(() => calls.createdPayloads).toHaveLength(1);
        expect(calls.createdPayloads[0]!.seller).toBeNull();
        const sellerRow = page
            .locator(".pending-plant-summary .review-row")
            .filter({
                has: page.locator("dt", { hasText: tr ? "Satıcı" : "Seller" }),
            });
        await expect(sellerRow).toContainText(
            tr ? "Santralin kendi şirketi" : "The plant's own company",
        );
        await expect(sellerRow.locator(".assumed-badge")).toBeVisible();
    });
}

test("review sends the preview's south-east azimuth", async ({ page }) => {
    const calls = await setupRegistrationMock(page);
    await page.route("**/api/tenants/1/sites/preview/", (route) =>
        route.fulfill({
            json: {
                ...buildMockPreview(route.request().postDataJSON()),
                directions: previewDirections.map((item) =>
                    item.direction === "south_east"
                        ? { ...item, azimuth: 138 }
                        : item,
                ),
            },
        }),
    );
    await openReview(page, /^Several directions$/);
    await page.getByRole("button", { name: "Set direction" }).click();
    await page
        .locator('select[name="override_direction"]')
        .selectOption("south_east");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("On a roof · South-east")).toBeVisible();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect
        .poll(() => calls.createdPayloads[0]?.array_overrides)
        .toEqual([{ position: 1, azimuth: 138 }]);
});

test("tracker details omit ground coverage and axis absent from the preview", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await openReview(page, /^South$/);
    await page.route("**/api/tenants/1/sites/preview/", (route) => {
        const preview = buildMockPreview(route.request().postDataJSON());
        return route.fulfill({
            json: {
                ...preview,
                arrays: preview.arrays.map((array) => ({
                    ...array,
                    gcr: null,
                    axis_azimuth: null,
                })),
            },
        });
    });
    await page
        .getByRole("button", { name: "Change: How is the plant built?" })
        .click();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByText("Technical assumptions").click();
    const details = page.locator(".review-assumptions-list");
    await expect(details).toContainText("55°");
    await expect(details).not.toContainText(/Ground coverage ratio|Axis:/);
});

test("found plant details show the preview's measurement point", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await page.route("**/api/tenants/1/registered-plants/?*", (route) =>
        route.fulfill({
            json: {
                plants: [
                    {
                        name: "RIDGE GES",
                        code: "40W0000000123055",
                        known_facts: {
                            name: "Ridge GES",
                            province: "Sivas",
                            latitude: 39.0938,
                            longitude: 37.3327,
                            mount_card: "ground_fixed",
                            direction: "south",
                            dc_capacity_mw: 10.9,
                            permitted_power_mw: 9,
                            production_start: "2018-08-01",
                            site_equipment: "none",
                            seller: "aggregator",
                            scheme: "yekdem",
                            scheme_ends_on: "2028-12-31",
                        },
                    },
                ],
                more: false,
                list_held: true,
            },
        }),
    );
    await page.route("**/api/tenants/1/sites/preview/", (route) =>
        route.fulfill({
            json: {
                ...buildMockPreview(route.request().postDataJSON()),
                measurement_basis: "ac_generation",
            },
        }),
    );
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await page
        .getByRole("searchbox", { name: "Plant name or EIC code" })
        .fill("Ridge");
    await page.getByRole("button", { name: /Ridge GES/ }).click();
    await page.getByText("Technical assumptions").click();
    await expect(page.locator(".review-technical-body")).toContainText(
        "Inverter output",
    );
});

async function openManualRegistration(page: Page) {
    const next = page.getByRole("button", { name: "Continue" });
    const manual = page.getByRole("button", {
        name: "My plant is not listed or has no licence",
    });
    const latitude = page.getByLabel("Latitude (°)");
    const longitude = page.getByLabel("Longitude (°)");
    const name = page.getByLabel("Plant name", { exact: true });
    await page.goto("/app/w/1/");
    await page.getByRole("button", { name: "Add plant" }).click();
    await manual.click();
    await expect(name).toBeVisible();
    return { latitude, longitude, name, next };
}

test("a refused location keeps every typed value", async ({ page }) => {
    await setupRegistrationMock(page);
    const { latitude, longitude, name, next } =
        await openManualRegistration(page);
    await latitude.fill("38.5000");
    await longitude.fill("32.5000");
    await name.fill("First Ridge");
    await page.route(
        "**/api/tenants/1/sites/location-check/",
        (route) =>
            route.fulfill({
                status: 400,
                json: errorBody(
                    "invalid_request",
                    "Check the highlighted values.",
                    { fields: { latitude: "Location refused." } },
                ),
            }),
        { times: 1 },
    );
    await next.click();
    await expect(page.getByText("Location refused.")).toBeVisible();
    await expect(latitude).toBeFocused();
    await expect(latitude).toHaveValue("38.5000");
    await expect(longitude).toHaveValue("32.5000");
    await expect(name).toHaveValue("First Ridge");
});

for (const [index, stepName] of [
    "where",
    "mount",
    "licence",
    "size",
    "review",
].entries()) {
    test(`reloading registration on ${stepName} keeps the step and all answers`, async ({
        page,
    }) => {
        const calls = await setupRegistrationMock(page);
        const { latitude, longitude, name, next } =
            await openManualRegistration(page);
        async function resume(step: number) {
            if (step !== index + 1) return;
            await expect(page.getByText(`Step ${step} of 5`)).toBeVisible();
            await page.reload();
            await expect(
                page.getByText("You started adding a plant: First Ridge."),
            ).toBeVisible();
            await next.click();
            await expect(page.getByText(`Step ${step} of 5`)).toBeVisible();
        }
        await latitude.fill("38.5000");
        await longitude.fill("32.5000");
        await name.fill("First Ridge");
        await resume(1);
        await expect(latitude).toHaveValue("38.5000");
        await expect(longitude).toHaveValue("32.5000");
        await expect(name).toHaveValue("First Ridge");
        await next.click();
        const roof = page.getByLabel(/On a roof/);
        const south = page.getByLabel(/^South$/);
        await roof.check();
        await south.check();
        await resume(2);
        await expect(roof).toBeChecked();
        await expect(south).toBeChecked();
        await next.click();
        const licence = page.getByLabel(
            /Unlicensed, all its energy goes to the grid/,
        );
        await licence.check();
        await resume(3);
        await expect(licence).toBeChecked();
        await next.click();
        const panels = page.getByLabel("Panel power (DC)");
        const enter = page.getByLabel("Enter power (kW)");
        const permitted = page.locator('input[name="permitted_power_text"]');
        const start = page.getByLabel("When did the plant start producing?");
        await panels.fill("510");
        await enter.check();
        await permitted.fill("430");
        await start.fill("2025-10-01");
        await resume(4);
        await expect(panels).toHaveValue("510");
        await expect(enter).toBeChecked();
        await expect(permitted).toHaveValue("430");
        await expect(start).toHaveValue("2025-10-01");
        await next.click();
        await resume(5);
        await page.getByRole("button", { name: "Send for approval" }).click();
        await expect(page).toHaveURL(/\/plants\/\d+\//);
        expect(calls.createdPayloads).toEqual([
            {
                name: "First Ridge",
                latitude: 38.5,
                longitude: 32.5,
                mount_card: "roof",
                direction: "south",
                licence_choice: "unlicensed_all_grid",
                dc_capacity_mw: 0.51,
                permitted_power_mw: 0.43,
                production_start: "2025-10-01",
                site_equipment: "none",
            },
        ]);
        expect(calls.locationChecks).toBe(1);
    });
}

test("a second plant after sending starts empty", async ({ page }) => {
    await setupRegistrationMock(page);
    await openReview(page, /^South$/);
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page).toHaveURL(/\/plants\/\d+\//);
    const { latitude, longitude, name, next } =
        await openManualRegistration(page);
    await expect(name).toHaveValue("");
    await expect(latitude).toHaveValue("");
    await expect(longitude).toHaveValue("");
    await name.fill("Second Ridge");
    await latitude.fill("39");
    await longitude.fill("33");
    await next.click();
    const roof = page.getByLabel(/On a roof/);
    await expect(roof).toBeVisible();
    await expect(page.locator('input[name="mount_card"]:checked')).toHaveCount(
        0,
    );
    await roof.check();
    const south = page.getByLabel(/^South$/);
    await expect(south).not.toBeChecked();
    await south.check();
    await next.click();
    const licence = page.getByLabel(
        /Unlicensed, all its energy goes to the grid/,
    );
    await expect(licence).not.toBeChecked();
    await licence.check();
    await next.click();
    const panels = page.getByLabel("Panel power (DC)");
    const enter = page.getByLabel("Enter power (kW)");
    const start = page.getByLabel("When did the plant start producing?");
    await expect(panels).toHaveValue("");
    await expect(enter).not.toBeChecked();
    await expect(start).toHaveValue("");
});

test("a slow preview arriving after a return to review leaves the newest answer", async ({
    page,
}) => {
    await setupRegistrationMock(page);
    await openReview(page, /^South$/);
    const back = page.getByRole("button", { name: "Back", exact: true });
    const next = page.getByRole("button", { name: "Continue" });
    const release = Promise.withResolvers<void>();
    const started = Promise.withResolvers<void>();
    let requests = 0;
    await page.route("**/api/tenants/1/sites/preview/", async (route) => {
        requests++;
        const body = route.request().postDataJSON() as PreviewPayload;
        if (body.dc_capacity_mw === 0.6) {
            started.resolve();
            await release.promise;
        }
        return route.fulfill({
            json: {
                ...buildMockPreview(body),
                inverter_capacity_mw: body.dc_capacity_mw,
                inverter_capacity_source: "assumed",
            },
        });
    });
    await back.click();
    await page.getByLabel("Panel power (DC)").fill("600");
    await next.click();
    await started.promise;
    await back.click();
    await page.getByLabel("Panel power (DC)").fill("700");
    await next.click();
    const newest = page.getByText("700\u00a0kW AC");
    await expect(newest).toBeVisible();
    const late = page.waitForResponse("**/api/tenants/1/sites/preview/");
    release.resolve();
    await (await late).finished();
    await page.getByText("Technical assumptions").click();
    await expect(newest).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Send for approval" }),
    ).toBeEnabled();
    expect(requests).toBe(2);
});
