import { useEffect, useState, useCallback, useRef } from "react";
import { useLocation } from "wouter";
import { motion } from "framer-motion";
import {
  ArrowLeft,
  Loader2,
  AlertCircle,
  FileText,
  Layers,
  Download,
  ChevronLeft,
  ChevronRight,
  ImageIcon,
  Lock,
} from "lucide-react";
import { buildFileDetailPath, sanitizeReturnPath, useRawSearchParams } from "@/lib/navigation";
import { useTranslation } from "@/components/Layout";
import { ReaderAccess } from "@/components/ReaderAccess";
import { accessError } from "@/lib/access-error";
import { useAuth } from "@/context/AuthContext";
import { useLatestRequestGuard } from "@/hooks/use-latest-request";
import { apiGet, apiGetBlob, getStoredAuthToken } from "@/lib/api";
import { IconButton } from "@/components/a11y/IconButton";
import { MarkdownContent } from "@/components/MarkdownContent";

interface FileInfo {
  url: string;
  title: string;
  original_filename: string;
  local_path: string;
  content_type: string;
  bytes: number;
}

interface ChunkItem {
  chunk_id: string;
  chunk_index: number;
  content: string;
  token_count: number;
  section_hierarchy?: string;
  chunk_set_id: string;
}

interface ChunkSetItem {
  chunk_set_id: string;
  profile_name?: string;
  chunk_count?: number;
  updated_at?: string;
}

