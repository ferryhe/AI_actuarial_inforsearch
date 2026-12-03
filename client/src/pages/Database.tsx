import { useEffect, useState, useCallback, useRef } from "react";
import { motion } from "framer-motion";
import { useLocation, useSearch } from "wouter";
import {
  Search,
  FileIcon,
  Inbox,
  ChevronLeft,
  ChevronRight,
  ArrowUpDown,
  ArrowUp,
  ArrowDown,
  Filter,
  X,
  Trash2,
  Download,
  Eye,
  Sparkles,
  Square,
  CheckSquare,
  FileSpreadsheet,
  Loader2,
} from "lucide-react";
import ConfirmDeleteModal from "@/components/ConfirmDeleteModal";
import { buildFileDetailPath, buildFilePreviewPath } from "@/lib/navigation";
import { cn } from "@/lib/utils";
import { useTranslation } from "@/components/Layout";
import { useAuth } from "@/context/AuthContext";
import { apiGet, apiPost } from "@/lib/api";
import { categoryDisplayName } from "@/lib/category-labels";
import { localizedCatalogMetadata } from "@/lib/bilingual-metadata";
import {
  buildDatabaseLocation,
  buildFilesParams,
  DATABASE_PAGE_SIZE,
  parseDatabaseQueryState,
  type DatabaseQueryState,
  type SortDir,
  type SortField,
} from "@/lib/database-query";
import {
  formatWeeklyDateTime,
  formatWeeklyPeriodUtcTitle,
  normalizePublicCategory,
  normalizePublicKeywords,
  normalizePublicMetadataText,
  resolveCachedListLoadState,
} from "@/lib/weekly-dashboard";
import { getCanonicalDisplayName, getChatValidName } from "./chat/displayName";

interface FileItem {
  url: string;
  title: string;
  original_filename: string;
  source_site: string;
  source_key?: string;
  source_name_zh?: string;
  source_name_en?: string;
  content_type: string;
  first_seen: string;
  material_key?: string;
  material_first_seen?: string | null;
  publication_date?: string | null;
  last_seen: string;
  category: string | null;
  keywords: unknown;
  summary: string | null;
  bilingual_metadata?: unknown;
  has_markdown: boolean;
  markdown_source: string | null;
  bytes: number | null;
  deleted_at: string | null;
}

interface FilesResponse {
  files: FileItem[];
  total: number;
  limit: number;
  offset: number;
}

interface CategoryOption {
  name: string;
  label?: string;
  labels?: { en?: string; zh?: string };
  count?: number | null;
}

const PAGE_SIZE = DATABASE_PAGE_SIZE;

const fadeUp = {
  hidden: { opacity: 0, y: 16 },
  visible: (i: number) => ({
    opacity: 1,
    y: 0,
    transition: { delay: i * 0.04, duration: 0.3, ease: "easeOut" as const },
  }),
};

function formatDate(dateStr: string, lang: string): string {
  const d = new Date(dateStr);
  if (Number.isNaN(d.getTime())) return dateStr;
  return new Intl.DateTimeFormat(lang === "zh" ? "zh-CN" : "en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
  }).format(d);
}

function formatPublicationDate(value: string, lang: string): string {
  const isoDate = value.length === 4 ? value + "-01-01" : value.length === 7 ? value + "-01" : value;
  return new Intl.DateTimeFormat(lang === "zh" ? "zh-CN" : "en-US", {
    year: "numeric",
    month: value.length >= 7 ? "short" : undefined,
    day: value.length === 10 ? "numeric" : undefined,
    timeZone: "UTC",
  }).format(new Date(isoDate + "T00:00:00Z"));
}

interface CachedFilesEntry {
  data: FilesResponse;
  timestamp: number;
}

interface SourceOption { source_key: string; source_name_zh: string; source_name_en: string; count: number; aliases?: string[]; }

interface CachedMetaEntry {
  sources: SourceOption[];
  categories: CategoryOption[];
  timestamp: number;
}

const FILES_CACHE_TTL_MS = 2 * 60 * 1000;
const META_CACHE_TTL_MS = 5 * 60 * 1000;
const MAX_FILES_CACHE_ENTRIES = 100;
const MAX_SCROLL_CACHE_ENTRIES = 200;

function isFresh(timestamp: number, ttlMs: number): boolean {
  return Date.now() - timestamp < ttlMs;
}

class FilesCache {
  private map = new Map<string, CachedFilesEntry>();

  get(key: string): CachedFilesEntry | undefined {
    const entry = this.map.get(key);
    if (!entry) return undefined;
    if (!isFresh(entry.timestamp, FILES_CACHE_TTL_MS)) {
      this.map.delete(key);
      return undefined;
    }
    return entry;
  }

  set(key: string, value: CachedFilesEntry): void {
    this.pruneStale();
    this.map.set(key, value);
    this.enforceSizeLimit();
  }

  delete(key: string): void {
    this.map.delete(key);
  }

  clear(): void {
    this.map.clear();
  }

  private pruneStale(): void {
    const now = Date.now();
    for (const [k, entry] of this.map) {
      if (now - entry.timestamp >= FILES_CACHE_TTL_MS) {
        this.map.delete(k);
      }
    }
  }

  private enforceSizeLimit(): void {
    while (this.map.size > MAX_FILES_CACHE_ENTRIES) {
      const oldest = this.map.keys().next().value;
      if (oldest === undefined) break;
      this.map.delete(oldest);
    }
  }
}

class ScrollCache {
  private map = new Map<string, number>();

  get(key: string): number | undefined {
    return this.map.get(key);
  }

  set(key: string, value: number): void {
    this.map.set(key, value);
    this.enforceSizeLimit();
  }

  private enforceSizeLimit(): void {
    while (this.map.size > MAX_SCROLL_CACHE_ENTRIES) {
      const oldest = this.map.keys().next().value;
      if (oldest === undefined) break;
      this.map.delete(oldest);
    }
  }
}

const fileListCache = new FilesCache();
let databaseMetaCache: CachedMetaEntry | null = null;
const databaseScrollCache = new ScrollCache();

function getCachedFiles(scope: number, key: string): FilesResponse | null {
  const entry = fileListCache.get(scope + ":" + key);
  return entry ? entry.data : null;
}

function setCachedFiles(scope: number, key: string, data: FilesResponse): void {
  fileListCache.set(scope + ":" + key, { data, timestamp: Date.now() });
}

