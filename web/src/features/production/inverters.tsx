"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import type { PlantScope, Site } from "@/lib/api";
import { cadence, useApiQuery } from "@/lib/api/query";
import { useOffline } from "@/lib/connection";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { useDataTime } from "@/ui/plant-link";
import { Resource } from "@/ui/resource";
import styles from "./inverters.module.css";

type Device = components["schemas"]["InverterOutput"];
type Readings = components["schemas"]["InvertersOutput"];
type Link = NonNullable<Site["link"]>;
const batch = 40;

function Rows({
    devices,
    night,
    history,
    timezone,
}: {
    devices: Device[];
    night: boolean;
    history: boolean;
    timezone: string;
}) {
    const t = useTranslations("Connections");
    const format = useFormat();
    const stamp = useDataTime(timezone);
    const [limit, setLimit] = useState(batch);
    return (
        <>
            <table className={styles.table}>
                <thead>
                    <tr>
                        <th scope="col">{t("inverter")}</th>
                        <th scope="col">
                            {t(night ? "todayEnergy" : "output")}
                        </th>
                        <th scope="col">{t("reading")}</th>
                    </tr>
                </thead>
                <tbody>
                    {devices.slice(0, limit).map((device) => {
                        const issue =
                            !history && (device.idle || device.missing);
                        const value = night ? device.day_kwh : device.power_kw;
                        return (
                            <tr
                                key={device.id}
                                className={
                                    issue
                                        ? styles.issue
                                        : history || (!night && !device.current)
                                          ? styles.old
                                          : undefined
                                }
                            >
                                <th scope="row">
                                    {device.address
                                        ? t("deviceAddress", {
                                              address: device.serial,
                                          })
                                        : device.serial}
                                    {device.station && (
                                        <small>{device.station}</small>
                                    )}
                                    {issue && (
                                        <small>
                                            {device.missing
                                                ? t("silent")
                                                : device.since
                                                  ? t("since", {
                                                        time: stamp(
                                                            device.since,
                                                        ),
                                                    })
                                                  : t("idle")}
                                        </small>
                                    )}
                                </th>
                                <td>
                                    {format.recordedQuantity(
                                        value,
                                        night ? "kWh" : "kW",
                                    )}
                                </td>
                                <td>{stamp(device.last)}</td>
                            </tr>
                        );
                    })}
                </tbody>
            </table>
            {devices.length > limit && (
                <button
                    className="button secondary"
                    type="button"
                    onClick={() => setLimit(limit + batch)}
                >
                    {t("more")}
                </button>
            )}
        </>
    );
}

function Inventory({
    data,
    timezone,
    history,
    link,
}: {
    data: Readings;
    timezone: string;
    history: boolean;
    link: Link;
}) {
    const t = useTranslations("Connections");
    const format = useFormat();
    const stamp = useDataTime(timezone);
    const [filter, setFilter] = useState("");
    const {
        devices,
        observed,
        power_kw: power,
        quarter,
        idle_kw: affected,
    } = data;
    const night = !data.daylight;
    const current = !history && quarter && observed > 0;
    const query = devices.length >= batch ? filter.trim().toLowerCase() : "";
    const visible = query
        ? devices.filter((d) =>
              `${d.serial} ${d.station}`.toLowerCase().includes(query),
          )
        : devices;
    const issue = (device: Device) =>
        !history && (device.idle || device.missing);
    const first = visible.filter(issue);
    const others = visible.filter((d) => !issue(d));
    const rows = { night, history, timezone };
    const expected = devices.filter((d) => d.last).length;
    const waiting = !expected && link.state === "waiting";
    const summary = [
        night && t("night"),
        expected > 0 &&
            (current && observed < expected
                ? `${observed} / ${t("count", { count: expected })}`
                : t("count", { count: expected })),
        current &&
            power !== null &&
            (power >= 1000
                ? format.measuredPower(power / 1000, { scale: 1, power: "MW" })
                : format.recordedQuantity(Number(power.toFixed(3)), "kW")),
        current && stamp(quarter),
    ]
        .filter(Boolean)
        .join(" · ");
    return (
        <section className="panel">
            <div className={styles.heading}>
                <div>
                    <h2>
                        {waiting ? t("waiting") : summary || t("inverterList")}
                    </h2>
                    {!current && link.last && (
                        <span className="fine">
                            {t("latest", { time: stamp(link.last) })}
                        </span>
                    )}
                    {current && affected !== null && (
                        <span>
                            {t("affected", {
                                power: format.recordedQuantity(affected, "kW"),
                            })}
                        </span>
                    )}
                </div>
                {devices.length >= batch && (
                    <label className="field">
                        <input
                            type="search"
                            aria-label={t("find")}
                            placeholder={t("find")}
                            value={filter}
                            onChange={(event) => setFilter(event.target.value)}
                        />
                    </label>
                )}
            </div>
            {query && !visible.length && <p role="status">{t("noMatches")}</p>}
            {!history && data.unassigned > 0 && <p>{t("checkUnits")}</p>}
            {first.length > 0 && <Rows {...rows} devices={first} />}
            {others.length > 0 &&
                (query ? (
                    <Rows key={query} {...rows} devices={others} />
                ) : (
                    <details>
                        <summary>
                            {first.length
                                ? t("others", { count: others.length })
                                : t("inverterList")}
                        </summary>
                        <Rows {...rows} devices={others} />
                    </details>
                ))}
        </section>
    );
}

export function Inverters({
    scope,
    timezone,
    link,
}: {
    scope: PlantScope;
    timezone: string;
    link: Link;
}) {
    const t = useTranslations("Connections");
    const offline = useOffline();
    const readings = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/inverters/",
        { path: scope },
        { poll: cadence.background },
    );
    const history =
        offline ||
        !!readings.error ||
        link.state === "lost" ||
        link.state === "denied";
    return (
        <Resource resource={readings} loading={t("loadingInverters")}>
            {(data) => (
                <Inventory
                    key={scope.plant_id}
                    data={data}
                    timezone={timezone}
                    link={link}
                    history={history}
                />
            )}
        </Resource>
    );
}
