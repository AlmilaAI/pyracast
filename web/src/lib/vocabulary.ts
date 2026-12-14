import type { components } from "./schema";

type Schemas = components["schemas"];

// Each label group in the `Enums` catalog names the generated enumeration it labels; a test keeps both in step.
export const vocabulary = {
    RegionStatus: "RegionStatusEnum",
    SiteAttention: "SiteAttentionEnum",
    PlantEditBlock: "PlantEditBlockEnum",
    LocationChangeStatus: "LocationChangeStatusEnum",
    Freshness: "FreshnessEnum",
    ChangeRequestKind: "ChangeRequestKindEnum",
    ChangeRequestStatus: "ChangeRequestStatusEnum",
    IncidentKind: "IncidentKindEnum",
    IncidentStatus: "IncidentStatusEnum",
    OutageEffect: "OutageEffectEnum",
    MeasurementBasis: "MeasurementBasisEnum",
    ObservationQuality: "ObservationQualityEnum",
    NotificationDeliveryStatus: "NotificationDeliveryStatusEnum",
    NotificationDeliveryError: "NotificationDeliveryErrorEnum",
    PreparedMessageKind: "PreparedMessageKindEnum",
    ReminderState: "ReminderStateEnum",
    WorkspaceRole: "WorkspaceRoleEnum",
    InvitationState: "InvitationStateEnum",
    LicenceKind: "LicenceKindEnum",
    SellerKind: "SellerKindEnum",
    SchemeKind: "SchemeKindEnum",
    GridLevel: "GridLevelEnum",
    SubscriberGroup: "SubscriberGroupEnum",
    VoltageLevel: "VoltageLevelEnum",
    TariffTimeStructure: "TariffTimeStructureEnum",
    ValueSource: "ValueSourceEnum",
    RegimeWarning: "RegimeWarningEnum",
} as const satisfies Record<string, keyof Schemas>;

export type Vocabulary = {
    [Group in keyof typeof vocabulary]: Schemas[(typeof vocabulary)[Group]];
};
