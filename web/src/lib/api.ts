import type { components } from "./schema";
export type Tenant = components["schemas"]["TenantOutput"];
export type Region = components["schemas"]["RegionOutput"];
export type Plant = components["schemas"]["PlantOutput"];
export type Site = components["schemas"]["SiteOutput"];
export type Forecast = components["schemas"]["PlantForecastOutput"];
export type RegionScope = { tenant_id: number; region_id: number };
export type PlantScope = RegionScope & { plant_id: number };
