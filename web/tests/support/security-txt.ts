const SECURITY_TXT_MIN_REMAINING_SECONDS = 60 * 24 * 60 * 60;
const SECURITY_TXT_MAX_REMAINING_SECONDS = 366 * 24 * 60 * 60;
const RFC3339_UTC = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$/;

export type ParsedSecurityTxt = {
    contact: string;
    expires: Date;
    preferredLanguages: string;
    canonical: string;
};

function parseUtcRfc3339(value: string): Date {
    const match = RFC3339_UTC.exec(value);
    if (!match)
        throw new Error(
            `Invalid security.txt Expires timestamp "${value}"; expected UTC RFC 3339 (YYYY-MM-DDTHH:MM:SSZ).`,
        );
    const [, y, m, d, hh, mm, ss] = match;
    const year = Number(y);
    const month = Number(m);
    const day = Number(d);
    const hour = Number(hh);
    const minute = Number(mm);
    const second = Number(ss);
    const date = new Date(Date.UTC(year, month - 1, day, hour, minute, second));
    if (
        date.getUTCFullYear() !== year ||
        date.getUTCMonth() !== month - 1 ||
        date.getUTCDate() !== day ||
        date.getUTCHours() !== hour ||
        date.getUTCMinutes() !== minute ||
        date.getUTCSeconds() !== second
    ) {
        throw new Error(
            `Invalid calendar date in security.txt Expires "${value}".`,
        );
    }
    return date;
}

export function validateSecurityTxt(
    body: string,
    options: {
        now: Date;
        expectedCanonical: string;
        expectedContact: string;
        expectedLanguages?: string;
    },
): ParsedSecurityTxt {
    if (body.includes("-----BEGIN PGP"))
        throw new Error("security.txt must use the unsigned RFC 9116 format.");

    const fields = new Map<string, string[]>();
    for (const rawLine of body.split(/\r?\n/u)) {
        const line = rawLine.trim();
        if (!line || line.startsWith("#")) continue;
        const colon = line.indexOf(":");
        if (colon <= 0)
            throw new Error(`Malformed line in security.txt: "${rawLine}".`);
        const name = line.slice(0, colon).trim().toLowerCase();
        const value = line.slice(colon + 1).trim();
        const existing = fields.get(name) ?? [];
        existing.push(value);
        fields.set(name, existing);
    }

    const expiresValues = fields.get("expires") ?? [];
    if (expiresValues.length === 0)
        throw new Error("Missing Expires field in security.txt.");
    if (expiresValues.length > 1)
        throw new Error(
            `Repeated Expires field in security.txt (${expiresValues.length} found).`,
        );

    const expires = parseUtcRfc3339(expiresValues[0]!);
    const remainingSeconds = (expires.getTime() - options.now.getTime()) / 1000;
    if (remainingSeconds <= SECURITY_TXT_MIN_REMAINING_SECONDS) {
        throw new Error(
            `security.txt expires at ${expires.toISOString()} (${Math.floor(remainingSeconds / 86400)} days left, threshold is 60 days). ` +
                "Renew web/public/.well-known/security.txt per docs/flows/public-site.md: verify who reads the Contact mailbox, edit Expires, release, and recheck HTTPS.",
        );
    }
    if (remainingSeconds > SECURITY_TXT_MAX_REMAINING_SECONDS) {
        throw new Error(
            `security.txt Expires "${expires.toISOString()}" is more than a year ahead of ${options.now.toISOString()}.`,
        );
    }

    const contacts = fields.get("contact") ?? [];
    if (!contacts.includes(options.expectedContact))
        throw new Error(
            `Expected Contact "${options.expectedContact}" in security.txt, found: ${contacts.join(", ") || "(none)"}.`,
        );

    const canonicals = fields.get("canonical") ?? [];
    if (
        canonicals.length !== 1 ||
        canonicals[0] !== options.expectedCanonical
    ) {
        throw new Error(
            `Expected single Canonical "${options.expectedCanonical}" in security.txt, found: ${canonicals.join(", ") || "(none)"}.`,
        );
    }

    const expectedLanguages = options.expectedLanguages ?? "tr, en";
    const languages = fields.get("preferred-languages") ?? [];
    if (languages.length !== 1 || languages[0] !== expectedLanguages) {
        throw new Error(
            `Expected Preferred-Languages "${expectedLanguages}" in security.txt, found: ${languages.join(", ") || "(none)"}.`,
        );
    }

    return {
        contact: options.expectedContact,
        expires,
        preferredLanguages: expectedLanguages,
        canonical: options.expectedCanonical,
    };
}
