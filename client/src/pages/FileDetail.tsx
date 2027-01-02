import { useEffect, useState, useCallback, useRef } from "react";
import { Link, useLocation } from "wouter";
import { motion } from "framer-motion";
import {
  ArrowLeft,
  Download,
  Trash2,
  Eye,
  Pencil,
  Save,
  X,
  Loader2,
  AlertCircle,
  ExternalLink,
  FileText,
  Tag,
  BookOpen,
  Layers,
  ChevronDown,
  ChevronUp,
  Sparkles,
  MessageSquare,
  RefreshCw,
  Check,
  Clock,
  CheckCircle2,
} from "lucide-react";
import { buildFileDetailPath, buildFilePreviewPath, sanitizeReturnPath, useRawSearchParams } from "@/lib/navigation";
import { cn } from "@/lib/utils";
import { useTranslation } from "@/components/Layout";
import { contentLimitError } from "@/lib/access-error";
import { apiGet, apiPost } from "@/lib/api";
import { useTaskOptions } from "@/hooks/use-task-options";
import { useLatestRequestGuard } from "@/hooks/use-latest-request";
import { ReaderAccess } from "@/components/ReaderAccess";
import { useAuth } from "@/context/AuthContext";
import ConfirmDeleteModal from "@/components/ConfirmDeleteModal";
import { MarkdownContent } from "@/components/MarkdownContent";
import {
  buildInterpretationHtml,
  buildInterpretationMarkdown,
  interpretationAuthors,
  interpretationBody,
  type ArticleInterpretation,
} from "@/lib/article-interpretation-format";
import { categoryDisplayName } from "@/lib/category-labels";
import { formatPublicationDate, type PublicationReference } from "@/lib/date-format";
import { hasCompleteLocalizedCatalogMetadata, localizedCatalogMetadata } from "@/lib/bilingual-metadata";

interface FileData {
  url: string;
  title: string;
  original_filename: string;
  source_site: string;
  source_key?: string;
  source_name_zh?: string;
  source_name_en?: string;
  source_page_url?: string;
  content_type: string;
  bytes: number;
  local_path?: string;
  has_local_original?: boolean;
  crawl_time?: string;
  last_seen?: string;
  publication_date?: string | null;
  publication_reference?: PublicationReference | null;
  date_evidence?: Partial<Record<"cover" | "document_version" | "revision", {
    status: string;
    value?: string;
  }>>;
  category?: string;
  summary?: string;
  keywords?: string[];
  bilingual_metadata?: unknown;
  catalog_status?: string;
  catalog_version?: string;
  catalog_model?: string;
  catalog_processed_at?: string;
  catalog_updated_at?: string;
  has_markdown?: boolean;
  markdown_source?: string;
  markdown_updated_at?: string;
  rag_chunk_count?: number;
  rag_indexed_at?: string;
  deleted_at?: string;
  sha256?: string;
  material_links?: Array<{ role: string; status: string; url: string | null; label: string; language: string; external?: boolean }>;
}

interface MarkdownData {
  markdown_content?: string;
  markdown_source?: string;
  markdown_updated_at?: string;
}

interface ChunkSet {
  chunk_set_id: string;
  status?: string;
  profile_name?: string;
  profile_id?: string;
  chunk_count?: number;
  created_at?: string;
  updated_at?: string;
  kb_id?: string;
  kb_name?: string;
}

interface ChunkProfile {
  profile_id: string;
  name: string;
  chunk_size?: number;
  chunk_overlap?: number;
}

interface CategoriesConfig {
  categories: Record<string, unknown>;
}

type TaskStatus = "idle" | "submitted" | "polling" | "completed" | "failed" | "stopped" | "timeout";

type ChunkEmbeddingTask = {
  id?: string;
  status?: string;
  result?: {
    chunk_sets?: Array<{ chunk_set_id?: string }>;
  };
  errors?: string[];
};

type EmbeddingCoverage = {
  provider?: string;
  model?: string;
  dimension?: number;
  expected_count?: number;
  ready_count?: number;
  missing?: number;
  invalid?: number;
};

