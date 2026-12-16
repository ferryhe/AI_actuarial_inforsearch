import "@testing-library/jest-dom/vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { AuthProvider, useAuth } from "@/context/AuthContext";
import { ApiError } from "@/lib/api";
import DatabasePage from "@/pages/Database";

const { apiGet } = vi.hoisted(() => ({ apiGet: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api")>(),
  apiGet,
}));

const permissions = ["files.read", "catalog.read"];
let reader = { id: 1, markdown: false };
let currentAuth: ReturnType<typeof useAuth>;

function Probe({ show }: { show: boolean }) {
  currentAuth = useAuth();
  return show ? <DatabasePage /> : null;
}

function Page({ show = true }: { show?: boolean }) {
  return <AuthProvider><Probe show={show} /></AuthProvider>;
}

function row(title: string) {
  return {
    title,
    url: "https://publisher.example/" + encodeURIComponent(title),
    original_filename: "introduction",
    material_key: title,
    material_first_seen: "2026-05-15T12:00:00Z",
  };
}

function responds(load: (params: URLSearchParams) => unknown) {
  apiGet.mockImplementation(async (url: string) => {
    if (url === "/api/auth/me") {
      return {
        data: {
          user: { id: reader.id, email: null, display_name: "Fixture reader", role: "registered" },
          permissions: reader.markdown ? [...permissions, "markdown.read"] : permissions,
        },
      };
    }
    if (url.startsWith("/api/files?")) {
      return load(new URLSearchParams(url.split("?")[1]));
    }
    if (url.startsWith("/api/sources")) return { source_options: [] };
    if (url.startsWith("/api/categories")) return { categories: [] };
    throw new Error("Unexpected request: " + url);
  });
}

function route(query: string) {
  window.history.replaceState(null, "", "/database?view=materials&query=" + encodeURIComponent(query));
}

async function changeReader(next: typeof reader) {
  reader = next;
  await act(async () => { await currentAuth.refresh(); });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((accept) => { resolve = accept; });
  return { promise, resolve };
}

beforeEach(() => {
  reader = { id: 1, markdown: false };
  window.scrollTo = vi.fn();
  localStorage.setItem("lang", "en");
  apiGet.mockReset();
});
afterEach(cleanup);

it("refetches materials when the same reader gains and loses Markdown access", async () => {
  route("same reader permission refresh");
  let fileRequests = 0;
  responds(() => {
    fileRequests += 1;
    return reader.markdown ? { files: [row("Verified Markdown introduction")], total: 1 } : { files: [], total: 0 };
  });
  render(<Page />);
  expect(await screen.findByTestId("empty-state")).toBeInTheDocument();

  await changeReader({ id: 1, markdown: true });
  expect((await screen.findAllByText("Verified Markdown introduction")).length).toBeGreaterThan(0);

  await changeReader({ id: 1, markdown: false });
  await waitFor(() => expect(screen.queryAllByText("Verified Markdown introduction")).toHaveLength(0));
  expect(await screen.findByTestId("empty-state")).toBeInTheDocument();
  expect(fileRequests).toBe(3);
});

it("skips a previous reader's material rows during initial navigation and failed requests", async () => {
  route("reader change and failed loading");
  const response = deferred<{ files: never[]; total: number }>();
  let secondReaderRequests = 0;
  responds(async () => {
    if (reader.id === 1) return { files: [row("Previous reader material")], total: 1 };
    secondReaderRequests += 1;
    await response.promise;
    throw new ApiError("Site temporarily unavailable", 503);
  });
  const { rerender } = render(<Page />);
  await screen.findAllByText("Previous reader material");
  rerender(<Page show={false} />);

  // Equal permissions also need an independent cache scope for the next reader.
  await changeReader({ id: 2, markdown: false });
  rerender(<Page />);
  await waitFor(() => expect(secondReaderRequests).toBe(1));
  expect(screen.queryAllByText("Previous reader material")).toHaveLength(0);
  await act(async () => { response.resolve({ files: [], total: 0 }); });
  expect(await screen.findByTestId("database-load-error")).toBeInTheDocument();
  expect(screen.queryAllByText("Previous reader material")).toHaveLength(0);
});

it("fetches adjacent pages only when a reader selects them", async () => {
  route("reader selects next page");
  const previousResponse = deferred<{ files: ReturnType<typeof row>[]; total: number }>();
  const pageRequests: string[] = [];
  responds((params) => {
    const offset = params.get("offset");
    pageRequests.push(`${reader.id}:${offset}`);
    if (reader.id === 1 && offset === "20") return previousResponse.promise;
    if (offset === "20") throw new ApiError("Next page unavailable", 503);
    return { files: [row("First page of materials")], total: 21 };
  });
  const { rerender } = render(<Page />);
  await screen.findAllByText("First page of materials");
  expect(pageRequests).toEqual(["1:0"]);
  await userEvent.click(screen.getByTestId("button-next-page"));
  await waitFor(() => expect(pageRequests).toEqual(["1:0", "1:20"]));
  rerender(<Page show={false} />);

  route("reader selects next page");
  await changeReader({ id: 2, markdown: false });
  rerender(<Page />);
  await screen.findAllByText("First page of materials");
  expect(pageRequests).toEqual(["1:0", "1:20", "2:0"]);

  await act(async () => {
    previousResponse.resolve({ files: [row("Previous reader next page")], total: 21 });
  });
  await userEvent.click(screen.getByTestId("button-next-page"));
  expect(await screen.findByTestId("database-load-error")).toBeInTheDocument();
  expect(pageRequests).toEqual(["1:0", "1:20", "2:0", "2:20"]);
  expect(screen.queryAllByText("Previous reader next page")).toHaveLength(0);
});

it("preserves deep links and requests only the first page when a search changes", async () => {
  route("deep link");
  window.history.replaceState(null, "", window.location.href + "&page=2");
  const requests: Array<[string | null, string | null]> = [];
  responds((params) => {
    const query = params.get("query");
    requests.push([query, params.get("offset")]);
    return { files: [row(query ?? "all materials")], total: 21 };
  });
  render(<Page />);
  await screen.findAllByText("deep link");
  expect(requests).toEqual([["deep link", "20"]]);

  const user = userEvent.setup();
  await user.clear(screen.getByTestId("input-search"));
  await user.type(screen.getByTestId("input-search"), "new search");
  await screen.findAllByText("new search");
  expect(requests).toEqual([["deep link", "20"], ["new search", "0"]]);
});
