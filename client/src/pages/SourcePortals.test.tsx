import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Router, Switch } from "wouter";
import { memoryLocation } from "wouter/memory-location";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  apiGet: vi.fn(),
  lang: "en",
  translate: (key: string, values?: Record<string, string | number>) => {
    const message = ({
      "source_portals.title": state.lang === "zh" ? "来源动态" : "Source Updates",
      "source_portals.daily": "Daily collection",
      "source_portals.browse": "Browse sources",
      "source_portals.collection_day": "Collection date",
      "source_portals.no_intake": "No intake records.",
      "source_portals.after_baseline": "Published after the baseline",
      "source_portals.back_to_daily": "Back to daily collection",
      "source_portals.subtitle": "Browse directories.",
      "source_portals.load_error": "Could not load source portals",
      "source_portals.empty": "No source portals are available yet.",
      "source_portals.open_source": "Open source directory",
      "source_portals.updates": state.lang === "zh" ? "来源动态" : "Source Updates",
      "source_portals.ai_details": "Verified AI materials ({count})",
      "source_portals.full_summary": "Read the full summary",
      "source_portals.no_updates": "No public updates yet.",
      "source_portals.search_label": "Search source portals",
      "source_portals.search_placeholder": "Search by name, institution, or overview…",
      "source_portals.no_results": "No source portals match your search.",
      "source_portals.latest_update": "Latest update",
      "source_portals.no_updates_yet": "No updates yet",
      "source_portals.column_title": "Source portal",
      "source_portals.column_institution": "Institution",
      "source_portals.column_overview": "Overview",
      "source_portals.column_latest": "Latest update",
      "source_portals.pagination": "Source portal pages",
      "source_portals.previous_page": "Previous",
      "source_portals.next_page": "Next",
      "source_portals.page_label": "Page {page} of {total}",
      "source_portals.back_to_list": state.lang === "zh" ? "返回来源动态" : "Back to Source Updates",
      "source_portals.not_found_title": "Source portal not found",
      "source_portals.not_found_description": "This source portal is unavailable or may have been removed.",
      "common.refresh": "Refresh",
    } as Record<string, string>)[key] || key;
    return values ? message.replace(/\{(\w+)\}/g, (_, name) => String(values[name] ?? `{${name}}`)) : message;
  },
}));
vi.mock("@/components/Layout", () => ({
  useTranslation: () => ({ lang: state.lang, t: state.translate }),
}));
vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  apiGet: state.apiGet,
}));

import SourcePortals, { SourcePortalDetail } from "./SourcePortals";

const portal = {
  portal_key: "soa-research-topics",
  url: "https://www.soa.org/research/research-topic-list/",
  title_zh: "研究主题目录",
  title_en: "Research Topics",
  institution_zh: "美国精算师协会（SOA）",
  institution_en: "Society of Actuaries (SOA)",
  overview_zh: "汇集 SOA 按研究主题整理的资料入口。",
  overview_en: "SOA's directory of materials organized by research topic.",
  updates: [
    {
      acquired_on: "2026-11-01",
      description_zh: "这次多了「研究新进展」，可以从入口继续阅读。",
      description_en: "The directory now includes “New research”.",
    },
    {
      acquired_on: "2026-10-31",
      description_zh: "汇集 SOA 按研究主题整理的资料入口。这里可以找到「AI 精算研究」资料。",
      description_en: "SOA's directory of materials organized by research topic. You can find “AI research” here.",
    },
  ],
};

function renderPortalApp(path = "/source-portals?view=sources") {
  const location = memoryLocation({ path, record: true });
  const result = render(
    <Router hook={location.hook}>
      <Switch>
        <Route path="/source-portals/:portalKey" component={SourcePortalDetail} />
        <Route path="/source-portals" component={SourcePortals} />
      </Switch>
    </Router>,
  );
  return { ...result, location };
}

function makePortal(index: number) {
  return {
    ...portal,
    portal_key: `source-${index}`,
    title_en: `Research Topic ${index}`,
    institution_en: index === 21 ? "Target Institution" : "SOA Research Group",
    overview_en: index === 21 ? "A unique phrase for this directory." : `Overview for source ${index}.`,
    updates: index === 21 ? portal.updates : [],
  };
}