async function waitForChunkEmbeddingTask(taskId: string): Promise<ChunkEmbeddingTask> {
  const deadline = Date.now() + 10 * 60 * 1000;
  while (Date.now() < deadline) {
    const active = await apiGet<{ tasks?: ChunkEmbeddingTask[] }>("/api/tasks/active");
    const activeTask = (active.tasks || []).find((candidate) => candidate.id === taskId);
    let task = activeTask;
    if (!activeTask) {
      const history = await apiGet<{ tasks?: ChunkEmbeddingTask[]; history?: ChunkEmbeddingTask[] }>(
        "/api/tasks/history?limit=200",
      );
      task = (history.tasks || history.history || []).find((candidate) => candidate.id === taskId);
    }
    if (task && ["completed", "success"].includes(String(task.status))) return task;
    if (task && ["error", "failed", "stopped"].includes(String(task.status))) {
      throw new Error(task.errors?.[0] || `Task ${taskId} ${task.status}`);
    }
    await new Promise((resolve) => window.setTimeout(resolve, 1000));
  }
  throw new Error(`Task ${taskId} timed out`);
}

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  let size = bytes;
  while (size >= 1024 && i < units.length - 1) { size /= 1024; i++; }
  return `${size.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

function formatDate(dateStr?: string): string {
  if (!dateStr) return "-";
  try {
    const d = new Date(dateStr);
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric", hour: "2-digit", minute: "2-digit" });
  } catch { return dateStr; }
}

function contentTypeLabel(ct: string): string {
  if (!ct) return "-";
  if (ct.includes("pdf")) return "PDF";
  if (ct.includes("word") || ct.includes("document")) return "DOCX";
  if (ct.includes("presentation") || ct.includes("powerpoint")) return "PPTX";
  if (ct.includes("spreadsheet") || ct.includes("excel")) return "XLSX";
  if (ct.includes("html")) return "HTML";
  return ct.split("/").pop()?.toUpperCase() || ct;
}

function contentTypeBadgeColor(ct: string): string {
  if (!ct) return "bg-gray-500/10 text-gray-600 dark:text-gray-400";
  if (ct.includes("pdf")) return "bg-red-500/10 text-red-600 dark:text-red-400";
  if (ct.includes("word") || ct.includes("document")) return "bg-blue-500/10 text-blue-600 dark:text-blue-400";
  if (ct.includes("presentation") || ct.includes("powerpoint")) return "bg-orange-500/10 text-orange-600 dark:text-orange-400";
  if (ct.includes("spreadsheet") || ct.includes("excel")) return "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400";
  if (ct.includes("html")) return "bg-violet-500/10 text-violet-600 dark:text-violet-400";
  return "bg-gray-500/10 text-gray-600 dark:text-gray-400";
}

function mapMarkdownSourceLabel(source: string | undefined, t: (key: string) => string): string {
  const raw = String(source || "").trim();
  if (!raw) return t("fv.markdownSource.none");
  const lower = raw.toLowerCase();
  if (lower === "manual") return t("fv.markdownSource.manual");
  if (lower === "original") return t("fv.markdownSource.original");
  if (lower.startsWith("converted_")) {
    const engine = raw.slice("converted_".length).toLowerCase();
    const engineLabel = ({
      opendataloader: t("fv.markdownSource.engine.opendataloader"),
      markitdown: t("fv.markdownSource.engine.markitdown"),
      docling: t("fv.markdownSource.engine.docling"),
      mathpix: t("fv.markdownSource.engine.mathpix"),
      marker: t("fv.markdownSource.engine.marker"),
      mistral: t("fv.markdownSource.engine.mistral"),
      deepseekocr: t("fv.markdownSource.engine.deepseekocr"),
      local: t("fv.markdownSource.engine.local"),
      auto: t("fv.markdownSource.engine.auto"),
    } as Record<string, string>)[engine] || engine;
    return t("fv.markdownSource.convertedVia").replace("{engine}", engineLabel);
  }
  return raw;
}

function getCatalogStatusInfo(file: FileData, t: (key: string) => string): { label: string; cls: string } {
  const status = String(file.catalog_status || "").trim().toLowerCase();
  const hasCatalogData = Boolean(
    String(file.summary || "").trim() ||
    String(file.category || "").trim() ||
    (file.keywords || []).length
  );

  if (status === "deleted") {
    return { label: t("fv.catalogStatus.deleted"), cls: "text-slate-600 bg-slate-500/10" };
  }
  if (status === "error") {
    return { label: t("fv.catalogStatus.error"), cls: "text-red-600 bg-red-500/10" };
  }
  if (status === "skipped") {
    return { label: t("fv.catalogStatus.skipped"), cls: "text-amber-700 bg-amber-500/10" };
  }
  if (status === "ok" || hasCatalogData) {
    return { label: t("fv.catalogStatus.ready"), cls: "text-emerald-700 bg-emerald-500/10" };
  }
  return { label: t("fv.catalogStatus.pending"), cls: "text-muted-foreground bg-muted" };
}

function useTaskPoller(onComplete: () => void, intervalMs = 2000, maxMs = 30000) {
  const [status, setStatus] = useState<TaskStatus>("idle");
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const jobIdRef = useRef<string | null>(null);

  const cleanup = useCallback(() => {
    if (timerRef.current) { clearInterval(timerRef.current); timerRef.current = null; }
    if (timeoutRef.current) { clearTimeout(timeoutRef.current); timeoutRef.current = null; }
    jobIdRef.current = null;
  }, []);

  const start = useCallback((jobId?: string) => {
    cleanup();
    jobIdRef.current = jobId || null;
    setStatus("submitted");

    const finish = (nextStatus: Exclude<TaskStatus, "idle" | "submitted" | "polling">) => {
      cleanup();
      setStatus(nextStatus);
      onComplete();
      setTimeout(() => setStatus("idle"), nextStatus === "timeout" ? 5000 : 3000);
    };

    const checkTask = async () => {
      try {
        const res = await apiGet<{ tasks?: Array<{ id?: string; status?: string }> }>("/api/tasks/active");
        const tasks = res.tasks || [];
        if (jobIdRef.current) {
          const myTask = tasks.find((t) => t.id === jobIdRef.current);
          if (myTask) {
            setStatus("polling");
            return;
          }
          try {
            const history = await apiGet<{ tasks?: Array<{ id?: string; status?: string }> }>("/api/tasks/history?limit=200");
            const historyTask = (history.tasks || []).find((t) => t.id === jobIdRef.current);
            const backendStatus = String(historyTask?.status || "").trim().toLowerCase();
            if (backendStatus === "completed") {
              finish("completed");
              return;
            }
            if (backendStatus === "failed" || backendStatus === "error") {
              finish("failed");
              return;
            }
            if (backendStatus === "stopped") {
              finish("stopped");
              return;
            }
          } catch {
            // Fall back to completed when history lookup fails.
          }
          finish("completed");
          return;
        }
        if (tasks.length > 0) {
          setStatus("polling");
          return;
        }
        finish("completed");
      } catch {
        setStatus((prev) => (prev === "submitted" ? "polling" : prev));
      }
    };

    void checkTask();
    timerRef.current = setInterval(() => { void checkTask(); }, intervalMs);
    timeoutRef.current = setTimeout(() => {
      finish("timeout");
    }, maxMs);
  }, [cleanup, onComplete, intervalMs, maxMs]);

  const reset = useCallback(() => { cleanup(); setStatus("idle"); }, [cleanup]);

  useEffect(() => cleanup, [cleanup]);

  return { status, start, reset };
}

function TaskStatusBadge({ status, t }: { status: TaskStatus; t: (k: string) => string }) {
  if (status === "idle") return null;
  const config = {
    submitted: { icon: <Loader2 className="w-3 h-3 animate-spin" />, text: t("fv.task_submitted"), cls: "text-blue-600 bg-blue-500/10" },
    polling: { icon: <Clock className="w-3 h-3 animate-pulse" />, text: t("fv.task_running"), cls: "text-amber-600 bg-amber-500/10" },
    completed: { icon: <CheckCircle2 className="w-3 h-3" />, text: t("fv.task_completed"), cls: "text-emerald-600 bg-emerald-500/10" },
    failed: { icon: <AlertCircle className="w-3 h-3" />, text: t("fv.task_failed"), cls: "text-red-600 bg-red-500/10" },
    stopped: { icon: <X className="w-3 h-3" />, text: t("fv.task_stopped"), cls: "text-slate-600 bg-slate-500/10" },
    timeout: { icon: <Clock className="w-3 h-3" />, text: t("fv.task_timeout"), cls: "text-orange-600 bg-orange-500/10" },
  }[status];
  if (!config) return null;
  return (
    <span className={cn("inline-flex items-center gap-1 text-[11px] font-medium px-2 py-0.5 rounded-full", config.cls)}>
      {config.icon}{config.text}
    </span>
  );
}

export default function FileDetail() {
  const { readerScope, isLoading } = useAuth();
  const searchParams = useRawSearchParams();
  const identity = searchParams.has("file_id") ? `id:${searchParams.get("file_id")}` : `url:${searchParams.get("url")}`;
  if (isLoading || readerScope === null) return null;
  return <FileDetailReader key={`${readerScope}:${identity}`} searchParams={searchParams} />;
}

function FileDetailReader({ searchParams }: { searchParams: URLSearchParams }) {
  const { t, lang } = useTranslation();
  const { permissions } = useAuth();
  const canReadConfig = permissions.includes("config.read");
  const canRunTasks = permissions.includes("tasks.run");
  const canMarkdownWrite = permissions.includes("markdown.write");
  const canCatalogWrite = permissions.includes("catalog.write");
  const [, navigate] = useLocation();
  const hasFileId = searchParams.has("file_id");
  const fileId = searchParams.get("file_id") || "";
  const fileUrl = hasFileId ? "" : searchParams.get("url") || "";
  const fileRequestIdentity = hasFileId ? `file_id:${fileId}` : fileUrl;
  const fromParam = sanitizeReturnPath(searchParams.get("from"));

  function goBack() {
    // If navigated from within the app with an explicit "from" param, use it.
    if (fromParam) {
      navigate(fromParam);
      return;
    }
    // Fallback: browser history back if referrer is same origin.
    try {
      const ref = document.referrer;
      if (ref && new URL(ref).origin === window.location.origin) {
        const refUrl = new URL(ref);
        const refPath = sanitizeReturnPath(`${refUrl.pathname}${refUrl.search}${refUrl.hash}`);
        if (refPath && !refPath.startsWith("/file-preview")) {
          navigate(refPath);
          return;
        }
      }
    } catch {
      // URL parse failed — fall through to default
    }
    navigate("/database");
  }

  const [file, setFile] = useState<FileData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [mutationError, setMutationError] = useState<{ action: "edit" | "markdown" | "conversion" | "catalog" | "interpretation"; message: string } | null>(null);

  const [editing, setEditing] = useState(false);
  const [editTitle, setEditTitle] = useState("");
  const [editCategory, setEditCategory] = useState("");
  const [editSummary, setEditSummary] = useState("");
  const [editKeywords, setEditKeywords] = useState("");
  const [editLanguage, setEditLanguage] = useState<"en" | "zh">("en");
  const [saving, setSaving] = useState(false);

  const [allCategories, setAllCategories] = useState<string[]>([]);
  const [showCategoryPicker, setShowCategoryPicker] = useState(false);

  const [markdown, setMarkdown] = useState<MarkdownData | null>(null);
  const [markdownError, setMarkdownError] = useState<unknown>(null);
  const [interpretation, setInterpretation] = useState<{ identity: string; item: ArticleInterpretation } | null>(null);
  const [interpretationError, setInterpretationError] = useState<{ identity: string; error: unknown } | null>(null);
  const [interpretationExpanded, setInterpretationExpanded] = useState(false);
  const [interpretationRevision, setInterpretationRevision] = useState(0);
  const [interpretationEditing, setInterpretationEditing] = useState(false);
  const [interpretationEditContent, setInterpretationEditContent] = useState("");
  const [interpretationEditTitle, setInterpretationEditTitle] = useState("");
  const [interpretationPreview, setInterpretationPreview] = useState(false);
  const [interpretationWarningsAcknowledged, setInterpretationWarningsAcknowledged] = useState(false);
  const [interpretationSaving, setInterpretationSaving] = useState(false);
  const interpretationEditDraft = useRef<{
    fileUrl: string;
    interpretationId: string;
    rawSha256: string;
    markdownSha256: string;
    expectedBodySha256: string;
    originalBody: string;
    body: string;
    preview: boolean;
    title: string;
    acceptContentWarnings: boolean;
    warningsAcknowledged: boolean;
  } | null>(null);
  const [mdLoading, setMdLoading] = useState(false);
  const [mdTab, setMdTab] = useState<"view" | "edit">("view");
  const [mdEditContent, setMdEditContent] = useState("");
  const [mdSaving, setMdSaving] = useState(false);
  const [mdExpanded, setMdExpanded] = useState(false);
  const [mdDirty, setMdDirty] = useState(false);

  const [convertEngine, setConvertEngine] = useState("");
  const [convertOverwrite, setConvertOverwrite] = useState(true);
  const [converting, setConverting] = useState(false);

  const [chunkSets, setChunkSets] = useState<ChunkSet[]>([]);
  const [chunkSetsLoading, setChunkSetsLoading] = useState(false);
  const [chunkProfiles, setChunkProfiles] = useState<ChunkProfile[]>([]);
  const [chunkProfileId, setChunkProfileId] = useState("");
  const [embeddingCoverage, setEmbeddingCoverage] = useState<EmbeddingCoverage | null>(null);
  const [chunkEmbeddingTaskIds, setChunkEmbeddingTaskIds] = useState<string[]>([]);
  const [chunkEmbeddingError, setChunkEmbeddingError] = useState("");

  const [showCatalogModal, setShowCatalogModal] = useState(false);
  const [catalogSource, setCatalogSource] = useState("markdown");
  const [catalogOverwrite, setCatalogOverwrite] = useState(false);
  const [catalogUpdateTitle, setCatalogUpdateTitle] = useState(false);
  const [catalogSubmitting, setCatalogSubmitting] = useState(false);

  const taskOptions = useTaskOptions(canReadConfig && (canMarkdownWrite || canCatalogWrite));

  const [showChunkModal, setShowChunkModal] = useState(false);
  const [chunkSubmitting, setChunkSubmitting] = useState(false);

  const [deleteConfirm, setDeleteConfirm] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const loadedFileIdentity = useRef("");
  const resolvedFileUrl = hasFileId
    ? loadedFileIdentity.current === fileRequestIdentity ? file?.url || "" : ""
    : fileUrl;
  const beginFileRequest = useLatestRequestGuard(fileRequestIdentity);
  const beginMarkdownRequest = useLatestRequestGuard(resolvedFileUrl);
  const interpretationIdentity = `${lang}:${resolvedFileUrl}:${interpretationRevision}`;
  const beginInterpretationRequest = useLatestRequestGuard(interpretationIdentity);
  const beginChunksRequest = useLatestRequestGuard(resolvedFileUrl);
  const beginChunkSubmission = useLatestRequestGuard(resolvedFileUrl);

  const fetchFile = useCallback(async () => {
    const requestIdentity = fileRequestIdentity;
    const isLatest = beginFileRequest(requestIdentity);
    if (!requestIdentity || !isLatest()) return;
    if (loadedFileIdentity.current !== requestIdentity) {
      loadedFileIdentity.current = requestIdentity;
      setFile(null);
    }
    setLoading(true);
    setError(null);
    try {
      const detailPath = hasFileId
        ? `/api/files/detail?file_id=${encodeURIComponent(fileId)}&view=compact`
        : `/api/files/detail?url=${encodeURIComponent(requestIdentity)}&view=compact`;
      const res = await apiGet<{ file: FileData }>(detailPath);
      if (!isLatest()) return;
      setFile(res.file);
    } catch (e) {
      if (!isLatest()) return;
      setError(e instanceof Error ? e.message : "Failed to load file");
    } finally {
      if (isLatest()) setLoading(false);
    }
  }, [beginFileRequest, fileId, fileRequestIdentity, hasFileId]);

  const refreshMarkdown = useCallback(async () => {
    const requestIdentity = resolvedFileUrl;
    const isLatest = beginMarkdownRequest(requestIdentity);
    if (!requestIdentity || !isLatest()) return;
    setMdLoading(true);
    setMarkdownError(null);
    try {
      const res = await apiGet<{ markdown?: MarkdownData }>(`/api/files/${encodeURIComponent(requestIdentity)}/markdown`);
      if (!isLatest()) return;
      setMarkdown(res.markdown || null);
      setFile((current) => current ? {
        ...current,
        has_markdown: Boolean(res.markdown?.markdown_content?.trim()),
        markdown_source: res.markdown?.markdown_source,
        markdown_updated_at: res.markdown?.markdown_updated_at,
      } : current);
      if (res.markdown?.markdown_content) setMdEditContent(res.markdown.markdown_content);
    } catch (error) {
      if (isLatest()) {
        setMarkdown(null);
        setMarkdownError(error);
      }
    } finally {
      if (isLatest()) setMdLoading(false);
    }
  }, [beginMarkdownRequest, resolvedFileUrl]);

  const refreshChunks = useCallback(async () => {
    const requestIdentity = resolvedFileUrl;
    const isLatest = beginChunksRequest(requestIdentity);
    if (!requestIdentity || !isLatest()) return;
    setChunkSetsLoading(true);
    try {
      const res = await apiGet<{ data?: { chunk_sets?: ChunkSet[] }; chunk_sets?: ChunkSet[] }>(`/api/files/${encodeURIComponent(requestIdentity)}/chunk-sets`);
      if (!isLatest()) return;
      const nextChunkSets = res.data?.chunk_sets || res.chunk_sets || [];
      setChunkSets(nextChunkSets);
      const query = nextChunkSets
        .filter((chunkSet) => chunkSet.status === "ready" && Number(chunkSet.chunk_count || 0) > 0)
        .map((chunkSet) => `chunk_set_id=${encodeURIComponent(chunkSet.chunk_set_id)}`)
        .join("&");
      if (canRunTasks && query) {
        const coverage = await apiGet<EmbeddingCoverage>(`/api/embeddings/coverage?${query}`).catch(() => null);
        if (isLatest()) setEmbeddingCoverage(coverage);
      } else {
        setEmbeddingCoverage(null);
      }
    } catch {
      if (isLatest()) setChunkSets([]);
    } finally {
      if (isLatest()) setChunkSetsLoading(false);
    }
  }, [beginChunksRequest, canRunTasks, resolvedFileUrl]);

  const refreshInterpretation = useCallback(async () => {
    const identity = interpretationIdentity;
    const isLatest = beginInterpretationRequest(identity);
    setInterpretation(null);
    setInterpretationError(null);
    const editDraft = interpretationEditDraft.current;
    if (editDraft?.fileUrl === resolvedFileUrl) {
      setInterpretationEditContent(editDraft.body);
      setInterpretationEditTitle(editDraft.title);
      setInterpretationEditing(lang === "zh");
      setInterpretationPreview(lang === "zh" && editDraft.preview);
      setInterpretationWarningsAcknowledged(editDraft.warningsAcknowledged);
    } else {
      interpretationEditDraft.current = null;
      setInterpretationEditing(false);
      setInterpretationPreview(false);
      setInterpretationWarningsAcknowledged(false);
    }
    if (!resolvedFileUrl || !isLatest()) return;
    try {
      const response = await apiGet<{ interpretations?: ArticleInterpretation[] }>(
        `/api/article-interpretations?file_url=${encodeURIComponent(resolvedFileUrl)}&locale=${lang}`
      );
      if (isLatest()) {
        const item = response.interpretations?.[0];
        setInterpretation(item ? { identity, item } : null);
      }
    } catch (error) {
      if (isLatest()) setInterpretationError({ identity, error });
    }
  }, [beginInterpretationRequest, interpretationIdentity, lang, resolvedFileUrl]);

  const invalidateInterpretation = useCallback(() => {
    setInterpretation(null);
    setInterpretationRevision((revision) => revision + 1);
  }, []);

  const refreshAfterConversion = useCallback(() => {
    void fetchFile();
    void refreshMarkdown();
    invalidateInterpretation();
  }, [fetchFile, invalidateInterpretation, refreshMarkdown]);
  const conversionPoller = useTaskPoller(refreshAfterConversion);
  const catalogPoller = useTaskPoller(fetchFile);

  const anyTaskRunning = converting || catalogSubmitting || chunkSubmitting ||
    conversionPoller.status === "submitted" ||
    conversionPoller.status === "polling" ||
    catalogPoller.status === "submitted" ||
    catalogPoller.status === "polling";
  const mdEditMode = mdTab === "edit";

  useEffect(() => {
    const fallbackEngine = taskOptions.defaultConversionTool || taskOptions.conversionToolsInfo[0]?.name || "auto";
    if (!convertEngine && taskOptions.conversionToolsInfo.length > 0) {
      setConvertEngine(fallbackEngine);
    } else if (convertEngine && taskOptions.conversionToolsInfo.length > 0) {
      const valid = taskOptions.conversionToolsInfo.some((t) => t.name === convertEngine);
      if (!valid) setConvertEngine(fallbackEngine);
    }
  }, [taskOptions.conversionToolsInfo, taskOptions.defaultConversionTool, convertEngine]);

  useEffect(() => { fetchFile(); }, [fetchFile]);

  useEffect(() => {
    if (!resolvedFileUrl || !canMarkdownWrite) return;
    void refreshMarkdown();
  }, [canMarkdownWrite, resolvedFileUrl, refreshMarkdown]);

  useEffect(() => {
    void refreshInterpretation();
  }, [interpretationIdentity, refreshInterpretation]);

  useEffect(() => {
    setInterpretationExpanded(false);
  }, [lang, resolvedFileUrl]);

  useEffect(() => {
    if (!resolvedFileUrl || !canRunTasks) return;
    void refreshChunks();
  }, [canRunTasks, resolvedFileUrl, refreshChunks]);

  useEffect(() => {
    if (!canRunTasks) return;
    apiGet<{ profiles?: ChunkProfile[]; data?: { profiles?: ChunkProfile[] } }>("/api/chunk/profiles").catch(() => null).then((profileRes) => {
      const profiles = profileRes?.profiles || profileRes?.data?.profiles || [];
      setChunkProfiles(profiles);
      setChunkProfileId((current) => current || profiles[0]?.profile_id || "");
    });
  }, [canRunTasks]);

  useEffect(() => {
    if (!canReadConfig || !canCatalogWrite) return;
    apiGet<CategoriesConfig>("/api/config/categories")
      .then((res) => {
        const cats = res.categories || {};
        setAllCategories(Object.keys(cats));
      })
      .catch(() => {});
  }, [canCatalogWrite, canReadConfig]);

  function startEdit() {
    setMutationError(null);
    if (!file) return;
    const metadata = localizedCatalogMetadata(file.bilingual_metadata, lang, file);
    setEditLanguage(lang === "zh" ? "zh" : "en");
    setEditTitle(metadata.title || "");
    setEditCategory(metadata.category || "");
    setEditSummary(metadata.summary || "");
    setEditKeywords(metadata.keywords.join(", "));
    setEditing(true);
  }

  async function saveEdit() {
    if (!file) return;
    setMutationError(null);
    setSaving(true);
    try {
      const kws = editKeywords.split(",").map((k) => k.trim()).filter(Boolean);
      const currentMetadata = localizedCatalogMetadata(file.bilingual_metadata, editLanguage, file);
      const titleChanged = editTitle.trim() !== (currentMetadata.title || "").trim();
      const languagePackageIsComplete = hasCompleteLocalizedCatalogMetadata(file.bilingual_metadata, editLanguage);
      const res = await apiPost<{ file?: FileData }>("/api/files/update", {
        url: file.url,
        ...(languagePackageIsComplete ? { lang: editLanguage } : {}),
        title: titleChanged ? editTitle.trim() : undefined,
        category: editCategory || undefined,
        summary: editSummary || undefined,
        keywords: kws.length > 0 ? kws : undefined,
      });
      if (res.file) setFile(res.file);
      setEditing(false);
    } catch (caught) { setMutationError({ action: "edit", message: caught instanceof Error ? caught.message : "Failed to save file" }); } finally { setSaving(false); }
  }

  function toggleCategory(cat: string) {
    const current = editCategory.split(";").map((c) => c.trim()).filter(Boolean);
    const idx = current.indexOf(cat);
    if (idx >= 0) current.splice(idx, 1);
    else current.push(cat);
    setEditCategory(current.join("; "));
  }

  async function saveMarkdown() {
    if (!resolvedFileUrl) return;
    setMutationError(null);
    setMdSaving(true);
    try {
      const res = await apiPost<{ markdown?: MarkdownData }>(`/api/files/${encodeURIComponent(resolvedFileUrl)}/markdown`, {
        markdown_content: mdEditContent,
        markdown_source: "manual",
      });
      if (res.markdown) setMarkdown(res.markdown);
      void fetchFile();
      invalidateInterpretation();
      setMdTab("view");
      setMdDirty(false);
    } catch (caught) { setMutationError({ action: "markdown", message: caught instanceof Error ? caught.message : "Failed to save markdown" }); } finally { setMdSaving(false); }
  }

  async function saveInterpretation() {
    const editDraft = interpretationEditDraft.current;
    if (!editDraft || !resolvedFileUrl) return;
    if (currentInterpretation && editDraft.fileUrl !== currentInterpretation.file_url) return;
    if (!currentInterpretation && editDraft.fileUrl !== resolvedFileUrl) return;
    setMutationError(null);
    setInterpretationSaving(true);
    try {
      await apiPost<{ success: boolean; body_sha256: string }>(
        `/api/article-interpretations/${encodeURIComponent(editDraft.interpretationId)}/body`,
        {
          file_url: editDraft.fileUrl,
          raw_sha256: editDraft.rawSha256,
          markdown_sha256: editDraft.markdownSha256,
          expected_body_sha256: editDraft.expectedBodySha256,
          body_markdown_zh: interpretationEditContent,
          ...(editDraft.acceptContentWarnings ? {
            accept_content_warnings: interpretationWarningsAcknowledged,
            title_zh: interpretationEditTitle,
          } : {}),
        },
      );
      if (interpretationEditDraft.current?.interpretationId === editDraft.interpretationId
          && interpretationEditDraft.current.expectedBodySha256 === editDraft.expectedBodySha256) {
        interpretationEditDraft.current = null;
        setInterpretationEditing(false);
        setInterpretationPreview(false);
        invalidateInterpretation();
      }
    } catch (caught) {
      const status = typeof caught === "object" && caught !== null && "status" in caught
        ? Number((caught as { status?: unknown }).status) : 0;
      const message = status === 409
        ? t("fv.interpretation_edit_conflict")
        : caught instanceof Error ? caught.message : t("fv.interpretation_edit_failed");
      setMutationError({ action: "interpretation", message });
    } finally {
      setInterpretationSaving(false);
    }
  }

  async function triggerConversion() {
    if (!file) return;
    if (mdDirty) {
      const ok = window.confirm(t("fv.confirm_discard_md"));
      if (!ok) return;
    }
    setConverting(true);
    setMutationError(null);
    try {
      const res = await apiPost<{ job_id?: string }>("/api/collections/run", {
        type: "markdown_conversion",
        name: `MD Convert: ${file.title || file.original_filename}`,
        file_urls: [file.url],
        conversion_tool: convertEngine,
        overwrite_existing: convertOverwrite,
      });
      setMdTab("view");
      setMdDirty(false);
      conversionPoller.start(res.job_id);
    } catch (caught) { setMutationError({ action: "conversion", message: caught instanceof Error ? caught.message : "Failed to convert markdown" }); } finally { setConverting(false); }
  }

  async function submitCatalog() {
    if (!file) return;
    setMutationError(null);
    setCatalogSubmitting(true);
    try {
      const res = await apiPost<{ job_id?: string }>("/api/collections/run", {
        type: "catalog",
        name: `Catalog: ${file.title || file.original_filename}`,
        file_urls: [file.url],
        input_source: catalogSource,
        output_language: "bilingual",
        overwrite_existing: catalogOverwrite,
        update_title: catalogUpdateTitle,
      });
      setShowCatalogModal(false);
      catalogPoller.start(res.job_id);
    } catch (caught) { setMutationError({ action: "catalog", message: caught instanceof Error ? caught.message : "Failed to submit catalog" }); } finally { setCatalogSubmitting(false); }
  }

  async function openChunkModal() {
    setShowChunkModal(true);
  }

  async function submitChunk() {
    if (!file) return;
    const requestIdentity = file.url;
    const isLatest = beginChunkSubmission(requestIdentity);
    if (!isLatest()) return;
    setChunkSubmitting(true);
    setChunkEmbeddingError("");
    setChunkEmbeddingTaskIds([]);
    const body: Record<string, unknown> = {
      type: "chunk_generation",
      name: `Chunk & Embedding: ${file.title || file.original_filename}`,
      file_urls: [requestIdentity],
    };
    if (chunkProfileId) {
      body.profile_id = chunkProfileId;
    } else {
      body.chunk_size = 800;
      body.chunk_overlap = 100;
      body.splitter = "semantic";
      body.tokenizer = "cl100k_base";
    }
    try {
      const chunk = await apiPost<{ job_id?: string }>("/api/collections/run", body);
      if (!chunk.job_id) throw new Error("Chunk task did not start");
      setChunkEmbeddingTaskIds([chunk.job_id]);
      const chunkTask = await waitForChunkEmbeddingTask(chunk.job_id);
      const chunk_set_ids = (chunkTask.result?.chunk_sets || [])
        .map((item) => item.chunk_set_id)
        .filter((id): id is string => Boolean(id));
      if (chunk_set_ids.length === 0) throw new Error("Chunk task returned no stable chunk_set_ids");
      const embedding = await apiPost<{ job_id?: string }>("/api/collections/run", {
        type: "embedding_generation",
        name: `Chunk & Embedding: ${file.title || file.original_filename}`,
        chunk_set_ids,
      });
      if (!embedding.job_id) throw new Error("Embedding task did not start");
      setChunkEmbeddingTaskIds([chunk.job_id, embedding.job_id]);
      await waitForChunkEmbeddingTask(embedding.job_id);
      if (!isLatest()) return;
      setShowChunkModal(false);
      await refreshChunks();
    } catch (caught) {
      if (isLatest()) setChunkEmbeddingError(caught instanceof Error ? caught.message : "Chunk & Embedding failed");
    } finally {
      if (isLatest()) setChunkSubmitting(false);
    }
  }

  async function handleDelete() {
    if (!file) return;
    setDeleteError(null);
    setDeleting(true);
    try {
      await apiPost("/api/files/delete", { url: file.url, confirm: "DELETE" });
      navigate(fromParam || "/database");
    } catch (caught) { setDeleteError(caught instanceof Error ? caught.message : "Failed to delete file"); setDeleting(false); }
  }

  function handleDownload() {
    if (!file) return;
    const a = document.createElement("a");
    a.href = `/api/download?url=${encodeURIComponent(file.url)}`;
    a.target = "_blank";
    a.click();
  }

  function explainCurrentFile() {
    if (!file || !canExplain) return;
    const filename = file.original_filename || file.title || "Document";
    navigate("/chat", {
      state: {
        explainDocument: {
          file_url: file.url,
          filename,
          title: file.title || filename,
        },
      },
    });
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-32">
        <Loader2 className="w-8 h-8 animate-spin text-muted-foreground" />
      </div>
    );
  }

  if (error || !file) {
    return (
      <div className="space-y-4 py-16 text-center">
        <AlertCircle className="w-12 h-12 mx-auto text-destructive/60" />
        <p className="text-muted-foreground">{error || "File not found"}</p>
        <button onClick={() => goBack()} className="inline-flex min-h-[48px] items-center px-3 text-sm text-primary hover:underline" data-testid="link-back-database">
          {t("fv.back")}
        </button>
      </div>
    );
  }

  const displayMetadata = localizedCatalogMetadata(file.bilingual_metadata, lang, file);
  const selectedCategories = (editing ? editCategory : displayMetadata.category || "").split(";").map((c) => c.trim()).filter(Boolean);
  const keywords = editing ? editKeywords.split(",").map((k) => k.trim()).filter(Boolean) : displayMetadata.keywords;
  const hasMarkdown = file.has_markdown ?? Boolean(markdown?.markdown_content?.trim());
  const isDeleted = !!file.deleted_at;
  const hasLocalFile = !!file.local_path && !isDeleted;
  const catalogStatus = getCatalogStatusInfo(file, t);
  const effectiveMarkdownSource = markdown?.markdown_source || file.markdown_source || "";
  const effectiveMarkdownUpdatedAt = markdown?.markdown_updated_at || file.markdown_updated_at || "";
  const markdownContent = markdown?.markdown_content || "";
  const reportLinks = (file.material_links ?? []).flatMap(({ role, url, label, language, external }) =>
    url && ["primary", "introduction", "attachment", "translation"].includes(role)
      ? [{ role, url, label, language, external }]
      : [],
  );
  const reportLanguages = reportLinks.length ? new Intl.DisplayNames([lang], { type: "language" }) : null;
  const candidateInterpretation = !isDeleted && interpretation?.identity === interpretationIdentity
    ? interpretation.item : null;
  const currentInterpretation = candidateInterpretation && (
    lang === "zh"
      ? !!candidateInterpretation.title_zh && (!!candidateInterpretation.body_markdown_zh || candidateInterpretation.truncated)
      : !!candidateInterpretation.title_en && (!!candidateInterpretation.body_markdown_en || candidateInterpretation.truncated)
  ) ? candidateInterpretation : null;
  const interpretationSourceName = lang === "en"
    ? currentInterpretation?.references?.source?.name_en
    : currentInterpretation?.references?.source?.name_zh;
  const interpretationLimit = interpretationError?.identity === interpretationIdentity
    ? contentLimitError(interpretationError.error, t) : undefined;
  const markdownLimit = contentLimitError(markdownError, t);
  const interpretationSourceEnglishName = currentInterpretation?.references?.source?.name_en;
  const interpretationPublishedTime = currentInterpretation?.references?.published_time;
  const draftOnlyInterpretation = !currentInterpretation
    && lang === "zh"
    && interpretationEditing
    && interpretationEditDraft.current?.fileUrl === resolvedFileUrl
    ? interpretationEditDraft.current
    : null;
  const warningAcceptanceCandidate = !currentInterpretation
    && lang === "zh"
    && permissions.includes("markdown.write")
    && candidateInterpretation?.content_warning_acceptance_available
    ? candidateInterpretation
    : null;

  function downloadInterpretation(extension: "md" | "html") {
    if (!currentInterpretation || !file) return;
    const item = currentInterpretation;
    const markdownText = buildInterpretationMarkdown(item, file.title, lang);
    const html = buildInterpretationHtml(item, file.title, lang);
    const blob = new Blob([extension === "md" ? markdownText : html], { type: extension === "md" ? "text/markdown;charset=utf-8" : "text/html;charset=utf-8" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `${item.interpretation_id}.${extension}`;
    link.click();
    URL.revokeObjectURL(link.href);
  }

  const disabledBtn = "opacity-40 pointer-events-none cursor-not-allowed";

  const canDownloadFile = permissions.includes("files.download");
  const canDeleteFile = permissions.includes("files.delete");
  const canEdit = canCatalogWrite && !anyTaskRunning && !mdEditMode;
  const canCatalog = canCatalogWrite && !isDeleted && !anyTaskRunning && !editing && !mdEditMode;
  const canRead = permissions.includes("markdown.read");
  const canExplain = permissions.includes("chat.query") && permissions.includes("ai.explain") && hasMarkdown && !isDeleted && !mdEditMode;
  const canDownload = hasLocalFile && canDownloadFile;
  const canPreview = canRead && !isDeleted && (file.has_local_original ?? hasLocalFile);
  const canDelete = canDeleteFile && !isDeleted && !anyTaskRunning;
  const canModifyChunk = canRunTasks && hasMarkdown && !isDeleted && !anyTaskRunning && !editing && !mdEditMode;
  const canSwitchMdEdit = canMarkdownWrite && !editing && !anyTaskRunning;
  const canEditInterpretation = canMarkdownWrite && lang === "zh" && !editing && !anyTaskRunning && !mdEditMode;
  const canConvert = canMarkdownWrite && hasLocalFile && !editing && !anyTaskRunning;

  return (
    <div className="space-y-6 max-w-4xl">
      {/* Section 1: Header */}
      <motion.div initial={{ opacity: 0, y: -10 }} animate={{ opacity: 1, y: 0 }} className="flex items-center gap-3">
        <button aria-label={t("a11y.back_file_preview")} onClick={() => goBack()} className="min-h-[48px] min-w-[48px] p-2 rounded-lg hover:bg-muted transition-colors" data-testid="button-back">
          <ArrowLeft className="w-5 h-5" />
        </button>
        <div className="min-w-0 flex-1">
          <h1 className="text-xl sm:text-2xl font-serif font-bold tracking-tight truncate" data-testid="text-file-title">
            {displayMetadata.title || file.original_filename || "Untitled"}
          </h1>
          <div className="flex items-center gap-2 mt-0.5 flex-wrap">
            <span className={cn("text-[10px] font-semibold px-2 py-0.5 rounded-full", contentTypeBadgeColor(file.content_type))}>
              {contentTypeLabel(file.content_type)}
            </span>
            <span className="text-xs text-muted-foreground">{formatBytes(file.bytes)}</span>
            {file.deleted_at && (
              <span className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-destructive/10 text-destructive">
                {t("fv.deleted")}
              </span>
            )}
          </div>
        </div>
      </motion.div>

      {/* Section 1b: Toolbar */}
      <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.05 }}
        className="flex flex-wrap items-center gap-2">
        {canCatalogWrite && (!editing ? (
          <button onClick={startEdit} disabled={!canEdit}
            className={cn("flex min-h-[44px] items-center gap-1.5 px-3 py-2 rounded-lg border border-border bg-card text-sm hover:bg-muted transition-colors", !canEdit && disabledBtn)}
            data-testid="button-edit">
            <Pencil className="w-3.5 h-3.5" />{t("fv.edit")}
          </button>
        ) : (
          <>
            <button onClick={saveEdit} disabled={saving} className="flex min-h-[44px] items-center gap-1.5 px-3 py-2 rounded-lg bg-primary text-primary-foreground text-sm hover:bg-primary/90 transition-colors disabled:opacity-50" data-testid="button-save" aria-describedby={mutationError?.action === "edit" ? "error-file-detail-mutation" : undefined}>
              {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}{t("fv.save")}
            </button>
            <button onClick={() => { setMutationError(null); setEditing(false); setShowCategoryPicker(false); }} className="flex min-h-[44px] items-center gap-1.5 px-3 py-2 rounded-lg border border-border text-sm hover:bg-muted transition-colors" data-testid="button-cancel">
              <X className="w-3.5 h-3.5" />{t("fv.cancel")}
            </button>
          </>
        ))}
        {canCatalogWrite && <button onClick={() => { setMutationError(null); setShowCatalogModal(true); }} disabled={!canCatalog}
          className={cn("flex min-h-[48px] items-center gap-1.5 px-3 py-2 rounded-lg border border-border bg-card text-sm hover:bg-muted transition-colors", !canCatalog && disabledBtn)}
          data-testid="button-catalog">
          <Sparkles className="w-3.5 h-3.5" />{t("fv.catalog")}
        </button>}
        <button onClick={explainCurrentFile} disabled={!canExplain}
          className={cn("flex min-h-[48px] items-center gap-1.5 px-3 py-2 rounded-lg border border-border bg-card text-sm hover:bg-muted transition-colors", !canExplain && disabledBtn)}
          data-testid="button-ai-explain">
          <MessageSquare className="w-3.5 h-3.5" />{t("fv.ai_explain")}
        </button>
        <button onClick={handleDownload} disabled={!canDownload}
          className={cn("flex min-h-[48px] items-center gap-1.5 px-3 py-2 rounded-lg border border-border bg-card text-sm hover:bg-muted transition-colors", !canDownload && disabledBtn)}
          data-testid="button-download">
          <Download className="w-3.5 h-3.5" />{t("fv.download")}
        </button>
        <button onClick={() => navigate(buildFilePreviewPath(file.url, buildFileDetailPath(file.url, fromParam)))} disabled={!canPreview}
          className={cn("flex min-h-[48px] items-center gap-1.5 px-3 py-2 rounded-lg border border-border bg-card text-sm hover:bg-muted transition-colors", !canPreview && disabledBtn)}
          data-testid="button-preview">
          <Eye className="w-3.5 h-3.5" />{t("fv.preview")}
        </button>
        {canDeleteFile && <button onClick={() => { setDeleteError(null); setDeleteConfirm(true); }} disabled={!canDelete}
          className={cn("flex min-h-[48px] items-center gap-1.5 px-3 py-2 rounded-lg border border-destructive/30 text-destructive text-sm hover:bg-destructive/10 transition-colors", !canDelete && disabledBtn)}
          data-testid="button-delete">
          <Trash2 className="w-3.5 h-3.5" />{t("fv.delete")}
        </button>}
        <ConfirmDeleteModal
          open={!!deleteConfirm}
          onClose={() => { setDeleteError(null); setDeleteConfirm(false); }}
          onConfirm={handleDelete}
          title={t("fv.confirm_delete")}
          loading={deleting}
          error={deleteError}
        />
        <div className="flex items-center gap-1.5 ml-auto">
          <TaskStatusBadge status={conversionPoller.status} t={t} />
          <TaskStatusBadge status={catalogPoller.status} t={t} />
        </div>
      </motion.div>
      {mutationError?.action === "edit" && <p id="error-file-detail-mutation" role="alert" className="rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">{mutationError.message}</p>}

      {!canRead && <ReaderAccess />}
      {reportLinks.length > 0 && (
        <section aria-label={t("fv.report_links")} className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border border-border bg-card px-4 py-2" data-testid="report-material-links">
          {reportLinks.map((relation, index) => {
            const action = relation.role === "primary"
              ? t("fv.report_body")
              : relation.role === "introduction"
                ? t("fv.report_intro")
                : relation.role === "translation"
                  ? t("fv.report_translation")
                  : relation.label || t("fv.report_attachment");
            const language = /^[a-z]{2,3}$/i.test(relation.language)
              ? reportLanguages?.of(relation.language)
              : undefined;
            const label = language ? t("fv.report_link_language", { action, language }) : action;
            const key = `${relation.role}-${relation.url}-${index}`;
            if (relation.external) {
              return <a key={key} href={relation.url} target="_blank" rel="noopener noreferrer" className="inline-flex min-h-[44px] items-center text-sm font-medium text-primary underline">{label}</a>;
            }
            return (
              <Link key={key} href={buildFileDetailPath(relation.url, fromParam)} className="inline-flex min-h-[44px] items-center text-sm font-medium text-primary underline">
                {label}
              </Link>
            );
          })}
        </section>
      )}

      {/* Section 2: Metadata Card */}
      <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.1 }}
        className="rounded-xl border border-border bg-card overflow-hidden">
        <div className="px-4 py-3 border-b border-border bg-muted/30 flex items-center gap-2">
          <FileText className="w-4 h-4 text-primary" />
          <h2 className="text-sm font-semibold">{t("fv.metadata")}</h2>
        </div>
        <div className="p-4">
          {embeddingCoverage && (
            <div className="mb-3 grid grid-cols-2 gap-2 text-xs text-muted-foreground sm:grid-cols-5">
              <span>{t("tasks.form.stat_chunks_ready")}: {embeddingCoverage.expected_count ?? 0}</span>
              <span>{t("tasks.form.stat_embeddings_ready")}: {embeddingCoverage.ready_count ?? 0}</span>
              <span>{t("tasks.form.stat_embeddings_missing")}: {embeddingCoverage.missing ?? 0}</span>
              <span>{t("tasks.form.stat_embeddings_invalid")}: {embeddingCoverage.invalid ?? 0}</span>
              <span>{embeddingCoverage.provider} / {embeddingCoverage.model} / {embeddingCoverage.dimension}</span>
            </div>
          )}
          {chunkEmbeddingTaskIds.length > 0 && (
            <p className="mb-3 text-xs text-muted-foreground">Task IDs: {chunkEmbeddingTaskIds.join(" → ")}</p>
          )}
          {chunkEmbeddingError && <p className="mb-3 text-xs text-destructive">{chunkEmbeddingError}</p>}
          <table className="w-full text-sm">
            <tbody className="divide-y divide-border">
              <MetaRow label={t("fv.source_site")} testId="text-source">
                {(lang === "zh" ? file.source_name_zh : file.source_name_en) || (lang === "zh" ? "来源待确认" : "Source pending confirmation")}
              </MetaRow>
              <MetaRow label={t("fv.orig_url")} testId="text-url">
                {file.source_site === "Local Import" || file.source_site === "File Import" ? (
                  <span className="text-muted-foreground text-xs break-all">{file.url}</span>
                ) : (
                  <a href={file.url} target="_blank" rel="noopener noreferrer" className="text-primary hover:underline text-xs break-all inline-flex items-center gap-1" data-testid="link-original-url">
                    {file.url}<ExternalLink className="w-3 h-3 shrink-0" />
                  </a>
                )}
              </MetaRow>
              {file.source_page_url && (
                <MetaRow label={t("fv.source_page")} testId="text-source-page">
                  <a href={file.source_page_url} target="_blank" rel="noopener noreferrer" className="text-primary hover:underline text-xs break-all inline-flex items-center gap-1">
                    {file.source_page_url}<ExternalLink className="w-3 h-3 shrink-0" />
                  </a>
                </MetaRow>
              )}
              <MetaRow label={t("fv.content_type")} testId="text-content-type">{file.content_type || "-"}</MetaRow>
              <MetaRow label={t("fv.file_size")} testId="text-file-size">{formatBytes(file.bytes)}</MetaRow>
              {canMarkdownWrite && file.local_path && <MetaRow label={t("fv.local_path")} testId="text-local-path"><span className="text-xs break-all font-mono">{file.local_path}</span></MetaRow>}
              <MetaRow label={t("db.publication_date")} testId="text-original-publication-date">
                {file.publication_date
                  ? <time dateTime={file.publication_date}>{formatPublicationDate(file.publication_date, lang)}</time>
                  : t("db.publication_date_unknown")}
              </MetaRow>
              {file.publication_reference && (
                <MetaRow label={t("db.publication_reference")} testId="text-publication-reference">
                  <time dateTime={file.publication_reference.value}>{formatPublicationDate(file.publication_reference.value, lang)}</time>
                  <span className="ml-2 rounded border px-1 text-xs">{t("db.publication_estimated")}</span>
                  <div className="mt-1 text-xs text-muted-foreground">
                    {t(`db.publication_reference_${file.publication_reference.kind}`)}
                    {" · "}{t(`db.publication_reference_${file.publication_reference.scope}`)}
                  </div>
                  <a className="text-xs text-primary underline" href={file.publication_reference.source_url} target="_blank" rel="noopener noreferrer">
                    {t("db.publication_reference_source")}
                  </a>
                  <div className="mt-1 break-all text-xs text-muted-foreground">
                    {t("db.publication_reference_target_version", { version: file.publication_reference.version_id })}
                    {" · "}{file.publication_reference.observed_version}
                  </div>
                </MetaRow>
              )}
              {([
                ["cover", "fv.cover_date"],
                ["document_version", "fv.document_version_date"],
                ["revision", "fv.revision_date"],
              ] as const).map(([semantic, label]) => {
                const date = file.date_evidence?.[semantic];
                return date?.status === "verified" && date.value ? (
                  <MetaRow key={semantic} label={t(label)} testId={`text-${semantic}-date`}>
                    <time dateTime={date.value}>{formatPublicationDate(date.value, lang)}</time>
                  </MetaRow>
                ) : null;
              })}
              <MetaRow label={t("fv.collected_date")} testId="text-collected">{formatDate(file.crawl_time || file.last_seen)}</MetaRow>
            </tbody>
          </table>
        </div>
      </motion.div>

      {/* Section 3: Catalog Information */}
      <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.15 }}
        className="rounded-xl border border-border bg-card overflow-hidden">
        <div className="px-4 py-3 border-b border-border bg-muted/30 flex items-center gap-2">
          <Tag className="w-4 h-4 text-primary" />
          <h3 className="text-sm font-semibold">{t("fv.catalog_info")}</h3>
          {canCatalogWrite && <span className={cn("ml-auto inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium", catalogStatus.cls)}>
            {catalogStatus.label}
          </span>}
        </div>
        <div className="p-4 space-y-4">
          <div>
            {editing ? <label htmlFor="input-title" className="text-xs font-medium text-muted-foreground mb-1.5 block">{t("fv.title")}</label> : <div className="text-xs font-medium text-muted-foreground mb-1.5">{t("fv.title")}</div>}
            {editing ? (
              <input id="input-title" value={editTitle} onChange={(e) => setEditTitle(e.target.value)}
                className="w-full min-h-[44px] px-3 py-2 rounded-lg border border-border bg-background text-sm focus:outline-none focus:ring-2 focus:ring-primary/30"
                placeholder={t("fv.title_ph")} data-testid="input-title" />
            ) : (
              <p className="text-sm font-medium" data-testid="text-title">
                {displayMetadata.title || <span className="text-muted-foreground italic">{file.original_filename}</span>}
              </p>
            )}
          </div>

          <div>
            <label className="text-xs font-medium text-muted-foreground mb-1.5 block">{t("fv.category")}</label>
            {editing ? (
              <div className="space-y-2">
                <div className="flex flex-wrap gap-1.5">
                  {selectedCategories.map((c) => (
                    <span key={c} className="inline-flex items-center gap-1 text-xs px-2 py-1 rounded-full bg-primary/10 text-primary">
                      {categoryDisplayName(c, editLanguage)}
                      <button aria-label={`Remove ${c}`} onClick={() => toggleCategory(c)} className="min-h-[44px] min-w-[44px] -my-2 -mr-2 inline-flex items-center justify-center hover:text-destructive"><X className="w-3 h-3" /></button>
                    </span>
                  ))}
                  {selectedCategories.length === 0 && <span className="text-xs text-muted-foreground">{t("fv.uncategorized")}</span>}
                </div>
                <button onClick={() => setShowCategoryPicker(!showCategoryPicker)}
                  className="min-h-[44px] px-2 text-xs text-primary hover:underline" data-testid="button-toggle-categories">
                  {t("fv.choose_cat")}
                </button>
                {showCategoryPicker && allCategories.length > 0 && (
                  <div className="flex flex-wrap gap-1.5 p-2 rounded-lg border border-border bg-muted/30">
                    {allCategories.map((c) => (
                      <button key={c} onClick={() => toggleCategory(c)}
                        className={cn("min-h-[44px] min-w-[44px] px-2 py-1 text-xs rounded-full border transition-colors",
                          selectedCategories.includes(c) ? "border-primary bg-primary/10 text-primary" : "border-border hover:border-primary/50"
                        )} data-testid={`button-cat-${c}`}>{categoryDisplayName(c, editLanguage)}</button>
                    ))}
                  </div>
                )}
              </div>
            ) : (
              <div className="flex flex-wrap gap-1.5">
                {selectedCategories.length > 0
                  ? selectedCategories.map((c) => (
                    <span key={c} className="text-xs px-2 py-1 rounded-full bg-primary/10 text-primary">{categoryDisplayName(c, lang)}</span>
                  ))
                  : <span className="text-xs text-muted-foreground">{t("fv.uncategorized")}</span>
                }
              </div>
            )}
          </div>

          <div>
            {editing ? <label htmlFor="input-summary" className="text-xs font-medium text-muted-foreground mb-1.5 block">{t("fv.summary")}</label> : <div className="text-xs font-medium text-muted-foreground mb-1.5">{t("fv.summary")}</div>}
            {editing ? (
              <textarea id="input-summary" value={editSummary} onChange={(e) => setEditSummary(e.target.value)} rows={4}
                className="w-full min-h-[44px] px-3 py-2 rounded-lg border border-border bg-background text-sm resize-y focus:outline-none focus:ring-2 focus:ring-primary/30"
                placeholder={t("fv.no_summary")} data-testid="input-summary" />
            ) : (
              <p className="text-sm whitespace-pre-wrap" data-testid="text-summary">
                {displayMetadata.summary || <span className="text-muted-foreground italic">{t("fv.no_summary")}</span>}
              </p>
            )}
          </div>

          <div>
            {editing ? <label htmlFor="input-keywords" className="text-xs font-medium text-muted-foreground mb-1.5 block">{t("fv.keywords")}</label> : <div className="text-xs font-medium text-muted-foreground mb-1.5">{t("fv.keywords")}</div>}
            {editing ? (
              <input id="input-keywords" value={editKeywords} onChange={(e) => setEditKeywords(e.target.value)}
                className="w-full min-h-[44px] px-3 py-2 rounded-lg border border-border bg-background text-sm focus:outline-none focus:ring-2 focus:ring-primary/30"
                placeholder={t("fv.kw_ph")} data-testid="input-keywords" />
            ) : (
              <div className="flex flex-wrap gap-1.5">
                {keywords.length > 0
                  ? keywords.map((k, i) => (
                    <span key={i} className="text-xs px-2 py-1 rounded-full bg-muted text-foreground">{k}</span>
                  ))
                  : <span className="text-xs text-muted-foreground italic">{t("fv.no_keywords")}</span>
                }
              </div>
            )}
          </div>

          {canCatalogWrite && file.catalog_model && (
            <p className="text-[11px] text-muted-foreground">
              {t("fv.ai_provider")}: {file.catalog_model} {file.catalog_updated_at ? `(${formatDate(file.catalog_updated_at)})` : ""}
            </p>
          )}
        </div>
      </motion.div>

      {interpretationLimit && <p role="status" className="rounded-lg border border-border p-4 text-sm text-muted-foreground">{interpretationLimit}</p>}
      {currentInterpretation && (
        <section className="rounded-xl border border-border bg-card overflow-hidden" data-testid="article-interpretation" data-interpretation-id={currentInterpretation.interpretation_id}>
          <div className="px-4 py-3 bg-muted/30 flex flex-wrap items-center justify-between gap-2">
            <button type="button" aria-expanded={interpretationExpanded} aria-controls="article-interpretation-body"
              onClick={() => setInterpretationExpanded((value) => !value)}
              className="min-h-[48px] flex items-center gap-2 text-sm font-semibold" data-testid="button-interpretation-toggle">
              <BookOpen className="w-4 h-4 text-primary" />{t("fv.interpretation")}
              {interpretationExpanded ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
            </button>
            {interpretationExpanded && <div className="flex flex-wrap gap-2">
              {lang === "zh" && canEditInterpretation && !!currentInterpretation.body_sha256 && !interpretationEditing && <button className="min-h-[44px] rounded border px-3 text-xs" onClick={() => {
                setInterpretationEditContent(currentInterpretation.body_markdown_zh);
                interpretationEditDraft.current = {
                  fileUrl: currentInterpretation.file_url,
                  interpretationId: currentInterpretation.interpretation_id,
                  rawSha256: currentInterpretation.raw_sha256,
                  markdownSha256: currentInterpretation.markdown_sha256,
                  expectedBodySha256: currentInterpretation.body_sha256 || "",
                  originalBody: currentInterpretation.body_markdown_zh,
                  body: currentInterpretation.body_markdown_zh,
                  preview: false,
                  title: currentInterpretation.title_zh,
                  acceptContentWarnings: false,
                  warningsAcknowledged: false,
                };
                setInterpretationEditTitle(currentInterpretation.title_zh);
                setInterpretationWarningsAcknowledged(false);
                setInterpretationPreview(false);
                setMutationError(null);
                setInterpretationEditing(true);
              }} data-testid="button-interpretation-edit">{t("fv.interpretation_edit")}</button>}
              {!interpretationEditing && !currentInterpretation.truncated && <>
                <button className="min-h-[44px] rounded border px-3 text-xs" onClick={() => void navigator.clipboard.writeText(buildInterpretationMarkdown(currentInterpretation, file.title, lang))}>{t("fv.interpretation_copy")}</button>
                <button className="min-h-[44px] rounded border px-3 text-xs" onClick={() => downloadInterpretation("md")}>{t("fv.interpretation_markdown")}</button>
                <button className="min-h-[44px] rounded border px-3 text-xs" onClick={() => downloadInterpretation("html")}>{t("fv.interpretation_html")}</button>
              </>}
            </div>}
          </div>
          {!!currentInterpretation.content_warnings?.length && <div className="mx-4 mt-3 rounded border border-amber-500/40 bg-amber-500/5 p-3 text-sm" data-testid="interpretation-content-warnings">
            <p className="font-medium">{t("fv.interpretation_content_warning")}</p>
            <ul className="mt-1 list-disc pl-5">{currentInterpretation.content_warnings.map((warning) => <li key={warning}>{t(warning === "unsupported_number" ? "fv.interpretation_warning_number" : "fv.interpretation_warning_inference")}</li>)}</ul>
          </div>}
          {interpretationExpanded && <div id="article-interpretation-body" className="p-4 space-y-3" data-testid="article-interpretation-body">
            <h3 className="text-lg font-semibold break-words">{lang === "en" ? currentInterpretation.title_en : currentInterpretation.title_zh}</h3>
            {interpretationEditing ? <div className="space-y-3">
              <div className="flex flex-wrap gap-2">
                <button type="button" className="min-h-[44px] rounded border px-3 text-xs" onClick={() => { setInterpretationPreview(false); if (interpretationEditDraft.current) interpretationEditDraft.current.preview = false; }} aria-pressed={!interpretationPreview} data-testid="button-interpretation-edit-mode">{t("fv.interpretation_edit")}</button>
                <button type="button" className="min-h-[44px] rounded border px-3 text-xs" onClick={() => { setInterpretationPreview(true); if (interpretationEditDraft.current) interpretationEditDraft.current.preview = true; }} aria-pressed={interpretationPreview} data-testid="button-interpretation-preview">{t("fv.interpretation_preview")}</button>
              </div>
              {interpretationPreview
                ? <div data-testid="interpretation-markdown-preview"><MarkdownContent content={interpretationEditContent} /></div>
                : <div><label htmlFor="input-interpretation-markdown" className="block text-xs font-medium text-muted-foreground">{t("fv.interpretation_edit_label")}</label><textarea id="input-interpretation-markdown" data-testid="input-interpretation-markdown" value={interpretationEditContent} disabled={interpretationSaving} onChange={(event) => { const body = event.target.value; setInterpretationEditContent(body); if (interpretationEditDraft.current) interpretationEditDraft.current.body = body; }} rows={16} className="mt-1 w-full rounded-lg border border-border bg-background p-3 font-mono text-sm leading-relaxed focus:outline-none focus:ring-2 focus:ring-ring" /></div>}
              <div className="flex flex-wrap gap-2">
                <button type="button" onClick={() => void saveInterpretation()} disabled={interpretationSaving || interpretationEditContent === currentInterpretation.body_markdown_zh} className="min-h-[44px] rounded bg-primary px-3 text-xs text-primary-foreground disabled:opacity-50" data-testid="button-save-interpretation">{interpretationSaving ? t("fv.interpretation_saving") : t("fv.interpretation_save")}</button>
                <button type="button" onClick={() => { interpretationEditDraft.current = null; setInterpretationEditing(false); setInterpretationPreview(false); setMutationError(null); }} disabled={interpretationSaving} className="min-h-[44px] rounded border px-3 text-xs" data-testid="button-cancel-interpretation">{t("fv.cancel")}</button>
              </div>
              {mutationError?.action === "interpretation" && <p role="alert" data-testid="interpretation-edit-error" className="text-sm text-destructive">{mutationError.message}</p>}
            </div> : <MarkdownContent content={interpretationBody(currentInterpretation, lang)} />}
            {currentInterpretation.requires_login && <ReaderAccess />}
            <div className="border-t pt-3 text-xs text-muted-foreground space-y-1 break-words">
              <p>{t("fv.interpretation_generated")}: {formatDate(currentInterpretation.generated_at)}</p>
              <p>{t("fv.interpretation_version")}: {currentInterpretation.raw_sha256.slice(0, 12)} · Markdown {currentInterpretation.markdown_sha256.slice(0, 12)}</p>
              <p>{t("fv.interpretation_original_title")}: {currentInterpretation.references?.original_title ?? file.title}</p>
              {interpretationAuthors(currentInterpretation).length > 0 && <p>{t("fv.interpretation_author")}: {interpretationAuthors(currentInterpretation).join(lang === "en" ? ", " : "、")}</p>}
              {interpretationSourceName && <p>{t("fv.interpretation_source")}: {interpretationSourceName}{lang === "zh" && interpretationSourceEnglishName ? ` (${interpretationSourceEnglishName})` : ""}{interpretationPublishedTime && interpretationPublishedTime !== "日期不明" && interpretationPublishedTime !== "Unknown date" ? ` · ${t("fv.interpretation_published")}: ${interpretationPublishedTime}` : ""}</p>}
              <p className="flex flex-wrap gap-x-3">
                <a className="underline break-all" href={currentInterpretation.file_url} target="_blank" rel="noopener noreferrer">{t("fv.interpretation_original_link")}</a>
                <a className="underline break-all" href={currentInterpretation.china_article_url} target="_blank" rel="noopener noreferrer">{t("fv.interpretation_domestic_link")}</a>
              </p>
            </div>
          </div>}
        </section>
      )}

      {warningAcceptanceCandidate && !interpretationEditing && (
        <section className="rounded-xl border border-amber-500/40 bg-card overflow-hidden" data-testid="article-interpretation-warning-candidate">
          <div className="p-4 space-y-3">
            <h3 className="text-sm font-semibold">{t("fv.interpretation")}</h3>
            <p className="text-sm">{t("fv.interpretation_warning_acceptance_available")}</p>
            <ul className="list-disc pl-5 text-sm">{warningAcceptanceCandidate.content_warnings?.map((warning) => <li key={warning}>{t(warning === "unsupported_number" ? "fv.interpretation_warning_number" : "fv.interpretation_warning_inference")}</li>)}</ul>
            <p className="text-xs text-muted-foreground">{t("fv.interpretation_version")}: {warningAcceptanceCandidate.raw_sha256.slice(0, 12)} · Markdown {warningAcceptanceCandidate.markdown_sha256.slice(0, 12)}</p>
            <button type="button" className="min-h-[44px] rounded border px-3 text-xs" data-testid="button-interpretation-review-warnings" onClick={() => {
              interpretationEditDraft.current = {
                fileUrl: warningAcceptanceCandidate.file_url,
                interpretationId: warningAcceptanceCandidate.interpretation_id,
                rawSha256: warningAcceptanceCandidate.raw_sha256,
                markdownSha256: warningAcceptanceCandidate.markdown_sha256,
                expectedBodySha256: warningAcceptanceCandidate.body_sha256 || "",
                originalBody: "",
                body: "",
                preview: false,
                title: "",
                acceptContentWarnings: true,
                warningsAcknowledged: false,
              };
              setInterpretationEditTitle("");
              setInterpretationEditContent("");
              setInterpretationWarningsAcknowledged(false);
              setInterpretationPreview(false);
              setMutationError(null);
              setInterpretationEditing(true);
            }}>{t("fv.interpretation_review_warnings")}</button>
          </div>
        </section>
      )}

      {draftOnlyInterpretation && (
        <section className="rounded-xl border border-border bg-card overflow-hidden" data-testid="article-interpretation-draft">
          <div className="px-4 py-3 bg-muted/30 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-sm font-semibold">{t("fv.interpretation")}</h3>
              {draftOnlyInterpretation.acceptContentWarnings
                ? <p className="mt-1 text-sm text-muted-foreground">{t("fv.interpretation_warning_acceptance_instruction")}</p>
                : <p role="alert" data-testid="interpretation-edit-error" className="mt-1 text-sm text-destructive">
                  {mutationError?.action === "interpretation" ? mutationError.message : t("fv.interpretation_edit_conflict")}
                </p>}
            </div>
            <button type="button" className="min-h-[44px] rounded border px-3 text-xs"
              onClick={() => void navigator.clipboard.writeText(interpretationEditContent)}
              data-testid="button-copy-interpretation-draft">{t("fv.interpretation_copy")}</button>
          </div>
          <div className="p-4 space-y-3">
            {draftOnlyInterpretation.acceptContentWarnings && <>
              <div className="space-y-1">
                <label htmlFor="input-interpretation-title" className="block text-xs font-medium text-muted-foreground">{t("fv.interpretation_title_label")}</label>
                <input id="input-interpretation-title" data-testid="input-interpretation-title" value={interpretationEditTitle} disabled={interpretationSaving}
                  onChange={(event) => { const title = event.target.value; setInterpretationEditTitle(title); draftOnlyInterpretation.title = title; }}
                  className="w-full rounded-lg border border-border bg-background p-3 text-sm" maxLength={120} />
              </div>
              <div className="rounded border border-amber-500/40 bg-amber-500/5 p-3 text-sm">
                <p className="font-medium">{t("fv.interpretation_content_warning")}</p>
                <ul className="mt-1 list-disc pl-5">{candidateInterpretation?.content_warnings?.map((warning) => <li key={warning}>{t(warning === "unsupported_number" ? "fv.interpretation_warning_number" : "fv.interpretation_warning_inference")}</li>)}</ul>
              </div>
            </>}
            <div className="flex flex-wrap gap-2">
              <button type="button" className="min-h-[44px] rounded border px-3 text-xs"
                onClick={() => { setInterpretationPreview(false); draftOnlyInterpretation.preview = false; }}
                aria-pressed={!interpretationPreview} data-testid="button-interpretation-edit-mode">{t("fv.interpretation_edit")}</button>
              <button type="button" className="min-h-[44px] rounded border px-3 text-xs"
                onClick={() => { setInterpretationPreview(true); draftOnlyInterpretation.preview = true; }}
                aria-pressed={interpretationPreview} data-testid="button-interpretation-preview">{t("fv.interpretation_preview")}</button>
            </div>
            {interpretationPreview
              ? <div data-testid="interpretation-markdown-preview"><MarkdownContent content={interpretationEditContent} /></div>
              : <div><label htmlFor="input-interpretation-markdown" className="block text-xs font-medium text-muted-foreground">{t("fv.interpretation_edit_label")}</label>
                <textarea id="input-interpretation-markdown" data-testid="input-interpretation-markdown" value={interpretationEditContent}
                  disabled={interpretationSaving}
                  onChange={(event) => { const body = event.target.value; setInterpretationEditContent(body); draftOnlyInterpretation.body = body; }}
                  rows={16} className="mt-1 w-full rounded-lg border border-border bg-background p-3 font-mono text-sm leading-relaxed focus:outline-none focus:ring-2 focus:ring-ring" />
              </div>}
            {draftOnlyInterpretation.acceptContentWarnings && <label className="flex items-start gap-2 text-sm">
              <input type="checkbox" checked={interpretationWarningsAcknowledged} disabled={interpretationSaving} onChange={(event) => {
                setInterpretationWarningsAcknowledged(event.target.checked);
                draftOnlyInterpretation.warningsAcknowledged = event.target.checked;
              }} data-testid="checkbox-interpretation-accept-warnings" />
              <span>{t("fv.interpretation_acknowledge_warnings")}</span>
            </label>}
            <div className="flex flex-wrap gap-2">
              <button type="button" onClick={() => void saveInterpretation()}
                disabled={interpretationSaving || (draftOnlyInterpretation.acceptContentWarnings
                  ? !interpretationEditTitle.trim() || !interpretationEditContent.trim() || !interpretationWarningsAcknowledged
                  : interpretationEditContent === draftOnlyInterpretation.originalBody)}
                className="min-h-[44px] rounded bg-primary px-3 text-xs text-primary-foreground disabled:opacity-50"
                data-testid="button-save-interpretation-draft">{interpretationSaving ? t("fv.interpretation_saving") : draftOnlyInterpretation.acceptContentWarnings ? t("fv.interpretation_accept_save") : t("fv.interpretation_save")}</button>
              <button type="button" onClick={() => { interpretationEditDraft.current = null; setInterpretationEditing(false); setInterpretationPreview(false); setMutationError(null); }}
                disabled={interpretationSaving} className="min-h-[44px] rounded border px-3 text-xs"
                data-testid="button-cancel-interpretation-draft">{t("fv.cancel")}</button>
            </div>
            {draftOnlyInterpretation.acceptContentWarnings && mutationError?.action === "interpretation" && <p role="alert" data-testid="interpretation-edit-error" className="text-sm text-destructive">{mutationError.message}</p>}
          </div>
        </section>
      )}

      {/* Section 4: Markdown Content */}
      {canMarkdownWrite && <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.2 }}
        className="rounded-xl border border-border bg-card overflow-hidden">
        <div className="px-4 py-3 border-b border-border bg-muted/30 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <BookOpen className="w-4 h-4 text-primary" />
            <h3 className="text-sm font-semibold">{t("fv.md_content")}</h3>
          </div>
          <div className="flex items-center gap-1">
            <button onClick={() => { setMdTab("view"); setMdDirty(false); }}
              className={cn("min-h-[56px] min-w-[48px] text-xs px-2.5 py-1 rounded-lg transition-colors", mdTab === "view" ? "bg-primary text-primary-foreground" : "hover:bg-muted text-muted-foreground")}
              data-testid="button-md-view">{t("fv.view")}</button>
            <button onClick={() => { setMdTab("edit"); if (markdown?.markdown_content) setMdEditContent(markdown.markdown_content); setMdDirty(false); }}
              disabled={!canSwitchMdEdit}
              className={cn("min-h-[56px] min-w-[48px] text-xs px-2.5 py-1 rounded-lg transition-colors",
                mdTab === "edit" ? "bg-primary text-primary-foreground" : "hover:bg-muted text-muted-foreground",
                !canSwitchMdEdit && disabledBtn
              )}
              data-testid="button-md-edit">{t("fv.md_edit")}</button>
            {hasMarkdown && (
              <button onClick={() => setMdExpanded(!mdExpanded)}
                aria-label={mdExpanded ? "Collapse markdown" : "Expand markdown"} className="min-h-[48px] min-w-[48px] text-xs px-2 py-1 rounded-lg hover:bg-muted text-muted-foreground transition-colors" data-testid="button-md-expand">
                {mdExpanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
              </button>
            )}
          </div>
        </div>
        {(effectiveMarkdownSource || effectiveMarkdownUpdatedAt) && (
          <div className="px-4 py-2 border-b border-border bg-background/60 text-[11px] text-muted-foreground flex flex-wrap items-center gap-2">
            {effectiveMarkdownSource && <span>{mapMarkdownSourceLabel(effectiveMarkdownSource, t)}</span>}
            {effectiveMarkdownUpdatedAt && <span>{t("fv.last_updated")}: {formatDate(effectiveMarkdownUpdatedAt)}</span>}
          </div>
        )}
        <div className="p-4">
          {mdLoading ? (
            <div className="flex items-center gap-2 text-xs text-muted-foreground"><Loader2 className="w-3.5 h-3.5 animate-spin" />{t("fv.loading")}</div>
          ) : mdTab === "view" && markdownLimit ? (
            <p role="status" className="text-sm text-muted-foreground">{markdownLimit}</p>
          ) : mdTab === "view" ? (
            markdownContent.trim() ? (
              <div className={cn("min-w-0 max-w-full overflow-y-auto transition-all", mdExpanded ? "max-h-none" : "max-h-[60vh]")}
                data-testid="text-markdown-content">
                <MarkdownContent content={markdownContent} />
              </div>
            ) : (
              <p className="text-xs text-muted-foreground italic">{t("fv.no_md")}</p>
            )
          ) : (
            <div className="space-y-3">
              <label htmlFor="input-markdown" className="block text-xs font-medium text-muted-foreground">{t("fv.md_edit_ph")}</label><textarea id="input-markdown" value={mdEditContent} onChange={(e) => { setMdEditContent(e.target.value); setMdDirty(true); }} rows={16}
                className="w-full px-3 py-2 rounded-lg border border-border bg-background text-xs font-mono resize-y focus:outline-none focus:ring-2 focus:ring-primary/30"
                placeholder={t("fv.md_edit_ph")} data-testid="input-markdown" />
              <div className="flex flex-wrap items-center gap-3 border-t border-border pt-3">
                <div className="flex items-center gap-2">
                  <label htmlFor="select-convert-engine" className="text-xs text-muted-foreground">{t("fv.convert_engine")}</label>
                  <select id="select-convert-engine" value={convertEngine} onChange={(e) => setConvertEngine(e.target.value)}
                    disabled={!canConvert}
                className={cn("min-h-[48px] text-xs px-2 py-1 rounded-lg border border-border bg-background", !canConvert && disabledBtn)}
                    data-testid="select-convert-engine">
                    {taskOptions.conversionToolsInfo.map((tool) => (
                      <option key={tool.name} value={tool.name}>{tool.displayName}</option>
                    ))}
                  </select>
                </div>
                <label className={cn("flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer", !canConvert && disabledBtn)}>
                  <input type="checkbox" checked={convertOverwrite} onChange={(e) => setConvertOverwrite(e.target.checked)} className="rounded" disabled={!canConvert} />
                  {t("fv.overwrite_md")}
                </label>
                <button onClick={triggerConversion} disabled={converting || !canConvert}
                  className={cn("min-h-[48px] text-xs px-3 py-1.5 rounded-lg border border-border hover:bg-muted transition-colors disabled:opacity-50 flex items-center gap-1.5", !canConvert && disabledBtn)}
                  data-testid="button-convert" aria-describedby={mutationError?.action === "conversion" ? "error-file-detail-mutation" : undefined}>
                  {converting ? <Loader2 className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />}
                  {t("fv.convert_btn")}
                </button>
              </div>
              <div className="flex items-center gap-2">
                <button onClick={saveMarkdown} disabled={mdSaving}
                  className="min-h-[48px] text-xs px-3 py-1.5 rounded-lg bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50 flex items-center gap-1.5"
                  data-testid="button-save-md" aria-describedby={mutationError?.action === "markdown" ? "error-file-detail-mutation" : undefined}>
                  {mdSaving ? <Loader2 className="w-3 h-3 animate-spin" /> : <Save className="w-3 h-3" />}
                  {t("fv.save_md")}
                </button>
                <button onClick={() => { setMutationError(null); setMdTab("view"); setMdDirty(false); }} className="min-h-[48px] text-xs px-3 py-1.5 rounded-lg border border-border hover:bg-muted transition-colors"
                  data-testid="button-cancel-md">{t("fv.cancel")}</button>
                {markdown?.markdown_updated_at && (
                  <span className="text-[11px] text-muted-foreground ml-auto">
                    {t("fv.last_updated")}: {formatDate(markdown.markdown_updated_at)}
                    {markdown.markdown_source && ` (${mapMarkdownSourceLabel(markdown.markdown_source, t)})`}
                  </span>
                )}
              </div>
              {mutationError && ["markdown", "conversion"].includes(mutationError.action) && <p id="error-file-detail-mutation" role="alert" className="text-xs text-destructive">{mutationError.message}</p>}
            </div>
          )}
        </div>
      </motion.div>}

      {/* Section 5: RAG Chunks */}
      {canRunTasks && <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.25 }}
        className="rounded-xl border border-border bg-card overflow-hidden">
        <div className="px-4 py-3 border-b border-border bg-muted/30 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Layers className="w-4 h-4 text-primary" />
            <h3 className="text-sm font-semibold">{t("fv.chunk_status")}</h3>
          </div>
          <button onClick={openChunkModal} disabled={!canModifyChunk}
            className={cn("min-h-[48px] text-xs px-2.5 py-1 rounded-lg bg-primary text-primary-foreground hover:bg-primary/90 transition-colors", !canModifyChunk && disabledBtn)}
            data-testid="button-modify-chunk">
            {t("fv.modify_chunk")}
          </button>
        </div>
        <div className="p-4">
          {chunkSetsLoading ? (
            <div className="flex items-center gap-2 text-xs text-muted-foreground"><Loader2 className="w-3.5 h-3.5 animate-spin" />{t("fv.loading")}</div>
          ) : chunkSets.length === 0 ? (
            <p className="text-xs text-muted-foreground italic">{t("fv.no_chunks")}</p>
          ) : (
            <div className="space-y-2">
              {chunkSets.map((cs) => (
                <div key={cs.chunk_set_id} className="flex items-center justify-between text-xs p-2 rounded-lg bg-muted/30 border border-border">
                  <div className="space-y-0.5">
                    <span className="font-medium">{cs.profile_name || cs.profile_id || "default"}</span>
                    {cs.kb_name && <span className="ml-2 text-muted-foreground">KB: {cs.kb_name}</span>}
                  </div>
                  <div className="flex items-center gap-3 text-muted-foreground">
                    <span>{cs.chunk_count ?? "?"} chunks</span>
                    <span>{formatDate(cs.updated_at || cs.created_at)}</span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </motion.div>}

      {/* Modal: AI Catalog */}
      {showCatalogModal && (
        <Modal onClose={() => { setMutationError(null); setShowCatalogModal(false); }}>
          <h3 className="text-base font-semibold flex items-center gap-2 mb-3">
            <Sparkles className="w-4 h-4 text-primary" />{t("fv.catalog_modal_title")}
          </h3>
          <p className="text-xs text-muted-foreground mb-4">{t("fv.catalog_hint")}</p>
          <div className="space-y-4">
            {taskOptions.catalogProviders.length === 0 && (
              <div className="px-3 py-2 rounded-lg border border-amber-500/30 bg-amber-500/5 text-xs text-amber-700 dark:text-amber-300">
                {t("fv.no_catalog_provider")}{" "}
                <a href="/settings" className="underline hover:no-underline">{t("fv.go_to_settings")}</a>
              </div>
            )}
            <div>
              <label htmlFor="select-catalog-source" className="text-xs font-medium text-muted-foreground mb-1 block">{t("fv.catalog_from")}</label>
              <select id="select-catalog-source" aria-describedby="hint-catalog-source" value={catalogSource} onChange={(e) => setCatalogSource(e.target.value)}
                className="w-full min-h-[48px] px-3 py-2 rounded-lg border border-border bg-background text-sm" data-testid="select-catalog-source">
                <option value="markdown">{t("fv.catalog_from_md")}</option>
                <option value="source">{t("fv.catalog_from_src")}</option>
              </select>
              <p id="hint-catalog-source" className="text-[11px] text-muted-foreground mt-1">{t("fv.catalog_from_hint")}</p>
            </div>
            {taskOptions.catalogProviders.length > 0 && (
              <div className="flex items-center gap-2 px-3 py-2 rounded-lg bg-muted/50 border border-border text-xs text-muted-foreground">
                <span className="font-medium">{t("fv.ai_provider")}:</span>
                <span>{taskOptions.catalogProviders.join(", ")}</span>
                <span className="ml-auto text-[10px]">({t("fv.configured_in_settings")})</span>
              </div>
            )}
            <label className="flex min-h-[48px] items-center gap-2 text-sm cursor-pointer">
              <input type="checkbox" checked={catalogOverwrite} onChange={(e) => setCatalogOverwrite(e.target.checked)} className="rounded" />
              {t("fv.overwrite_recompute")}
            </label>
            {taskOptions.catalogProviders.length > 0 && (
              <label className="flex min-h-[48px] items-center gap-2 text-sm cursor-pointer">
                <input type="checkbox" checked={catalogUpdateTitle} onChange={(e) => setCatalogUpdateTitle(e.target.checked)} className="rounded" data-testid="checkbox-update-title" />
                <span>
                  {t("fv.update_title_with_ai")}
                  <span className="ml-1 text-[11px] text-muted-foreground">{t("fv.update_title_hint")}</span>
                </span>
              </label>
            )}
            <p className="text-xs text-muted-foreground" data-testid="text-catalog-language-mode">
              {t("tasks.form.bilingual_metadata_note")}
            </p>
            <div className="flex justify-end gap-2 pt-2 border-t border-border">
              <button onClick={() => { setMutationError(null); setShowCatalogModal(false); }} className="min-h-[48px] text-sm px-3 py-2 rounded-lg border border-border hover:bg-muted transition-colors" data-testid="button-cancel-catalog">
                {t("fv.cancel")}
              </button>
              <button onClick={submitCatalog} disabled={catalogSubmitting || taskOptions.catalogProviders.length === 0}
                className="min-h-[48px] text-sm px-3 py-2 rounded-lg bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50 flex items-center gap-1.5"
                data-testid="button-submit-catalog" aria-describedby={mutationError?.action === "catalog" ? "error-file-detail-mutation" : undefined}>
                {catalogSubmitting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
                {t("fv.submit_catalog")}
              </button>
            </div>
            {mutationError?.action === "catalog" && <p id="error-file-detail-mutation" role="alert" className="text-xs text-destructive">{mutationError.message}</p>}
          </div>
        </Modal>
      )}

      {/* Modal: Chunk Generation */}
      {showChunkModal && (
        <Modal onClose={() => setShowChunkModal(false)}>
          <h3 className="text-base font-semibold flex items-center gap-2 mb-3">
            <Layers className="w-4 h-4 text-primary" />{t("fv.chunk_modal_title")}
          </h3>
          <p className="text-xs text-muted-foreground mb-4">{t("fv.chunk_hint")}</p>
          <div className="space-y-4">
            <div className="space-y-3">
              <div className="px-3 py-2 rounded-lg border border-border bg-muted/30 text-xs text-muted-foreground">
                {t("fv.chunk_modal_migration_notice")}
              </div>
              <div>
                <label htmlFor="select-file-chunk-profile" className="text-xs font-medium text-muted-foreground mb-1 block">{t("tasks.form.chunk_profile")}</label>
                <select id="select-file-chunk-profile"
                  value={chunkProfileId}
                  onChange={(e) => setChunkProfileId(e.target.value)}
                  className="w-full min-h-[48px] px-3 py-2 rounded-lg border border-border bg-background text-sm"
                  data-testid="select-file-chunk-profile"
                >
                  {chunkProfiles.length === 0 ? (
                    <option value="">{t("knowledge.no_profiles")}</option>
                  ) : chunkProfiles.map((profile) => (
                    <option key={profile.profile_id} value={profile.profile_id}>
                      {profile.name} ({profile.chunk_size}/{profile.chunk_overlap})
                    </option>
                  ))}
                </select>
              </div>
            </div>
            {chunkEmbeddingError && <p id="error-file-chunk-submit" role="alert" className="text-xs text-destructive">{chunkEmbeddingError}</p>}
            <div className="flex justify-end gap-2 pt-2 border-t border-border">
              <button onClick={() => setShowChunkModal(false)} className="min-h-[48px] text-sm px-3 py-2 rounded-lg border border-border hover:bg-muted transition-colors" data-testid="button-cancel-chunk">
                {t("fv.cancel")}
              </button>
              <button onClick={submitChunk} disabled={chunkSubmitting}
                className="min-h-[48px] text-sm px-3 py-2 rounded-lg bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50 flex items-center gap-1.5"
                data-testid="button-submit-chunk" aria-describedby={chunkEmbeddingError ? "error-file-chunk-submit" : undefined}>
                {chunkSubmitting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
                {t("fv.submit_chunk")}
              </button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}

function MetaRow({ label, children, testId }: { label: string; children: React.ReactNode; testId?: string }) {
  return (
    <tr>
      <td className="py-2 pr-4 text-xs font-medium text-muted-foreground whitespace-nowrap align-top w-[140px]">{label}</td>
      <td className="py-2 text-sm" data-testid={testId}>{children}</td>
    </tr>
  );
}

function Modal({ children, onClose }: { children: React.ReactNode; onClose: () => void }) {
  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center p-4 bg-black/50" onClick={onClose}>
      <motion.div initial={{ opacity: 0, scale: 0.95 }} animate={{ opacity: 1, scale: 1 }}
        className="w-full max-w-lg rounded-xl border border-border bg-card p-5 shadow-xl"
        onClick={(e) => e.stopPropagation()} data-testid="file-detail-modal-surface">
        {children}
      </motion.div>
    </div>
  );
}
