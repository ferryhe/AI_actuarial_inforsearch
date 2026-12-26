import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const [output, overseas] = process.argv.slice(2);
if (!output || !["0", "1"].includes(overseas)) {
  throw new Error("Usage: node scripts/frontend-seo.mjs <frontend directory> <0 for China, 1 for overseas>");
}

const origin = overseas === "1" ? "https://www.aiinforsearch.com" : "https://aiactuary.cn";
const robots = overseas === "1"
  ? readFileSync(new URL("../config/robots.overseas.txt", import.meta.url), "utf8").replaceAll("\r\n", "\n")
  : "User-agent: *\nDisallow: /api/files/\n";
const index = join(output, "index.html");
const html = readFileSync(index, "utf8");
const tags = [
  '    <link rel="icon" href="/favicon.ico" sizes="any" />',
  '    <link rel="apple-touch-icon" href="/apple-touch-icon.png" />',
  `    <meta property="og:image" content="${origin}/opengraph.jpg" />`,
].join("\n");
const headEnd = "  </head>";
if (!html.includes(headEnd) || (html.includes('property="og:image"') && !html.includes(tags))) {
  throw new Error("Unexpected frontend head markup");
}

writeFileSync(join(output, "robots.txt"), `${robots.trimEnd()}\n\nSitemap: ${origin}/sitemap.xml\n`);
writeFileSync(join(output, "sitemap.xml"), `<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>${origin}/</loc></url>
</urlset>
`);
if (!html.includes(tags)) writeFileSync(index, html.replace(headEnd, `${tags}\n${headEnd}`));
