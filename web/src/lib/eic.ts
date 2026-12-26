export type EicRefusal = "characters" | "length" | "shape" | "mistyped";
export type EicCheck =
    | { kind: "accepted"; code: string }
    | { kind: "refused"; reason: EicRefusal };

const alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-";
// Two office digits, an object type letter, and never a hyphen as the last character.
const shape = /^\d\d[XYZWTVA].{12}[^-]$/;
const turkishPlantCodes = { prefix: "40W" } as const;

export function upperCaseAscii(text: string): string {
    return text.replace(/[a-z]/g, (letter) => letter.toUpperCase());
}

export function normalizeEic(text: string): string {
    return upperCaseAscii(text.replace(/[\p{Z}\p{Cc}\p{Cf}]/gu, ""));
}

// ENTSO-E EIC Data Exchange Implementation Guide v1.2, pp. 20-21; 36 (a hyphen) is never valid.
function checkCharacter(code: string): string {
    let weighted = 0;
    for (let index = 0; index < 15; index++)
        weighted += alphabet.indexOf(code.charAt(index)) * (16 - index);
    return alphabet.charAt(36 - ((weighted - 1) % 37));
}

function refusal(code: string): EicRefusal | null {
    if (/[^0-9A-Z-]/.test(code)) return "characters";
    if (code.length !== 16) return "length";
    if (!shape.test(code)) return "shape";
    if (code.charAt(15) !== checkCharacter(code)) return "mistyped";
    return null;
}

export function checkEic(text: string): EicCheck {
    const code = normalizeEic(text);
    const reason = refusal(code);
    return reason ? { kind: "refused", reason } : { kind: "accepted", code };
}

export function outsideMarket(
    code: string,
    profile: { prefix: string } = turkishPlantCodes,
): boolean {
    return !code.startsWith(profile.prefix);
}
