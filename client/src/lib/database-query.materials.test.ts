import { describe, expect, it } from "vitest";

import { buildDatabaseLocation, buildFilesParams, parseDatabaseQueryState } from "./database-query";

describe("report material browsing", () => {
  it("uses the material view for ordinary browsing and keeps file management explicit", () => {
    const ordinary = parseDatabaseQueryState("");
    expect(buildFilesParams(ordinary).get("view")).toBe("materials");
    expect(buildFilesParams(ordinary).get("order_by")).toBe("publication_date");
    expect(buildFilesParams(ordinary).get("order_dir")).toBe("desc");
    const originals = parseDatabaseQueryState("?view=files&order_by=first_seen");
    expect(buildFilesParams(originals).has("view")).toBe(false);
    expect(buildDatabaseLocation(originals)).toContain("view=files");
    const intake = parseDatabaseQueryState("?order_by=first_seen&order_dir=desc&page=2");
    expect(buildFilesParams(intake).get("order_by")).toBe("first_seen");
    expect(buildFilesParams(intake).get("offset")).toBe("20");
    expect(parseDatabaseQueryState("?order_by=last_seen&order_dir=asc").orderBy).toBe("last_seen");
  });

  it("keeps snapshot and intake-period links on the file view", () => {
    const snapshot = parseDatabaseQueryState("?snapshot_id=weekly");
    expect(buildFilesParams(snapshot).has("view")).toBe(false);
    expect(snapshot.orderBy).toBe("snapshot_order");
    const period = parseDatabaseQueryState("?first_seen_from=from&first_seen_before=before");
    expect(buildFilesParams(period).has("view")).toBe(false);
    expect(period.orderBy).toBe("first_seen");
  });
});
