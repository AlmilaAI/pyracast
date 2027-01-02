export const qrColours = { background: "#ffffff", foreground: "#000000" };

export const brand = {
    forest: "#09383a",
    amber: "#ffb545",
    cream: "#f4f2e8",
};

export const workbookColours = {
    headerText: "#ffffff",
    headerFill: brand.forest,
    noticeFill: "#fdf6e7",
} as const;

export const brandProperties = {
    "--forest": brand.forest,
    "--forest-822": "#144547",
    "--amber": brand.amber,
    "--amber-65": "#fef2df",
    "--amber-69": "#f9f0e2",
    "--amber-220": "#eecfa0",
    "--amber-329-a0": "#f7bb5f00",
    "--amber-329-a20": "#f7bb5f33",
    "--amber-684": "#a16100",
    "--amber-755": "#7d4b00",
    "--cream": brand.cream,
    "--cream-39": "#f9f7f2",
    "--cream-45": "#f8f6ef",
    "--teal-65": "#e9f3f4",
    "--teal-708": "#207175",
    "--teal-729": "#236467",
    "--teal-753": "#11696d",
    "--teal-802": "#184b4d",
    "--teal-824": "#0c4b4e",
    "--teal-841-a3": "#153b3c08",
    "--teal-841-a4": "#153b3c0a",
    "--teal-841-a5": "#153b3c0d",
} as const;

export const eu15Colours = {
    "--neg-ink": "#4b3f8f",
    "--neg-fill": "#eceaf6",
    "--neg-bar": "#6d5fb8",
} as const;

export const appWindowColour = brand.forest;

export const proofViewerProperties = {
    "--pv-bg": "#edf2ee",
    "--pv-surface": "#ffffff",
    "--pv-ink": "#173b37",
    "--pv-muted": "#4a655e",
    "--pv-line": "#cddbd1",
    "--pv-accent": "#146653",
    "--pv-accent-hover": "#0f5142",
    "--pv-focus": "#a16100",
    "--pv-white": "#ffffff",
} as const;

export const socialImageSpacing = { page: "54px 62px", title: 48 };

/** The rows in the home page's field. */
export const fieldPaint = {
    day: {
        steel: "#36516a",
        glassFar: "#1067f6",
        glassNear: "#082d9e",
        edge: "#193852",
        frame: "#eaf5ff",
        grid: "#b9e3ff95",
        side: "#173554",
        base: "#6a8293",
        post: "#283f53",
        rim: "#edfaff",
        axle: "#d7e3f0",
    },
    night: {
        steel: "#759bbb",
        glassFar: "#1d416d",
        glassNear: "#071e42",
        edge: "#44638a",
        frame: "#7295c8",
        grid: "#6485b5",
        side: "#577397",
        base: "#5581a8",
        post: "#84accc",
        rim: "#90bbdd",
        axle: "#a8c9ef",
    },
    steelLight: "#c2d6df",
    cells: "#d3eaff28",
    glare: [
        [0, "#b2e6ff00"],
        [0.38, "#9bd5ff77"],
        [0.5, "#dff5ff"],
        [0.62, "#9bd5ff80"],
        [1, "#b2e6ff00"],
    ],
    module: "#102e4e",
    moduleLight: "#8fadc4",
    bearing: "#27415e",
    shadow: "#3866891d",
    postShadow: "#23496c21",
    silver: "#becfdb",
    silverFrame: "#ffffff",
    leader: "#2e4b60",
} as const;
