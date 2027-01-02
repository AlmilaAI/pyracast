const drawings = {
    arrow: "M3 12h17m-7-7 7 7-7 7",
    search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6",
    download: "M12 3v12m-6-6 6 6 6-6M4 15v5h16v-5",
    copy: "M8 8h13v13H8zM16 4V2H2v14h2",
    close: "M5 5l14 14M19 5 5 19",
    mail: "M2 5h20v14H2zM2 6l10 7 10-7",
};

export function Icon({ name }: { name: keyof typeof drawings }) {
    return (
        <svg
            aria-hidden="true"
            width="20"
            height="20"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
        >
            <path d={drawings[name]} />
        </svg>
    );
}

/** A horizontal bar; a style attribute would not pass the page's security policy. */
export function Bar({ value, of }: { value: number; of: number }) {
    return (
        <svg aria-hidden="true" width="100%" height="100%">
            <rect
                width={`${of > 0 ? ((100 * value) / of).toFixed(3) : 0}%`}
                height="100%"
                fill="currentColor"
            />
        </svg>
    );
}
