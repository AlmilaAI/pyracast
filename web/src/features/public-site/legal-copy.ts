import en from "./legal-copy.en.json";
import tr from "./legal-copy.tr.json";
import { contactEmail } from "@/lib/public-metadata";

type Language = "en" | "tr";
export type LegalKind = "privacy" | "terms" | "data-processing" | "contact";

type OptionalOperatorField =
    "fullAddress" | "phone" | "taxNumber" | "mersis" | "kep";

export type PublicOperator = {
    name: string;
    address: string;
    country: string;
    email: string;
    fullAddress?: string;
    phone?: string;
    taxNumber?: string;
    mersis?: string;
    kep?: string;
};

export type LegalTable = {
    caption?: string;
    columns: string[];
    rows: string[][];
    smallColumn?: number;
};

type LegalFact = {
    label: string;
    value: string;
    when?: OptionalOperatorField;
    href?: string;
};

type LegalSection = {
    id: string;
    title: string;
    paragraphs?: string[];
    bullets?: string[];
    facts?: LegalFact[];
    table?: LegalTable;
    note?: string;
    links?: { label: string; href: string }[];
};

type RawLegalDocument = {
    title: string;
    intro: string;
    updated: string;
    summaryTitle?: string;
    summary?: string[];
    sections: LegalSection[];
};

export type LegalContent = RawLegalDocument & {
    kind: LegalKind;
    operator: PublicOperator;
};

// Optional public disclosures (fullAddress, phone, taxNumber, mersis, kep) stay omitted until configured.
export const operatorDetails: {
    name: string;
    address: Record<Language, string>;
    country: string;
    email: string;
    fullAddress?: string;
    phone?: string;
    taxNumber?: string;
    mersis?: string;
    kep?: string;
} = {
    name: "HARUN ERKURT",
    address: { en: "Istanbul", tr: "İstanbul" },
    country: "Türkiye",
    email: contactEmail,
    phone: "+90 545 849 78 09",
};

const documents: Record<Language, Record<LegalKind, RawLegalDocument>> = {
    en: en as Record<LegalKind, RawLegalDocument>,
    tr: tr as Record<LegalKind, RawLegalDocument>,
};

function hasValue(value: string | undefined): value is string {
    return typeof value === "string" && value.trim().length > 0;
}

function withOperator(text: string, operator: PublicOperator): string {
    const resolvedAddress = hasValue(operator.fullAddress)
        ? operator.fullAddress
        : operator.address;
    const values = {
        name: operator.name,
        address: resolvedAddress,
        country: operator.country,
        email: operator.email,
        fullAddress: operator.fullAddress ?? "",
        phone: operator.phone ?? "",
        taxNumber: operator.taxNumber ?? "",
        mersis: operator.mersis ?? "",
        kep: operator.kep ?? "",
    };
    return text.replaceAll(
        /\{(name|address|country|email|fullAddress|phone|taxNumber|mersis|kep)\}/gu,
        (_, field: keyof typeof values) => values[field],
    );
}

function optionalValue(value: string | undefined): string | undefined {
    return hasValue(value) ? value.trim() : undefined;
}

export function legalCopy(
    language: Language,
    kind: LegalKind,
    operatorOverride?: Partial<PublicOperator>,
): LegalContent {
    const merged: PublicOperator = {
        name: operatorDetails.name,
        address: operatorDetails.address[language],
        country: operatorDetails.country,
        email: operatorDetails.email,
        fullAddress: operatorDetails.fullAddress,
        phone: operatorDetails.phone,
        taxNumber: operatorDetails.taxNumber,
        mersis: operatorDetails.mersis,
        kep: operatorDetails.kep,
        ...operatorOverride,
    };
    const fullAddress = optionalValue(merged.fullAddress);
    const operator: PublicOperator = {
        name: merged.name,
        address: fullAddress ?? merged.address,
        country: merged.country,
        email: merged.email,
        fullAddress,
        phone: optionalValue(merged.phone),
        taxNumber: optionalValue(merged.taxNumber),
        mersis: optionalValue(merged.mersis),
        kep: optionalValue(merged.kep),
    };
    const document = documents[language][kind];
    return {
        kind,
        operator,
        title: withOperator(document.title, operator),
        intro: withOperator(document.intro, operator),
        updated: document.updated,
        ...(document.summaryTitle
            ? { summaryTitle: document.summaryTitle }
            : {}),
        ...(document.summary
            ? {
                  summary: document.summary.map((line) =>
                      withOperator(line, operator),
                  ),
              }
            : {}),
        sections: document.sections.map((section) => {
            const facts = section.facts
                ?.filter((fact) => !fact.when || hasValue(operator[fact.when]))
                .map((fact) => {
                    const value = withOperator(fact.value, operator);
                    return {
                        label: fact.label,
                        value,
                        ...(fact.when === "phone"
                            ? { href: `tel:${value.replace(/\s/gu, "")}` }
                            : {}),
                    };
                });
            return {
                id: section.id,
                title: section.title,
                paragraphs: section.paragraphs?.map((text) =>
                    withOperator(text, operator),
                ),
                bullets: section.bullets?.map((text) =>
                    withOperator(text, operator),
                ),
                ...(facts && facts.length > 0 ? { facts } : {}),
                ...(section.table
                    ? {
                          table: {
                              ...(section.table.caption
                                  ? {
                                        caption: withOperator(
                                            section.table.caption,
                                            operator,
                                        ),
                                    }
                                  : {}),
                              columns: section.table.columns,
                              ...(section.table.smallColumn !== undefined
                                  ? { smallColumn: section.table.smallColumn }
                                  : {}),
                              rows: section.table.rows.map((row) =>
                                  row.map((cell) =>
                                      withOperator(cell, operator),
                                  ),
                              ),
                          },
                      }
                    : {}),
                ...(section.note
                    ? { note: withOperator(section.note, operator) }
                    : {}),
                ...(section.links ? { links: section.links } : {}),
            };
        }),
    };
}
