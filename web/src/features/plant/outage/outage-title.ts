import { useLabel } from "@/ui/vocabulary";
import type { Outage } from "./model";

// A planned outage carries a reason and no title of its own.
export function useOutageTitle() {
    const label = useLabel();
    return ({ title, kind }: Pick<Outage, "title" | "kind">) =>
        title || label("IncidentKind", kind);
}
