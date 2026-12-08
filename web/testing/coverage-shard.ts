export function partFile(index: number): string {
    return `coverage/web-part-${index}/part.json`;
}

export function shardNumbers(shard: string): { index: number; count: number } {
    const match = /^([1-9][0-9]*)\/([1-9][0-9]*)$/.exec(shard);
    const index = Number(match?.[1]);
    const count = Number(match?.[2]);
    if (
        !Number.isSafeInteger(index) ||
        !Number.isSafeInteger(count) ||
        count < 2 ||
        index > count
    )
        throw new Error("Invalid coverage part");
    return { index, count };
}