it("shows manual intake on the daily timeline without a directory check", async () => {
  const arxiv = {
    ...portal,
    portal_key: "arxiv",
    title_en: "arXiv",
    updates: [{
      acquired_on: "2027-01-01",
      description_zh: "按人工提供的链接收录了 1 篇论文。",
      description_en: "Collected 1 paper from manually supplied links.",
      manual_intake: true,
    }],
  };
  state.apiGet.mockImplementation(async (path: string) => path === "/api/source-portals"
    ? { portals: [arxiv] }
    : { intake: { arxiv: [{
      url: "https://arxiv.org/pdf/2612.34833v1",
      title: "Manual paper",
      timing: "new",
      published_on: "2026-12-21",
    }] } });
  renderPortalApp("/source-portals?day=2027-01-01");
  expect(await screen.findByText(arxiv.updates[0].description_en)).toBeInTheDocument();
  expect(await screen.findByText("Manual paper")).toBeInTheDocument();
  expect(screen.queryByText("source_portals.catalog_checked")).not.toBeInTheDocument();
});

beforeEach(() => {
  state.apiGet.mockReset();
  state.lang = "en";
});
afterEach(() => cleanup());

it("defaults to the latest public day, links verified intake and supports browsing an older day", async () => {
  const url = "https://www.soa.org/archive.pdf";
  state.apiGet.mockImplementation(async (path: string) => {
    if (path === "/api/source-portals") return { portals: [portal, { ...portal, portal_key: "older", updates: [portal.updates[1]] }] };
    if (path.endsWith("2026-11-01")) {
      return { intake: { [portal.portal_key]: [
        { url, title: "Archived report", timing: "backfill", published_on: "2024-06-01", since_baseline: true },
      ] } };
    }
    return { intake: {} };
  });
  const user = userEvent.setup();
  renderPortalApp("/source-portals");
  expect(await screen.findByRole("combobox", { name: "Collection date" })).toHaveValue("2026-11-01");
  expect(await screen.findAllByTestId("source-daily-row")).toHaveLength(1);
  const details = await screen.findByTestId("source-daily-intake");
  expect(details).not.toHaveAttribute("open");
  await user.click(details.querySelector("summary")!);
  const file = within(details).getByRole("link", { name: "Archived report" });
  expect(new URL(file.getAttribute("href")!, "http://localhost").searchParams.get("url")).toBe(url);
  expect(details).toHaveTextContent("Published after the baseline");
  await user.selectOptions(screen.getByRole("combobox"), "2026-10-31");
  expect(await screen.findAllByText("No intake records.")).toHaveLength(2);
  expect(screen.queryByText("Archived report")).not.toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: "Browse sources" }));
  expect(await screen.findAllByTestId("source-portal-row")).toHaveLength(2);
});

it("collapses verified AI titles while keeping all original links available", async () => {
  const materials = Array.from({ length: 9 }, (_, index) => ({
    url: `https://www.soa.org/study-${index + 1}.pdf`, title: `Verified study ${index + 1}`,
  }));
  state.apiGet.mockResolvedValue({ portals: [{
    ...portal,
    updates: [{ ...portal.updates[0], ai_discovery: { materials, partial: false } }],
  }] });
  renderPortalApp(`/source-portals/${portal.portal_key}`);
  const disclosure = await screen.findByTestId("source-portal-ai-details");
  const summary = disclosure.querySelector("summary")!;
  expect(summary).toHaveTextContent("9");
  expect(summary).not.toHaveTextContent("Verified study 1");
  expect(summary).not.toHaveTextContent("Verified study 9");
  expect(disclosure).not.toHaveAttribute("open");
  await userEvent.click(summary);
  expect(disclosure).toHaveAttribute("open");
  expect(within(disclosure).getAllByRole("link")).toHaveLength(9);
  expect(within(disclosure).getByRole("link", { name: "Verified study 9" })).toHaveAttribute("href", materials[8].url);
});

