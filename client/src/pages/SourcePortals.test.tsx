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
      "source_portals.title": "Source Portals",
      "source_portals.subtitle": "Browse directories.",
      "source_portals.load_error": "Could not load source portals",
      "source_portals.empty": "No source portals are available yet.",
      "source_portals.open_source": "Open source directory",
      "source_portals.updates": "Periodic updates",
      "source_portals.observation_label": state.lang === "zh" ? "采集观察" : "Collection observations",
      "source_portals.ai_details": "New AI materials ({count})",
      "source_portals.intake_total": "{count} collected records",
      "source_portals.intake_details": "Intake details ({count})",
      "source_portals.new_count": "{count} new materials",
      "source_portals.intake_new": "New material",
      "weekly.backfill_count": "{count} verified backfills",
      "weekly.other_intake_count": "{count} pending or other records",
      "source_portals.no_updates": "Future updates to this directory will be introduced here.",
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
      "source_portals.back_to_list": "Back to source portals",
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

function renderPortalApp(path = "/source-portals") {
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

beforeEach(() => {
  state.apiGet.mockReset();
  state.lang = "en";
});
afterEach(() => cleanup());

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
  expect(summary).toHaveTextContent("Verified study 1");
  expect(summary).not.toHaveTextContent("Verified study 9");
  expect(disclosure).not.toHaveAttribute("open");
  await userEvent.click(summary);
  expect(disclosure).toHaveAttribute("open");
  expect(within(disclosure).getAllByRole("link")).toHaveLength(9);
  expect(within(disclosure).getByRole("link", { name: "Verified study 9" })).toHaveAttribute("href", materials[8].url);
});

it("shows each activity date once and opens the IAA intake on demand", async () => {
  const first = "https://actuaries.org/prompting.pdf";
  const second = "https://actuaries.org/framework.pdf";
  const published = {
    ...portal,
    portal_key: "iaa-papers",
    updates: [
      {
        acquired_on: "2026-11-09",
        description_zh: "发现两份资料。",
        description_en: "Found 2 new AI materials: “Prompting for Actuaries”; “A Framework for Considering AI Risk”.",
      },
      {
        acquired_on: "2026-11-10",
        description_zh: "未发现新的资料。",
        description_en: "No new materials were found.",
      },
    ],
    intake_updates: [{
      acquired_on: "2026-11-09",
      new_count: 2,
      backfill_count: 0,
      other_count: 0,
      files: [
        { url: first, title: "Prompting for Actuaries", timing: "new", published_on: "2026-11-07" },
        { url: second, title: "A Framework for Considering AI Risk", timing: "new", published_on: "2026-11-07" },
      ],
    }],
  };
  state.apiGet.mockResolvedValue({ portals: [published] });
  const { location } = renderPortalApp();
  expect(await screen.findByTestId("source-portal-intake-counts")).toHaveTextContent("2 new materials · 0 verified backfills · 0 pending or other records");
  await userEvent.click(screen.getByRole("link", { name: "Research Topics" }));
  const [observedOnly, entry] = await screen.findAllByTestId("source-portal-activity-day");
  expect(screen.getAllByTestId("source-portal-activity-day")).toHaveLength(2);
  expect(observedOnly).toHaveTextContent("Nov 10, 2026");
  expect(observedOnly).toHaveTextContent("No new materials were found.");
  expect(observedOnly).toHaveTextContent("0 collected records");
  expect(observedOnly.querySelector("details")).toBeNull();
  expect(entry).toHaveTextContent("Nov 9, 2026");
  expect(within(entry).getByText("Found 2 AI resource leads: “Prompting for Actuaries”; “A Framework for Considering AI Risk”.")).toBeVisible();
  expect(within(entry).getByText(/2 collected records.*2 new materials/)).toBeVisible();
  expect(entry.querySelector("details")).not.toHaveAttribute("open");
  expect(screen.getByText("Prompting for Actuaries")).not.toBeVisible();
  await userEvent.click(within(entry).getByText("Intake details (2)"));
  expect(entry).toHaveTextContent("New material · 2026-11-07");
  const link = screen.getByRole("link", { name: "Prompting for Actuaries" });
  expect(link).toBeVisible();
  expect(link.getAttribute("href")).toContain(encodeURIComponent(first));
  expect(location.history).toContain("/source-portals/iaa-papers");
});

