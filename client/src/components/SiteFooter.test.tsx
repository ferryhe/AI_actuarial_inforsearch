import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import SiteFooter from "./SiteFooter";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each(["aiactuary.cn", "www.aiactuary.cn"])("links to MIIT on %s", (hostname) => {
  vi.stubGlobal("location", { hostname });
  render(<SiteFooter />);
  const link = screen.getByRole("link", { name: "京ICP备2026005464号-2" });
  expect(link.getAttribute("href")).toBe("https://beian.miit.gov.cn/");
  expect(link.getAttribute("target")).toBe("_blank");
});

it.each(["aiinforsearch.com", "www.aiinforsearch.com", "localhost"])("omits the footer on %s", (hostname) => {
  vi.stubGlobal("location", { hostname });
  const { container } = render(<SiteFooter />);
  expect(container.childElementCount).toBe(0);
});