it.each(["zh", "en"])("links collected daily discoveries to their local details in %s", async (language) => {
  state.lang = language;
  const directory = "https://www.institutdesactuaires.com/memoires";
  const collected = `${directory}?id=1`;
  const unavailable = `${directory}?id=2`;
  const discoveryOnly = `${directory}?id=3`;
  const materials = [
    { url: collected, title: "ALBARIC L." },
    { url: unavailable, title: "CHOUSSAT T." },
    { url: discoveryOnly, title: "TIERNY B." },
  ];
  const entry = {
    url: collected, title: "ALBARIC L.", title_zh: "寿险偿付能力预测", title_en: "Predicting life insurance solvency",
    timing: "other", published_on: null, available: true,
  };
  state.apiGet.mockImplementation(async (path: string) => path === "/api/source-portals"
    ? { portals: [{ ...portal, updates: [{ ...portal.updates[0], ai_discovery: { materials, partial: false } }] }] }
    : { intake: { [portal.portal_key]: [entry, { ...entry, url: unavailable, available: false }] } });
  renderPortalApp("/source-portals?day=2026-11-01");
  await screen.findByTestId("source-daily-intake");
  const disclosure = screen.getByTestId("source-portal-ai-details");
  await userEvent.click(disclosure.querySelector("summary")!);

  const link = within(disclosure).getByRole("link", { name: language === "zh" ? entry.title_zh : entry.title_en });
  const detail = new URL(link.getAttribute("href")!, "http://localhost");
  expect(detail.pathname).toBe("/file-detail");
  expect(detail.searchParams.get("url")).toBe(collected);
  expect(detail.searchParams.get("from")).toBe("/source-portals?day=2026-11-01");
  expect(within(disclosure).getByRole("link", { name: "CHOUSSAT T." })).toHaveAttribute("href", unavailable);
  expect(within(disclosure).getByRole("link", { name: "TIERNY B." })).toHaveAttribute("href", discoveryOnly);
});

it("waits for daily intake before presenting discovery links", async () => {
  const materials = [{ url: "https://www.soa.org/report.pdf", title: "Discovered report" }];
  const pendingIntake = new Promise<never>(() => {});
  state.apiGet.mockImplementation((path: string) => path === "/api/source-portals"
    ? Promise.resolve({ portals: [{
      ...portal,
      updates: [{ ...portal.updates[0], ai_discovery: { materials, partial: false } }],
    }] })
    : pendingIntake);
  renderPortalApp("/source-portals?day=2026-11-01");

  expect(await screen.findByText("source_portals.loading_intake")).toBeVisible();
  expect(screen.queryByTestId("source-portal-ai-details")).not.toBeInTheDocument();
});

it.each(["legacy", "verified"])("keeps a long %s public summary short until expanded", async (kind) => {
  const firstLine = "The directory added several research topics.";
  const detail = "The longer published directory summary is still available in the disclosure.";
  const discovery = kind === "verified"
    ? { materials: [{ url: "https://www.soa.org/verified.pdf", title: "A verified report" }], partial: false }
    : undefined;
  state.apiGet.mockResolvedValue({ portals: [{
    ...portal,
    updates: [{
      ...portal.updates[0],
      description_en: [discovery && "Found 1 new AI material: A verified report.", firstLine, detail].filter(Boolean).join("\n"),
      ai_discovery: discovery,
    }],
  }] });
  renderPortalApp(`/source-portals/${portal.portal_key}`);

  expect(await screen.findByText(firstLine, { exact: true })).toBeVisible();
  const disclosure = screen.getByTestId(discovery ? "source-portal-ai-details" : "source-portal-summary-details");
  expect(disclosure).not.toHaveAttribute("open");
  expect(within(disclosure).getByText(new RegExp(detail))).not.toBeVisible();
  await userEvent.click(disclosure.querySelector("summary")!);
  expect(within(disclosure).getByText(new RegExp(detail))).toBeVisible();
  if (discovery) {
    expect(within(disclosure).getByRole("link", { name: "A verified report" })).toBeVisible();
  }
});

