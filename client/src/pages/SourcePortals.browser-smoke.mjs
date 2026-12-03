import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright-core";

const browser = await chromium.launch({
  executablePath: process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe",
  headless: true,
});
const base = process.env.SMOKE_URL || "http://127.0.0.1:5185";
const portals = Array.from({ length: 21 }, (_, index) => {
  const number = index + 1;
  return {
    portal_key: `source-${number}`,
    url: `https://example.org/research/source-${number}`,
    title_zh: `研究入口 ${number}`,
    title_en: `Research Topic ${number}`,
    institution_zh: number === 21 ? "特别机构" : `机构 ${number}`,
    institution_en: number === 21 ? "Special Target Institution" : `Institution ${number}`,
    overview_zh: `第 ${number} 个资料入口的简短介绍。`,
    overview_en: `Brief overview for source ${number}.`,
    updates: number === 20 ? [] : [{
      acquired_on: "2026-11-01",
      description_zh: `动态全文 ${number}，详情页才会显示。`,
      description_en: `Full update prose for source ${number}, shown only on its detail page.`,
    }],
  };
});
portals[0].portal_key = "soa-artificial-intelligence";
portals[0].title_zh = "人工智能专题";
portals[0].title_en = "Artificial Intelligence";
portals[0].entry_links = [
  { url: "https://www.soa.org/programs/ai-resources/", title_zh: "SOA 人工智能资源", title_en: "SOA AI Resources" },
  { url: "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/", title_zh: "SOA 人工智能研究报告目录", title_en: "SOA AI Research Reports" },
  { url: "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/", title_zh: "SOA 人工智能公报", title_en: "SOA AI Bulletin" },
];
portals[0].updates.push({
  acquired_on: "2026-11-02",
  description_zh: "未发现新的 AI 资料。",
  description_en: "No new AI materials were found.",
});
portals[0].intake_updates = [{
  acquired_on: "2026-11-01",
  new_count: 1,
  backfill_count: 0,
  other_count: 0,
  files: [{
    url: "https://example.org/research/new-material.pdf",
    title: "New AI Study",
    timing: "new",
    published_on: "2026-10-31",
  }],
}];
portals[1].portal_key = "soa-research-topics";
const original = "https://www.soa.org/globalassets/assets/files/resources/research-report/2025/2025-10-provider-use-ai-healthcare.pdf";
const sharedRun = {
  run_id: "a".repeat(64), site_id: "soa", date_local: "2026-12-02",
  history_remaining: 1, history_cursor: original,
  request_count: 1, request_limit: 30,
  progress: { changed: { finished: 0 }, history: { finished: 1 } },
  discoveries: [], originals: [], stops: [], targets: { china: [], overseas: [] },
};
portals[0].catalog_runs = [{ ...sharedRun, baseline: "first" }];
portals[1].catalog_runs = [{
  ...sharedRun, baseline: "not_recorded",
  originals: [{ url: original, event: "intake", targets: {} }],
}];
const otherCursor = "https://actuaries.org/paper/example/";
portals[2].catalog_runs = [{ ...sharedRun, site_id: "iaa", baseline: "first", history_cursor: otherCursor }];
const fixture = process.env.SOA_ROTATION_REPLAY;
const replays = fixture ? JSON.parse(await readFile(fixture, "utf8")) : [null];

