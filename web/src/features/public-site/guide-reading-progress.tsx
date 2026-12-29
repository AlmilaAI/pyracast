export function GuideReadingProgress() {
    return (
        <>
            <link
                rel="stylesheet"
                href={
                    "/solar/guides.css?v=" +
                    (process.env.NEXT_PUBLIC_APP_BUILD ?? "dev")
                }
                precedence="default"
            />
            <div data-guide-progress="" aria-hidden="true" />
        </>
    );
}