it("uses only public summaries for the list date and the daily timeline", async () => {
  state.lang = "zh";
  state.apiGet.mockResolvedValue({
    portals: [{
      ...portal,
      updates: [
        {
          acquired_on: "2026-11-10",
          description_zh: "未发现新的AI资料。",
          description_en: "No new AI materials were found.",
        },
        ...portal.updates,
      ],
      intake_updates: [{ acquired_on: "2026-11-12", files: [{ title: "Internal intake" }] }],
      catalog_runs: [{ date_local: "2026-11-13", run_id: "internal-run-id" }],
    }],
    other_intake_updates: [{ acquired_on: "2026-11-14", files: [] }],
  });
  renderPortalApp();

  expect(await screen.findByRole("heading", { name: "来源动态" })).toBeVisible();
  const row = await screen.findByTestId("source-portal-row");
  expect(row.querySelector("time")).toHaveAttribute("dateTime", "2026-11-10");
  expect(screen.getAllByTestId("source-portal-row")).toHaveLength(1);
  await userEvent.click(screen.getByRole("link", { name: portal.title_zh }));

  const updates = await screen.findAllByTestId("source-portal-activity-day");
  expect(updates.map((entry) => entry.querySelector("time")?.dateTime)).toEqual([
    "2026-11-10", "2026-11-01", "2026-10-31",
  ]);
  expect(updates[0]).toHaveTextContent("未发现新的 AI 资料线索。");
  expect(updates[0].querySelector("details")).toBeNull();
  expect(updates[1]).toHaveTextContent(portal.updates[0].description_zh);
  expect(screen.queryByText("Internal intake")).not.toBeInTheDocument();
  expect(screen.queryByTestId("source-portal-catalog-run")).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "返回来源动态" })).toHaveAttribute("href", "/source-portals?view=sources");
});

it.each(["en", "zh"])("shows three SOA AI entry links in %s and keeps other cards' single link", async (language) => {
  state.lang = language;
  const ai = {
    ...portal,
    portal_key: "soa-artificial-intelligence",
    url: "https://www.soa.org/programs/ai-resources/",
    title_en: "Artificial Intelligence",
    title_zh: "人工智能专题",
    entry_links: [
      { url: "https://www.soa.org/programs/ai-resources/", title_en: "SOA AI Resources", title_zh: "SOA 人工智能资源" },
      { url: "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/", title_en: "SOA AI Research Reports", title_zh: "SOA 人工智能研究报告目录" },
      { url: "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/", title_en: "SOA AI Bulletin", title_zh: "SOA 人工智能公报" },
    ],
  };
  state.apiGet.mockResolvedValue({ portals: [ai, portal] });
  renderPortalApp("/source-portals/soa-artificial-intelligence");

  expect(await screen.findByTestId("source-portal-detail")).toBeInTheDocument();
  const links = screen.getAllByTestId("source-portal-entry-link");
  expect(links).toHaveLength(3);
  expect(links.map((link) => link.getAttribute("href"))).toEqual(ai.entry_links.map((entry) => entry.url));
  expect(links.map((link) => link.textContent)).toEqual(ai.entry_links.map((entry) => language === "zh" ? entry.title_zh : entry.title_en));
  expect(screen.getByText(language === "zh" ? "这次多了「研究新进展」，可以从入口继续阅读。" : "The directory now includes “New research”.")).toBeInTheDocument();

  cleanup();
  renderPortalApp("/source-portals/soa-research-topics");
  expect(await screen.findByTestId("source-portal-original-link")).toHaveAttribute("href", portal.url);
  expect(screen.queryByTestId("source-portal-entry-link")).not.toBeInTheDocument();
});

it("shows compact rows without exposing update prose", async () => {
  state.apiGet.mockResolvedValue({ portals: [portal, { ...portal, portal_key: "empty-history", updates: [] }] });
  renderPortalApp();

  expect(await screen.findAllByRole("link", { name: "Research Topics" })).toHaveLength(2);
  expect(screen.getAllByText("SOA's directory of materials organized by research topic.")).toHaveLength(2);
  expect(screen.getByRole("columnheader", { name: "Latest update" })).toBeInTheDocument();
  expect(screen.getByText("Nov 1, 2026")).toBeInTheDocument();
  expect(screen.getByText("No updates yet")).toBeInTheDocument();
  expect(screen.queryByText("The directory now includes “New research”.")).not.toBeInTheDocument();
  expect(screen.queryByText("SOA's directory of materials organized by research topic. You can find “AI research” here.")).not.toBeInTheDocument();
  expect(screen.getAllByRole("link", { name: "Research Topics" })[0]).toHaveAttribute("href", "/source-portals/soa-research-topics?view=sources");
});

