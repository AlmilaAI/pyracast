"use client";
import { useTranslations } from "next-intl";
import { usePathname } from "next/navigation";
import {
    Fragment,
    useEffect,
    useId,
    useLayoutEffect,
    useMemo,
    useRef,
    useState,
    type KeyboardEvent,
    type PointerEvent,
} from "react";
import type { Plant, Tenant } from "@/lib/api";
import { useApiList } from "@/lib/api/query";
import {
    buildQuickItems,
    filterQuickItems,
    type QuickGroup,
    type QuickItem,
} from "./quick-switcher-model";

const GROUP_ORDER: readonly QuickGroup[] = [
    "plants",
    "sections",
    "pages",
    "workspaces",
];

function isOutsideDialog(
    event: PointerEvent<HTMLDialogElement>,
    dialog: HTMLDialogElement,
): boolean {
    const rect = dialog.getBoundingClientRect();
    return (
        event.clientX < rect.left ||
        event.clientX > rect.right ||
        event.clientY < rect.top ||
        event.clientY > rect.bottom
    );
}

export function WorkspaceQuickSwitcher({
    tenant,
    tenants,
    activePlant,
    canManage,
    visit,
    onSelect,
    onClose,
}: {
    tenant?: Tenant;
    tenants: readonly Tenant[];
    activePlant?: { siteId: number; plant: Plant } | null;
    canManage: boolean;
    visit: boolean;
    onSelect: (href: string) => void;
    onClose: () => void;
}) {
    const t = useTranslations("QuickSwitcher");
    const dashboard = useTranslations("Dashboard");
    const plantNav = useTranslations("PlantWorkspace");
    const pathname = usePathname();
    const id = useId();
    const dialogRef = useRef<HTMLDialogElement>(null);
    const inputRef = useRef<HTMLInputElement>(null);
    const pressedOutside = useRef(false);
    const closedRef = useRef(false);
    const [query, setQuery] = useState("");
    const [selectedId, setSelectedId] = useState<string | null>(null);

    const sites = useApiList(
        "/api/tenants/{tenant_id}/sites/",
        { path: { tenant_id: tenant?.id ?? 0 } },
        { enabled: tenant !== undefined },
    );

    useLayoutEffect(() => {
        const dialog = dialogRef.current;
        if (!dialog) return;
        if (!dialog.open) dialog.showModal();
        inputRef.current?.focus();
    }, []);

    const allItems = useMemo(
        () =>
            buildQuickItems({
                tenant,
                tenants,
                sites: sites.data?.results ?? [],
                activePlant,
                pathname,
                canManage,
                visit,
                labels: {
                    workspaceFallback: dashboard("workspace"),
                    overview: dashboard("overview"),
                    inbox: dashboard("inbox"),
                    members: dashboard(
                        tenant?.plant_links ? "settings" : "members",
                    ),
                    account: dashboard("account"),
                    section: (section) => plantNav(section),
                },
            }),
        [
            tenant,
            tenants,
            sites.data?.results,
            activePlant,
            pathname,
            canManage,
            visit,
            dashboard,
            plantNav,
        ],
    );

    const filtered = useMemo(
        () => filterQuickItems(allItems, query),
        [allItems, query],
    );

    const grouped = useMemo(() => {
        const ordered: Array<{ group: QuickGroup; items: QuickItem[] }> = [];
        for (const group of GROUP_ORDER) {
            const matches = filtered.filter((item) => item.group === group);
            if (matches.length > 0) ordered.push({ group, items: matches });
        }
        return ordered;
    }, [filtered]);

    const flatItems = useMemo(
        () => grouped.flatMap((section) => section.items),
        [grouped],
    );

    const activeIndex = useMemo(() => {
        if (flatItems.length === 0) return -1;
        if (selectedId !== null) {
            const matched = flatItems.findIndex(
                (item) => item.id === selectedId,
            );
            if (matched >= 0) return matched;
        }
        return 0;
    }, [flatItems, selectedId]);

    const activeItem = activeIndex >= 0 ? flatItems[activeIndex] : undefined;
    const activeOptionId = activeItem
        ? `${id}-opt-${activeItem.id}`
        : undefined;
    const listboxId = `${id}-list`;

    useEffect(() => {
        if (!activeOptionId) return;
        document
            .getElementById(activeOptionId)
            ?.scrollIntoView({ block: "nearest" });
    }, [activeOptionId]);

    const finishClose = () => {
        if (closedRef.current) return;
        closedRef.current = true;
        onClose();
    };

    const closeDialog = () => {
        const dialog = dialogRef.current;
        if (dialog?.open) dialog.close();
        finishClose();
    };

    function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
        if (flatItems.length === 0) return;
        if (event.key === "ArrowDown") {
            event.preventDefault();
            const next = flatItems[(activeIndex + 1) % flatItems.length];
            if (next) setSelectedId(next.id);
        } else if (event.key === "ArrowUp") {
            event.preventDefault();
            const next =
                flatItems[
                    (activeIndex - 1 + flatItems.length) % flatItems.length
                ];
            if (next) setSelectedId(next.id);
        } else if (event.key === "Home") {
            event.preventDefault();
            if (flatItems[0]) setSelectedId(flatItems[0].id);
        } else if (event.key === "End") {
            event.preventDefault();
            const last = flatItems[flatItems.length - 1];
            if (last) setSelectedId(last.id);
        } else if (event.key === "Enter" && activeItem) {
            event.preventDefault();
            closeDialog();
            onSelect(activeItem.href);
        }
    }

    return (
        <dialog
            ref={dialogRef}
            className="pyra-cmd"
            aria-labelledby={`${id}-title`}
            data-quick-switcher=""
            onCancel={(event) => {
                event.preventDefault();
                closeDialog();
            }}
            onClose={finishClose}
            onPointerDown={(event) => {
                const dialog = dialogRef.current;
                pressedOutside.current = dialog
                    ? isOutsideDialog(event, dialog)
                    : false;
            }}
            onPointerUp={(event) => {
                const dialog = dialogRef.current;
                if (
                    pressedOutside.current &&
                    dialog &&
                    isOutsideDialog(event, dialog)
                ) {
                    closeDialog();
                }
                pressedOutside.current = false;
            }}
        >
            <h1 id={`${id}-title`} className="sr-only">
                {t("title")}
            </h1>
            <div className="pyra-cmd-head">
                <input
                    ref={inputRef}
                    type="search"
                    name="quick-switcher-query"
                    className="pyra-cmd-input"
                    role="combobox"
                    aria-expanded="true"
                    aria-controls={listboxId}
                    aria-autocomplete="list"
                    aria-activedescendant={activeOptionId}
                    aria-label={t("searchLabel")}
                    placeholder={t("placeholder")}
                    value={query}
                    onChange={(event) => {
                        setQuery(event.target.value);
                        setSelectedId(null);
                    }}
                    onKeyDown={handleKeyDown}
                />
                <button
                    type="button"
                    className="pyra-close-btn"
                    aria-label={t("close")}
                    onClick={closeDialog}
                >
                    ×
                </button>
            </div>
            <div
                id={listboxId}
                role="listbox"
                aria-label={t("resultsLabel")}
                className="pyra-cmd-list"
            >
                {tenant !== undefined && sites.loading && (
                    <p className="pyra-cmd-empty" role="status">
                        {t("loadingPlants")}
                    </p>
                )}
                {tenant !== undefined && sites.error && !sites.data && (
                    <p className="pyra-cmd-empty" role="alert">
                        {t("plantsFailed")}
                    </p>
                )}
                {flatItems.length === 0
                    ? !(tenant !== undefined && sites.loading) && (
                          <p className="pyra-cmd-empty">{t("noMatches")}</p>
                      )
                    : grouped.map(({ group, items }) => (
                          <Fragment key={group}>
                              <div
                                  className="pyra-cmd-group"
                                  aria-hidden="true"
                              >
                                  {t(`groups.${group}`)}
                              </div>
                              {items.map((item) => {
                                  const selected = activeItem?.id === item.id;
                                  return (
                                      <button
                                          key={item.id}
                                          id={`${id}-opt-${item.id}`}
                                          type="button"
                                          role="option"
                                          tabIndex={-1}
                                          aria-selected={selected}
                                          className="pyra-cmd-option"
                                          onMouseEnter={() =>
                                              setSelectedId(item.id)
                                          }
                                          onClick={() => {
                                              const dialog = dialogRef.current;
                                              if (dialog?.open) dialog.close();
                                              else onClose();
                                              onSelect(item.href);
                                          }}
                                      >
                                          <span>{item.label}</span>
                                          {item.meta && (
                                              <span className="pyra-cmd-meta">
                                                  {item.meta}
                                              </span>
                                          )}
                                      </button>
                                  );
                              })}
                          </Fragment>
                      ))}
            </div>
        </dialog>
    );
}
