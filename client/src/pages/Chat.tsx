import { memo, useEffect, useLayoutEffect, useState, useRef, useCallback } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { useLocation } from "wouter";
import { useHistoryState } from "wouter/use-browser-location";
import {
  Send,
  Plus,
  MessageSquare,
  Trash2,
  Bot,
  BookOpen,
  Loader2,
  ChevronDown,
  X,
  FileText,
  Database,
  Search,
  ChevronRight,
  ExternalLink,
  Sparkles,
  AlertTriangle,
  Check,
} from "lucide-react";
import FilePagination from "@/components/FilePagination";
import { usePagedFiles } from "@/hooks/use-paged-files";
import { cn } from "@/lib/utils";
import { watchVisualViewport } from "@/lib/visual-viewport";
import { MarkdownContent } from "@/components/MarkdownContent";
import { MessageBubble } from "@/components/MessageBubble";
import { TypingIndicator } from "@/components/TypingIndicator";
import { useTranslation } from "@/components/Layout";
import { useAuth } from "@/context/AuthContext";
import {
  buildFileDetailPath,
  buildFilePreviewPath,
  parseAskAiChatTarget,
  useRawSearch,
} from "@/lib/navigation";
import { isChatKnowledgeBaseAvailable } from "@/lib/chat-knowledge-bases";
import {
  fetchAvailableDocuments,
  fetchDocumentCategories,
  fetchDocumentMarkdown,
  fetchKnowledgeBases,
  clearChatDocumentScope,
  queryChat,
} from "./chat/api";
import { useChatSession } from "./chat/useChatSession";
import { getChatDisplayName, getChatValidName } from "./chat/displayName";
import { RetrievalIndicators } from "./chat/RetrievalIndicators";
import { IconButton } from "@/components/a11y/IconButton";
import { resolveAskAiRouteInitialization } from "./chat/routeTarget";
import { FailedTurn, chatFailurePayload } from "./chat/failure";
import type {
  AgenticToolTraceEntry,
  AvailableDocument,
  CategoryOption,
  ChatMode,
  ChatRouteState,
  Citation,
  DocumentContext,
  DocumentScopeSource,
  KnowledgeBase,
  Message,
  RagMode,
  RetrievedBlock,
  SendMessageOptions,
} from "./chat/types";
import { MAX_DOCUMENT_CONTEXT_SOURCES, MODES, RAG_MODES } from "./chat/types";

function splitCategoryNames(value: string): string[] {
  return value
    .split(";")
    .map((item) => item.trim())
    .filter(Boolean);
}

function normalizeCategoryNames(items: unknown): string[] {
  if (!Array.isArray(items)) return [];
  const names = items.flatMap((item) => {
    if (typeof item === "string") return splitCategoryNames(item);
    if (item && typeof item === "object" && "name" in item) {
      return splitCategoryNames(String((item as CategoryOption).name || ""));
    }
    return [];
  });
  return names.filter((item, index, all): item is string => Boolean(item) && all.indexOf(item) === index);
}

function extractFileUrlFromLegacyRoute(value: string): string {
  const raw = String(value || "").trim();
  if (!raw) return "";
  try {
    if (raw.startsWith("/file/")) {
      const pathPart = raw.slice("/file/".length).split("?")[0] || "";
      return decodeURIComponent(pathPart);
    }
    if (raw.startsWith("/file_preview") || raw.startsWith("/file-preview")) {
      return new URLSearchParams(raw.split("?")[1] || "").get("file_url") || "";
    }
    if (raw.startsWith("/file-detail")) {
      return new URLSearchParams(raw.split("?")[1] || "").get("url") || "";
    }
  } catch {
    return "";
  }
  return raw;
}

function normalizeFileRouteHref(value: string | undefined, kind: "detail" | "preview", fallbackFileUrl?: string): string {
  const raw = String(value || "").trim();
  if (raw.startsWith("/file-detail") || raw.startsWith("/file-preview")) return raw;
  const fileUrl = extractFileUrlFromLegacyRoute(raw) || String(fallbackFileUrl || "").trim();
  if (!fileUrl) return "";
  return kind === "detail"
    ? buildFileDetailPath(fileUrl, "/chat")
    : buildFilePreviewPath(fileUrl, "/chat");
}

function CitationCard({ citation, index }: { citation: Citation; index: number }) {
  const { t } = useTranslation();
  const title = getChatDisplayName(citation, t("chat.source_fallback"));
  const snippet = citation.content || citation.quote;
  const detailHref = normalizeFileRouteHref(citation.file_detail_url, "detail", citation.file_url || citation.source);
  const previewHref = normalizeFileRouteHref(citation.file_preview_url, "preview", citation.file_url || citation.source);

  return (
    <div
      className="inline-flex max-w-full items-start gap-2 rounded-lg border border-border bg-muted/50 px-3 py-2 text-xs sm:max-w-sm hover:border-primary/30 transition-colors"
      data-testid={`citation-${index}`}
    >
      <FileText className="w-3.5 h-3.5 text-primary shrink-0 mt-0.5" strokeWidth={1.8} />
      <div className="min-w-0">
        <p className="font-medium truncate">{title}</p>
        {citation.kb_name && (
          <p className="text-muted-foreground mt-0.5">{citation.kb_name}</p>
        )}
        {citation.original_version && (
          <p className="text-muted-foreground mt-0.5" title={citation.original_version.raw_sha256}>
            {t("chat.original_version")} {citation.original_version.content_version_id}
          </p>
        )}
        <div className="mt-2">
          <RetrievalIndicators
            semanticRelevance100={citation.semantic_relevance_100}
            keywordRelevance100={citation.keyword_relevance_100}
            retrievalMethod={citation.retrieval_method}
            t={t}
          />
        </div>
        {snippet && (
          <p className="text-muted-foreground line-clamp-3 mt-1 whitespace-pre-wrap">{snippet}</p>
        )}
        {(detailHref || previewHref) && (
          <div className="flex flex-wrap gap-2 mt-2">
            {detailHref && (
              <a
                href={detailHref}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 text-primary hover:underline"
              >
                {t("chat.file_detail")}
                <ExternalLink className="w-3 h-3" />
              </a>
            )}
            {previewHref && (
              <a
                href={previewHref}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 text-primary hover:underline"
              >
                {t("chat.preview")}
                <ExternalLink className="w-3 h-3" />
              </a>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function normalizeRetrievedBlocks(value: unknown): RetrievedBlock[] {
  if (Array.isArray(value)) {
    return value.filter((item): item is RetrievedBlock => Boolean(item && typeof item === "object"));
  }
  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      return Array.isArray(parsed)
        ? parsed.filter((item): item is RetrievedBlock => Boolean(item && typeof item === "object"))
        : [];
    } catch {
      return [];
    }
  }
  return [];
}

type Translate = (key: string) => string;

function formatCountLabel(t: Translate, key: string, count: number): string {
  return t(key).replace("{count}", String(count));
}

function getKbResultCountLabel(kb: KnowledgeBase, ragMode: RagMode, t: Translate): string {
  if (ragMode === "agentic") {
    const sectionCount = kb.agentic_ready_manifest?.section_count;
    if (sectionCount != null) {
      return formatCountLabel(t, "chat.sections_label", sectionCount);
    }
  }
  if (kb.chunk_count != null) {
    return formatCountLabel(t, "chat.chunks_label", kb.chunk_count);
  }
  return "";
}

function getKbAvailabilityLabel(kb: KnowledgeBase, t: Translate): string {
  if (kb.reason) return t(`knowledge.kb_status.${kb.reason}`);
  if (kb.availability === "needs_reindex") return t("chat.kb_status.needs_reindex");
  if (kb.availability === "building") return t("chat.kb_status.building");
  if (kb.availability === "ready") return t("chat.kb_status.ready");
  return kb.availability || "";
}

function normalizeAgenticToolTrace(value: unknown): AgenticToolTraceEntry[] {
  if (Array.isArray(value)) {
    return value.filter((item): item is AgenticToolTraceEntry => Boolean(item && typeof item === "object"));
  }
  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      return normalizeAgenticToolTrace(parsed);
    } catch {
      return [];
    }
  }
  return [];
}

function RetrievedBlocks({ blocks }: { blocks: RetrievedBlock[] }) {
  const { t } = useTranslation();
  if (blocks.length === 0) {
    return null;
  }

  return (
    <details className="w-full mt-2 rounded-lg border border-border/70 bg-muted/30 px-3 py-2">
      <summary className="cursor-pointer text-xs font-medium text-muted-foreground">
        Retrieved blocks ({blocks.length})
      </summary>
      <div className="mt-3 space-y-3">
        {blocks.map((block, index) => {
          const filename = getChatDisplayName(block, t("chat.document_fallback"));
          const kbName = block.kb_name || block.kb_id || "Unknown KB";
          const detailHref = normalizeFileRouteHref(block.file_detail_url, "detail", block.file_url || block.source_url);
          const previewHref = normalizeFileRouteHref(block.file_preview_url, "preview", block.file_url || block.source_url);
          const blockContent = block.content || block.quote || "(empty chunk)";

          return (
            <div key={`${block.chunk_id || filename}-${index}`} className="rounded-md border border-border/60 bg-background/80 p-3">
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <strong className="text-foreground">{filename}</strong>
                <span className="rounded-full bg-muted px-2 py-0.5 text-muted-foreground">KB: {kbName}</span>
                <span className="rounded-full bg-muted px-2 py-0.5 text-muted-foreground">Chunk: {block.chunk_id || "n/a"}</span>
                {block.original_version && (
                  <span className="text-muted-foreground" title={block.original_version.raw_sha256}>
                    {t("chat.original_version")} {block.original_version.content_version_id}
                  </span>
                )}
                <RetrievalIndicators
                  semanticRelevance100={block.semantic_relevance_100}
                  keywordRelevance100={block.keyword_relevance_100}
                  retrievalMethod={block.retrieval_method}
                  t={t}
                />
                {(detailHref || previewHref) && (
                  <span className="flex flex-wrap items-center gap-2 ml-auto">
                    {detailHref && (
                      <a
                        href={detailHref}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-primary hover:underline"
                      >
                        {t("chat.file_detail")}
                        <ExternalLink className="w-3 h-3" />
                      </a>
                    )}
                    {previewHref && (
                      <a
                        href={previewHref}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-primary hover:underline"
                      >
                        {t("chat.preview")}
                        <ExternalLink className="w-3 h-3" />
                      </a>
                    )}
                  </span>
                )}
              </div>
              <pre className="mt-3 whitespace-pre-wrap break-words rounded-md bg-muted/60 p-3 text-xs leading-relaxed text-muted-foreground overflow-x-auto">
                {blockContent}
              </pre>
            </div>
          );
        })}
      </div>
    </details>
  );
}

function AgenticTrace({ trace }: { trace: AgenticToolTraceEntry[] }) {
  const { t } = useTranslation();
  if (trace.length === 0) {
    return null;
  }

  return (
    <details className="w-full mt-2 rounded-lg border border-border/70 bg-muted/30 px-3 py-2" data-testid="agentic-trace">
      <summary className="cursor-pointer text-xs font-medium text-muted-foreground">
        {t("chat.agentic_trace")} ({trace.length})
      </summary>
      <div className="mt-2 space-y-1.5">
        {trace.map((entry, traceIndex) => {
          const toolName = entry.tool_name || entry.tool || "tool";
          const status = entry.status || "unknown";
          const resultCount = Number(entry.result_count ?? entry.count ?? 0);
          const resultText = Number.isFinite(resultCount) ? String(resultCount) : "0";
          const error = typeof entry.error === "string" ? entry.error : "";

          return (
            <div
              key={`${toolName}-${traceIndex}`}
              className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground"
              data-testid={`agentic-trace-step-${traceIndex}`}
            >
              <span className="font-medium text-foreground">{toolName}</span>
              <span
                className={cn(
                  "rounded-full px-2 py-0.5 text-[10px] font-medium uppercase",
                  status === "ok"
                    ? "bg-emerald-500/10 text-emerald-600"
                    : "bg-amber-500/10 text-amber-700"
                )}
              >
                {status}
              </span>
              {error ? (
                <span className="break-words text-destructive">
                  {t("chat.agentic_trace_error").replace("{error}", error)}
                </span>
              ) : (
                <span>{t("chat.agentic_trace_results").replace("{count}", resultText)}</span>
              )}
            </div>
          );
        })}
      </div>
    </details>
  );
}

const ChatMessage = memo(function ChatMessage({ message, index, onRetry }: { message: Message; index: number; onRetry: (message: Message) => void }) {
  const isUser = message.role === "user";
  const retrievedBlocks = normalizeRetrievedBlocks(message.metadata?.retrieved_blocks);
  const toolTrace = normalizeAgenticToolTrace(message.metadata?.tool_trace);
  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.3, delay: Math.min(index * 0.05, 0.3) }}
      data-testid={`message-${index}`}
    >
      <MessageBubble
        role={message.role}
        content={isUser ? message.content : <MarkdownContent content={message.content} />}
      >
        <FailedTurn message={message} onRetry={onRetry} />
        {!isUser && message.citations && message.citations.length > 0 && (
          <div className="flex flex-wrap gap-2 mt-1">
            {message.citations.map((c, i) => (
              <CitationCard key={i} citation={c} index={i} />
            ))}
          </div>
        )}
        {!isUser && <RetrievedBlocks blocks={retrievedBlocks} />}
        {!isUser && <AgenticTrace trace={toolTrace} />}
      </MessageBubble>
    </motion.div>
  );
});

