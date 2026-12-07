export function sendsPreviousDay(send: string, morning: string): boolean {
    return send < morning;
}