function getCachedMeta(): CachedMetaEntry | null {
  if (!databaseMetaCache) return null;
  if (!isFresh(databaseMetaCache.timestamp, META_CACHE_TTL_MS)) {
    return null;
  }
  return databaseMetaCache;
}

function setCachedMeta(sources: SourceOption[], categories: CategoryOption[]): void {
  databaseMetaCache = {
    sources,
    categories,
    timestamp: Date.now(),
  };
}

function normalizeCategories(items: Array<string | CategoryOption> | undefined): CategoryOption[] {
  return (items || [])
    .map<CategoryOption | null>((item) => {
      if (typeof item === "string") {
        const name = item.trim();
        return name ? { name } : null;
      }
      if (item && typeof item.name === "string" && item.name.trim()) {
        return {
          name: item.name.trim(),
          label: typeof item.label === "string" ? item.label : undefined,
          labels: item.labels,
          count: typeof item.count === "number" ? item.count : null,
        };
      }
      return null;
    })
    .filter((item): item is CategoryOption => item !== null);
}

export default function DatabasePage() {
  const { readerScope } = useAuth();
  if (readerScope === null) {
    return (
      <div className="flex justify-center py-16" aria-busy="true">
        <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-hidden="true" />
      </div>
    );
  }
  return <ScopedDatabasePage key={readerScope} readerScope={readerScope} />;
}