type SidebarTab = "conversations" | "documents";

const FAILED_TURN_CODES = new Set([
  "CHAT_CONTEXT_TOO_LARGE",
  "CHAT_PROVIDER_TIMEOUT",
  "CHAT_PROVIDER_UPSTREAM",
  "CHAT_PROVIDER_AUTH",
  "CHAT_RETRIEVAL_FAILED",
  "CHAT_KB_UNAVAILABLE",
  "CHAT_CONVERSATION_FAILED",
  "CHAT_AGENTIC_UNAVAILABLE",
  "CHAT_PROCESSING_FAILED",
  "CHAT_DOCUMENT_EMPTY",
  "CHAT_DOCUMENT_SCOPE_MISMATCH",
  "KB_EMBEDDING_MISMATCH",
]);

export default function Chat() {
  const { t } = useTranslation();
  const [location, navigate] = useLocation();
  const rawSearch = useRawSearch();
  const routeState = useHistoryState<ChatRouteState | null>();
  const { permissions, isLoading: authLoading } = useAuth();
  const canUseConversations = permissions.includes("chat.conversations");
  const [mode, setMode] = useState<ChatMode>("expert");
  const [chosenRagMode, setRagMode] = useState<RagMode>();
  const getMode = useCallback(() => mode, [mode]);
  const {
    conversations,
    activeConvId,
    setActiveConvId,
    messages,
    setMessages,
    documentScope,
    setDocumentScope,
    loadingConversation,
    conversationLoadError,
    loadingConvs,
    resetSession,
    loadConversations,
    loadConversation: loadSessionConversation,
    createConversation: createSessionConversation,
    removeConversation,
  } = useChatSession({
    canUseConversations,
    newConversationTitle: t("chat.new_conversation"),
    getMode,
  });
  const [knowledgeBases, setKnowledgeBases] = useState<KnowledgeBase[]>([]);
  const [knowledgeBasesLoaded, setKnowledgeBasesLoaded] = useState(false);
  const [chosenKbs, setSelectedKbs] = useState<string[] | null>(null);
  const defaultAiKb = knowledgeBases.find((kb) => kb.kb_id === "ai" && isChatKnowledgeBaseAvailable(kb));
  const ragMode = chosenRagMode ?? (defaultAiKb ? "agentic" : "standard");
  const selectedKbs = chosenKbs ?? (ragMode === "agentic" && defaultAiKb ? [defaultAiKb.kb_id] : []);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [clearingDocumentScope, setClearingDocumentScope] = useState(false);
  const [documentScopeClearPending, setDocumentScopeClearPending] = useState(false);
  const [isMobile, setIsMobile] = useState(() => (
    typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches
  ));
  const [desktopSidebarOpen, setDesktopSidebarOpen] = useState(true);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const sidebarOpen = isMobile ? mobileSidebarOpen : desktopSidebarOpen;
  const setSidebarOpen = useCallback((open: boolean) => {
    if (isMobile) setMobileSidebarOpen(open);
    else setDesktopSidebarOpen(open);
  }, [isMobile]);
  const [sidebarTab, setSidebarTab] = useState<SidebarTab>("conversations");
  const [showKbDropdown, setShowKbDropdown] = useState(false);
  const [showModeDropdown, setShowModeDropdown] = useState(false);
  const documentPage = usePagedFiles(fetchAvailableDocuments, sidebarTab === "documents");
  const documents = documentPage.items;
  const loadingDocs = documentPage.loading;
  const docSearch = documentPage.search;
  const setDocSearch = documentPage.setSearch;
  const selectedDocCategories = documentPage.categories;
  const [docCategoryOptions, setDocCategoryOptions] = useState<string[]>([]);
  const [selectedCompareDocs, setSelectedCompareDocs] = useState<AvailableDocument[]>([]);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [quotaWarning, setQuotaWarning] = useState<string | null>(null);
  const [compactChat, setCompactChat] = useState(false);
  const [optionsInHistory, setOptionsInHistory] = useState(false);
  const chatFrame = useRef<HTMLDivElement>(null);
  const chatViewport = useRef<HTMLDivElement>(null);
  const chatHistory = useRef<HTMLDivElement>(null);
  const conversationControlsRef = useRef<HTMLDivElement>(null);
  const composerErrorRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLDivElement>(null);
  const composerOptionsRef = useRef<HTMLDivElement>(null);
  const modeTriggerRef = useRef<HTMLButtonElement>(null);
  const kbTriggerRef = useRef<HTMLButtonElement>(null);
  const pendingOptionFocus = useRef<string | undefined>(undefined);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const openSidebarRef = useRef<HTMLButtonElement>(null);
  const closeSidebarRef = useRef<HTMLButtonElement>(null);
  const mobileDrawerWasOpenRef = useRef(false);
  const routeExplainKeyRef = useRef<string | null>(null);
  const routeDocument = routeState?.explainDocument;
  const routeExplainKey = routeDocument?.file_url
    ? `${routeDocument.file_url}\n${routeDocument.filename || ""}\n${routeDocument.title || ""}`
    : "";
  const currentRouteExplainKeyRef = useRef(routeExplainKey);
  currentRouteExplainKeyRef.current = routeExplainKey;
  const routeMountedRef = useRef(false);
  useEffect(() => {
    routeMountedRef.current = true;
    return () => { routeMountedRef.current = false; };
  }, []);
  const processedAskAiTargetKeyRef = useRef<string | null>(null);
  const sessionEpochRef = useRef(0);
  const scopeClearRequestRef = useRef(0);
  const documentScopeSwitchPendingRef = useRef(false);

  useLayoutEffect(() => {
    const frame = chatFrame.current;
    const panel = chatViewport.current;
    if (!frame || !panel) return;
    const rows = [conversationControlsRef.current, composerErrorRef.current];
    const composer = composerRef.current;
    const options = composerOptionsRef.current;
    let height = 0;
    let visibleTop = 0;
    const updateLayout = () => {
      const shortComposer = height < 288;
      panel.toggleAttribute("data-short-chat", shortComposer);
      // Use the same row sizes in and out of history so moving them cannot flip the decision.
      const fixedHeight = rows.reduce((total, row) => total + (row?.getBoundingClientRect().height ?? 0), 0);
      const composerHeight = composer?.getBoundingClientRect().height ?? 0;
      const optionsHeight = options?.getBoundingClientRect().height ?? 0;
      const historyWithFixedOptions = height - composerHeight - (optionsInHistory ? optionsHeight : 0);
      let menuRoom = Infinity;
      if (composer && options) {
        const composerBounds = composer.getBoundingClientRect();
        const optionsBounds = options.getBoundingClientRect();
        const panelRight = panel.getBoundingClientRect().right;
        const style = getComputedStyle(composer);
        // Predict the same fixed anchor even while its row is in the scroller.
        const fixedOptionsTop = optionsInHistory
          ? composerBounds.top - optionsHeight + parseFloat(style.paddingTop) + parseFloat(style.borderTopWidth)
          : optionsBounds.top;
        for (const [trigger, width] of [[modeTriggerRef.current, 140], [kbTriggerRef.current, 220]] as const) {
          if (!trigger) continue;
          const bounds = trigger.getBoundingClientRect();
          if (!bounds.height) continue;
          const room = Math.floor(fixedOptionsTop + bounds.top - optionsBounds.top - visibleTop - 4);
          menuRoom = Math.min(menuRoom, room);
          trigger.parentElement?.style.setProperty("--chat-menu-height", `${Math.max(0, room)}px`);
          trigger.parentElement?.style.setProperty("--chat-menu-left", `${Math.min(0, panelRight - bounds.left - width - 8)}px`);
        }
      }
      setCompactChat(shortComposer || historyWithFixedOptions - fixedHeight < 48);
      const moveOptions = historyWithFixedOptions < 48 || menuRoom < 44;
      if (moveOptions !== optionsInHistory) {
        const active = document.activeElement;
        if (active instanceof HTMLElement && panel.contains(active) && active.closest("[data-chat-options], [data-chat-option-menu]")) {
          pendingOptionFocus.current = active.dataset.testid;
        }
        setOptionsInHistory(moveOptions);
      }
    };
    const stopWatching = watchVisualViewport((viewportTop, viewportBottom) => {
      const bounds = frame.getBoundingClientRect();
      const top = Math.max(bounds.top, viewportTop);
      visibleTop = top;
      const bottom = Math.min(bounds.bottom, viewportBottom);
      height = Math.max(0, Math.floor(bottom - top));
      panel.style.setProperty("--chat-visible-offset", `${top - bounds.top}px`);
      panel.style.setProperty("--chat-visible-height", `${height}px`);
      panel.style.setProperty("--chat-drawer-top", `${viewportTop}px`);
      panel.style.setProperty("--chat-drawer-height", `${viewportBottom - viewportTop}px`);
      panel.toggleAttribute("data-short-drawer", isMobile && viewportBottom - viewportTop < 288);
      updateLayout();
    });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(updateLayout);
    for (const row of [...rows, composer, options]) if (row) observer?.observe(row);
    if (pendingOptionFocus.current) {
      panel.querySelector<HTMLElement>(`[data-testid="${pendingOptionFocus.current}"]`)?.focus();
      pendingOptionFocus.current = undefined;
    }
    return () => {
      observer?.disconnect();
      stopWatching();
    };
  }, [compactChat, isMobile, optionsInHistory]);

  const scrollToBottom = useCallback(() => {
    const history = chatHistory.current;
    if (history) history.scrollTo?.({ top: history.scrollHeight, behavior: "smooth" });
  }, []);

  useEffect(() => {
    scrollToBottom();
  }, [messages, sending, scrollToBottom]);

  useEffect(() => {
    const query = window.matchMedia("(max-width: 767px)");
    const updateViewport = () => setIsMobile(query.matches);
    query.addEventListener("change", updateViewport);
    return () => query.removeEventListener("change", updateViewport);
  }, []);

  useEffect(() => {
    if (!isMobile || !sidebarOpen) return;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => { document.body.style.overflow = previousOverflow; };
  }, [isMobile, sidebarOpen]);

  useEffect(() => {
    if (!isMobile || !sidebarOpen) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setSidebarOpen(false);
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [isMobile, sidebarOpen, setSidebarOpen]);

  useEffect(() => {
    if (!isMobile) {
      mobileDrawerWasOpenRef.current = false;
      return;
    }
    const target = sidebarOpen ? closeSidebarRef.current : mobileDrawerWasOpenRef.current ? openSidebarRef.current : null;
    mobileDrawerWasOpenRef.current = sidebarOpen;
    const frame = target ? requestAnimationFrame(() => target.focus()) : undefined;
    return () => { if (frame !== undefined) cancelAnimationFrame(frame); };
  }, [isMobile, sidebarOpen]);

  useEffect(() => {
    if (authLoading) return;
    if (canUseConversations) {
      setSidebarTab("conversations");
      loadConversations();
    } else {
      sessionEpochRef.current += 1;
      setDocumentScopeClearPending(false);
      documentScopeSwitchPendingRef.current = false;
      resetSession();
      setSidebarTab("documents");
    }
    loadKnowledgeBases();
  }, [authLoading, canUseConversations, loadConversations, resetSession]);

  async function loadKnowledgeBases() {
    setKnowledgeBasesLoaded(false);
    try {
      const nextKnowledgeBases = await fetchKnowledgeBases();
      setKnowledgeBases(nextKnowledgeBases);
      setSelectedKbs((prev) => prev?.filter((kbId) => nextKnowledgeBases.some((kb) => (
        kb.kb_id === kbId && isChatKnowledgeBaseAvailable(kb)
      ))) ?? null);
      setKnowledgeBasesLoaded(true);
    } catch {
      setKnowledgeBases([]);
      setSelectedKbs(null);
    }
  }

  useEffect(() => {
    const initialization = resolveAskAiRouteInitialization({
      target: parseAskAiChatTarget(rawSearch),
      knowledgeBases,
      knowledgeBasesLoaded,
      processedTargetKey: processedAskAiTargetKeyRef.current,
    });
    processedAskAiTargetKeyRef.current = initialization.processedTargetKey;
    if (!initialization.selection) return;
    setRagMode(initialization.selection.ragMode);
    setSelectedKbs(initialization.selection.selectedKbs);
  }, [knowledgeBases, knowledgeBasesLoaded, rawSearch]);


  async function loadDocumentCategories() {
    try {
      const categories = await fetchDocumentCategories();
      setDocCategoryOptions(normalizeCategoryNames(categories).sort((a, b) => a.localeCompare(b)));
    } catch {}
  }

  useEffect(() => {
    if (sidebarTab === "documents") void loadDocumentCategories();
  }, [sidebarTab]);

  function searchDocuments() {
    documentPage.reload();
  }

  function toggleDocCategory(category: string) {
    documentPage.setCategories(selectedDocCategories.includes(category)
      ? selectedDocCategories.filter((item) => item !== category)
      : [...selectedDocCategories, category]);
  }

  function clearDocCategories() {
    documentPage.setCategories([]);
  }

  async function loadConversation(id: string) {
    sessionEpochRef.current += 1;
    scopeClearRequestRef.current += 1;
    setDocumentScopeClearPending(false);
    documentScopeSwitchPendingRef.current = false;
    setClearingDocumentScope(false);
    setErrorMsg(null);
    await loadSessionConversation(id);
  }

  async function createConversation() {
    sessionEpochRef.current += 1;
    scopeClearRequestRef.current += 1;
    setDocumentScopeClearPending(false);
    documentScopeSwitchPendingRef.current = false;
    setClearingDocumentScope(false);
    setErrorMsg(null);
    const created = await createSessionConversation();
    if (created) {
      setSidebarTab("conversations");
    }
  }

  async function deleteConversation(id: string) {
    if (id === activeConvId) {
      sessionEpochRef.current += 1;
      scopeClearRequestRef.current += 1;
      setDocumentScopeClearPending(false);
      documentScopeSwitchPendingRef.current = false;
      setClearingDocumentScope(false);
    }
    await removeConversation(id);
  }

  async function clearDocumentScope() {
    if (sending || clearingDocumentScope || !documentScope.length) return;
    if (!activeConvId || !canUseConversations) {
      setDocumentScope([]);
      documentScopeSwitchPendingRef.current = false;
      setDocumentScopeClearPending(true);
      return;
    }
    const epoch = sessionEpochRef.current;
    const requestId = ++scopeClearRequestRef.current;
    setClearingDocumentScope(true);
    setErrorMsg(null);
    try {
      await clearChatDocumentScope(activeConvId);
      if (epoch === sessionEpochRef.current && requestId === scopeClearRequestRef.current) {
        setDocumentScope([]);
        documentScopeSwitchPendingRef.current = false;
        setDocumentScopeClearPending(false);
      }
    } catch (err: unknown) {
      if (epoch === sessionEpochRef.current && requestId === scopeClearRequestRef.current) {
        setErrorMsg(err instanceof Error ? err.message : t("chat.error_sending"));
      }
    } finally {
      if (requestId === scopeClearRequestRef.current) setClearingDocumentScope(false);
    }
  }

  async function askAboutDocument(doc: AvailableDocument, options?: SendMessageOptions) {
    const questionText = `${t("chat.explain_document")}: "${getChatDisplayName(doc, t("chat.document_fallback"))}"`;
    if (canUseConversations) setSidebarTab("conversations");
    await sendMessage({ ...options, text: questionText, document: doc });
  }

  async function retryFailedMessage(message: Message) {
    const retry = message.metadata?.retry_request;
    const documents = (retry?.document_sources || []).map((source) => ({
      file_url: source.file_url || "",
      filename: source.filename || "",
      title: source.title || "",
      category: "",
      keywords: [],
    }));
    if (Array.isArray(retry?.kb_ids)) setSelectedKbs(retry.kb_ids);
    if (retry?.rag_mode === "agentic" || retry?.rag_mode === "standard") setRagMode(retry.rag_mode);
    if (retry?.require_document_content) setMessages((current) => current.filter((item) => item !== message));
    await sendMessage({
      text: message.content,
      documents: documents.length ? documents : undefined,
      modeOverride: retry?.mode,
      kbIds: retry?.kb_ids,
      ragModeOverride: retry?.rag_mode,
      requireDocumentContent: retry?.require_document_content,
    });
  }

  function toggleCompareDocument(doc: AvailableDocument) {
    setSelectedCompareDocs((current) => {
      const fileUrl = doc.file_url;
      if (current.some((item) => item.file_url === fileUrl)) {
        return current.filter((item) => item.file_url !== fileUrl);
      }
      if (current.length >= MAX_DOCUMENT_CONTEXT_SOURCES) {
        setErrorMsg(t("chat.compare_limit_reached"));
        return current;
      }
      return [...current, doc];
    });
  }

  async function compareSelectedDocuments() {
    if (selectedCompareDocs.length < 2) {
      setErrorMsg(t("chat.compare_requires_two"));
      return;
    }
    const filenames = selectedCompareDocs
      .map((doc) => getChatDisplayName(doc, t("chat.document_fallback")))
      .filter(Boolean)
      .join(", ");
    const questionText = t("chat.compare_documents_prompt").replace("{filenames}", filenames);
    const sent = await sendMessage({ text: questionText, documents: selectedCompareDocs, modeOverride: "comparison" });
    if (sent) {
      setMode("comparison");
      setSidebarTab("conversations");
      setSelectedCompareDocs([]);
    }
  }

  async function loadDocumentMarkdown(doc: AvailableDocument): Promise<DocumentContext> {
    const suppliedContent = (doc.document_content || "").trim();
    if (suppliedContent) {
      return {
        content: suppliedContent,
        title: getChatValidName(doc.title),
        filename: getChatValidName(doc.filename),
        fileUrl: doc.file_url,
      };
    }

    let content = "";
    if (doc.file_url) {
      try {
        const res = await fetchDocumentMarkdown(doc.file_url);
        content = (res.markdown?.markdown_content || "").trim();
      } catch {
        // Let /chat/query persist a structured source-unavailable turn.
      }
    }

    return {
      content,
      title: getChatValidName(doc.title),
      filename: getChatValidName(doc.filename),
      fileUrl: doc.file_url,
    };
  }

  useEffect(() => {
    if (!routeDocument || !routeExplainKey) {
      routeExplainKeyRef.current = null;
      return;
    }
    if (authLoading || sending || loadingConversation || conversationLoadError || clearingDocumentScope) return;
    if (routeExplainKeyRef.current === routeExplainKey) return;
    routeExplainKeyRef.current = routeExplainKey;
    void askAboutDocument(routeDocument, {
      requireDocumentContent: routeState?.requireDocumentContent,
      consumeRoute: () => {
        if (!routeMountedRef.current || currentRouteExplainKeyRef.current !== routeExplainKey) return false;
        navigate(location, { replace: true, state: null });
        return true;
      },
    });
  }, [authLoading, clearingDocumentScope, conversationLoadError, loadingConversation,
    location, navigate, routeDocument, routeExplainKey, routeState, sending]);

  async function sendMessage(options?: SendMessageOptions): Promise<boolean> {
    const text = (options?.text ?? input).trim();
    if (!text || sending || loadingConversation || conversationLoadError || clearingDocumentScope) return false;

    const sessionEpoch = sessionEpochRef.current;
    const explicitlySelectedDocuments = options?.documents?.length
      ? options.documents
      : options?.document
        ? [options.document]
        : [];
    const documentInputs = explicitlySelectedDocuments.length
      ? explicitlySelectedDocuments
      : documentScope.map((source) => ({
          file_url: source.file_url,
          filename: source.filename || "",
          title: source.title || "",
          category: "",
          keywords: [],
        }));
    const requestDocumentScope: DocumentScopeSource[] = documentInputs
      .filter((document) => Boolean(document.file_url))
      .map((document) => ({
        file_url: document.file_url,
        filename: document.filename,
        title: document.title,
      }));
    const clearScopeForRequest = (
      documentScopeClearPending && explicitlySelectedDocuments.length === 0
    );
    const requestRagMode = options?.ragModeOverride || ragMode;
    const shouldUseAgentic = requestRagMode === "agentic" && documentInputs.length === 0;
    const requestKbIds = options?.kbIds ?? (shouldUseAgentic ? selectedKbs : chosenKbs ?? []);
    if (requestRagMode === "agentic" && requestKbIds.length === 0 && shouldUseAgentic) {
      setErrorMsg(t("chat.agentic_requires_kb"));
      return false;
    }
    const selectedAgenticKb = shouldUseAgentic ? knowledgeBases.find((kb) => kb.kb_id === requestKbIds[0]) : undefined;
    if (shouldUseAgentic && (requestKbIds.length !== 1 || !isChatKnowledgeBaseAvailable(selectedAgenticKb))) {
      setErrorMsg(t("chat.agentic_requires_kb"));
      return false;
    }

    setShowKbDropdown(false);
    setShowModeDropdown(false);
    setSending(true);
    setErrorMsg(null);
    const userMsg: Message = { role: "user", content: text };

    try {
      const documentContexts = documentInputs.length > 0
        ? await Promise.all(documentInputs.map((doc) => loadDocumentMarkdown(doc)))
        : [];
      if (!routeMountedRef.current || sessionEpoch !== sessionEpochRef.current) return false;
      // Clear the entry before sending so Back cannot submit the same question again.
      if (options?.consumeRoute?.() === false) return false;
      if (explicitlySelectedDocuments.length) {
        setDocumentScope(requestDocumentScope);
        documentScopeSwitchPendingRef.current = true;
        setDocumentScopeClearPending(false);
      }
      if (options?.requireDocumentContent && documentContexts.some(({ content }) => !content)) {
        setMessages((prev) => [...prev, {
          ...userMsg,
          metadata: {
            status: "failed",
            error_code: "CHAT_DOCUMENT_EMPTY",
            retryable: true,
            retry_request: {
              document_sources: requestDocumentScope,
              require_document_content: true,
            },
          },
        }]);
        return false;
      }
      setMessages((prev) => [...prev, userMsg]);
      if (!options?.text) {
        setInput("");
        if (inputRef.current) inputRef.current.style.height = "auto";
      }
      if (shouldUseAgentic) {
        const activeMode = options?.modeOverride || mode;
        const agenticKb = selectedAgenticKb as KnowledgeBase;
        const res = await queryChat({
          conversation_id: activeConvId,
          message: text,
          rag_mode: "agentic",
          document_scope: requestDocumentScope,
          document_scope_clear: clearScopeForRequest,
          kb_ids: [agenticKb.kb_id],
          mode: activeMode,
          limit: 10,
        });
        if (sessionEpoch !== sessionEpochRef.current) return false;
        documentScopeSwitchPendingRef.current = false;
        if (clearScopeForRequest) setDocumentScopeClearPending(false);
        const responseText =
          res.data?.response || res.response || t("chat.agentic_no_evidence");
        const citations = res.data?.citations || res.citations || [];
        const retrievedBlocks = normalizeRetrievedBlocks(
          res.data?.retrieved_blocks ?? res.data?.metadata?.retrieved_blocks
        );
        const metadata = res.data?.metadata || {};
        const toolTrace = normalizeAgenticToolTrace(metadata.tool_trace);
        if (res.data?.conversation_id && !activeConvId) {
          setActiveConvId(res.data.conversation_id);
          if (canUseConversations) loadConversations();
        }
        const assistantMsg: Message = {
          role: "assistant",
          content: responseText,
          citations,
          metadata: {
            ...metadata,
            tool_trace: toolTrace,
            retrieved_blocks: retrievedBlocks,
          },
        };
        setMessages((prev) => [...prev, assistantMsg]);
        return true;
      }

      const activeMode = options?.modeOverride || mode;
      const res = await queryChat({
        conversation_id: activeConvId,
        message: text,
        kb_ids: requestKbIds.length > 0 ? requestKbIds : undefined,
          mode: activeMode,
          document_scope: requestDocumentScope,
          document_scope_switch: documentScopeSwitchPendingRef.current,
          document_scope_clear: clearScopeForRequest,
          ...(documentContexts.length > 0
          ? {
              document_content: documentContexts[0].content,
              document_title: documentContexts[0].title,
              document_filename: documentContexts[0].filename,
              document_file_url: documentContexts[0].fileUrl,
              ...(documentContexts.length > 1
                ? {
                    document_sources: documentContexts.map((documentContext) => ({
                      content: documentContext.content,
                      title: documentContext.title,
                      filename: documentContext.filename,
                      file_url: documentContext.fileUrl,
                    })),
                  }
                : {}),
            }
            : {}),
      });
      if (sessionEpoch !== sessionEpochRef.current) return false;
      documentScopeSwitchPendingRef.current = false;
      if (clearScopeForRequest) setDocumentScopeClearPending(false);

      const responseText =
        res.data?.response || res.response || t("chat.no_response");
      const citations = res.data?.citations || res.citations || [];
      const retrievedBlocks = normalizeRetrievedBlocks(
        res.data?.retrieved_blocks ?? res.data?.metadata?.retrieved_blocks
      );

      if (res.data?.conversation_id && !activeConvId) {
        setActiveConvId(res.data.conversation_id);
        if (canUseConversations) loadConversations();
      }

      const assistantMsg: Message = {
        role: "assistant",
        content: responseText,
        citations,
        metadata: {
          ...(res.data?.metadata || {}),
          retrieved_blocks: retrievedBlocks,
        },
      };
      if (res.data?.metadata?.context_truncated) {
        setQuotaWarning(t("chat.context_truncated_notice"));
      }
      setMessages((prev) => [...prev, assistantMsg]);
      return true;
    } catch (err: unknown) {
      if (sessionEpoch !== sessionEpochRef.current) return false;
      const detail = chatFailurePayload(err);
      const code = typeof detail?.code === "string" ? detail.code : "";
      const errorData = detail?.data && typeof detail.data === "object"
        ? detail.data as Record<string, unknown>
        : null;
      const scopeAcceptedFailure = FAILED_TURN_CODES.has(code)
        && code !== "CHAT_DOCUMENT_SCOPE_MISMATCH"
        && typeof errorData?.conversation_id === "string"
        && typeof errorData?.message_id === "string";
      if (scopeAcceptedFailure) {
        documentScopeSwitchPendingRef.current = false;
        setDocumentScopeClearPending(false);
      }
      if (FAILED_TURN_CODES.has(code)) {
        const failedMessageId = typeof errorData?.message_id === "string"
          ? errorData.message_id
          : typeof detail?.message_id === "string" ? detail.message_id : "";
        const retryDocuments = documentInputs.map((document) => ({
          file_url: document.file_url,
          filename: document.filename,
          title: document.title,
        }));
        setMessages((prev) => prev.map((item, index) => index === prev.length - 1 && item.role === "user"
          ? {
              ...item,
              message_id: failedMessageId || item.message_id,
              metadata: {
                status: "failed",
                error_code: code,
                retryable: detail?.retryable !== false,
                retry_request: {
                  mode: options?.modeOverride || mode,
                  rag_mode: requestRagMode,
                  kb_ids: requestKbIds,
                  document_sources: retryDocuments,
                },
              },
            }
          : item));
        const failedConversationId = typeof errorData?.conversation_id === "string"
          ? errorData.conversation_id
          : typeof detail?.conversation_id === "string" ? detail.conversation_id : "";
        if (failedConversationId && !activeConvId) {
          setActiveConvId(failedConversationId);
          if (canUseConversations) loadConversations();
        }
        setErrorMsg(null);
      } else {
        setErrorMsg(err instanceof Error ? err.message : t("chat.error_sending"));
      }
      return false;
    } finally {
      setSending(false);
    }
  }

  function handleKeyDown(e: React.KeyboardEvent) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  }

  function toggleKb(id: string) {
    const target = knowledgeBases.find((kb) => kb.kb_id === id);
    if (!isChatKnowledgeBaseAvailable(target)) {
      return;
    }
    if (ragMode === "agentic") {
      setSelectedKbs(selectedKbs.includes(id) ? [] : [id]);
      return;
    }
    setSelectedKbs(selectedKbs.includes(id) ? selectedKbs.filter((kbId) => kbId !== id) : [...selectedKbs, id]);
    setShowKbDropdown(false);
  }

  const conversationControls = (
    <div ref={conversationControlsRef} className="flow-root shrink-0">
      {!sidebarOpen && (
        <div className="p-2 border-b border-border flex items-center gap-2">
          <IconButton
            ref={openSidebarRef}
            onClick={() => setSidebarOpen(true)}
            label={t("a11y.open_chat_sidebar")}
            className="hover:bg-muted text-muted-foreground"
            data-testid="button-open-chat-sidebar"
          >
            <ChevronRight className="w-4 h-4" />
          </IconButton>
          <span className="text-xs text-muted-foreground">{t("chat.show_sidebar")}</span>
        </div>
      )}

      {documentScope.length > 0 && (
        <div
          className="mx-4 sm:mx-6 mt-3 flex min-w-0 items-center gap-2 rounded-lg border border-primary/20 bg-primary/5 px-3 py-2 text-xs"
          data-testid="chat-document-scope"
        >
          <FileText className="h-3.5 w-3.5 shrink-0 text-primary" />
          <span className="shrink-0 font-medium text-muted-foreground">
            {t("chat.current_document_scope")}
          </span>
          <span className="min-w-0 flex-1 truncate font-medium" title={documentScope.map((source) => source.title || source.filename).join(", ")}>
            {documentScope.map((source) => source.title || source.filename || t("chat.document_fallback")).join(", ")}
          </span>
          <button
            type="button"
            onClick={clearDocumentScope}
            disabled={sending || clearingDocumentScope}
            aria-busy={clearingDocumentScope}
            className="shrink-0 rounded-md px-2 py-1 text-muted-foreground hover:bg-muted hover:text-foreground disabled:cursor-not-allowed disabled:opacity-60"
            aria-label={t("chat.clear_document_scope")}
            data-testid="button-clear-document-scope"
          >
            {clearingDocumentScope ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : t("chat.clear_document_scope")}
          </button>
        </div>
      )}

      {conversationLoadError && activeConvId && (
        <div
          role="alert"
          className="mx-4 sm:mx-6 mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-xs"
          data-testid="conversation-load-error"
        >
          <span className="min-w-0 flex-1">{t("chat.conversation_load_failed")}</span>
          <button
            type="button"
            onClick={() => { void loadConversation(activeConvId); }}
            className="rounded-md px-2 py-1 font-medium text-foreground hover:bg-muted"
            data-testid="button-retry-load-conversation"
          >
            {t("chat.retry_loading_conversation")}
          </button>
          <button
            type="button"
            onClick={() => { void createConversation(); }}
            className="rounded-md px-2 py-1 font-medium text-foreground hover:bg-muted"
            data-testid="button-new-conversation-after-load-error"
          >
            {t("chat.start_new_conversation")}
          </button>
        </div>
      )}
    </div>
  );
  const composerError = (
    <div ref={composerErrorRef} className="flow-root shrink-0">
      {errorMsg && (
        <div className="mx-4 sm:mx-6 mb-2 px-3 py-2 rounded-lg bg-destructive/10 text-destructive text-xs flex items-center gap-2">
          <span className="flex-1">{errorMsg}</span>
          <IconButton onClick={() => setErrorMsg(null)} label={t("a11y.dismiss_error")} className="shrink-0">
            <X className="w-3.5 h-3.5" />
          </IconButton>
        </div>
      )}
    </div>
  );

  const modeMenu = showModeDropdown && (
    <div data-chat-option-menu className={cn("bg-card border border-border rounded-lg shadow-lg py-1 min-w-[140px]", optionsInHistory ? "mb-2" : "absolute bottom-full mb-1 left-[var(--chat-menu-left,0px)] z-50 w-[140px] max-h-[var(--chat-menu-height)] overflow-y-auto")}>
      {MODES.map((m) => (
        <button
          key={m}
          onClick={() => {
            setMode(m);
            setShowModeDropdown(false);
          }}
          className={cn(
            "w-full text-left px-3 py-1.5 text-xs hover:bg-muted transition-colors",
            mode === m && "text-primary font-medium"
          )}
          data-testid={`mode-option-${m}`}
        >
          {t(`chat.mode.${m}`)}
        </button>
      ))}
    </div>
  );
  const kbMenu = showKbDropdown && (
    <div data-chat-option-menu className={cn("bg-card border border-border rounded-lg shadow-lg py-1 min-w-[220px]", optionsInHistory ? "mb-2" : "absolute bottom-full mb-1 left-[var(--chat-menu-left,0px)] z-50 w-[220px] max-h-[min(12rem,var(--chat-menu-height))] overflow-y-auto")}>
      {knowledgeBases.length === 0 ? (
        <div className="px-3 py-2 text-xs text-muted-foreground">
          {t("chat.no_kbs")}
        </div>
      ) : (
        knowledgeBases.map((kb) => {
          const isSelected = selectedKbs.includes(kb.kb_id);
          const isSelectable = isChatKnowledgeBaseAvailable(kb);
          const resultCountLabel = getKbResultCountLabel(kb, ragMode, t);
          const availabilityLabel = getKbAvailabilityLabel(kb, t);
          return (
            <button
              key={kb.kb_id}
              onClick={() => toggleKb(kb.kb_id)}
              disabled={!isSelectable}
              className={cn(
                "w-full text-left px-3 py-2 text-xs transition-colors flex items-center gap-2",
                isSelectable ? "hover:bg-muted" : "opacity-60 cursor-not-allowed bg-muted/20",
                isSelected && "text-primary font-medium"
              )}
              data-testid={`kb-option-${kb.kb_id}`}
            >
              <div
                className={cn(
                  "w-3.5 h-3.5 rounded border flex items-center justify-center shrink-0",
                  isSelected
                    ? "bg-primary border-primary"
                    : "border-border"
                )}
              >
                {isSelected && (
                  <svg className="w-2.5 h-2.5 text-primary-foreground" viewBox="0 0 12 12">
                    <path d="M10 3L4.5 8.5 2 6" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
                  </svg>
                )}
              </div>
              <div className="min-w-0 flex-1">
                <span className="truncate block">{kb.name}</span>
                <div className="flex items-center gap-2 min-w-0">
                  {kb.description && (
                    <span className="text-[10px] text-muted-foreground truncate block">{kb.description}</span>
                  )}
                  {availabilityLabel && (
                    <span className={cn(
                      "shrink-0 rounded-full px-1.5 py-0.5 text-[9px] font-medium",
                      kb.availability === "ready" && "bg-emerald-500/10 text-emerald-600",
                      kb.availability === "needs_reindex" && "bg-amber-500/10 text-amber-700",
                      kb.availability === "building" && "bg-slate-500/10 text-slate-600"
                    )}>
                      {availabilityLabel}
                    </span>
                  )}
                </div>
              </div>
              {resultCountLabel && (
                <span className="text-[10px] text-muted-foreground shrink-0">{resultCountLabel}</span>
              )}
            </button>
          );
        })
      )}
    </div>
  );
  const composerOptions = (
    <>
      <div ref={composerOptionsRef} data-chat-options className="flex flex-wrap items-center gap-2 pb-2">
        <div className="relative group-data-[feedback-open=true]/support-widget:pointer-events-auto">
          <button
            ref={modeTriggerRef}
            onClick={() => {
              setShowModeDropdown(!showModeDropdown);
              setShowKbDropdown(false);
            }}
            className={cn("flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-muted hover:bg-muted/80 transition-colors", showModeDropdown && !optionsInHistory && "relative z-50")}
            aria-expanded={showModeDropdown}
            data-testid="button-mode-selector"
          >
            {t(`chat.mode.${mode}`)}
            <ChevronDown className="w-3 h-3" />
          </button>
          {!optionsInHistory && showModeDropdown && (
            <>
              <div className="fixed inset-0 z-40" onClick={() => setShowModeDropdown(false)} />
              {modeMenu}
            </>
          )}
        </div>

        <div className="flex rounded-lg bg-muted p-0.5 group-data-[feedback-open=true]/support-widget:pointer-events-auto" data-testid="rag-mode-selector">
          {RAG_MODES.map((nextMode) => (
            <button
              key={nextMode}
              type="button"
              aria-pressed={ragMode === nextMode}
              onClick={() => {
                setRagMode(nextMode);
                if (nextMode === "agentic" && ragMode !== "agentic") {
                  const available = selectedKbs.filter((kbId) => (
                    isChatKnowledgeBaseAvailable(knowledgeBases.find((kb) => kb.kb_id === kbId))
                  ));
                  setSelectedKbs(available.length ? available.slice(0, 1) : null);
                }
                setShowKbDropdown(false);
                setShowModeDropdown(false);
              }}
              className={cn(
                "inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-xs font-medium transition-colors",
                ragMode === nextMode
                  ? "bg-card text-foreground shadow-sm"
                  : "text-muted-foreground hover:text-foreground"
              )}
              data-testid={`rag-mode-option-${nextMode}`}
            >
              {nextMode === "agentic" ? (
                <Sparkles className="h-3 w-3" />
              ) : (
                <Search className="h-3 w-3" />
              )}
              {t(`chat.rag_mode.${nextMode}`)}
            </button>
          ))}
        </div>

        <div className="relative group-data-[feedback-open=true]/support-widget:pointer-events-auto">
          <button
            ref={kbTriggerRef}
            onClick={() => {
              setShowKbDropdown(!showKbDropdown);
              setShowModeDropdown(false);
            }}
            className={cn(
              "flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors",
              showKbDropdown && !optionsInHistory && "relative z-50",
              selectedKbs.length > 0
                ? "bg-primary/10 text-primary hover:bg-primary/15"
                : "bg-muted hover:bg-muted/80"
            )}
            aria-expanded={showKbDropdown}
            data-testid="button-kb-selector"
          >
            <BookOpen className="w-3 h-3" />
            {selectedKbs.length > 0
              ? `${selectedKbs.length} ${t("chat.kbs_selected")}`
              : t("chat.select_kb")}
            <ChevronDown className="w-3 h-3" />
          </button>
          {!optionsInHistory && showKbDropdown && (
            <>
              <div className="fixed inset-0 z-40" onClick={() => setShowKbDropdown(false)} />
              {kbMenu}
            </>
          )}
        </div>
      </div>
      {optionsInHistory && (modeMenu || kbMenu)}
    </>
  );

  const panel = (
    <div
      ref={chatViewport}
      data-testid="chat-viewport"
      data-compact-chat={compactChat || undefined}
      className="group/chat-viewport absolute inset-x-0 top-[var(--chat-visible-offset,0px)] flex h-[var(--chat-visible-height,100%)] overflow-hidden"
    >
      <AnimatePresence>
        {sidebarOpen && (
          <>
            {isMobile && (
              <div
                aria-hidden="true"
                className="fixed inset-x-0 top-[var(--chat-drawer-top,0px)] z-[70] h-[var(--chat-drawer-height,100vh)] bg-black/40"
                data-testid="chat-sidebar-backdrop"
                onClick={() => setSidebarOpen(false)}
              />
            )}
            <motion.div
            initial={isMobile ? { x: "-100%", opacity: 1 } : { width: 0, opacity: 0 }}
            animate={isMobile ? { x: 0, opacity: 1 } : { width: 300, opacity: 1 }}
            exit={isMobile ? { x: "-100%", opacity: 1 } : { width: 0, opacity: 0 }}
            transition={{ duration: 0.2 }}
            className={cn(
              "border-r border-border bg-card flex flex-col overflow-hidden",
              isMobile ? "fixed left-0 top-[var(--chat-drawer-top,0px)] z-[80] h-[var(--chat-drawer-height,100vh)] w-[min(18.75rem,calc(100vw-1rem))] shadow-xl group-data-[short-drawer]/chat-viewport:overflow-y-auto group-data-[short-drawer]/chat-viewport:overscroll-y-contain" : "shrink-0",
            )}
          >
            <div className="p-3 border-b border-border space-y-2 group-data-[short-drawer]/chat-viewport:sticky group-data-[short-drawer]/chat-viewport:top-0 group-data-[short-drawer]/chat-viewport:z-10 group-data-[short-drawer]/chat-viewport:shrink-0 group-data-[short-drawer]/chat-viewport:bg-card">
              <div className="flex items-center gap-2">
                {canUseConversations && (
                  <button
                    onClick={createConversation}
                    className="flex-1 flex items-center justify-center gap-2 px-3 py-2 rounded-lg bg-primary text-primary-foreground text-sm font-medium hover:bg-primary/90 transition-colors"
                    data-testid="button-new-conversation"
                  >
                    <Plus className="w-4 h-4" />
                    {t("chat.new_conversation")}
                  </button>
                )}
                <IconButton
                  ref={closeSidebarRef}
                  onClick={() => setSidebarOpen(false)}
                  label={t("a11y.close_chat_sidebar")}
                  className="hover:bg-muted text-muted-foreground"
                  data-testid="button-close-chat-sidebar"
                >
                  <X className="w-4 h-4" />
                </IconButton>
              </div>

              <div className="flex items-center justify-between gap-2 rounded-lg bg-muted/50 px-2 py-1.5">
                <span className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                  <MessageSquare className="w-3.5 h-3.5" />
                  {t("chat.tab_history")}
                </span>
                <button
                  type="button"
                  onClick={() => {
                    if (!canUseConversations) return;
                    setSidebarTab((current) => current === "documents" ? "conversations" : "documents");
                  }}
                  disabled={!canUseConversations}
                  className={cn(
                    "inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium transition-colors",
                    sidebarTab === "documents"
                      ? "bg-card text-foreground shadow-sm"
                      : "text-muted-foreground hover:bg-card hover:text-foreground",
                    !canUseConversations && "cursor-not-allowed opacity-60"
                  )}
                  data-testid="button-toggle-documents-panel"
                >
                  <Database className="w-3 h-3" />
                  {t("chat.tab_documents")}
                </button>
              </div>
            </div>

            <div className="border-b border-border bg-background/40 p-3" data-testid="kb-first-sidebar">
              <div className="mb-2 flex items-center justify-between gap-2">
                <div className="inline-flex items-center gap-1.5 text-sm font-medium">
                  <BookOpen className="w-4 h-4 text-primary" />
                  {t("chat.select_kb")}
                </div>
                {selectedKbs.length > 0 && (
                  <span className="rounded-full bg-primary/10 px-2 py-0.5 text-[10px] font-medium text-primary">
                    {selectedKbs.length} {t("chat.kbs_selected")}
                  </span>
                )}
              </div>
              <div className="max-h-60 space-y-1 overflow-y-auto pr-1">
                {knowledgeBases.length === 0 ? (
                  <div className="rounded-lg border border-dashed border-border px-3 py-4 text-center text-xs text-muted-foreground">
                    {t("chat.no_kbs")}
                  </div>
                ) : (
                  knowledgeBases.map((kb) => {
                    const isSelected = selectedKbs.includes(kb.kb_id);
                    const isSelectable = isChatKnowledgeBaseAvailable(kb);
                    const resultCountLabel = getKbResultCountLabel(kb, ragMode, t);
                    const availabilityLabel = getKbAvailabilityLabel(kb, t);
                    return (
                      <button
                        key={kb.kb_id}
                        type="button"
                        onClick={() => toggleKb(kb.kb_id)}
                        disabled={!isSelectable}
                        className={cn(
                          "w-full rounded-lg border px-3 py-2 text-left text-xs transition-colors",
                          isSelected
                            ? "border-primary/40 bg-primary/10 text-primary"
                            : "border-border bg-card hover:border-primary/30 hover:bg-muted/60",
                          !isSelectable && "cursor-not-allowed opacity-60"
                        )}
                        data-testid={`kb-sidebar-option-${kb.kb_id}`}
                      >
                        <div className="flex items-center gap-2">
                          <span className={cn(
                            "flex h-4 w-4 shrink-0 items-center justify-center rounded border",
                            isSelected ? "border-primary bg-primary text-primary-foreground" : "border-border"
                          )}>
                            {isSelected && <Check className="h-3 w-3" />}
                          </span>
                          <span className="min-w-0 flex-1 truncate font-medium">{kb.name}</span>
                          {resultCountLabel && (
                            <span className="shrink-0 text-[10px] text-muted-foreground">{resultCountLabel}</span>
                          )}
                        </div>
                        {(kb.description || availabilityLabel) && (
                          <div className="mt-1 flex items-center gap-2 pl-6">
                            {kb.description && <span className="min-w-0 flex-1 truncate text-[10px] text-muted-foreground">{kb.description}</span>}
                            {availabilityLabel && <span className="shrink-0 text-[10px] text-muted-foreground">{availabilityLabel}</span>}
                          </div>
                        )}
                      </button>
                    );
                  })
                )}
              </div>
            </div>

            {sidebarTab === "conversations" && canUseConversations ? (
              <div className="flex-1 overflow-y-auto p-2 space-y-0.5 group-data-[short-drawer]/chat-viewport:flex-none group-data-[short-drawer]/chat-viewport:overflow-visible">
                {loadingConvs ? (
                  <div className="flex justify-center py-8">
                    <Loader2 className="w-5 h-5 animate-spin text-muted-foreground" />
                  </div>
                ) : conversations.length === 0 ? (
                  <div className="text-center py-8 px-4">
                    <MessageSquare className="w-10 h-10 mx-auto text-muted-foreground/30 mb-2" strokeWidth={1.2} />
                    <p className="text-sm text-muted-foreground">{t("chat.no_conversations")}</p>
                    <p className="text-xs text-muted-foreground/60 mt-1">{t("chat.no_conversations_desc")}</p>
                  </div>
                ) : (
                  conversations.map((conv) => (
                    <div
                      key={conv.id}
                      className={cn(
                        "group flex items-center gap-2 px-3 py-2.5 rounded-lg cursor-pointer transition-colors text-sm",
                        activeConvId === conv.id
                          ? "bg-primary/10 text-primary"
                          : "hover:bg-muted text-foreground"
                      )}
                      onClick={() => loadConversation(conv.id)}
                      data-testid={`conversation-${conv.id}`}
                    >
                      <MessageSquare className="w-4 h-4 shrink-0" strokeWidth={1.8} />
                      <div className="flex-1 min-w-0">
                        <span className="truncate block text-sm">{conv.title || t("chat.untitled")}</span>
                        {conv.created_at && (
                          <span className="text-[10px] text-muted-foreground">
                            {new Date(conv.created_at).toLocaleDateString()}
                          </span>
                        )}
                      </div>
                      {canUseConversations && (
                        <IconButton
                          onClick={(e) => {
                            e.stopPropagation();
                            deleteConversation(conv.id);
                          }}
                          label={t("a11y.delete_conversation", { target: conv.title || t("chat.untitled") })}
                          className="opacity-0 group-hover:opacity-100 focus-visible:opacity-100 hover:bg-destructive/10 hover:text-destructive"
                          data-testid={`button-delete-conversation-${conv.id}`}
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </IconButton>
                      )}
                    </div>
                  ))
                )}
              </div>
            ) : (
              <div className="flex-1 flex flex-col overflow-hidden">
                <div className="p-2 space-y-2 border-b border-border">
                  <div className="flex gap-1.5">
                    <div className="relative flex-1">
                      <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-muted-foreground" />
                      <input
                        type="text"
                        value={docSearch}
                        onChange={(e) => setDocSearch(e.target.value)}
                        onKeyDown={(e) => e.key === "Enter" && searchDocuments()}
                        placeholder={t("chat.search_documents")}
                        className="w-full pl-8 pr-3 py-1.5 text-xs rounded-lg border border-border bg-background focus:outline-none focus:ring-1 focus:ring-ring"
                        data-testid="input-doc-search"
                      />
                    </div>
                    <IconButton
                      onClick={searchDocuments}
                      label={t("chat.search_documents")}
                      className="bg-primary text-primary-foreground hover:bg-primary/90"
                      data-testid="button-doc-search"
                    >
                      <Search className="w-3.5 h-3.5" />
                    </IconButton>
                  </div>
                  <div className="space-y-1.5" data-testid="doc-category-filter">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[11px] font-medium text-muted-foreground">{t("knowledge.categories")}</span>
                      {selectedDocCategories.length > 0 && (
                        <button
                          type="button"
                          onClick={clearDocCategories}
                          className="inline-flex items-center gap-1 text-[11px] text-muted-foreground hover:text-foreground"
                          data-testid="button-clear-doc-categories"
                        >
                          <X className="w-3 h-3" />
                          {t("db.clear_filters")}
                        </button>
                      )}
                    </div>
                    {docCategoryOptions.length === 0 ? (
                      <p className="text-xs text-muted-foreground/70 px-1 py-1">{t("knowledge.no_categories_available")}</p>
                    ) : (
                      <div className="flex max-h-24 flex-wrap gap-1.5 overflow-y-auto pr-1">
                        {docCategoryOptions.map((category) => {
                          const selected = selectedDocCategories.includes(category);
                          return (
                            <button
                              key={category}
                              type="button"
                              onClick={() => toggleDocCategory(category)}
                              className={cn(
                                "inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs font-medium transition-colors",
                                selected
                                  ? "border-primary bg-primary text-primary-foreground"
                                  : "border-border bg-background text-muted-foreground hover:bg-muted hover:text-foreground"
                              )}
                              data-testid={`button-toggle-doc-category-${category}`}
                            >
                              {selected && <Check className="h-3 w-3" />}
                              <span className="max-w-[9rem] truncate">{category}</span>
                            </button>
                          );
                        })}
                      </div>
                    )}
                    {selectedDocCategories.length > 0 && (
                      <p className="text-[11px] text-muted-foreground px-1">
                        {selectedDocCategories.length} {t("db.selected_count")}
                      </p>
                    )}
                  </div>
                </div>
                <div className="flex-1 overflow-y-auto p-2 space-y-1">
                  {loadingDocs ? (
                    <div className="flex justify-center py-8">
                      <Loader2 className="w-5 h-5 animate-spin text-muted-foreground" />
                    </div>
                  ) : documents.length === 0 ? (
                    <div className="text-center py-8 px-4">
                      <Database className="w-10 h-10 mx-auto text-muted-foreground/30 mb-2" strokeWidth={1.2} />
                      <p className="text-sm text-muted-foreground">{t("chat.no_documents")}</p>
                      <p className="text-xs text-muted-foreground/60 mt-1">{t("chat.no_documents_desc")}</p>
                    </div>
                  ) : (
                    <>
                      <div className="text-[10px] text-muted-foreground px-2 py-1">
                        {documentPage.total} {t("chat.documents_available")}
                      </div>
                      {documents.map((doc, i) => {
                        const selectedForCompare = selectedCompareDocs.some((item) => item.file_url === doc.file_url);
                        const compareSelectionLimitReached = !selectedForCompare && selectedCompareDocs.length >= MAX_DOCUMENT_CONTEXT_SOURCES;
                        return (
                          <div
                            key={doc.file_url}
                            className="group flex items-start gap-2 px-3 py-2.5 rounded-lg hover:bg-muted cursor-pointer transition-colors"
                            role="button"
                            tabIndex={0}
                            aria-label={`${t("chat.explain_document")}: ${getChatDisplayName(doc, t("chat.document_fallback"))}`}
                            onClick={() => askAboutDocument(doc)}
                            onKeyDown={(event) => {
                              if (event.target !== event.currentTarget) return;
                              if (event.key === "Enter" || event.key === " ") {
                                event.preventDefault();
                                askAboutDocument(doc);
                              }
                            }}
                            data-testid={`document-${i}`}
                            data-file-url={doc.file_url}
                          >
                            <FileText className="w-4 h-4 shrink-0 mt-0.5 text-muted-foreground group-hover:text-primary transition-colors" strokeWidth={1.5} />
                            <div className="flex-1 min-w-0">
                              <p className="text-sm font-medium truncate group-hover:text-primary transition-colors">
                                {getChatDisplayName(doc, t("chat.document_fallback"))}
                              </p>
                            </div>
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                toggleCompareDocument(doc);
                              }}
                              className={cn(
                                "mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-md border transition-colors",
                                selectedForCompare
                                  ? "border-primary bg-primary text-primary-foreground"
                                  : compareSelectionLimitReached
                                    ? "border-border text-muted-foreground/50 cursor-not-allowed"
                                    : "border-border text-muted-foreground hover:border-primary/40 hover:text-primary"
                              )}
                              aria-label={compareSelectionLimitReached ? t("chat.compare_limit_reached") : t("chat.toggle_compare_document")}
                              aria-disabled={compareSelectionLimitReached}
                              title={compareSelectionLimitReached ? t("chat.compare_limit_reached") : t("chat.toggle_compare_document")}
                              data-testid={`button-toggle-compare-document-${i}`}
                            >
                              {selectedForCompare ? <Check className="w-3.5 h-3.5" /> : <Sparkles className="w-3.5 h-3.5" />}
                            </button>
                          </div>
                        );
                      })}
                    </>
                  )}
                </div>
                {documentPage.error && <p role="alert" className="p-2 text-xs text-red-500">{documentPage.error}</p>}
                <FilePagination {...documentPage} onOffset={documentPage.setOffset} testId="chat-document-pagination" />
                {selectedCompareDocs.length > 0 && (
                  <div className="border-t border-border bg-card/80 backdrop-blur-sm p-2 space-y-2" data-testid="compare-documents-bar">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[11px] text-muted-foreground" data-testid="compare-selected-count">
                        {t("chat.compare_selected_count").replace("{count}", String(selectedCompareDocs.length))}
                      </span>
                      <button
                        type="button"
                        onClick={() => setSelectedCompareDocs([])}
                        className="p-1 rounded-md text-muted-foreground hover:bg-muted hover:text-foreground"
                        aria-label={t("chat.clear_compare_selection")}
                        title={t("chat.clear_compare_selection")}
                        data-testid="button-clear-compare-documents"
                      >
                        <X className="w-3.5 h-3.5" />
                      </button>
                    </div>
                    <button
                      type="button"
                      onClick={compareSelectedDocuments}
                      disabled={sending || selectedCompareDocs.length < 2}
                      aria-busy={sending}
                      aria-describedby={selectedCompareDocs.length < 2 ? "compare-disabled-reason" : undefined}
                      aria-label={sending ? t("chat.compare_sending") : t("chat.compare_documents")}
                      className={cn(
                        "inline-flex w-full items-center justify-center gap-1.5 rounded-lg px-2 py-1.5 text-xs font-medium transition-colors",
                        selectedCompareDocs.length >= 2 && !sending
                          ? "bg-primary text-primary-foreground hover:bg-primary/90"
                          : "bg-muted text-muted-foreground cursor-not-allowed"
                      )}
                      data-testid="button-compare-selected-documents"
                    >
                      {sending ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Sparkles className="w-3.5 h-3.5" />}
                      {sending ? t("chat.compare_sending") : t("chat.compare_documents")}
                    </button>
                    {selectedCompareDocs.length < 2 && (
                      <p id="compare-disabled-reason" className="text-[11px] text-muted-foreground" role="status">
                        {t("chat.compare_requires_two")}
                      </p>
                    )}
                  </div>
                )}
              </div>
            )}
          </motion.div>
          </>
        )}
      </AnimatePresence>

      <div className="flex-1 flex flex-col min-h-0 min-w-0">
        {!compactChat && conversationControls}

        <div ref={chatHistory} data-testid="chat-history" className="min-h-0 flex-1 overflow-y-auto">
          {compactChat && conversationControls}
          {optionsInHistory && <div className="px-4 sm:px-6">{composerOptions}</div>}
          <div className="min-h-full px-4 sm:px-6">
            {messages.length === 0 ? (
              <div className="flex min-h-full flex-col items-center justify-center py-6 text-center">
                <motion.div
                  initial={{ opacity: 0, scale: 0.9 }}
                  animate={{ opacity: 1, scale: 1 }}
                  transition={{ duration: 0.4 }}
                  className="max-w-md"
                >
                  <div className="w-16 h-16 rounded-2xl bg-primary/10 flex items-center justify-center mx-auto mb-4">
                    <Bot className="w-8 h-8 text-primary" />
                  </div>
                  <h2 className="text-xl font-serif font-bold mb-2">{t("chat.welcome")}</h2>
                  <p className="text-sm text-muted-foreground mb-6">
                    {t("chat.welcome_desc")}
                  </p>
                  <div className="grid grid-cols-2 gap-2 text-left">
                    <button
                      onClick={() => {
                        setInput(t("chat.suggestion_1"));
                        setShowKbDropdown(false);
                        setShowModeDropdown(false);
                      }}
                      className="p-3 rounded-lg border border-border bg-card hover:border-primary/30 hover:bg-muted/50 transition-all text-xs text-muted-foreground"
                      data-testid="suggestion-1"
                    >
                      {t("chat.suggestion_1")}
                    </button>
                    <button
                      onClick={() => {
                        setInput(t("chat.suggestion_2"));
                        setShowKbDropdown(false);
                        setShowModeDropdown(false);
                      }}
                      className="p-3 rounded-lg border border-border bg-card hover:border-primary/30 hover:bg-muted/50 transition-all text-xs text-muted-foreground"
                      data-testid="suggestion-2"
                    >
                      {t("chat.suggestion_2")}
                    </button>
                  </div>
                </motion.div>
              </div>
            ) : (
              <div className={cn("space-y-4 pt-6", optionsInHistory ? "pb-1" : "pb-6")}>
                {messages.map((msg, i) => (
                  <ChatMessage key={i} message={msg} index={i} onRetry={retryFailedMessage} />
                ))}
                {sending && <TypingIndicator />}
              </div>
            )}
          </div>
          {compactChat && composerError}
        </div>

        {!compactChat && composerError}

        <div ref={composerRef} data-chat-composer className="relative shrink-0 group-data-[feedback-open=true]/support-widget:z-[60] group-data-[feedback-open=true]/support-widget:pointer-events-none group-data-[feedback-open=true]/support-widget:border-transparent group-data-[feedback-open=true]/support-widget:bg-transparent group-data-[feedback-open=true]/support-widget:backdrop-blur-none border-t border-border bg-card/80 backdrop-blur-sm px-4 sm:px-6 py-3 group-data-[short-chat]/chat-viewport:py-1">
          {!optionsInHistory && composerOptions}

          <div className="flex items-end gap-2 group-data-[feedback-open=true]/support-widget:pointer-events-auto">
            {quotaWarning && (
              <div className="w-full mb-1 px-2 py-1.5 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-600 dark:text-amber-400 text-xs flex items-center gap-1.5">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                {quotaWarning}
              </div>
            )}
            <textarea
              ref={inputRef}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              disabled={loadingConversation || conversationLoadError || clearingDocumentScope}
              onFocus={() => { setShowKbDropdown(false); setShowModeDropdown(false); setQuotaWarning(null); }}
              onKeyDown={handleKeyDown}
              placeholder={t("chat.input_placeholder")}
              rows={1}
              className="min-w-0 flex-1 resize-none rounded-xl border border-border bg-background px-4 py-2.5 text-[16px] focus:outline-none focus:ring-2 focus:ring-ring focus:border-transparent transition-shadow min-h-[42px] max-h-[120px] group-data-[short-chat]/chat-viewport:max-h-[clamp(42px,calc(var(--chat-visible-height)/3),84px)]"
              style={{ height: "auto" }}
              onInput={(e) => {
                const el = e.currentTarget;
                el.style.height = "auto";
                el.style.height = Math.min(el.scrollHeight, 120) + "px";
              }}
              data-testid="input-chat-message"
            />
            <IconButton
              type="button"
              label={t("a11y.send_message")}
              onClick={() => sendMessage()}
              disabled={!input.trim() || sending || loadingConversation || conversationLoadError || clearingDocumentScope}
              className={cn(
                "p-2.5 rounded-xl transition-colors shrink-0",
                input.trim() && !sending
                  ? "bg-primary text-primary-foreground hover:bg-primary/90"
                  : "bg-muted text-muted-foreground cursor-not-allowed"
              )}
              data-testid="button-send-message"
              data-chat-send
            >
              {sending ? (
                <Loader2 className="w-5 h-5 animate-spin" />
              ) : (
                <Send className="w-5 h-5" />
              )}
            </IconButton>
            <div data-chat-support-slot className="shrink-0 empty:hidden" />
          </div>
        </div>
      </div>
    </div>
  );

  return (
    <div ref={chatFrame} className="relative h-[calc(100vh-8rem)] -mx-4 sm:-mx-6 -my-6">
      {panel}
    </div>
  );
}
