import styles from "./solar-field.module.css";

const rays = Array.from({ length: 60 }, (_, index) => {
    const angle = (index * Math.PI) / 30;
    const [x, y] = [Math.cos(angle), Math.sin(angle)];
    const length = index % 5 ? 42 : 47;
    return `M${Math.round(x * 36)} ${Math.round(y * 36)}L${Math.round(x * length)} ${Math.round(y * length)}`;
}).join("");

export function SunDisc({ id }: { id: string }) {
    return (
        <g className={styles.disc}>
            <defs>
                <linearGradient id={id} x2="0" y2="1">
                    <stop className={styles.sunTop} />
                    <stop offset="1" className={styles.sunBase} />
                </linearGradient>
            </defs>
            <path
                fill="none"
                stroke="var(--sun-base)"
                strokeWidth="1.9"
                d={rays}
            />
            <circle r="31" fill={`url(#${id})`} />
        </g>
    );
}