it("counts historical backfills from other sources and disables unavailable file links", async () => {
  const url = "https://example.org/2021.pdf";
  state.apiGet.mockResolvedValue({
    portals: [portal],
    other_intake_updates: [{
      acquired_on: "2026-10-12",
      new_count: 0,
      backfill_count: 1,
      other_count: 1,
      files: [
        { url, title: "2021 Report", timing: "backfill", published_on: "2021", available: true },
        { url: "https://example.org/archived.pdf", title: "Unavailable Report", timing: "other", published_on: null, available: false },
      ],
    }],
  });
  renderPortalApp();
  await userEvent.click(await screen.findByRole("link", { name: "Other Sources" }));
  const entry = await screen.findByTestId("source-portal-activity-day");
  expect(entry).toHaveTextContent("Oct 12, 2026");
  expect(entry).toHaveTextContent("0 new materials · 1 verified backfills · 1 pending or other records");
  expect(screen.getByText("Unavailable Report")).not.toBeVisible();
  await userEvent.click(within(entry).getByText("Intake details (2)"));
  expect(screen.getByRole("link", { name: "2021 Report" }).getAttribute("href")).toContain(encodeURIComponent(url));
  expect(screen.getByText("Unavailable Report")).toBeVisible();
  expect(screen.queryByRole("link", { name: "Unavailable Report" })).toBeNull();
  expect(screen.queryByTestId("source-portal-original-link")).toBeNull();
});

it.each([
  ["zh", "采集观察", "发现 1 条 AI 资料线索：「Spotlight on Andrea Cross」。 部分内容暂时无法查看。", "未发现新的 AI 资料线索。"],
  ["en", "Collection observations", "Found 1 AI resource lead: “Spotlight on Andrea Cross”. Some content could not be checked.", "No new AI resource leads were found."],
])("labels a discovered lead separately from a different backfill in %s", async (lang, label, lead, noLeads) => {
  state.lang = lang;
  state.apiGet.mockResolvedValue({ portals: [{
    ...portal,
    updates: [
      {
        acquired_on: "2026-11-10",
        description_zh: "新发现1份AI资料：「Spotlight on Andrea Cross」。 部分内容暂时无法查看。",
        description_en: "Found 1 new AI material: “Spotlight on Andrea Cross”. Some content could not be checked.",
      },
      {
        acquired_on: "2026-11-09",
        description_zh: "未发现新的AI资料。",
        description_en: "No new AI materials were found.",
      },
    ],
    intake_updates: [{
      acquired_on: "2026-11-10", new_count: 0, backfill_count: 1, other_count: 0,
      files: [{
        url: "https://example.org/introduction-to-quantum-computing",
        title: "Introduction to Quantum Computing",
        timing: "backfill",
        published_on: "2025-11-17",
      }],
    }],
  }] });
  renderPortalApp("/source-portals/soa-research-topics");

  const [observedWithIntake, observedOnly] = await screen.findAllByTestId("source-portal-activity-day");
  expect(within(observedWithIntake).getByText(label)).toBeVisible();
  expect(within(observedWithIntake).getByText(lead)).toBeVisible();
  expect(observedWithIntake).toHaveTextContent("1 collected records · 0 new materials · 1 verified backfills");
  const details = within(observedWithIntake).getByTestId("source-portal-intake-details");
  expect(details).not.toHaveAttribute("open");
  await userEvent.click(within(details).getByText("Intake details (1)"));
  expect(within(details).getByRole("link", { name: "Introduction to Quantum Computing" })).toBeVisible();
  expect(within(observedOnly).getByText(noLeads)).toBeVisible();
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
  expect(screen.getAllByRole("link", { name: "Research Topics" })[0]).toHaveAttribute("href", "/source-portals/soa-research-topics");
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
  const backLink = screen.getByRole("link", { name: "Back to source portals" });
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
  expect(screen.getByTestId("source-portal-no-updates")).toHaveTextContent("Future updates to this directory will be introduced here.");
  expect(screen.getByRole("link", { name: "Back to source portals" })).toHaveAttribute("href", "/source-portals?query=SOA&page=2");

  cleanup();
  state.apiGet.mockResolvedValue({ portals: [portal] });
  const notFoundApp = renderPortalApp("/source-portals/not-a-portal");
  expect(await screen.findByTestId("source-portal-not-found")).toHaveTextContent("Source portal not found");
  expect(screen.getByRole("link", { name: "Back to source portals" })).toHaveAttribute("href", "/source-portals");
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