try {
  for (const [index, replay] of replays.entries()) for (const language of ["en", "zh"]) {
    for (const viewport of [{ width: 1280, height: 800 }, { width: 375, height: 812 }]) {
      const page = await browser.newPage({ viewport });
      const portalRows = replay
        ? portals.map((portal) => ({ ...portal, catalog_runs: replay[portal.portal_key] ?? portal.catalog_runs }))
        : portals;
      const calls = [];
      await page.addInitScript((value) => localStorage.setItem("lang", value), language);
      await page.route("**/api/**", (route) => {
        const { pathname } = new URL(route.request().url());
        calls.push({ method: route.request().method(), pathname });
        const body = pathname === "/api/auth/me"
          ? { data: { require_auth: false, authenticated: true, user: { id: 1, role: "admin", is_active: true }, permissions: ["files.read", "stats.read"] } }
          : pathname === "/api/source-portals" ? { portals: portalRows } : {};
        return route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
      });

      await page.goto(base);
      const sourceEntry = page.locator('a[data-testid^="stat-"][href="/source-portals"]');
      await sourceEntry.waitFor();
      await sourceEntry.click();
      await page.waitForURL(/\/source-portals$/);

      await page.goto(`${base}/source-portals`);
      await page.getByTestId("source-portals-title").waitFor();
      await page.getByTestId("source-portals-list").waitFor();
      assert.equal(await page.getByTestId("source-portal-row").count(), 20);
      if (viewport.width >= 640) {
        assert.equal(await page.getByRole("columnheader").count(), 4);
      }
      assert.equal(await page.getByText(language === "zh" ? "动态全文 1，详情页才会显示。" : "Full update prose for source 1, shown only on its detail page.").count(), 0);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      await page.goto(`${base}/source-portals/soa-artificial-intelligence`);
      await page.getByTestId("source-portal-detail").waitFor();
      const entryLinks = page.getByTestId("source-portal-entry-link");
      assert.equal(await entryLinks.count(), 3);
      for (const [index, entry] of portals[0].entry_links.entries()) {
        assert.equal(await entryLinks.nth(index).getAttribute("href"), entry.url);
        assert.equal((await entryLinks.nth(index).innerText()).trim(), language === "zh" ? entry.title_zh : entry.title_en);
      }
      assert.equal(await page.getByText(language === "zh" ? portals[0].updates[0].description_zh : portals[0].updates[0].description_en).count(), 1);
      const activity = page.getByTestId("source-portal-activity-day");
      assert.deepEqual(await activity.locator("time").evaluateAll((nodes) => nodes.map((node) => node.dateTime)), ["2026-12-02", "2026-11-02", "2026-11-01"]);
      assert.equal(await activity.nth(1).locator("details").count(), 0);
      assert.ok((await activity.nth(1).innerText()).includes(language === "zh" ? "当天入库 0 条" : "0 collected records"));
      const intake = activity.nth(2).getByTestId("source-portal-intake-details");
      const file = intake.getByText("New AI Study", { exact: true });
      assert.equal(await file.isVisible(), false);
      await intake.locator("summary").focus();
      await page.keyboard.press("Enter");
      await file.waitFor({ state: "visible" });
      await intake.locator("summary").click();
      await file.waitFor({ state: "hidden" });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      const zh = language === "zh";
      const sharedLabel = zh ? "SOA 轮转共用" : "Shared across the SOA rotation";
      const history = zh ? "历史队列剩余 1" : "Historical queue remaining: 1";
      const progress = zh ? "增量完成 0 项、历史完成 1 项" : "Completed work: 0 incremental and 1 historical";
      const cursor = zh ? "历史续采位置" : "Historical cursor";
      const discoveries = zh ? "新链接 0 个网页、0 份文件" : "New links: 0 pages and 0 files";
      for (const [key, baseline, originalCount] of [
        ["soa-artificial-intelligence", zh ? "首次基线" : "First baseline", 0],
        ["soa-research-topics", zh ? "未记录" : "Not recorded", 1],
        ["source-3", zh ? "首次基线" : "First baseline", 0],
      ]) {
        await page.goto(`${base}/source-portals/${key}`);
        const run = page.getByTestId("source-portal-catalog-run");
        await run.locator("summary").click();
        assert.ok((await run.locator("summary").innerText()).includes(baseline));
        const shared = run.getByRole("group", { name: sharedLabel });
        if (key === "source-3") {
          assert.equal(await shared.count(), 0);
          const summary = await run.innerText();
          for (const expected of [history, progress, cursor, otherCursor]) assert.ok(summary.includes(expected));
        } else {
          assert.equal(await shared.count(), 1, `${key} ${language} ${viewport.width} shared rotation scope`);
          const summary = await shared.innerText();
          for (const expected of [sharedLabel, history, progress, cursor, original]) assert.ok(summary.includes(expected));
          assert.ok(!summary.includes(discoveries));
          assert.equal(await shared.locator("a").count(), 0);
        }
        assert.ok((await run.innerText()).includes(discoveries));
        assert.equal(await run.locator(`a[href="${original}"]`).count(), originalCount);
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      }
      await page.goto(`${base}/source-portals`);
      await page.getByTestId("source-portals-list").waitFor();
      if (viewport.width === 375) {
        const row = page.getByTestId("source-portal-row").nth(19);
        const cells = row.locator(":scope > [role='cell']");
        const [rowBox, titleBox, overviewBox, statusBox] = await Promise.all([
          row.boundingBox(),
          cells.nth(0).boundingBox(),
          cells.nth(2).boundingBox(),
          cells.nth(3).boundingBox(),
        ]);
        assert.ok(rowBox && titleBox && overviewBox && statusBox);
        assert.ok(titleBox.width >= rowBox.width * 0.85);
        assert.ok(statusBox.width >= rowBox.width * 0.85);
        assert.ok(titleBox.y < overviewBox.y && overviewBox.y < statusBox.y);
        assert.equal((await cells.nth(3).innerText()).trim(), language === "zh" ? "暂无动态" : "No updates yet");
      }

      await page.getByTestId("source-portals-pagination-next").click();
      await page.waitForURL(/\/source-portals\?page=2$/);
      await page.getByTestId("source-portal-row").first().waitFor({ state: "visible" });
      assert.equal(await page.getByTestId("source-portal-row").count(), 1);
      const targetTitle = language === "zh" ? "研究入口 21" : "Research Topic 21";
      await page.getByRole("link", { name: targetTitle }).focus();
      await page.keyboard.press("Enter");
      await page.getByTestId("source-portal-detail-title").waitFor();
      await page.waitForURL(/\/source-portals\/source-21\?page=2$/);
      assert.equal(await page.getByTestId("source-portal-original-link").getAttribute("href"), portals[20].url);
      assert.equal(await page.getByText(language === "zh" ? "动态全文 21，详情页才会显示。" : "Full update prose for source 21, shown only on its detail page.").count(), 1);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      await page.getByTestId("source-portal-back").click();
      await page.waitForURL(/\/source-portals\?page=2$/);
      await page.getByRole("link", { name: targetTitle }).waitFor({ state: "visible" });

      const search = page.getByTestId("input-source-portal-search");
      await search.fill("Special Target Institution");
      await page.waitForURL(/\/source-portals\?query=Special\+Target\+Institution$/);
      await page.getByRole("link", { name: targetTitle }).waitFor({ state: "visible" });
      assert.equal(await page.getByTestId("source-portal-row").count(), 1);
      await page.getByRole("link", { name: targetTitle }).click();
      await page.waitForURL(/\/source-portals\/source-21\?query=Special\+Target\+Institution$/);
      await page.getByTestId("source-portal-back").click();
      await page.waitForURL(/\/source-portals\?query=Special\+Target\+Institution$/);
      await page.getByRole("link", { name: targetTitle }).waitFor({ state: "visible" });

      await page.goto(`${base}/source-portals/source-20`);
      await page.getByTestId("source-portal-detail-title").waitFor();
      await page.getByTestId("source-portal-no-updates").waitFor();
      await page.goto(`${base}/source-portals/unknown-entry`);
      await page.getByTestId("source-portal-not-found").waitFor();
      await page.getByTestId("source-portal-back").click();
      await page.waitForURL(`${base}/source-portals`);
      assert.ok(calls.every(({ method, pathname }) => method === "GET" && !/generate|retry/.test(pathname)));
      await page.close();
      console.log(`Source portal scope passed for ${replay ? `target ${index + 1}` : "fixture"}, ${language}, ${viewport.width}px.`);
    }
  }
  console.log("Source portal list/detail smoke passed in English and Chinese at desktop and mobile widths.");
} finally {
  await browser.close();
}
