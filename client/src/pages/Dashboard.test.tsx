import "@testing-library/jest-dom/vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import Dashboard from "./Dashboard";

const mocks = vi.hoisted(() => ({ apiGet: vi.fn(), weekly: vi.fn() }));
vi.mock("@/lib/api", () => ({ apiGet: mocks.apiGet }));
vi.mock("@/lib/weekly-dashboard", () => ({ loadLatestWeeklyDashboard: mocks.weekly }));
vi.mock("@/components/Layout", () => ({
  useTranslation: () => ({ lang: "en", t: (key: string) => key }),
}));

afterEach(cleanup);

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((accept) => { resolve = accept; });
  return { promise, resolve };
}

it("shows totals and categories independently while the weekly snapshot is pending", async () => {
  const stats = deferred<{ total_files: number; total_sources: number }>();
  const categories = deferred<{ categories: string[] }>();
  const weekly = deferred<{ status: string }>();
  mocks.apiGet.mockImplementation((path: string) => path === "/api/stats" ? stats.promise : categories.promise);
  mocks.weekly.mockReturnValue(weekly.promise);

  render(<Dashboard />);
  await act(async () => stats.resolve({ total_files: 42, total_sources: 7 }));
  expect(screen.getByTestId("stat-dashboard.original_files")).toHaveTextContent("42");
  expect(screen.queryByTestId("category-row-0")).toBeNull();

  await act(async () => categories.resolve({ categories: ["Pricing"] }));
  expect(screen.getByTestId("category-row-0")).toHaveTextContent("Pricing");
  expect(screen.queryByText("dashboard.snapshot_unavailable")).toBeNull();

  await act(async () => weekly.resolve({ status: "unavailable" }));
  expect(screen.getByText("dashboard.snapshot_unavailable")).toBeInTheDocument();
  expect(screen.getByTestId("stat-dashboard.original_files")).toHaveTextContent("42");
});
