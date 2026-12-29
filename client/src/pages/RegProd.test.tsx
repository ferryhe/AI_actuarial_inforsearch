import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "@/App";

const US = {
  region_id: "US",
  status: "open",
  release_id: "local+release",
  snapshot_id: "local-snapshot",
  published_at: "2026-12-20T08:00:00Z",
  counts: { regulations: 381, products: 260, product_documents: 1612, carriers: 85, product_lines: 15 },
};
const HK = { region_id: "HK", status: "preparing" };
const BOUNDARIES = { features: [{ id: "US", geometry: { type: "Polygon",
  coordinates: [[[-120, 30], [-120, 48], [-80, 48], [-80, 30], [-120, 30]]] } }] };

function authResponse(registered: boolean) {
  return Response.json({ data: {
    permissions: ["files.read"],
    user: registered ? { id: 1, email: "market@test.example", is_active: true, role: "registered", display_name: "Reader" } : null,
  } });
}

function mockNetwork({ ready = true, map = true, preparing = false, hkOpen = false, registered = false,
  authReply = () => Promise.resolve(authResponse(registered)) } = {}) {
  const fetch = vi.fn(async (path: string) => {
    if (path === "/api/v1/reg-prod/markets") {
      return ready ? Response.json({ markets: [preparing ? { region_id: "US", status: "preparing" } : US,
        hkOpen ? { ...US, region_id: "HK", release_id: "hk-fixture" } : HK], preview: true })
        : new Response(null, { status: 503 });
    }
    if (path === "/globe/country-boundaries.json") {
      return map ? Response.json(BOUNDARIES) : new Response(null, { status: 404 });
    }
    if (path === "/api/auth/me") return authReply();
    if (path.startsWith("/api/globe?")) {
      return Response.json({ years: [2026], year: 2026, current_year: 2026, total: 7, files: [],
        sources: [{ key: "mock", name_en: "Mock", location: "US", count: 7 }] });
    }
    return Response.json({ data: {} });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

beforeEach(() => {
  window.history.replaceState(null, "", "/reg_prod");
  localStorage.clear();
  sessionStorage.clear();
  vi.spyOn(navigator, "language", "get").mockReturnValue("zh-CN");
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Regulations & Products", () => {
  it.each([true, false])("opens an available Hong Kong market (registered %s)", async (registered) => {
    mockNetwork({ hkOpen: true, registered });
    render(<App />);
    await userEvent.click(await screen.findByRole("button", { name: /Hong Kong/ }));
    const name = registered ? "Explore Hong Kong" : "Sign in to explore Hong Kong";
    expect(await screen.findByRole("link", { name })).toHaveAttribute("href",
      registered ? "/reg_prod/hk" : "/login?next=%2Freg_prod%2Fhk");
  });

  it.each([true, false])("uses the canonical market link until the session check completes (registered %s)", async (registered) => {
    let finishAuth: () => void = () => {};
    const pending = new Promise<Response>((resolve) => {
      finishAuth = () => resolve(authResponse(registered));
    });
    mockNetwork({ authReply: () => pending });
    render(<App />);

    const entry = await screen.findByRole("link", { name: /explore (?:the )?United States/i });
    expect(entry).toHaveAttribute("href", "/reg_prod/us");
    expect(entry).toHaveAccessibleName("Explore United States");

    await act(async () => { finishAuth(); });
    if (registered) {
      expect(screen.getByRole("link", { name: "Explore United States" })).toHaveAttribute("href", "/reg_prod/us");
    } else {
      expect(screen.getByRole("link", { name: "Sign in to explore the United States" })).toHaveAttribute("href", "/login?next=%2Freg_prod%2Fus");
    }
  });

  it("lets the gateway check the session while logout refreshes the reader identity", async () => {
    let finishAuth: () => void = () => {};
    const pending = new Promise<Response>((resolve) => {
      finishAuth = () => resolve(authResponse(false));
    });
    const authReply = vi.fn(() => pending).mockResolvedValueOnce(authResponse(true));
    mockNetwork({ authReply });
    render(<App />);
    expect(await screen.findByRole("link", { name: "Explore United States" })).toHaveAttribute("href", "/reg_prod/us");

    await userEvent.click(await screen.findByTestId("button-logout"));
    await waitFor(() => expect(authReply).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("link", { name: "Explore United States" })).toHaveAttribute("href", "/reg_prod/us");
    await act(async () => { finishAuth(); });
  });

  it("selects without navigating and restores the zoom, rotation and focus when reopened", async () => {
    mockNetwork({ registered: true });
    const user = userEvent.setup();
    const page = render(<App />);
    const explore = await screen.findByRole("link", { name: "Explore United States" });
    expect(explore).toHaveAttribute("href", "/reg_prod/us");
    expect(screen.getByText("Local preview")).toBeInTheDocument();
    expect(screen.getByText("1,612")).toBeInTheDocument();
    expect(localStorage.getItem("lang")).toBeNull();

    const map = screen.getByRole("img", { name: "Interactive globe" });
    map.setPointerCapture = vi.fn();
    const pin = map.querySelector('g[data-location="US"] circle');
    expect(pin).toBeTruthy();
    if (pin) await user.pointer({ keys: "[MouseLeft]", target: pin });
    expect(map.setPointerCapture).toHaveBeenCalled();
    expect(location.pathname).toBe("/reg_prod");
    await user.click(screen.getByRole("button", { name: /Hong Kong/ }));
    expect(screen.queryByRole("link", { name: /^Explore/ })).toBeNull();
    expect(map.querySelector('[data-location="HK"]')).toBeTruthy();
    const us = screen.getByRole("button", { name: /United States/ });
    us.focus();
    await user.keyboard("{Enter}");
    expect(us).toHaveAttribute("aria-pressed", "true");
    fireEvent.keyDown(map, { key: "ArrowRight" });
    await user.click(screen.getByRole("button", { name: "Zoom in" }));
    fireEvent.keyDown(map, { key: "Enter" });
    const marker = map.querySelector('g[data-location="US"]')?.getAttribute("transform");
    const orbit = map.querySelector("circle")?.getAttribute("r");
    expect(marker).toBeTruthy();
    expect(orbit).not.toBe("204");
    expect(location.pathname).toBe("/reg_prod");

    window.addEventListener("click", (event) => event.preventDefault(), { once: true });
    await user.click(screen.getByRole("link", { name: "Explore United States" }));
    page.unmount();
    render(<App />);
    const restored = await screen.findByRole("button", { name: /United States/ });
    expect(restored).toHaveFocus();
    const restoredMap = screen.getByRole("img", { name: "Interactive globe" });
    expect(restoredMap.querySelector('g[data-location="US"]')).toHaveAttribute("transform", marker);
    expect(restoredMap.querySelector("circle")).toHaveAttribute("r", orbit);
  });

  it("keeps the list usable with a failed map and shows a retry when the API is unavailable", async () => {
    mockNetwork({ ready: false, map: false });
    const user = userEvent.setup();
    render(<App />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Market summaries are temporarily unavailable.");
    expect(screen.queryByText("Open markets")).toBeNull();
    mockNetwork({ map: false });
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("The globe could not load. Select a market from the list.")).toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "Sign in to explore the United States" })).toHaveAttribute("href", "/login?next=%2Freg_prod%2Fus");
  });

  it("uses saved language and theme and keeps a preparing US market closed", async () => {
    localStorage.setItem("lang", "zh");
    localStorage.setItem("theme", "dark");
    sessionStorage.setItem("reg-prod:entry-lang", "en");
    mockNetwork({ preparing: true });
    render(<App />);
    expect(await screen.findByRole("heading", { name: "法律和产品" })).toBeInTheDocument();
    const list = within(screen.getByRole("region", { name: "选择市场" }));
    expect(await list.findByRole("button", { name: /美国 筹备中/ })).toHaveAttribute("aria-pressed", "true");
    expect(document.documentElement).toHaveClass("dark");
    expect(screen.queryByText("监管资料")).toBeNull();
    expect(screen.queryByRole("link", { name: "进入美国市场" })).toBeNull();
  });

  it("continues to use publisher counts and the browser language on the news globe", async () => {
    window.history.replaceState(null, "", "/globe");
    const requests = mockNetwork();
    render(<App />);
    const locations = within(await screen.findByRole("region", { name: "匹配地点" }));
    expect(await locations.findByRole("button", { name: /美国 7/ })).toBeInTheDocument();
    expect(requests.mock.calls.some(([path]) => path.startsWith("/api/globe?"))).toBe(true);
    expect(requests.mock.calls.some(([path]) => path === "/api/v1/reg-prod/markets")).toBe(false);
  });

  it("carries Chinese from the news navigation through the market link and a fresh mount on return", async () => {
    window.history.replaceState(null, "", "/");
    mockNetwork({ registered: true });
    const user = userEvent.setup();
    const page = render(<App />);
    await user.click(screen.getByRole("link", { name: "法律和产品" }));
    const explore = await screen.findByRole("link", { name: "进入美国市场" });
    expect(location.pathname).toBe("/reg_prod");
    expect(sessionStorage.getItem("reg-prod:entry-lang")).toBe("zh");
    expect(localStorage.getItem("lang")).toBeNull();

    window.addEventListener("click", (event) => event.preventDefault(), { once: true });
    await user.click(explore);
    page.unmount();
    render(<App />);
    expect(await screen.findByRole("link", { name: "进入美国市场" })).toBeInTheDocument();
    expect(document.documentElement.lang).toBe("zh");
  });
});
