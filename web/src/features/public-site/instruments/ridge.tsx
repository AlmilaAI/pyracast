// The hills behind the drawings; the page gives them their height and colour.
export function Ridge({ className }: { className?: string }) {
    return (
        <svg
            className={className}
            viewBox="0 0 800 210"
            preserveAspectRatio="none"
            aria-hidden="true"
        >
            <path d="M0 122l64 -24 37 27 79 -43 70 42 104 -74 29 19 68 -24 27 8 35 -17 52 31 32 12 34 5 87 -38 62 30 20 -4v138H0Z" />
        </svg>
    );
}