function ScopedDatabasePage({ readerScope }: { readerScope: number }) {
  const { t, lang } = useTranslation();
  const { permissions, isLoading: authLoading } = useAuth();
  const mayDeleteFiles = permissions.includes("files.delete");
  const canDownloadFiles = permissions.includes("files.download");
  const canExportFiles = permissions.includes("export.read");
  const canExportFull = permissions.includes("export.full");
  const [, navigate] = useLocation();
  const searchStr = useSearch();

  const initialStateRef = useRef<DatabaseQueryState | null>(null);
  if (initialStateRef.current === null) {
    initialStateRef.current = parseDatabaseQueryState(searchStr);
  }
  const initialState = initialStateRef.current;
  const [view, setView] = useState(initialState.view);
  const canDeleteFiles = mayDeleteFiles && view === "files";
  const canSwitchView = !initialState.snapshotId && !initialState.firstSeenFrom && !initialState.firstSeenBefore;
  const initialRequestKey = buildFilesParams(initialState).toString();
  const initialCachedFiles = getCachedFiles(readerScope, initialRequestKey);
  const initialCachedMeta = getCachedMeta();

  const [files, setFiles] = useState<FileItem[]>(initialCachedFiles?.files || []);
  const [total, setTotal] = useState(initialCachedFiles?.total ?? 0);
  const [loading, setLoading] = useState(!initialCachedFiles);
  const [loadError, setLoadError] = useState(false);
  const [offset, setOffset] = useState(initialState.offset);

  const [query, setQuery] = useState(initialState.query);
  const [debouncedQuery, setDebouncedQuery] = useState(initialState.query);
  const [source, setSource] = useState(initialState.source);
  const [category, setCategory] = useState(initialState.category);
  const [includeDeleted, setIncludeDeleted] = useState(initialState.includeDeleted);
  const [orderBy, setOrderBy] = useState<SortField>(initialState.orderBy);
  const [orderDir, setOrderDir] = useState<SortDir>(initialState.orderDir);

  // Track whether state was initialized from URL (avoid double-reset of offset)
  const initializedRef = useRef(false);
  const fetchSeqRef = useRef(0);
  const scrollRestoreAttemptedRef = useRef(false);

  const [sources, setSources] = useState<SourceOption[]>(initialCachedMeta?.sources || []);
  const [categories, setCategories] = useState<CategoryOption[]>(initialCachedMeta?.categories || []);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const sortMenuRef = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    function dismiss(event: MouseEvent | KeyboardEvent) {
      const menu = sortMenuRef.current;
      if (!menu?.open) return;
      if (event instanceof KeyboardEvent && event.key === "Escape") {
        menu.open = false;
        menu.querySelector("summary")?.focus();
      } else if (event instanceof MouseEvent && !menu.contains(event.target as Node)) {
        menu.open = false;
      }
    }
    document.addEventListener("click", dismiss);
    document.addEventListener("keydown", dismiss);
    return () => { document.removeEventListener("click", dismiss); document.removeEventListener("keydown", dismiss); };
  }, []);
  const [selectedUrls, setSelectedUrls] = useState<string[]>([]);
  const [showBulkDeleteModal, setShowBulkDeleteModal] = useState(false);
  const [bulkDeleting, setBulkDeleting] = useState(false);
  const [bulkDeleteProgress, setBulkDeleteProgress] = useState<{ current: number; total: number } | null>(null);
  const [pageJumpInput, setPageJumpInput] = useState("1");
  const [includeInternalExportFields, setIncludeInternalExportFields] = useState(false);

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedQuery(query), 300);
    return () => clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    // Only reset offset to 0 when filters change, not on initial render
    if (!initializedRef.current) {
      initializedRef.current = true;
      return;
    }
    setOffset(0);
  }, [debouncedQuery, source, category, includeDeleted, orderBy, orderDir, view]);

  const requestState: DatabaseQueryState = {
    offset,
    view,
    query: debouncedQuery,
    source,
    category,
    includeDeleted: !authLoading && canDeleteFiles && includeDeleted,
    orderBy,
    orderDir,
    snapshotId: initialState.snapshotId,
    firstSeenFrom: initialState.firstSeenFrom,
    firstSeenBefore: initialState.firstSeenBefore,
  };
  const requestKey = buildFilesParams(requestState).toString();
  const locationKey = buildDatabaseLocation(requestState);

  // Persist current state to URL so back-navigation restores filters/page
  useEffect(() => {
    if (authLoading) return;
    window.history.replaceState(null, "", locationKey);
  }, [authLoading, locationKey]);

  useEffect(() => {
    const cachedMeta = getCachedMeta();
    if (cachedMeta) {
      setSources(cachedMeta.sources);
      setCategories(cachedMeta.categories);
      return;
    }

    let cancelled = false;
    Promise.allSettled([
      apiGet<{ source_options: SourceOption[] }>("/api/sources"),
      apiGet<{ categories: Array<string | CategoryOption> }>("/api/categories?mode=used"),
    ])
      .then(([sourcesResult, categoriesResult]) => {
        if (cancelled) return;
        const nextSources =
          sourcesResult.status === "fulfilled" ? sourcesResult.value.source_options || [] : [];
        const nextCategories =
          categoriesResult.status === "fulfilled"
            ? normalizeCategories(categoriesResult.value.categories)
            : [];
        setSources(nextSources);
        setCategories(nextCategories);
        setCachedMeta(nextSources, nextCategories);
      })
      .catch(() => {});

    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!source || !sources.length) return;
    const token = source.trim().toLowerCase();
    const option = sources.find((item) => item.source_key === token) || sources.find((item) => item.aliases?.includes(token));
    if (option && option.source_key !== source) setSource(option.source_key);
  }, [source, sources]);

  const fetchFiles = useCallback(
    async ({ targetOffset = offset, forceNetwork = false }: { targetOffset?: number; forceNetwork?: boolean } = {}) => {
      const targetState: DatabaseQueryState = {
        offset: targetOffset,
        view,
        query: debouncedQuery,
        source,
        category,
        includeDeleted: !authLoading && canDeleteFiles && includeDeleted,
        orderBy,
        orderDir,
        snapshotId: initialState.snapshotId,
        firstSeenFrom: initialState.firstSeenFrom,
        firstSeenBefore: initialState.firstSeenBefore,
      };
      const targetKey = buildFilesParams(targetState).toString();
      const availableCached = getCachedFiles(readerScope, targetKey);
      const cached = forceNetwork ? null : availableCached;
      const isCurrentRequest = targetOffset === offset;

      if (isCurrentRequest) {
        setLoadError(false);
        if (cached) {
          setFiles(cached.files || []);
          setTotal(cached.total ?? 0);
          setLoading(false);
        } else {
          setLoading(true);
        }
      } else if (cached) {
        return cached;
      }

      const requestId = isCurrentRequest ? ++fetchSeqRef.current : fetchSeqRef.current;

      try {
        const data = await apiGet<FilesResponse>(`/api/files?${targetKey}`);
        setCachedFiles(readerScope, targetKey, data);

        if (isCurrentRequest && requestId === fetchSeqRef.current) {
          const next = resolveCachedListLoadState<FileItem>(data, null);
          setFiles(next.files);
          setTotal(next.total);
          setLoadError(next.loadError);
        }

        return data;
      } catch {
        if (isCurrentRequest && requestId === fetchSeqRef.current) {
          const next = resolveCachedListLoadState<FileItem>(null, availableCached);
          setFiles(next.files);
          setTotal(next.total);
          setLoadError(next.loadError);
        }
        return null;
      } finally {
        if (isCurrentRequest && requestId === fetchSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [offset, debouncedQuery, source, category, authLoading, canDeleteFiles, includeDeleted, orderBy, orderDir, view, readerScope]
  );

  useEffect(() => {
    if (authLoading) return;
    void fetchFiles();
  }, [authLoading, fetchFiles, requestKey]);

  useEffect(() => {
    if (authLoading || loading || total <= 0) return;
    const prevOffset = offset - PAGE_SIZE;
    const nextOffset = offset + PAGE_SIZE;
    if (prevOffset >= 0) {
      void fetchFiles({ targetOffset: prevOffset });
    }
    if (nextOffset < total) {
      void fetchFiles({ targetOffset: nextOffset });
    }
  }, [authLoading, fetchFiles, loading, offset, total]);

  useEffect(() => {
    return () => {
      databaseScrollCache.set(locationKey, window.scrollY);
    };
  }, [locationKey]);

  useEffect(() => {
    if (loading || scrollRestoreAttemptedRef.current) return;
    scrollRestoreAttemptedRef.current = true;
    const savedY = databaseScrollCache.get(locationKey);
    if (savedY == null) return;
    const frame = window.requestAnimationFrame(() => {
      window.scrollTo({ top: savedY, behavior: "auto" });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [loading, locationKey]);

  useEffect(() => {
    setSelectedUrls((current) => current.filter((url) => files.some((file) => file.url === url && !file.deleted_at)));
  }, [files]);


  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const currentPage = Math.floor(offset / PAGE_SIZE) + 1;

  useEffect(() => {
    setPageJumpInput(String(currentPage));
  }, [currentPage]);

  function handlePageJump() {
    const normalizedPage = pageJumpInput.trim();
    if (!/^\d+$/.test(normalizedPage)) {
      setPageJumpInput(String(currentPage));
      return;
    }
    const parsedPage = Number(normalizedPage);
    if (!Number.isSafeInteger(parsedPage)) {
      setPageJumpInput(String(currentPage));
      return;
    }
    const targetPage = Math.min(totalPages, Math.max(1, parsedPage));
    setPageJumpInput(String(targetPage));
    setOffset((targetPage - 1) * PAGE_SIZE);
  }

  function handleSort(field: SortField) {
    if (orderBy === field) {
      setOrderDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setOrderBy(field);
      setOrderDir("desc");
    }
  }

  function SortIcon({ field }: { field: SortField }) {
    if (orderBy !== field) return <ArrowUpDown className="w-3 h-3 opacity-40" />;
    return orderDir === "asc" ? <ArrowUp className="w-3 h-3" /> : <ArrowDown className="w-3 h-3" />;
  }

  function navigateToFile(file: FileItem) {
    databaseScrollCache.set(locationKey, window.scrollY);
    navigate(buildFileDetailPath(file.url, locationKey));
  }

  function navigateToPreview(file: FileItem) {
    databaseScrollCache.set(locationKey, window.scrollY);
    navigate(buildFilePreviewPath(file.url, locationKey));
  }

  function explainFile(file: FileItem) {
    const metadata = localizedCatalogMetadata(file.bilingual_metadata, lang, file);
    const displayName = getCanonicalDisplayName({ ...file, title: metadata.title }, t("dashboard.untitled_material"));
    const filename = getChatValidName(file.original_filename) || displayName;
    databaseScrollCache.set(locationKey, window.scrollY);
    navigate("/chat", {
      state: {
        explainDocument: {
          file_url: file.url,
          filename,
          title: displayName,
          category: metadata.category,
          keywords: [],
        },
      },
    });
  }

  function toggleSelected(url: string) {
    setSelectedUrls((current) => (current.includes(url) ? current.filter((item) => item !== url) : [...current, url]));
  }

  function toggleSelectAllVisible() {
    const visibleUrls = files.filter((file) => !file.deleted_at).map((file) => file.url);
    if (visibleUrls.length === 0) return;
    setSelectedUrls((current) => {
      const allSelected = visibleUrls.every((url) => current.includes(url));
      if (allSelected) {
        return current.filter((url) => !visibleUrls.includes(url));
      }
      return Array.from(new Set([...current, ...visibleUrls]));
    });
  }

  function downloadFile(file: FileItem) {
    const a = document.createElement("a");
    a.href = `/api/download?url=${encodeURIComponent(file.url)}`;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function downloadExport(url: string) {
    const a = document.createElement("a");
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function exportCsv() {
    if (requestState.includeDeleted) return;
    const params = buildFilesParams({ ...requestState, offset: 0, view: "files" });
    params.set("format", "csv");
    downloadExport(`/api/export?${params.toString()}`);
  }

  function exportFullCsv() {
    const deleted = t(requestState.includeDeleted ? "db.export_selection_on" : "db.export_selection_off");
    const internal = t(includeInternalExportFields ? "db.export_selection_on" : "db.export_selection_off");
    const confirmation = t("db.export_full_confirm")
      .replace("{deleted}", deleted)
      .replace("{internal}", internal);
    if (!window.confirm(confirmation)) return;
    const params = buildFilesParams({ ...requestState, offset: 0, view: "files" });
    params.set("format", "csv");
    if (includeInternalExportFields) params.set("include_internal", "true");
    downloadExport(`/api/export/full?${params.toString()}`);
  }

  async function refreshCurrentPage() {
    await fetchFiles({ forceNetwork: true });
  }

  async function confirmBulkDelete() {
    if (selectedUrls.length === 0) {
      setShowBulkDeleteModal(false);
      return;
    }
    setBulkDeleting(true);
    setBulkDeleteProgress({ current: 0, total: selectedUrls.length });
    try {
      for (let i = 0; i < selectedUrls.length; i += 1) {
        const url = selectedUrls[i];
        await apiPost("/api/files/delete", { url, confirm: "DELETE" });
        setBulkDeleteProgress({ current: i + 1, total: selectedUrls.length });
      }
      setSelectedUrls([]);
      setShowBulkDeleteModal(false);
      await refreshCurrentPage();
    } finally {
      setBulkDeleting(false);
      setBulkDeleteProgress(null);
    }
  }

  const activeFilterCount = [source, category, canDeleteFiles && includeDeleted ? "y" : ""].filter(Boolean).length;
  const selectableVisibleUrls = canDeleteFiles ? files.filter((file) => !file.deleted_at).map((file) => file.url) : [];
  const allVisibleSelected = selectableVisibleUrls.length > 0 && selectableVisibleUrls.every((url) => selectedUrls.includes(url));
  const dateField = orderBy === "first_seen" || orderBy === "last_seen" || orderBy === "publication_date"
    ? orderBy
    : "first_seen";
  const dateLabel = t(dateField === "publication_date" ? "db.publication_date" : dateField === "last_seen" ? "db.last_seen" : "db.first_seen");

  const selectedCategory = categories.find((item) => item.name === category);
  const categoryLabel = category === "__uncategorized__"
    ? t("db.uncategorized")
    : selectedCategory ? categoryDisplayName(selectedCategory, lang) : category;
  const dateSort = orderBy === "first_seen" || orderBy === "publication_date" || orderBy === "last_seen";
  const sortLabels = {
    last_seen: t("db.last_seen"),
    title: t("db.sort_field_title"),
    source_site: t("db.source"),
    bytes: t("db.sort_field_size"),
  };
  let directionLabel = orderDir === "desc" ? t("db.newest_first") : t("db.oldest_first");
  if (orderBy === "title" || orderBy === "source_site") {
    directionLabel = orderDir === "asc" ? t("db.ascending") : t("db.descending");
  } else if (orderBy === "bytes") {
    directionLabel = orderDir === "asc" ? t("db.smallest_first") : t("db.largest_first");
  }
  function chooseSort(field: SortField) {
    const nextIsDate = field === "first_seen" || field === "publication_date" || field === "last_seen";
    if (field !== orderBy && (!dateSort || !nextIsDate)) {
      setOrderDir(field === "title" || field === "source_site" ? "asc" : "desc");
    }
    setOrderBy(field);
    if (sortMenuRef.current?.open) {
      sortMenuRef.current.open = false;
      sortMenuRef.current.querySelector("summary")?.focus();
    }
  }

  return (
    <div className="space-y-6">
      <motion.div initial={{ opacity: 0, y: -10 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.5 }}
        className="flex flex-col items-start justify-between gap-3 sm:flex-row">
        <div>
          <h1 className="text-2xl sm:text-3xl font-serif font-bold tracking-tight">
            {t("db.title")}
          </h1>
          <p className="text-muted-foreground mt-1 text-sm">{t("db.subtitle")}</p>
        </div>
        <div className="flex items-center gap-2 flex-wrap justify-start sm:justify-end">
          {!initialState.snapshotId && (
            <div className="relative flex flex-wrap items-center gap-1" role="group" aria-label={t("db.sort_by")}>
              {(["first_seen", "publication_date"] as const).map((field) => (
                <button key={field} type="button" aria-pressed={orderBy === field}
                  data-testid={"button-sort-" + field}
                  onClick={() => chooseSort(field)}
                  className={cn("min-h-[44px] rounded-lg border px-3 text-sm", orderBy === field ? "border-primary bg-primary/10 text-primary" : "border-border bg-card")}>
                  {field === "first_seen" ? t("db.first_seen") : t("db.publication_date")}
                </button>
              ))}
              <details ref={sortMenuRef}>
                <summary className="min-h-[44px] cursor-pointer rounded-lg border border-border bg-card px-3 py-2 text-sm" aria-label={orderBy in sortLabels ? `${t("db.other_sort")}: ${sortLabels[orderBy as keyof typeof sortLabels]}` : t("db.other_sort")}>{orderBy in sortLabels ? sortLabels[orderBy as keyof typeof sortLabels] + " ▾" : "⋯"}</summary>
                <div className="absolute right-0 z-20 mt-1 min-w-[160px] rounded-lg border border-border bg-card p-2 shadow-lg">
                  {(["last_seen", "title", "source_site", "bytes"] as const).map((field) => (
                    <button key={field} type="button" data-testid={"button-sort-" + field} aria-pressed={orderBy === field}
                      className="block min-h-[44px] w-full rounded px-3 text-left text-sm hover:bg-muted"
                      onClick={() => chooseSort(field)}>
                      {sortLabels[field]}
                    </button>
                  ))}
                </div>
              </details>
              <button type="button" data-testid="button-sort-direction"
                onClick={() => setOrderDir(orderDir === "desc" ? "asc" : "desc")}
                className="min-h-[44px] rounded-lg border border-border bg-card px-3 text-sm">
                {directionLabel}
              </button>
            </div>
          )}
          {canExportFiles && (
            <>
              <button
                onClick={exportCsv}
                disabled={requestState.includeDeleted}
                className="inline-flex min-h-[48px] items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-xs font-medium text-foreground hover:bg-muted transition-colors disabled:cursor-not-allowed disabled:opacity-50"
                data-testid="button-export-csv"
              >
                <FileSpreadsheet className="w-3.5 h-3.5" />
                {t("db.export_csv")}
              </button>
              {requestState.includeDeleted && <span className="text-xs text-muted-foreground">{t("db.export_filtered_active_only")}</span>}
            </>
          )}
          {canExportFull && (
            <>
              <button
                onClick={exportFullCsv}
                className="inline-flex min-h-[48px] items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-xs font-medium text-foreground hover:bg-muted transition-colors"
                data-testid="button-export-full-csv"
              >
                <FileSpreadsheet className="w-3.5 h-3.5" />
                {t("db.export_full_csv")}
              </button>
              <label className="flex min-h-[48px] items-center gap-1 text-xs text-muted-foreground">
                <input
                  type="checkbox"
                  checked={includeInternalExportFields}
                  onChange={(event) => setIncludeInternalExportFields(event.target.checked)}
                  data-testid="checkbox-export-internal-fields"
                />
                {t("db.export_internal_fields")}
              </label>
            </>
          )}
        </div>
      </motion.div>

      {initialState.firstSeenFrom && initialState.firstSeenBefore && (
        <div
          className="rounded-xl border border-primary/20 bg-primary/5 px-4 py-3 text-sm break-words [overflow-wrap:anywhere]"
          data-testid={initialState.snapshotId ? "weekly-period-context" : "intake-period-context"}
          title={formatWeeklyPeriodUtcTitle(initialState.firstSeenFrom, initialState.firstSeenBefore)}
        >
          {t(initialState.snapshotId ? "db.weekly_period_context" : "db.intake_period_context")
            .replace("{snapshot}", initialState.snapshotId)
            .replace("{start}", formatWeeklyDateTime(initialState.firstSeenFrom, lang))
            .replace("{end}", formatWeeklyDateTime(initialState.firstSeenBefore, lang))}
        </div>
      )}

      {canDeleteFiles && (files.length > 0 || selectedUrls.length > 0) && (
        <div className="flex flex-col gap-3 rounded-xl border border-border bg-card px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
          <button
            type="button"
            onClick={toggleSelectAllVisible}
            className="inline-flex min-h-[48px] items-center gap-2 text-sm font-medium text-foreground hover:text-primary transition-colors"
            data-testid="button-select-all-visible"
          >
            {allVisibleSelected ? <CheckSquare className="w-4 h-4" /> : <Square className="w-4 h-4" />}
            {t("db.select_all")}
          </button>
          <div className="flex items-center gap-2 sm:justify-end">
            <span className="text-sm text-muted-foreground" data-testid="text-selected-count">
              {selectedUrls.length} {t("db.selected_count")}
            </span>
            <button
              type="button"
              onClick={() => setShowBulkDeleteModal(true)}
              disabled={selectedUrls.length === 0 || bulkDeleting}
              className="inline-flex min-h-[48px] items-center gap-2 rounded-lg bg-destructive px-3 py-2 text-sm font-medium text-destructive-foreground hover:bg-destructive/90 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
              data-testid="button-bulk-delete"
            >
              {bulkDeleting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Trash2 className="w-4 h-4" />}
              {t("db.bulk_delete")}
            </button>
          </div>
        </div>
      )}

      <div className="flex flex-col sm:flex-row gap-3">
        <div className="relative flex-1">
          <label htmlFor="input-search" className="mb-1 block text-xs font-medium text-muted-foreground">{t("db.search")}</label>
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-muted-foreground" />
          <input
            id="input-search"
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t("db.search_placeholder")}
            className="w-full min-h-[44px] pl-9 pr-4 py-2.5 rounded-lg border border-border bg-card text-sm focus:outline-none focus:ring-2 focus:ring-primary/30 transition-shadow"
            data-testid="input-search"
          />
          {query && (
            <button
              onClick={() => setQuery("")}
              className="absolute right-1 top-1/2 min-h-[48px] min-w-[48px] -translate-y-1/2 rounded hover:bg-muted"
              data-testid="button-clear-search"
              aria-label={t("db.clear_search")}
              title={t("db.clear_search")}
            >
              <X className="w-3.5 h-3.5 text-muted-foreground" />
            </button>
          )}
        </div>

        <button
          onClick={() => setFiltersOpen(!filtersOpen)}
          className={cn(
            "flex min-h-[44px] items-center gap-2 px-4 py-2.5 rounded-lg border text-sm font-medium transition-colors",
            filtersOpen || activeFilterCount > 0
              ? "border-primary/40 bg-primary/5 text-primary"
              : "border-border bg-card text-muted-foreground hover:text-foreground"
          )}
          data-testid="button-toggle-filters"
        >
          <Filter className="w-4 h-4" />
          {t("db.display_controls")}
          {activeFilterCount > 0 && (
            <span className="ml-1 w-5 h-5 rounded-full bg-primary text-primary-foreground text-xs flex items-center justify-center">
              {activeFilterCount}
            </span>
          )}
        </button>
      </div>

      {filtersOpen && (
        <motion.div
          initial={{ opacity: 0, height: 0 }}
          animate={{ opacity: 1, height: "auto" }}
          exit={{ opacity: 0, height: 0 }}
          className="flex flex-col sm:flex-row gap-3 flex-wrap rounded-xl border border-border bg-card p-4"
        >
          <div className="flex-1 min-w-[160px]">
            <label htmlFor="select-source" className="text-xs font-medium text-muted-foreground mb-1 block">{t("db.source")}</label>
            <select
              id="select-source"
              value={source}
              onChange={(e) => setSource(e.target.value)}
              className="w-full min-h-[44px] px-3 py-2 rounded-lg border border-border bg-card text-sm focus:outline-none focus:ring-2 focus:ring-primary/30"
              data-testid="select-source"
            >
              <option value="">{t("db.all_sources")}</option>
              {source && !sources.some((item) => item.source_key === source) && <option value={source}>{lang === "zh" ? "来源筛选待确认" : "Unrecognized source filter"}</option>}
              {sources.map((s) => (
                <option key={s.source_key} value={s.source_key}>{lang === "zh" ? s.source_name_zh : s.source_name_en}</option>
              ))}
            </select>
          </div>
          <div className="flex-1 min-w-[160px]">
            <label htmlFor="select-category" className="text-xs font-medium text-muted-foreground mb-1 block">{t("db.category")}</label>
            <select
              id="select-category"
              value={category}
              onChange={(e) => setCategory(e.target.value)}
              className="w-full min-h-[44px] px-3 py-2 rounded-lg border border-border bg-card text-sm focus:outline-none focus:ring-2 focus:ring-primary/30"
              data-testid="select-category"
            >
              <option value="">{t("db.all_categories")}</option>
              <option value="__uncategorized__">{t("db.uncategorized")}</option>
              {categories.map((c) => (
                <option key={c.name} value={c.name}>
                  {c.count != null ? `${categoryDisplayName(c, lang)} (${c.count})` : categoryDisplayName(c, lang)}
                </option>
              ))}
            </select>
          </div>
          {initialState.snapshotId && (
            <div className="flex-1 min-w-[160px]">
              <label htmlFor="snapshot-sort" className="block text-xs font-medium text-muted-foreground">{t("db.sort_by")}</label>
              <select id="snapshot-sort" data-testid="select-sort" value={`${orderBy}:${orderDir}`}
                className="min-h-[44px] w-full rounded-lg border border-border bg-card px-3 text-sm"
                onChange={(e) => { const [field, direction] = e.target.value.split(":") as [SortField, SortDir]; setOrderBy(field); setOrderDir(direction); }}>
                <option value="snapshot_order:asc">{t("db.snapshot_order")}</option>
                <option value="last_seen:desc">{t("db.sort_date_newest")}</option><option value="last_seen:asc">{t("db.sort_date_oldest")}</option>
                <option value="first_seen:desc">{t("db.sort_first_seen_newest")}</option><option value="first_seen:asc">{t("db.sort_first_seen_oldest")}</option>
                <option value="title:asc">{t("db.sort_title_az")}</option><option value="source_site:asc">{t("db.sort_source_az")}</option><option value="bytes:desc">{t("db.sort_size_largest")}</option>
              </select>
            </div>
          )}
          {canSwitchView && (
            <div className="w-full flex flex-wrap items-center gap-2 border-t border-border pt-3">
              <span className="text-xs font-medium text-muted-foreground">{t("db.display_label")}</span>
              <div className="inline-flex rounded-lg border border-border bg-card p-1" role="group" aria-label={t("db.display_label")}>
              {(["materials", "files"] as const).map((target) => (
                <button key={target} type="button" aria-pressed={view === target}
                  data-testid={view !== target ? "button-switch-database-view" : undefined}
                  onClick={() => { if (target !== view) { setSelectedUrls([]); setIncludeDeleted(false); setOffset(0); setView(target); } }}
                  className={cn("min-h-[44px] rounded-md px-3 text-sm", view === target ? "bg-primary/10 text-primary" : "bg-card text-muted-foreground")}>
                  {target === "materials" ? (t("db.group_materials")) : (t("db.show_originals"))}
                </button>
              ))}
              </div>
            </div>
          )}
          <div className="flex items-end gap-3">
            {canDeleteFiles && (
              <label className="flex min-h-[48px] items-center gap-2 cursor-pointer px-3 py-2 rounded-lg border border-border bg-card text-sm" data-testid="checkbox-include-deleted">
                <input
                  type="checkbox"
                  checked={includeDeleted}
                  onChange={(e) => setIncludeDeleted(e.target.checked)}
                  className="rounded border-border"
                />
                <Trash2 className="w-3.5 h-3.5 text-muted-foreground" />
                {t("db.include_deleted")}
              </label>
            )}
            {activeFilterCount > 0 && (
              <button
                onClick={() => { setSource(""); setCategory(""); setIncludeDeleted(false); }}
                className="min-h-[48px] px-3 py-2 rounded-lg text-sm text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                data-testid="button-clear-filters"
              >
                {t("db.clear_filters")}
              </button>
            )}
          </div>
        </motion.div>
      )}

      <div className="flex flex-wrap justify-between gap-2 text-xs text-muted-foreground">
        <span>{t("db.showing")} {total > 0 ? offset + 1 : 0}–{Math.min(offset + PAGE_SIZE, total)} {t("db.of")} {total} {t(view === "materials" ? "db.materials" : "db.files")}</span>
        {canSwitchView && <span>{source && (sources.find((item) => item.source_key === source)?.[lang === "zh" ? "source_name_zh" : "source_name_en"] || source)}{source && category ? " · " : ""}{categoryLabel}{(source || category) && " · "}{view === "materials" ? (t("db.grouped_materials")) : (t("db.original_files"))}</span>}
      </div>

      {loading ? (
        <div className="space-y-2">
          {[...Array(6)].map((_, i) => (
            <div key={i} className="h-14 rounded-lg bg-muted animate-pulse" />
          ))}
        </div>
      ) : loadError ? (
        <div
          className="rounded-xl border border-destructive/30 bg-destructive/10 p-4 text-sm text-destructive"
          data-testid="database-load-error"
        >
          {t("db.load_error")}
        </div>
      ) : files.length === 0 ? (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          className="text-center py-16 rounded-xl border border-dashed border-border bg-card"
          data-testid="empty-state"
        >
          <Inbox className="w-12 h-12 mx-auto text-muted-foreground/40 mb-3" />
          <p className="font-medium text-muted-foreground">{t("db.no_files")}</p>
          <p className="text-xs text-muted-foreground/70 mt-1">{t("db.no_files_desc")}</p>
        </motion.div>
      ) : (
        <div className="rounded-xl border border-border bg-card overflow-hidden">
          <div className={cn("hidden lg:grid gap-3 px-4 py-2.5 bg-muted/50 text-xs font-medium text-muted-foreground uppercase tracking-wider", canDeleteFiles ? "grid-cols-[36px_minmax(0,1fr)_minmax(90px,140px)_110px_176px]" : "grid-cols-[minmax(0,1fr)_minmax(90px,140px)_110px_136px]")}>
            {canDeleteFiles && (
              <button
                type="button"
                onClick={toggleSelectAllVisible}
                className="flex items-center justify-center hover:text-foreground transition-colors"
                data-testid="checkbox-select-all-header"
                aria-label={t(allVisibleSelected ? "db.deselect_all" : "db.select_all")}
                title={t(allVisibleSelected ? "db.deselect_all" : "db.select_all")}
              >
                {allVisibleSelected ? <CheckSquare className="w-4 h-4" /> : <Square className="w-4 h-4 opacity-70" />}
              </button>
            )}
            <button onClick={() => handleSort("title")} className="flex items-center gap-1 hover:text-foreground transition-colors text-left" data-testid="sort-title">
              {t("table.title")} <SortIcon field="title" />
            </button>
            <button onClick={() => handleSort("source_site")} className="flex items-center gap-1 hover:text-foreground transition-colors text-left" data-testid="sort-source_site">
              {t("table.source")} <SortIcon field="source_site" />
            </button>
            <button onClick={() => handleSort(dateField)} className="flex items-center gap-1 hover:text-foreground transition-colors text-left" data-testid={"sort-" + dateField.replace("_", "-")}>
              {dateLabel} <SortIcon field={dateField} />
            </button>
            <span>{t("table.actions")}</span>
          </div>

          {files.map((file, i) => {
            const metadata = localizedCatalogMetadata(file.bilingual_metadata, lang, file);
            const hasMd = file.has_markdown;
            const isDeleted = !!file.deleted_at;
            const isSelected = selectedUrls.includes(file.url);
            const displayName = getCanonicalDisplayName({ ...file, title: metadata.title }, t("dashboard.untitled_material"));
            const dateValue = dateField === "publication_date" ? file.publication_date
              : dateField === "last_seen" ? file.last_seen
              : "material_first_seen" in file ? file.material_first_seen : file.first_seen;
            const displayDate = dateValue
              ? dateField === "publication_date" ? formatPublicationDate(dateValue, lang) : formatDate(dateValue, lang)
              : t(dateField === "publication_date" ? "db.publication_date_unknown" : "db.date_unknown");
            const dateContent = dateValue ? <time dateTime={dateValue} title={dateValue}>{displayDate}</time> : displayDate;
            const categoryText = normalizePublicCategory(metadata.category)
              .split(";")
              .map((name) => categoryDisplayName(name.trim(), lang))
              .filter((name) => name !== "-")
              .join("; ");
            const keywordText = normalizePublicKeywords(metadata.keywords).join(", ");
            const summaryText = normalizePublicMetadataText(metadata.summary);
            const selectionLabel = t(isSelected ? "db.deselect_file" : "db.select_file");
            const explainLabel = t(hasMd ? "db.explain_with_ai" : "db.explain_unavailable");

            return (
              <motion.div
                key={file.material_key || file.url}
                custom={i}
                variants={fadeUp}
                initial="hidden"
                animate="visible"
                className={cn(
                  "grid min-w-0 gap-1 lg:gap-3 px-4 py-3 border-t border-border hover:bg-muted/30 transition-colors cursor-pointer",
                  canDeleteFiles ? "lg:grid-cols-[36px_minmax(0,1fr)_minmax(90px,140px)_110px_176px]" : "lg:grid-cols-[minmax(0,1fr)_minmax(90px,140px)_110px_136px]",
                  isDeleted && "opacity-50"
                )}
                onClick={() => navigateToFile(file)}
                data-testid={`file-row-${i}`}
              >
                {canDeleteFiles && (
                  <div className="hidden lg:flex items-center justify-center">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        if (isDeleted) return;
                        toggleSelected(file.url);
                      }}
                      disabled={isDeleted}
                      className="inline-flex min-h-[48px] min-w-[48px] items-center justify-center text-muted-foreground hover:text-foreground disabled:opacity-40 disabled:cursor-not-allowed"
                      data-testid={`checkbox-select-${i}`}
                      aria-label={selectionLabel}
                      title={selectionLabel}
                    >
                      {isSelected ? <CheckSquare className="w-4 h-4" /> : <Square className="w-4 h-4" />}
                    </button>
                  </div>
                )}

                <div className="min-w-0">
                  <div className="flex items-center gap-2 min-w-0">
                    <FileIcon className="w-4 h-4 text-muted-foreground shrink-0" strokeWidth={1.5} />
                    <span className="text-sm font-medium break-words [overflow-wrap:anywhere]" title={displayName} data-testid={`text-title-${i}`}>
                      {displayName}
                    </span>
                    {isDeleted && (
                      <span className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-red-500/10 text-red-600 dark:text-red-400 shrink-0">
                        {t("db.deleted_label")}
                      </span>
                    )}
                  </div>
                  {categoryText ? (
                    <p className="mt-1 min-w-0 pl-6 text-xs text-muted-foreground" data-testid={`text-category-${i}`}>
                      <span className="font-medium text-foreground/70">{t("db.category")}: </span>
                      <span className="break-words [overflow-wrap:anywhere]">{categoryText}</span>
                    </p>
                  ) : null}
                  {keywordText ? (
                    <p className="mt-1 min-w-0 pl-6 text-xs text-muted-foreground" data-testid={`text-keywords-${i}`}>
                      <span className="font-medium text-foreground/70">{t("db.keywords")}: </span>
                      <span className="line-clamp-2 break-words [overflow-wrap:anywhere]">{keywordText}</span>
                    </p>
                  ) : null}
                  {summaryText ? (
                    <p className="mt-1 min-w-0 pl-6 text-xs leading-relaxed text-muted-foreground/80" data-testid={`text-summary-${i}`}>
                      <span className="font-medium text-foreground/70">{t("db.summary")}: </span>
                      <span className="line-clamp-3 whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{summaryText}</span>
                    </p>
                  ) : null}
                </div>

                <span className="text-xs text-muted-foreground truncate hidden lg:flex items-center" data-testid={`text-source-${i}`}>
                  {(lang === "zh" ? file.source_name_zh : file.source_name_en) || (lang === "zh" ? "来源待确认" : "Source pending confirmation")}
                </span>

                <span className="text-xs text-muted-foreground hidden lg:flex items-center" data-testid={`text-date-${i}`}>
                  {dateContent}
                </span>

                <div className="hidden lg:flex items-center gap-1.5 justify-end">
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      if (!hasMd || isDeleted) return;
                      explainFile(file);
                    }}
                    disabled={!hasMd || isDeleted}
                    className="inline-flex items-center justify-center rounded-md border border-border p-2 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors disabled:opacity-40 disabled:cursor-not-allowed disabled:hover:bg-transparent disabled:hover:text-muted-foreground"
                    data-testid={`button-ai-explain-${i}`}
                    aria-label={explainLabel}
                    title={explainLabel}
                  >
                    <Sparkles className="w-4 h-4" />
                  </button>
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      navigateToPreview(file);
                    }}
                    className="inline-flex items-center justify-center rounded-md border border-border p-2 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                    data-testid={`button-preview-${i}`}
                    aria-label={t("db.preview")}
                    title={t("db.preview")}
                  >
                    <Eye className="w-4 h-4" />
                  </button>
                  {canDownloadFiles && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        downloadFile(file);
                      }}
                      className="inline-flex items-center justify-center rounded-md border border-border p-2 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                      data-testid={`button-download-${i}`}
                      aria-label={t("db.download")}
                      title={t("db.download")}
                    >
                      <Download className="w-4 h-4" />
                    </button>
                  )}
                </div>

                <div className="flex items-center gap-2 lg:hidden mt-1">
                  {canDeleteFiles && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        if (isDeleted) return;
                        toggleSelected(file.url);
                      }}
                      disabled={isDeleted}
                      className="inline-flex min-h-[48px] min-w-[48px] items-center justify-center text-muted-foreground hover:text-foreground disabled:opacity-40 disabled:cursor-not-allowed"
                      data-testid={`checkbox-select-mobile-${i}`}
                      aria-label={selectionLabel}
                      title={selectionLabel}
                    >
                      {isSelected ? <CheckSquare className="w-4 h-4" /> : <Square className="w-4 h-4" />}
                    </button>
                  )}
                  <span className="min-w-0 truncate text-xs text-muted-foreground" data-testid={`text-source-mobile-${i}`}>
                    {(lang === "zh" ? file.source_name_zh : file.source_name_en) || (lang === "zh" ? "来源待确认" : "Source pending confirmation")}
                  </span>
                  <span className="shrink-0 text-xs text-muted-foreground" data-testid={`text-date-mobile-${i}`}>
                    {dateValue ? <>{dateLabel} · {dateContent}</> : displayDate}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2 lg:hidden mt-2 pl-6">
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      if (!hasMd || isDeleted) return;
                      explainFile(file);
                    }}
                    disabled={!hasMd || isDeleted}
                    className="inline-flex min-h-[48px] items-center gap-1 rounded-md border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground hover:bg-muted transition-colors disabled:opacity-40 disabled:cursor-not-allowed disabled:hover:bg-transparent disabled:hover:text-muted-foreground"
                    data-testid={`button-ai-explain-mobile-${i}`}
                    title={explainLabel}
                  >
                    <Sparkles className="w-3.5 h-3.5" />
                    {t("db.explain_with_ai")}
                  </button>
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      navigateToPreview(file);
                    }}
                    className="inline-flex min-h-[48px] items-center gap-1 rounded-md border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                    data-testid={`button-preview-mobile-${i}`}
                    title={t("db.preview")}
                  >
                    <Eye className="w-3.5 h-3.5" />
                    {t("db.preview")}
                  </button>
                  {canDownloadFiles && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        downloadFile(file);
                      }}
                      className="inline-flex min-h-[48px] items-center gap-1 rounded-md border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                      data-testid={`button-download-mobile-${i}`}
                      title={t("db.download")}
                    >
                      <Download className="w-3.5 h-3.5" />
                      {t("db.download")}
                    </button>
                  )}
                </div>
              </motion.div>
            );
          })}
        </div>
      )}

      {totalPages > 1 && (
        <div className="flex flex-col gap-3 pt-2 sm:flex-row sm:items-center sm:justify-between">
          <button
            onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            disabled={offset === 0}
            className="flex min-h-[48px] items-center gap-1 px-3 py-2 rounded-lg border border-border bg-card text-sm font-medium disabled:opacity-40 disabled:cursor-not-allowed hover:bg-muted transition-colors"
            data-testid="button-prev-page"
          >
            <ChevronLeft className="w-4 h-4" />
            {t("db.prev")}
          </button>

          <span className="text-sm text-muted-foreground" data-testid="text-page-info">
            {t("db.page")} {currentPage} / {totalPages}
          </span>

          <div className="flex items-center justify-center gap-2 text-sm text-muted-foreground">
            <label htmlFor="database-page-jump" className="whitespace-nowrap">
              {t("db.go_to_page")}
            </label>
            <input
              id="database-page-jump"
              type="number"
              min={1}
              max={totalPages}
              inputMode="numeric"
              value={pageJumpInput}
              onChange={(e) => setPageJumpInput(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && handlePageJump()}
              className="min-h-[48px] w-20 rounded-lg border border-border bg-background px-2 text-center text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-ring"
              data-testid="input-page-jump"
            />
            <button
              type="button"
              onClick={handlePageJump}
              className="min-h-[48px] min-w-[48px] rounded-lg border border-border bg-card px-3 text-sm font-medium text-foreground hover:bg-muted transition-colors"
              data-testid="button-page-jump"
            >
              {t("db.jump")}
            </button>
          </div>

          <button
            onClick={() => setOffset(offset + PAGE_SIZE)}
            disabled={offset + PAGE_SIZE >= total}
            className="flex min-h-[48px] items-center gap-1 px-3 py-2 rounded-lg border border-border bg-card text-sm font-medium disabled:opacity-40 disabled:cursor-not-allowed hover:bg-muted transition-colors"
            data-testid="button-next-page"
          >
            {t("db.next")}
            <ChevronRight className="w-4 h-4" />
          </button>
        </div>
      )}

      <ConfirmDeleteModal
        open={showBulkDeleteModal}
        onClose={() => {
          if (!bulkDeleting) {
            setShowBulkDeleteModal(false);
            setBulkDeleteProgress(null);
          }
        }}
        onConfirm={() => {
          void confirmBulkDelete();
        }}
        loading={bulkDeleting}
        message={bulkDeleteProgress
          ? t("db.bulk_delete_progress")
              .replace("{current}", String(bulkDeleteProgress.current))
              .replace("{total}", String(bulkDeleteProgress.total))
          : t("common.confirm_delete_msg")}
      />
    </div>
  );
}
