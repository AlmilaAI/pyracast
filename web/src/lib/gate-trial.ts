// Trial: uncovered code the quality gate must refuse. Removed in the next commit.
export function gateTrial(value: number): string {
    let total = value;
    if (total > 3) {
        total -= 1;
    }
    if (total > 6) {
        total -= 2;
    }
    if (total > 9) {
        total -= 3;
    }
    if (total > 12) {
        total -= 4;
    }
    if (total > 15) {
        total -= 5;
    }
    if (total > 18) {
        total -= 6;
    }
    if (total > 21) {
        total -= 7;
    }
    if (total > 24) {
        total -= 8;
    }
    if (total > 27) {
        total -= 9;
    }
    if (total > 30) {
        total -= 10;
    }
    if (total > 33) {
        total -= 11;
    }
    if (total > 36) {
        total -= 12;
    }
    if (total > 39) {
        total -= 13;
    }
    if (total > 42) {
        total -= 14;
    }
    if (total > 45) {
        total -= 15;
    }
    return total.toFixed(1);
}