interface PreviewData {
  file_info: FileInfo;
  markdown: { content: string; source: string; updated_at: string };
  chunk_sets: ChunkSetItem[];
  active_chunk_set_id: string;
  chunks: ChunkItem[];
}

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  let size = bytes;
  while (size >= 1024 && i < units.length - 1) { size /= 1024; i++; }
  return `${size.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

function PdfViewer({ fileUrl, errorText }: { fileUrl: string; errorText: string }) {
  const { t } = useTranslation();
  const limitText = t("access.read_limit_no_wait");
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [pdfDoc, setPdfDoc] = useState<any>(null);
  const [currentPage, setCurrentPage] = useState(1);
  const [totalPages, setTotalPages] = useState(0);
  const [pdfLoading, setPdfLoading] = useState(true);
  const [pdfError, setPdfError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function loadPdf() {
      setPdfLoading(true);
      setPdfError(null);
      try {
        const pdfjsLib = await loadPdfjsLib();
        const previewUrl = `/api/rag/files/preview/raw?file_url=${encodeURIComponent(fileUrl)}`;
        const authToken = getStoredAuthToken();
        const doc = await pdfjsLib.getDocument({
          url: previewUrl,
          httpHeaders: authToken ? { "X-Auth-Token": authToken } : {},
          withCredentials: true,
        }).promise;
        if (cancelled) return;
        setPdfDoc(doc);
        setTotalPages(doc.numPages);
        setCurrentPage(1);
      } catch (error) {
        if (!cancelled) setPdfError((error as { status?: number })?.status === 429 ? limitText : errorText);
      } finally {
        if (!cancelled) setPdfLoading(false);
      }
    }
    loadPdf();
    return () => { cancelled = true; };
  }, [errorText, fileUrl, limitText]);

  useEffect(() => {
    if (!pdfDoc || !canvasRef.current) return;
    let cancelled = false;
    async function renderPage() {
      try {
        const page = await pdfDoc.getPage(currentPage);
        if (cancelled) return;
        const canvas = canvasRef.current;
        if (!canvas) return;
        const container = canvas.parentElement;
        const containerWidth = container ? container.clientWidth - 16 : 800;
        const viewport = page.getViewport({ scale: 1 });
        const scale = containerWidth / viewport.width;
        const scaledViewport = page.getViewport({ scale });
        canvas.height = scaledViewport.height;
        canvas.width = scaledViewport.width;
        const ctx = canvas.getContext("2d");
        if (ctx) {
          await page.render({ canvasContext: ctx, viewport: scaledViewport }).promise;
        }
      } catch (error) {
        if (!cancelled) setPdfError((error as { status?: number })?.status === 429 ? limitText : errorText);
      }
    }
    renderPage();
    return () => { cancelled = true; };
  }, [pdfDoc, currentPage, errorText, limitText]);

  if (pdfLoading) return <div className="flex items-center justify-center py-16"><Loader2 className="w-6 h-6 animate-spin text-muted-foreground" /></div>;
  if (pdfError) return <div className="text-xs text-destructive py-4 text-center flex items-center justify-center gap-2"><AlertCircle className="w-4 h-4" />{pdfError}</div>;

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-center gap-3 py-2">
        <IconButton onClick={() => setCurrentPage((p) => Math.max(1, p - 1))} disabled={currentPage <= 1}
          label={t("a11y.previous_pdf_page")} className="hover:bg-muted disabled:opacity-30" data-testid="button-pdf-prev">
          <ChevronLeft className="w-4 h-4" />
        </IconButton>
        <span className="text-xs text-muted-foreground" data-testid="text-pdf-page">{currentPage} / {totalPages}</span>
        <IconButton onClick={() => setCurrentPage((p) => Math.min(totalPages, p + 1))} disabled={currentPage >= totalPages}
          label={t("a11y.next_pdf_page")} className="hover:bg-muted disabled:opacity-30" data-testid="button-pdf-next">
          <ChevronRight className="w-4 h-4" />
        </IconButton>
      </div>
      <div className="overflow-auto rounded-lg border border-border bg-white dark:bg-gray-900 p-2">
        <canvas ref={canvasRef} className="mx-auto" data-testid="canvas-pdf" />
      </div>
    </div>
  );
}

const PDFJS_SCRIPT_URL = "/vendor/pdfjs/pdf.min.js";
const PDFJS_WORKER_URL = "/vendor/pdfjs/pdf.worker.min.js";

let _pdfjsLibPromise: Promise<any> | null = null;
function loadPdfjsLib(): Promise<any> {
  if (_pdfjsLibPromise) return _pdfjsLibPromise;
  _pdfjsLibPromise = new Promise((resolve, reject) => {
    const configureAndResolve = (lib: any) => {
      lib.GlobalWorkerOptions.workerSrc = PDFJS_WORKER_URL;
      resolve(lib);
    };

    const existing = (window as any).pdfjsLib;
    if (existing) { configureAndResolve(existing); return; }

    const script = document.createElement("script");
    script.src = PDFJS_SCRIPT_URL;
    script.onload = () => {
      const lib = (window as any).pdfjsLib;
      if (lib) {
        configureAndResolve(lib);
      } else reject(new Error(`pdfjsLib not found after loading ${PDFJS_SCRIPT_URL}`));
    };
    script.onerror = () => reject(new Error(`Failed to load PDF.js from ${PDFJS_SCRIPT_URL}`));
    document.head.appendChild(script);
  }).catch((err) => {
    _pdfjsLibPromise = null;
    return Promise.reject(err);
  });
  return _pdfjsLibPromise;
}

function ImageViewer({ fileUrl, errorText }: { fileUrl: string; errorText: string }) {
  const { t } = useTranslation();
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [failure, setFailure] = useState<string>();

  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    apiGetBlob(`/api/rag/files/preview/raw?file_url=${encodeURIComponent(fileUrl)}`)
      .then((blob) => {
        const nextUrl = URL.createObjectURL(blob);
        if (cancelled) {
          URL.revokeObjectURL(nextUrl);
          return;
        }
        objectUrl = nextUrl;
        setImageUrl(nextUrl);
      })
      .catch((error) => {
        if (!cancelled) setFailure(accessError(error, t) || errorText);
      });
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [errorText, fileUrl, t]);

  return (
    <div className="overflow-auto rounded-lg border border-border bg-white dark:bg-gray-900 p-2">
      {failure ? (
        <p className="text-sm text-muted-foreground text-center py-8" role="status">{failure}</p>
      ) : imageUrl ? (
        <img src={imageUrl} alt="File preview" className="max-w-full mx-auto" data-testid="img-preview"
          onError={() => setFailure(errorText)} />
      ) : (
        <div className="flex items-center justify-center py-16"><Loader2 className="w-6 h-6 animate-spin text-muted-foreground" /></div>
      )}
    </div>
  );
}

function OriginalPane({ fileInfo, canDownload }: { fileInfo: FileInfo; canDownload: boolean }) {
  const { t } = useTranslation();
  const ct = fileInfo.content_type || "";
  const isPdf = ct.includes("pdf");
  const isImage = ct.includes("image");

  return (
    <div className="flex flex-col h-full">
      <div className="px-3.5 py-2.5 border-b border-border bg-muted/30 flex items-center gap-2">
        {isPdf ? <FileText className="w-4 h-4 text-red-500" /> : isImage ? <ImageIcon className="w-4 h-4 text-blue-500" /> : <FileText className="w-4 h-4 text-muted-foreground" />}
        <span className="text-xs font-medium truncate">{fileInfo.title || fileInfo.original_filename}</span>
        <span className="text-[10px] text-muted-foreground ml-auto">{formatBytes(fileInfo.bytes)}</span>
      </div>
      <div className="flex-1 overflow-y-auto p-3">
        {isPdf && canDownload ? (
          <PdfViewer fileUrl={fileInfo.url} errorText={t("fp.preview_error")} />
        ) : isImage && canDownload ? (
          <ImageViewer key={fileInfo.url} fileUrl={fileInfo.url} errorText={t("fp.preview_error")} />
        ) : (
          <div className="text-center py-12">
            <FileText className="w-12 h-12 mx-auto text-muted-foreground/40 mb-3" />
            <p className="text-sm text-muted-foreground mb-3">{t("fp.no_preview")}</p>
            {canDownload ? (
              <a href={`/api/download?url=${encodeURIComponent(fileInfo.url)}`} target="_blank" rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 text-sm text-primary hover:underline" data-testid="link-download-original">
                <Download className="w-4 h-4" />{t("fv.download")}
              </a>
            ) : (
              <div className="inline-flex items-center gap-1.5 text-sm text-muted-foreground">
                <Lock className="w-4 h-4" />{t("fp.download_requires_login")}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function ChunksPane({ chunks, chunkSets, activeChunkSetId, onChunkSetChange }: {
  chunks: ChunkItem[];
  chunkSets: ChunkSetItem[];
  activeChunkSetId: string;
  onChunkSetChange: (id: string) => void;
}) {
  const { t } = useTranslation();
  const [showSource, setShowSource] = useState(false);
  return (
    <div className="flex flex-col h-full">
      <div className="flex flex-wrap items-center gap-2 border-b border-border bg-muted/30 px-3.5 py-2.5">
        <Layers className="w-4 h-4 text-primary" />
        <span id="label-chunk-set" className="text-xs font-medium">{t("fp.chunks")} ({chunks.length})</span>
        <button type="button" onClick={() => setShowSource((value) => !value)}
          className="ml-auto min-h-[44px] rounded px-2 text-[11px] text-primary hover:bg-muted" data-testid="button-chunk-source">
          {showSource ? t("fp.rendered_view") : t("fp.view_source")}
        </button>
        {chunkSets.length > 1 && (<>
          <select id="select-chunk-set" aria-labelledby="label-chunk-set" value={activeChunkSetId} onChange={(e) => onChunkSetChange(e.target.value)}
            className="min-h-[48px] w-full min-w-0 max-w-full rounded border border-border bg-background px-2 py-1 text-[11px] sm:w-auto sm:max-w-[16rem]" data-testid="select-chunk-set">
            {chunkSets.map((cs) => (
              <option key={cs.chunk_set_id} value={cs.chunk_set_id}>
                {cs.profile_name || "default"} ({cs.chunk_count ?? "?"})
              </option>
            ))}
          </select>
        </>)}
      </div>
      <div className="flex-1 overflow-y-auto p-3 space-y-3">
        {chunks.length === 0 ? (
          <p className="text-xs text-muted-foreground italic text-center py-8">{t("fp.no_chunks")}</p>
        ) : (
          chunks.map((chunk) => (
            <div key={chunk.chunk_id} className="rounded-lg border border-border bg-card p-3 space-y-1.5" data-testid={`chunk-${chunk.chunk_index}`}>
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-semibold text-primary">#{chunk.chunk_index + 1}</span>
                <span className="text-[10px] text-muted-foreground">{chunk.token_count} tokens</span>
              </div>
              {chunk.section_hierarchy && (
                <p className="text-[10px] text-muted-foreground/70 truncate">{chunk.section_hierarchy}</p>
              )}
              {showSource ? (
                <pre className="max-h-[200px] max-w-full overflow-auto whitespace-pre-wrap break-words text-xs leading-relaxed [overflow-wrap:anywhere]" data-testid={`chunk-source-${chunk.chunk_index}`}>{chunk.content}</pre>
              ) : <MarkdownContent content={chunk.content} imagePlaceholder className="max-h-[200px] overflow-auto" />}
            </div>
          ))
        )}
      </div>
    </div>
  );
}

export default function FilePreview() {
  const { permissions, readerScope, isLoading } = useAuth();
  if (isLoading || readerScope === null) return null;
  if (!permissions.includes("markdown.read")) return <ReaderAccess />;
  return <PreviewReader key={readerScope} />;
}

function PreviewReader() {
  const { t } = useTranslation();
  const { permissions } = useAuth();
  const canDownload = permissions.includes("files.download");
  const [, navigate] = useLocation();
  const searchParams = useRawSearchParams();
  const fileUrl = searchParams.get("file_url") || "";
  const initialChunkSetId = searchParams.get("chunk_set_id") || "";
  const fromParam = sanitizeReturnPath(searchParams.get("from"));

  const [data, setData] = useState<PreviewData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [activeChunkSetId, setActiveChunkSetId] = useState(initialChunkSetId);
  const beginPreviewRequest = useLatestRequestGuard(fileUrl);

  const fetchPreview = useCallback(async (chunkSetId?: string) => {
    const requestIdentity = fileUrl;
    const isLatest = beginPreviewRequest(requestIdentity);
    if (!requestIdentity || !isLatest()) return;
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams({ file_url: requestIdentity });
      if (chunkSetId) params.set("chunk_set_id", chunkSetId);
      const res = await apiGet<{ data?: PreviewData } & PreviewData>(`/api/rag/files/preview?${params}`);
      const d = res.data || res;
      if (!isLatest()) return;
      setData(d);
      setActiveChunkSetId(d.active_chunk_set_id || "");
    } catch (error) {
      if (!isLatest()) return;
      setError(accessError(error, t) || t("fp.preview_error"));
    } finally {
      if (isLatest()) setLoading(false);
    }
  }, [beginPreviewRequest, fileUrl, t]);

  useEffect(() => { fetchPreview(initialChunkSetId); }, [fetchPreview, initialChunkSetId]);

  function handleChunkSetChange(id: string) {
    setActiveChunkSetId(id);
    fetchPreview(id);
  }

  function goBack() {
    navigate(fromParam || buildFileDetailPath(fileUrl));
  }

  if (!fileUrl) {
    return (
      <div className="text-center py-16">
        <AlertCircle className="w-12 h-12 mx-auto text-muted-foreground/40 mb-3" />
        <p className="text-muted-foreground">{t("fp.no_file_url")}</p>
      </div>
    );
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-32">
        <Loader2 className="w-8 h-8 animate-spin text-muted-foreground" />
      </div>
    );
  }

  if (error || !data) {
    return (
      <div className="space-y-4 py-16 text-center">
        <AlertCircle className="w-12 h-12 mx-auto text-destructive/60" />
        <p className="text-muted-foreground">{error || "Preview unavailable"}</p>
        <button onClick={goBack}
          className="inline-flex min-h-[48px] items-center text-sm text-primary hover:underline" data-testid="link-back-error">
          <ArrowLeft className="w-4 h-4 inline mr-1" />{t("fp.back_to_detail")}
        </button>
      </div>
    );
  }

  return (
    <div className="min-h-[calc(100vh-80px)] space-y-3 lg:h-[calc(100vh-80px)]">
      <motion.div initial={{ opacity: 0, y: -10 }} animate={{ opacity: 1, y: 0 }} className="flex items-center gap-3">
        <IconButton onClick={goBack} label={t("a11y.back_file_preview")} className="hover:bg-muted" data-testid="button-back-preview">
          <ArrowLeft className="w-5 h-5" />
        </IconButton>
        <h1 className="text-lg font-serif font-bold truncate" data-testid="text-preview-title">
          {data.file_info.title || data.file_info.original_filename || "File Preview"}
        </h1>
      </motion.div>

      <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.05 }}
        className="grid grid-cols-1 gap-3 lg:h-[calc(100%-52px)] lg:grid-cols-2">
        <div className="min-h-[24rem] overflow-hidden rounded-xl border border-border bg-card lg:min-h-0" data-testid="pane-original">
          <OriginalPane fileInfo={data.file_info} canDownload={canDownload} />
        </div>
        <div className="min-h-[24rem] overflow-hidden rounded-xl border border-border bg-card lg:min-h-0" data-testid="pane-chunks">
          <ChunksPane
            chunks={data.chunks}
            chunkSets={data.chunk_sets}
            activeChunkSetId={activeChunkSetId}
            onChunkSetChange={handleChunkSetChange}
          />
        </div>
      </motion.div>
    </div>
  );
}
