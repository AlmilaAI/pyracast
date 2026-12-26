const prefix = "#case=";

export type CaseFields = Readonly<Record<string, string | number>>;

export function readCaseFragment(fragment: string): URLSearchParams | null {
    if (!fragment.startsWith(prefix)) return null;
    const params = new URLSearchParams(fragment.slice(prefix.length));
    return params.size && new Set(params.keys()).size === params.size
        ? params
        : null;
}

export function caseFragment(fields: CaseFields): string {
    return (
        prefix +
        new URLSearchParams(
            Object.entries(fields).map(([key, value]) => [key, String(value)]),
        ).toString()
    );
}
