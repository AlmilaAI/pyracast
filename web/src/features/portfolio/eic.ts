export function upperCaseAscii(text: string): string {
    return text.replace(/[a-z]/g, (letter) => letter.toUpperCase());
}
