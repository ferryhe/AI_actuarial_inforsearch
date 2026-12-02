export const DATABASE_PAGE_SIZE = 20;

export type SortField = "title" | "source_site" | "last_seen" | "first_seen" | "bytes" | "publication_date" | "snapshot_order";
export type SortDir = "asc" | "desc";
type DatabaseView = "materials" | "files";

export interface DatabaseQueryState {
  offset: number;
  view: DatabaseView;
  query: string;
  source: string;
  category: string;
  includeDeleted: boolean;
  orderBy: SortField;
  orderDir: SortDir;
  snapshotId: string;
  firstSeenFrom: string;
  firstSeenBefore: string;
}

const VALID_SORT_FIELDS: readonly SortField[] = [
  "title",
  "source_site",
  "last_seen",
  "first_seen",
  "bytes",
  "publication_date",
  "snapshot_order",
];

export function parseDatabaseQueryState(search: string): DatabaseQueryState {
  const params = new URLSearchParams(search);
  const rawPage = Number(params.get("page") || "1");
  const page = Number.isSafeInteger(rawPage) && rawPage > 0 ? rawPage : 1;
  const rawOrderBy = params.get("order_by") || "";
  const rawOrderDir = params.get("order_dir") || "";
  const snapshotId = params.get("snapshot_id") || "";
  const intakeRange = params.has("first_seen_from") || params.has("first_seen_before");
  const view = params.get("view") === "files" || snapshotId || intakeRange || params.get("include_deleted") === "true"
    ? "files"
    : "materials";
  const defaultOrderBy = snapshotId ? "snapshot_order" : intakeRange ? "first_seen" : view === "materials" ? "publication_date" : "last_seen";
  const orderBy = VALID_SORT_FIELDS.includes(rawOrderBy as SortField) && (rawOrderBy !== "snapshot_order" || snapshotId)
    ? rawOrderBy as SortField
    : defaultOrderBy;
  return {
    offset: (page - 1) * DATABASE_PAGE_SIZE,
    view,
    query: params.get("query") || "",
    source: params.get("source") || "",
    category: params.get("category") || "",
    includeDeleted: params.get("include_deleted") === "true",
    orderBy,
    orderDir: rawOrderDir === "asc" || (!rawOrderDir && orderBy === "snapshot_order") ? "asc" : "desc",
    snapshotId,
    firstSeenFrom: params.get("first_seen_from") || "",
    firstSeenBefore: params.get("first_seen_before") || "",
  };
}

function addContextParams(params: URLSearchParams, state: DatabaseQueryState): void {
  if (state.snapshotId) params.set("snapshot_id", state.snapshotId);
  if (state.firstSeenFrom) params.set("first_seen_from", state.firstSeenFrom);
  if (state.firstSeenBefore) params.set("first_seen_before", state.firstSeenBefore);
}

export function buildFilesParams(state: DatabaseQueryState): URLSearchParams {
  const params = new URLSearchParams({
    limit: String(DATABASE_PAGE_SIZE),
    offset: String(state.offset),
    order_by: state.orderBy,
    order_dir: state.orderDir,
  });
  if (state.query) params.set("query", state.query);
  if (state.source) params.set("source", state.source);
  if (state.category) params.set("category", state.category);
  if (state.includeDeleted) params.set("include_deleted", "true");
  if (state.view === "materials" && !state.snapshotId && !state.firstSeenFrom && !state.firstSeenBefore && !state.includeDeleted) {
    params.set("view", "materials");
  }
  addContextParams(params, state);
  return params;
}

export function buildDatabaseLocation(state: DatabaseQueryState): string {
  const page = Math.floor(state.offset / DATABASE_PAGE_SIZE) + 1;
  const params = new URLSearchParams({
    page: String(page),
    order_by: state.orderBy,
    order_dir: state.orderDir,
  });
  if (state.query) params.set("query", state.query);
  if (state.source) params.set("source", state.source);
  if (state.category) params.set("category", state.category);
  if (state.includeDeleted) params.set("include_deleted", "true");
  if (state.view === "files") params.set("view", "files");
  addContextParams(params, state);
  return `/database?${params.toString()}`;
}
