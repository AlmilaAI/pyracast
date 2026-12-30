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

export const imageShades = { "--amber-296": "#fec369" } as const;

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

export const landscapePaint = {
    sunset: "#b97576",
    afterglow: "#ffc078",
    moon: "#ffebac",
    midnight: "#0d2537",
    paper: "#f9f8ef",
    dusk: "#19374e",
    twilight: "#365374",
    horizon: "#9e8c9a",
    star: "#fffae8",
    starlight: "#ffefcb",
    halo: "#ffdf94a0",
    transparentHalo: "#fffbda00",
    cloud: "#fffdf434",
    nightPath: "#fbd187a0",
    path: "#925323a8",
    nightMark: "#ffd790",
    mark: "#995323",
    nightHour: "#ffebcb",
    hour: "#634727",
    tick: "#a864263e",
    longTick: "#a8642699",
    ring: "#c5752288",
    discTop: imageShades["--amber-296"],
    discCentre: "#ff971b",
    discBase: "#f86619",
    nightPeak: "#555469",
    snow: "#fff9eb32",
    nightSlope: "#394560",
    rock: "#fff7d61f",
    nightRidge: "#203c50",
    nightHill: "#142f42",
    hill: "#537c72",
    nightField: "#233b43",
    straw: "#fff5b542",
    grass: "#1c444235",
    nightSteel: "#0d2434",
    steel: "#274e4e",
    nightTree: "#172d39",
    tree: "#3a6456",
    lampGlow: "#ffbb5433",
    lamp: "#ffb958",
    shadowNight: "#071b2560",
    shadow: "#573b1d56",
    frame: "#0a2930",
    reflectedSkyNight: "#476782",
    reflectedDusk: "#bd9890",
    reflectedSky: "#6598a4",
    glintNight: "#87a0b4",
    glassNight: "#2c4968",
    glass: "#2c6072",
    module: "#102f42",
    reflection: "#fff4cde0",
    reflectionEdge: "#ffb74d00",
    tintTop: "#07294322",
    tintMiddle: "#0829447a",
    tintBase: "#041829a8",
    rowWire: "#cde5dc54",
    rail: "#dbede4bd",
    cellWire: "#dff2ed60",
    joint: "#04242c",
    seam: "#cfddd7",
    rimNight: "#6d8994",
    rim: "#ffe1a1",
};
export function skyTone(values: number[]) {
    return "rgb(" + values.join(",") + ")";
}
