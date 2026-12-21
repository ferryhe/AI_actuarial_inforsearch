import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

// Loopback-only integration of the independently built US portal in local previews.
const localMarkets = process.env.REG_PROD_LOCAL === "1";
const marketsEnabled = localMarkets || process.env.REG_PROD_ENABLED === "1";

const buildValue = (name: string, pattern: RegExp) => {
  const value = process.env[name] || "unknown";
  return pattern.test(value) ? value : "unknown";
};

export default defineConfig({
  define: {
    __REG_PROD__: JSON.stringify(marketsEnabled),
    __BUILD_INFO__: JSON.stringify({
      release_manifest_id: buildValue("BUILD_RELEASE_ID", /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/),
      git_sha: buildValue("BUILD_GIT_SHA", /^[a-fA-F0-9]{7,40}$/),
      build_utc: buildValue("BUILD_UTC", /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/),
    }),
  },
  plugins: [
    react(),
    tailwindcss(),
    marketsEnabled && {
      name: "market-noscript",
      transformIndexHtml: () => [{
        tag: "noscript",
        injectTo: "body-prepend",
        children: '<p class="p-4">Enable JavaScript to sign in. 登录需要启用 JavaScript。 <a class="text-primary underline" href="/reg_prod/markets">Already signed in? View insurance markets / 已登录？查看保险市场</a></p>',
      }],
    },
  ],
  resolve: {
    alias: {
      "@": path.resolve(import.meta.dirname, "client", "src"),
    },
  },
  root: path.resolve(import.meta.dirname, "client"),
  build: {
    outDir: path.resolve(import.meta.dirname, "dist/public"),
    emptyOutDir: true,
  },
  server: {
    host: localMarkets ? "127.0.0.1" : "0.0.0.0",
    allowedHosts: localMarkets ? ["127.0.0.1"] : true,
    proxy: {
      ...(localMarkets ? {
        "^/(?:reg_prod/[^/?]+|api/v1/reg-prod)(?:[/?]|$)": {
          target: process.env.REG_PROD_GATEWAY_TARGET || "http://127.0.0.1:5194",
        },
      } : {}),
      "/api": {
        target: process.env.API_PROXY_TARGET || "http://127.0.0.1:8000",
        changeOrigin: true,
      },
    },
  },
});
