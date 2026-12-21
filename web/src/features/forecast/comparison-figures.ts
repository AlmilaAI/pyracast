import type { components } from "@/lib/schema";

export type Performance = components["schemas"]["PerformanceOutput"];
export type ComparisonDayData = Performance["days"][number];
export type ComparisonSide = components["schemas"]["ComparisonSideEnum"];
export type PlanComparisonState =
    components["schemas"]["PlanComparisonStateEnum"];
