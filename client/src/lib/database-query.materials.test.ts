import { describe, expect, it } from "vitest";

import { buildDatabaseLocation, buildFilesParams, parseDatabaseQueryState } from "./database-query";

describe("report material browsing", () => {
  it("uses the material view for ordinary browsing and keeps file management explicit", () => {
    const ordinary = parseDatabaseQueryState("");
    expect(buildFilesParams(ordinary).get("view")).toBe("materials");
    const originals = parseDatabaseQueryState("?view=files&order_by=first_seen");
    expect(buildFilesParams(originals).has("view")).toBe(false);
    expect(buildDatabaseLocation(originals)).toContain("view=files");
  });

  it("keeps snapshot and intake-period links on the file view", () => {
    const snapshot = parseDatabaseQueryState("?snapshot_id=weekly");
    expect(buildFilesParams(snapshot).has("view")).toBe(false);
    const period = parseDatabaseQueryState("?first_seen_from=from&first_seen_before=before");
    expect(buildFilesParams(period).has("view")).toBe(false);
  });
});
