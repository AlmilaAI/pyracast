import type { PlantKind } from "@/lib/kupst";
import shared from "./stage.module.css";

const selfConsumptionPath = "/tr/hesapla/oz-tuketim/";

type WhoPaysInput = {
    kind: PlantKind;
    inGroup?: boolean;
    abovePlan?: boolean;
};

type WhoPaysNote = {
    lead?: string;
    body: string;
    yekdem?: string;
    link?: { label: string; href: string };
};

export function whoPays({
    kind,
    inGroup = false,
    abovePlan = false,
}: WhoPaysInput): WhoPaysNote {
    const yekdem =
        kind === "licensed" && abovePlan
            ? "Yenilenebilir enerji desteği (YEKDEM) kapsamındaysanız planı aşan üretimin desteği bazı saatlerde kesilebilir; bu tutara dahil değil."
            : undefined;
    if (inGroup && (kind === "licensed" || kind === "storage"))
        return {
            lead: "Kim öder?",
            body: "Tutar grup sorumlusuna yazılır, payınızı sözleşmeniz belirler.",
            yekdem,
        };
    if (kind === "licensed" || kind === "storage")
        return {
            lead: "Kim öder?",
            body: "Kendiniz satıyorsanız siz. Toplayıcıyla çalışıyorsanız payınızı sözleşmeniz belirler.",
            yekdem,
        };
    if (kind === "unlicensedDistribution")
        return {
            body: "Bu tutar tek santrale çıkmaz. Satışı yapan tedarik şirketinin veya toplayıcının portföyüne hesaplanır; size kesinti olarak yansıyabilir.",
            link: {
                label: "Ek yükü kaçta çalıştırmalı? →",
                href: selfConsumptionPath,
            },
        };
    return {
        lead: "Kim öder?",
        body: "KÜPST'yi santral sahibi öder.",
    };
}

export function WhoPays(props: WhoPaysInput) {
    const { lead, body, yekdem, link } = whoPays(props);
    return (
        <div className={shared.whoPays}>
            <p>
                {lead && (
                    <>
                        <strong>{lead}</strong>{" "}
                    </>
                )}
                {body}
                {yekdem && <> {yekdem}</>}
            </p>
            {link && (
                <a className={shared.whoPaysLink} href={link.href}>
                    {link.label}
                </a>
            )}
        </div>
    );
}