it("searches names, institutions, and overviews and keeps the query in the URL", async () => {
  state.apiGet.mockResolvedValue({ portals: Array.from({ length: 21 }, (_, index) => makePortal(index + 1)) });
  const user = userEvent.setup();
  const { location } = renderPortalApp();

  expect((await screen.findAllByTestId("source-portal-row"))).toHaveLength(20);
  const search = screen.getByRole("searchbox", { name: "Search source portals" });
  fireEvent.change(search, { target: { value: "unique phrase" } });

  expect(await screen.findByRole("link", { name: "Research Topic 21" })).toBeInTheDocument();
  expect(screen.getAllByTestId("source-portal-row")).toHaveLength(1);
  expect(location.history.at(-1)).toBe("/source-portals?query=unique+phrase");
  expect(screen.queryByTestId("source-portals-pagination")).not.toBeInTheDocument();

  await user.clear(search);
  await user.type(search, "Research Topic 7");
  expect(await screen.findByRole("link", { name: "Research Topic 7" })).toBeInTheDocument();
  expect(screen.getAllByTestId("source-portal-row")).toHaveLength(1);

  await user.clear(search);
  await user.type(search, "Target Institution");
  expect(await screen.findByRole("link", { name: "Research Topic 21" })).toBeInTheDocument();
  expect(screen.getAllByTestId("source-portal-row")).toHaveLength(1);
  expect(location.history.at(-1)).toBe("/source-portals?query=Target+Institution");
});

it("paginates and returns from a detail page to the same list page", async () => {
  state.apiGet.mockResolvedValue({ portals: Array.from({ length: 21 }, (_, index) => makePortal(index + 1)) });
  const user = userEvent.setup();
  const { location } = renderPortalApp("/source-portals?page=2");

  expect(await screen.findAllByTestId("source-portal-row")).toHaveLength(1);
  expect(screen.getByTestId("source-portals-page-label")).toHaveTextContent("Page 2 of 2");
  const portalLink = screen.getByRole("link", { name: "Research Topic 21" });
  expect(portalLink).toHaveAttribute("href", "/source-portals/source-21?page=2");
  await user.click(portalLink);

  expect(await screen.findByTestId("source-portal-detail-title")).toHaveTextContent("Research Topic 21");
  expect(screen.getByText("The directory now includes “New research”.")).toBeInTheDocument();
  expect(screen.getByTestId("source-portal-original-link")).toHaveAttribute("href", portal.url);
  const backLink = screen.getByRole("link", { name: "Back to Source Updates" });
  expect(backLink).toHaveAttribute("href", "/source-portals?page=2");
  await user.click(backLink);

  expect(await screen.findByTestId("source-portals-page-label")).toHaveTextContent("Page 2 of 2");
  expect(screen.getAllByTestId("source-portal-row")).toHaveLength(1);
  expect(location.history.at(-1)).toBe("/source-portals?page=2");
});

it("supports direct detail routes, empty history, and a returnable not-found state", async () => {
  state.apiGet.mockResolvedValue({ portals: [{ ...portal, updates: [] }] });
  renderPortalApp("/source-portals/soa-research-topics?query=SOA&page=2");

  expect(await screen.findByTestId("source-portal-detail")).toBeInTheDocument();
  expect(screen.getByTestId("source-portal-no-updates")).toHaveTextContent("No public updates yet.");
  expect(screen.getByRole("link", { name: "Back to Source Updates" })).toHaveAttribute("href", "/source-portals?query=SOA&page=2");

  cleanup();
  state.apiGet.mockResolvedValue({ portals: [portal] });
  const notFoundApp = renderPortalApp("/source-portals/not-a-portal");
  expect(await screen.findByTestId("source-portal-not-found")).toHaveTextContent("Source portal not found");
  expect(screen.getByRole("link", { name: "Back to Source Updates" })).toHaveAttribute("href", "/source-portals?view=sources");
  expect(notFoundApp.location.history[0]).toBe("/source-portals/not-a-portal");
});

it("offers a retry after the source portal request fails", async () => {
  state.apiGet.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({ portals: [portal] });
  const user = userEvent.setup();
  renderPortalApp();

  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load source portals");
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByRole("link", { name: "Research Topics" })).toBeInTheDocument();
  expect(state.apiGet).toHaveBeenCalledTimes(2);
});
