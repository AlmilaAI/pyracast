"use client";
import { createContext, useContext } from "react";
import type { PlantRef } from "@/lib/exports";
import type { Vocabulary } from "@/lib/vocabulary";

export type PlantContext = PlantRef & {
    canEditSales?: boolean;
    unlicensed?: boolean;
    measurementBasis?: Vocabulary["MeasurementBasis"];
    needsUnlicensedFile?: boolean;
};

// The plant that every export on the plant screens names; the plant workspace provides it.
export const ExportPlant = createContext<PlantContext | null>(null);

export function useExportPlant(): PlantContext {
    const plant = useContext(ExportPlant);
    if (!plant) throw new Error("A plant export needs its plant.");
    return plant;
}
