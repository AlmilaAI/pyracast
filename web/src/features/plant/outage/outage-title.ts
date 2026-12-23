import { useLabel } from "@/ui/vocabulary";
import type { NamedOutage } from "./model";

// An outage without a title is called by its kind.
export function useOutageTitle() {
    const label = useLabel();
    return ({ title, kind }: NamedOutage) =>
        title || label("IncidentKind", kind);
}
