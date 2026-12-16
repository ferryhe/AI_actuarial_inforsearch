import "@testing-library/jest-dom/vitest";
import axe from "axe-core";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import Layout from "@/components/Layout";
import DatabasePage from "@/pages/Database";

const { apiGet, apiPost } = vi.hoisted(() => ({ apiGet: vi.fn(), apiPost: vi.fn() }));
vi.mock("@/lib/api", () => ({ apiGet, apiPost }));
vi.mock("@/context/AuthContext", () => ({ useAuth: () => ({ readerScope: 1, permissions: ["catalog.read", "files.delete", "files.download"] }) }));
vi.mock("@/hooks/use-theme", () => ({ useTheme: () => ({ theme: "light", toggleTheme: vi.fn() }) }));
beforeEach(() => { window.scrollTo = vi.fn(); apiGet.mockImplementation((url: string) => Promise.resolve(url.includes("/sources") ? { sources: ["smoke"], source_options: [{ source_key: "smoke", source_name_zh: "示例出版来源", source_name_en: "Smoke Publisher", count: 1 }, {
    source_key: "cas", source_name_zh: "美国产险精算协会",
    source_name_en: "Casualty Actuarial Society", count: 1, aliases: ["casualty actuarial society"],
  }] } : url.includes("/categories") ? { categories: ["General"] } : { files: [], total: 40 })); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("labels the real Database search and filter controls with no axe violations", async () => {
  localStorage.setItem("lang", "en");
  const user = userEvent.setup(); const { container } = render(<Layout><DatabasePage /></Layout>);
  expect(screen.getByTestId("input-search")).toHaveAccessibleName("Search materials");
  await user.click(screen.getByTestId("toggle-lang"));
  expect(screen.getByTestId("input-search")).toHaveAccessibleName("搜索资料");
  await user.click(screen.getByTestId("toggle-lang"));
  await user.click(screen.getByTestId("button-toggle-filters"));
  for (const id of ["input-search", "select-source", "select-category"]) {
    const control = screen.getByTestId(id) as HTMLInputElement;
    expect(control.labels?.[0]?.textContent?.trim()).not.toBe("");
  }
  expect((await axe.run(container, { rules: { "color-contrast": { enabled: false } } })).violations).toEqual([]);
});

it("keeps clear search and page-jump controls at the mobile target class", async () => {
  const user = userEvent.setup(); render(<Layout><DatabasePage /></Layout>);
  await user.type(await screen.findByTestId("input-search"), "smoke");
  for (const id of ["button-clear-search", "input-page-jump", "button-page-jump"]) expect(screen.getByTestId(id)).toHaveClass("min-h-[48px]");
  expect(screen.getByTestId("button-page-jump")).toHaveClass("min-w-[48px]");
});

it("gives populated mobile selection, row, and pagination actions 48px targets", async () => {
  apiGet.mockImplementation((url: string) => Promise.resolve(url.includes("/sources") ? { sources: ["smoke"], source_options: [{ source_key: "smoke", source_name_zh: "示例出版来源", source_name_en: "Smoke Publisher", count: 1 }] } : url.includes("/categories") ? { categories: ["General"] } : { files: [{ url: "file-smoke", title: "Smoke", original_filename: "smoke.pdf", markdown_status: "ready", source_site: "Smoke", first_seen: "2026-01-01T00:00:00Z" }], total: 40 }));
  render(<Layout><DatabasePage /></Layout>);
  await userEvent.click(await screen.findByTestId("button-toggle-filters"));
  await userEvent.click(await screen.findByTestId("button-switch-database-view"));
  await screen.findByTestId("button-select-all-visible");
  for (const id of ["button-select-all-visible", "button-bulk-delete", "checkbox-select-mobile-0", "button-ai-explain-mobile-0", "button-preview-mobile-0", "button-download-mobile-0", "button-prev-page", "button-next-page"]) expect(screen.getByTestId(id)).toHaveClass("min-h-[48px]");
  expect(screen.getByTestId("checkbox-select-mobile-0")).toHaveClass("min-w-[48px]");
});


it("renders bilingual publisher identity and filters with its exact stable key", async () => {
  localStorage.setItem("lang", "en");
  window.history.pushState({}, "", "/database?query=source-publisher");
  apiGet.mockImplementation((url: string) => Promise.resolve(url.includes("/sources") ? { sources: ["smoke"], source_options: [{ source_key: "smoke", source_name_zh: "示例出版来源", source_name_en: "Smoke Publisher", count: 1 }] } : url.includes("/categories") ? { categories: [] } : { files: [{ url: "https://publisher.example/identity.pdf", title: "Publisher fixture", source_site: "Quick Check", source_key: "smoke", source_name_zh: "示例出版来源", source_name_en: "Smoke Publisher" }], total: 1 }));
  const user = userEvent.setup();
  render(<Layout><DatabasePage /></Layout>);
  expect((await screen.findAllByText("Smoke Publisher")).length).toBeGreaterThan(0);
  expect(screen.queryByText("Quick Check")).toBeNull();
  await user.click(screen.getByTestId("button-toggle-filters"));
  await user.selectOptions(screen.getByTestId("select-source"), "smoke");
  expect((screen.getByTestId("select-source") as HTMLSelectElement).value).toBe("smoke");
  await user.click(screen.getByTestId("toggle-lang"));
  expect((await screen.findAllByText("示例出版来源")).length).toBeGreaterThan(0);
  localStorage.setItem("lang", "en");
});


it("translates a bookmarked publisher in the summary without reloading its results", async () => {
  const bookmark = "Casualty Actuarial Society";
  localStorage.setItem("lang", "en");
  window.history.pushState({}, "", "/database?source=" + encodeURIComponent(bookmark));
  apiGet.mockClear();
  const user = userEvent.setup();
  render(<Layout><DatabasePage /></Layout>);

  expect(await screen.findByText("Casualty Actuarial Society · Grouped materials"))
    .toBeInTheDocument();
  await user.click(screen.getByTestId("button-toggle-filters"));
  expect(screen.getByTestId("select-source")).toHaveValue("cas");
  await user.click(screen.getByTestId("toggle-lang"));
  expect(await screen.findByText("美国产险精算协会 · 同一资料合并"))
    .toBeInTheDocument();
  const fileRequests = apiGet.mock.calls.filter(([url]) => url.startsWith("/api/files?"));
  expect(fileRequests).toHaveLength(1);
  expect(new URL(fileRequests[0][0], window.location.origin).searchParams.get("source")).toBe(bookmark);
});


it("shows verified publication dates at their original precision", async () => {
  localStorage.setItem("lang", "en");
  window.history.pushState({}, "", "/database?query=publication-precision&order_by=publication_date");
  apiGet.mockImplementation((url: string) => Promise.resolve(
    url.includes("/sources") ? { source_options: [] }
      : url.includes("/categories") ? { categories: [] } : {
        files: ["2026-11-09", "2026-11", "2026", null].map((publication_date, index) => ({
          url: "precision-" + index, title: "Precision sample " + index, publication_date,
        })),
        total: 4,
      },
  ));
  render(<Layout><DatabasePage /></Layout>);
  await screen.findByTestId("file-row-0");
  for (const [index, label, value] of [
    [0, "Nov 9, 2026", "2026-11-09"],
    [1, "Nov 2026", "2026-11"],
    [2, "2026", "2026"],
  ] as const) {
    expect(screen.getByTestId("text-date-" + index).querySelector("time")).toHaveAttribute("datetime", value);
    expect(screen.getByTestId("text-date-" + index)).toHaveTextContent(label);
    expect(screen.getByTestId("text-date-mobile-" + index)).toHaveTextContent("Original publication date · " + label);
  }
  expect(screen.getByTestId("text-date-3")).toHaveTextContent("Publication date pending");
});

it("keeps an unknown material intake date separate from the original URL date", async () => {
  localStorage.setItem("lang", "en");
  window.history.pushState({}, "", "/database?query=fixture-unknown-version-date&order_by=first_seen");
  apiGet.mockImplementation((url: string) => Promise.resolve(
    url.includes("/sources") ? { source_options: [] }
      : url.includes("/categories") ? { categories: [] } : {
        files: [{
          url: "fixture-unknown-version", title: "Replacement version",
          first_seen: "2026-10-15T15:00:00Z",
          ...(url.includes("view=materials") ? { material_first_seen: null } : {}),
        }],
        total: 1,
      },
  ));
  render(<Layout><DatabasePage /></Layout>);
  await screen.findByTestId("file-row-0");
  expect(screen.queryAllByText("Oct 15, 2026")).toHaveLength(0);
  await userEvent.click(screen.getByTestId("button-toggle-filters"));
  expect(screen.queryByTestId("button-bulk-delete")).not.toBeInTheDocument();
  expect(screen.queryByTestId("checkbox-include-deleted")).not.toBeInTheDocument();
  await userEvent.click(screen.getByTestId("button-switch-database-view"));
  expect((await screen.findAllByText("Oct 15, 2026")).length).toBeGreaterThan(0);
  expect(screen.getByTestId("button-bulk-delete")).toBeInTheDocument();
  expect(screen.getByTestId("checkbox-include-deleted")).toBeInTheDocument();
});

it("preserves filters and publication sort in both display modes", async () => {
  localStorage.setItem("lang", "en");
  window.history.pushState({}, "", "/database");
  const user = userEvent.setup();
  render(<Layout><DatabasePage /></Layout>);
  await user.click(await screen.findByTestId("button-toggle-filters"));
  await user.selectOptions(screen.getByTestId("select-source"), "smoke");
  await user.type(screen.getByTestId("input-search"), "report");
  await user.click(screen.getByTestId("button-sort-publication_date"));
  await user.click(screen.getByTestId("button-sort-direction"));
  for (const expectedView of ["files", "materials"]) {
    await user.click(screen.getByTestId("button-switch-database-view"));
    expect(screen.getByTestId("select-source")).toHaveValue("smoke");
    expect(screen.getByTestId("input-search")).toHaveValue("report");
    expect(screen.getByTestId("button-sort-publication_date")).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("button-sort-direction")).toHaveTextContent("Oldest first");
    expect(screen.getByRole("button", { name: expectedView === "files" ? "Show original files" : "Group materials" })).toHaveAttribute("aria-pressed", "true");
  }
});

it("keeps the direction across date fields and displays the selected secondary sort", async () => {
  localStorage.setItem("lang", "en");
  window.history.pushState({}, "", "/database");
  const user = userEvent.setup();
  render(<Layout><DatabasePage /></Layout>);
  await user.click(await screen.findByTestId("button-sort-direction"));
  const menu = screen.getByLabelText("Other sorting");
  await user.click(menu);
  await user.click(screen.getByTestId("button-sort-last_seen"));
  expect(menu).toHaveTextContent("Last seen");
  expect(menu).toHaveAccessibleName("Other sorting: Last seen");
  expect(screen.getByTestId("button-sort-last_seen")).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByTestId("button-sort-title")).toHaveAttribute("aria-pressed", "false");
  expect(menu).toHaveFocus();
  expect(screen.getByTestId("button-sort-direction")).toHaveTextContent("Oldest first");
  await user.click(menu);
  await user.click(screen.getByTestId("button-sort-title"));
  expect(menu).toHaveTextContent("Title");
  await user.click(screen.getByTestId("button-sort-direction"));
  await user.click(menu);
  await user.click(screen.getByTestId("button-sort-title"));
  expect(screen.getByTestId("button-sort-direction")).toHaveTextContent("Descending");
  await user.click(menu);
  await user.click(screen.getByTestId("button-sort-bytes"));
  expect(menu).toHaveTextContent("File size");
  await user.click(screen.getByTestId("button-sort-direction"));
  expect(screen.getByTestId("button-sort-direction")).toHaveTextContent("Smallest first");
  await user.click(menu);
  await user.click(screen.getByTestId("button-sort-bytes"));
  expect(screen.getByTestId("button-sort-direction")).toHaveTextContent("Smallest first");
  await user.click(screen.getByTestId("button-sort-publication_date"));
  expect(screen.getByTestId("button-sort-direction")).toHaveTextContent("Newest first");
  await user.click(menu);
  await user.keyboard("{Escape}");
  expect(menu.parentElement).not.toHaveAttribute("open");
});
