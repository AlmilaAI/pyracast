"use client";

export function GuideMenu({
    items,
}: {
    items: { id: string; title: string }[];
}) {
    return (
        <ol>
            {items.map(({ id, title }) => (
                <li key={id}>
                    <a
                        href={`#${id}`}
                        onClick={(event) => {
                            const menu = event.currentTarget.closest("details");
                            if (menu) menu.open = false;
                        }}
                    >
                        {title}
                    </a>
                </li>
            ))}
        </ol>
    );
}
