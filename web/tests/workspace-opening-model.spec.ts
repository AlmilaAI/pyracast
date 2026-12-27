import { expect, test } from "@playwright/test";
import type { Tenant } from "../src/lib/api";
import { workspaceLabel } from "../src/lib/identity";
import {
    findAppearedWorkspaces,
    mergeCreatedWorkspace,
    type PaginatedTenantList,
} from "../src/features/workspace/workspace-opening";

function tenant(id: number, name: string): Tenant {
    return {
        id,
        name,
        role: "admin",
        pending_review_count: 0,
        unread_outcome_count: 0,
        support_changed_at: null,
        terms_to_accept: null,
    };
}

test("mergeCreatedWorkspace handles absent list, append, and replacement without mutation", () => {
    const first = tenant(1, "Sunfield Energy");
    const second = tenant(2, "North Solar");

    const fromUndefined = mergeCreatedWorkspace(undefined, first);
    expect(fromUndefined).toEqual({
        count: 1,
        next: null,
        previous: null,
        results: [first],
    });

    const initial: PaginatedTenantList = {
        count: 1,
        next: null,
        previous: null,
        results: [first],
    };
    const appended = mergeCreatedWorkspace(initial, second);
    expect(appended.count).toBe(2);
    expect(appended.results).toEqual([first, second]);
    expect(initial.results).toEqual([first]);

    const updated = tenant(2, "North Solar Renamed");
    const replaced = mergeCreatedWorkspace(appended, updated);
    expect(replaced.count).toBe(2);
    expect(replaced.results).toEqual([first, updated]);
});

test("findAppearedWorkspaces returns only new workspaces in server order", () => {
    const rows = [tenant(1, "Alpha"), tenant(2, "Beta"), tenant(3, "Gamma")];
    expect(findAppearedWorkspaces(new Set([1, 2, 3]), rows)).toEqual([]);
    expect(findAppearedWorkspaces(new Set([1, 2]), rows)).toEqual([rows[2]]);
    expect(findAppearedWorkspaces(new Set([1]), rows)).toEqual([
        rows[1],
        rows[2],
    ]);
});

test("workspaceLabel disambiguates exact, case, and whitespace collisions with ids", () => {
    const alpha = tenant(1, "Alpha");
    const beta = tenant(2, "Beta");
    const unique = [alpha, beta];
    expect(workspaceLabel(unique, alpha, "Workspace")).toBe("Alpha");
    expect(workspaceLabel(unique, beta, "Workspace")).toBe("Beta");

    const solar1 = tenant(1, "Solar");
    const solar2 = tenant(2, "Solar");
    const exact = [solar1, solar2];
    expect(workspaceLabel(exact, solar1, "Workspace")).toBe("Solar (#1)");
    expect(workspaceLabel(exact, solar2, "Workspace")).toBe("Solar (#2)");

    const padded = tenant(1, "  Solar  Power ");
    const lower = tenant(2, "solar power");
    const normalized = [padded, lower];
    expect(workspaceLabel(normalized, padded, "Workspace")).toBe(
        "Solar Power (#1)",
    );
    expect(workspaceLabel(normalized, lower, "Workspace")).toBe(
        "solar power (#2)",
    );
});
