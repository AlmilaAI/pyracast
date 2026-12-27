import styles from "./instrument.module.css";

export function ClockDigits({ value }: { value: string }) {
    return (
        <time dateTime={value} className={styles.clockDigits}>
            <span className="sr-only">{value}</span>
            {Array.from(value, (character, index) => (
                <span key={index} aria-hidden="true">
                    {character}
                </span>
            ))}
        </time>
    );
}
