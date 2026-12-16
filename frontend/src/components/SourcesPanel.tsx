import { memo, useState } from 'react';
import { motion } from 'motion/react';
import {
  AlertCircle,
  CheckCircle2,
  FileText,
  Loader2,
  Lock,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  RotateCcw,
  Trash2,
} from 'lucide-react';
import type { DocType, SourceDocument, SourceStatus } from '../types/contracts';
import {
  UPLOAD_LIMITS,
  computeIngestionPercent,
  formatBytes,
  materializePdfFile,
  validatePdfUpload,
} from '../utils/validation';
import { Squircle } from './Squircle';

interface SourcesPanelProps {
  sources: SourceDocument[];
  isDemoWorkspace: boolean;
  /** null means all ready sources are included; array means explicit selection */
  selectedSourceIds: string[] | null;
  activeViewerSourceId: string | null;
  quotaUsage: { sourceCount: number; storageBytes: number };
  collapsed?: boolean;
  onToggleCollapse?: () => void;
  onToggleSelectSource: (sourceId: string) => void;
  onSelectAllReady: () => void;
  onOpenSourceInViewer: (sourceId: string) => void;
  onOpenUploadModal: () => void;
  onQuickDropUpload: (file: File, docType: DocType) => Promise<void>;
  onRetrySource: (sourceId: string) => Promise<void>;
  onDeleteSource: (sourceId: string) => Promise<void>;
  onPromptSignIn: () => void;
}

const DOC_TYPE_LABELS: Record<DocType, string> = {
  syllabus: 'Syllabus',
  notes: 'Notes',
  pyq: 'PYQ',
  other: 'Other',
};

const DOC_TYPE_ACCENT: Record<DocType, string> = {
  syllabus: '#64748B',
  notes: '#D4943A',
  pyq: '#C26D53',
  other: '#71717A',
};

/**
 * Miniature physical archival paper sheet icon (zero runtime overhead SVG)
 * with folded dog-ear corner, hairline printed lines, and subtle back-sheet depth.
 */
function ArchivalSheetIcon({
  docType,
  isViewing,
  isMultiPage,
}: {
  docType: DocType;
  isViewing: boolean;
  isMultiPage: boolean;
}) {
  const accent = DOC_TYPE_ACCENT[docType];
  return (
    <span
      aria-hidden="true"
      className={`relative mt-0.5 w-[26px] h-[31px] shrink-0 flex items-center justify-center transition-transform duration-150 ${
        isViewing ? 'scale-[1.03]' : 'opacity-85 group-hover:opacity-100'
      }`}
    >
      <svg viewBox="0 0 26 32" className="w-full h-full overflow-visible" fill="none">
        {/* Subtle stacked back sheet for multi-page documents */}
        {isMultiPage && (
          <rect
            x="4.5"
            y="3.5"
            width="19"
            height="25"
            rx="2"
            transform="rotate(4.5 14 16)"
            fill={isViewing ? '#E5E1D8' : '#32343A'}
            className={isViewing ? '' : 'fill-[#DDD9D0] dark:fill-[#222328]'}
            stroke="rgba(0,0,0,0.18)"
            strokeWidth="0.6"
          />
        )}
        {/* Main archival front sheet with folded top-right dog-ear */}
        <path
          d="M 4 2.5 H 16.5 L 22 8 V 28.5 C 22 29.3 21.3 30 20.5 30 H 4 C 3.2 30 2.5 29.3 2.5 28.5 V 4 C 2.5 3.2 3.2 2.5 4 2.5 Z"
          className={
            isViewing
              ? 'fill-[#FFFFFF] stroke-black/20 dark:stroke-white/30'
              : 'fill-[#FAF9F5] dark:fill-[#1A1B1F] stroke-black/15 dark:stroke-white/15'
          }
          strokeWidth="0.85"
        />
        {/* Folded corner triangle */}
        <path
          d="M 16.5 2.5 V 7.2 C 16.5 7.65 16.85 8 17.3 8 H 22 Z"
          className={
            isViewing
              ? 'fill-[#E6E2D9]'
              : 'fill-[#E7E4DC] dark:fill-[#2A2C33]'
          }
        />
        {/* Doc-type archival header bar */}
        <rect x="5.5" y="7" width="8.5" height="2" rx="1" fill={accent} />
        {/* Miniature printed body lines */}
        <rect
          x="5.5"
          y="12"
          width="13"
          height="1.2"
          rx="0.6"
          className={isViewing ? 'fill-black/25' : 'fill-black/18 dark:fill-white/22'}
        />
        <rect
          x="5.5"
          y="15.2"
          width="11"
          height="1.2"
          rx="0.6"
          className={isViewing ? 'fill-black/18' : 'fill-black/14 dark:fill-white/15'}
        />
        <rect
          x="5.5"
          y="18.4"
          width="12.5"
          height="1.2"
          rx="0.6"
          className={isViewing ? 'fill-black/18' : 'fill-black/14 dark:fill-white/15'}
        />
        <rect
          x="5.5"
          y="21.6"
          width="8.5"
          height="1.2"
          rx="0.6"
          className={isViewing ? 'fill-black/14' : 'fill-black/10 dark:fill-white/12'}
        />
      </svg>
    </span>
  );
}

function StatusChip({ status }: { status: SourceStatus }) {
  switch (status) {
    case 'ready':
      return (
        <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700 dark:text-emerald-400 whitespace-nowrap">
          <CheckCircle2 className="w-3 h-3" aria-hidden="true" />
          ready
        </span>
      );
    case 'pending':
    case 'parsing':
    case 'indexing':
      return (
        <span className="inline-flex items-center gap-1 text-[11px] font-medium text-amber-700 dark:text-amber-400 whitespace-nowrap">
          <Loader2 className="w-3 h-3 animate-spin" aria-hidden="true" />
          {status}
        </span>
      );
    case 'failed':
      return (
        <span className="inline-flex items-center gap-1 text-[11px] font-medium text-red-700 dark:text-red-400 whitespace-nowrap">
          <AlertCircle className="w-3 h-3" aria-hidden="true" />
          failed
        </span>
      );
    case 'deleting':
      return (
        <span className="inline-flex items-center gap-1 text-[11px] font-medium text-[#71717A] whitespace-nowrap">
          <Loader2 className="w-3 h-3 animate-spin" aria-hidden="true" />
          deleting
        </span>
      );
  }
}

export const SourcesPanel = memo(function SourcesPanel({
  sources,
  isDemoWorkspace,
  selectedSourceIds,
  activeViewerSourceId,
  quotaUsage,
  collapsed = false,
  onToggleCollapse,
  onToggleSelectSource,
  onSelectAllReady,
  onOpenSourceInViewer,
  onOpenUploadModal,
  onQuickDropUpload,
  onRetrySource,
  onDeleteSource,
  onPromptSignIn,
}: SourcesPanelProps) {
  const [dropDocType, setDropDocType] = useState<DocType>('notes');
  const [isDragging, setIsDragging] = useState(false);
  const [dropError, setDropError] = useState<string | null>(null);

  const readySources = sources.filter((s) => s.status === 'ready');
  const effectiveSelectedCount =
    selectedSourceIds === null
      ? readySources.length
      : selectedSourceIds.filter((id) => readySources.some((r) => r.id === id))
          .length;

  const allReadySelected =
    readySources.length > 0 && effectiveSelectedCount === readySources.length;

  const handleDrop = async (e: React.DragEvent) => {
    e.preventDefault();
    setIsDragging(false);
    if (isDemoWorkspace) return;
    setDropError(null);
    const file = e.dataTransfer.files?.[0];
    if (!file) return;

    const err = validatePdfUpload({
      filename: file.name,
      mimeType: file.type,
      sizeBytes: file.size,
      currentUserSourceCount: quotaUsage.sourceCount,
      currentUserStorageBytes: quotaUsage.storageBytes,
    });
    if (err) {
      setDropError(err.message);
      return;
    }

    let bufferedFile: File;
    try {
      bufferedFile = await materializePdfFile(file);
    } catch {
      setDropError(
        'Could not read the selected PDF from cloud storage. Download it to your device and try again.',
      );
      return;
    }

    const bufferedErr = validatePdfUpload({
      filename: bufferedFile.name,
      mimeType: bufferedFile.type,
      sizeBytes: bufferedFile.size,
      currentUserSourceCount: quotaUsage.sourceCount,
      currentUserStorageBytes: quotaUsage.storageBytes,
    });
    if (bufferedErr) {
      setDropError(bufferedErr.message);
      return;
    }

    try {
      await onQuickDropUpload(bufferedFile, dropDocType);
    } catch (uploadErr) {
      setDropError(
        uploadErr instanceof Error ? uploadErr.message : 'Upload failed.',
      );
    }
  };

  // Collapsed slim desktop rail (NotebookLM style)
  if (collapsed) {
    return (
      <div className="relative w-14 shrink-0 h-full">
        <Squircle
          as="aside"
          radius={22}
          surface="panel"
          aria-label="Workspace PDF sources (collapsed)"
          className="w-full h-full bg-white dark:bg-[#050505] flex flex-col items-center py-2.5 gap-2.5"
        >
        {onToggleCollapse && (
          <button
            type="button"
            onClick={onToggleCollapse}
            aria-label="Expand sources rail"
            title="Expand sources"
            className="p-2 rounded-xl text-[#71717A] hover:text-[#141518] dark:hover:text-white hover:bg-black/[0.045] dark:hover:bg-white/[0.06] transition-colors"
          >
            <PanelLeftOpen className="w-4 h-4" aria-hidden="true" />
          </button>
        )}
        {!isDemoWorkspace && (
          <button
            type="button"
            onClick={onOpenUploadModal}
            aria-label="Upload PDF"
            title="Add PDF source"
            className="p-2 rounded-xl text-[#A66A14] dark:text-[#E2A44D] bg-[#E2A44D]/12 hover:bg-[#E2A44D]/20 transition-colors"
          >
            <Plus className="w-4 h-4" aria-hidden="true" />
          </button>
        )}
        <div className="flex-1 flex flex-col items-center gap-2 overflow-y-auto pt-1">
          {sources.map((src) => {
            const active = activeViewerSourceId === src.id;
            return (
              <button
                key={src.id}
                type="button"
                onClick={() => onOpenSourceInViewer(src.id)}
                aria-label={`Open ${src.filename}`}
                title={`${src.filename} (${DOC_TYPE_LABELS[src.doc_type]})`}
                className={`p-2 rounded-xl transition-colors ${
                  active
                    ? 'bg-[#E2A44D]/18 text-[#A66A14] dark:text-[#E2A44D]'
                    : 'text-[#71717A] hover:text-[#141518] dark:hover:text-white hover:bg-black/[0.045] dark:hover:bg-white/[0.06]'
                }`}
              >
                <FileText className="w-4 h-4" aria-hidden="true" />
              </button>
            );
          })}
        </div>
        </Squircle>
      </div>
    );
  }

  return (
    <div className="relative flex flex-col h-full min-h-0">
      <Squircle
        as="aside"
        radius={22}
        surface="panel"
        highlighted={isDragging}
        aria-label="Workspace PDF sources"
        onDragOver={(e: React.DragEvent) => {
          if (isDemoWorkspace) return;
          e.preventDefault();
          if (!isDragging) setIsDragging(true);
        }}
        onDragLeave={(e: React.DragEvent) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
            setIsDragging(false);
          }
        }}
        onDrop={handleDrop}
        className={`flex flex-col flex-1 min-h-0 transition-colors ${
          isDragging
            ? 'bg-[#E2A44D]/[0.04]'
            : 'bg-white dark:bg-[#050505]'
        }`}
      >
      {/* Rail Header: exact 52px horizon aligned across all 3 studio panels */}
      <div className="h-[52px] pl-4 pr-2.5 flex items-center justify-between gap-2 border-b border-black/[0.06] dark:border-white/[0.08] shrink-0">
        <div className="flex items-center gap-2 min-w-0">
          <h2 className="text-[13px] font-semibold text-[#141518] dark:text-[#F4F4F5] tracking-tight">
            Sources
          </h2>
          <span className="font-mono text-[11px] text-[#71717A] tabular-nums">
            {sources.length}
          </span>
        </div>
        {onToggleCollapse && (
          <button
            type="button"
            onClick={onToggleCollapse}
            aria-label="Collapse sources rail"
            title="Collapse sources"
            className="hidden lg:inline-flex w-8 h-8 items-center justify-center rounded-[12px] text-[#71717A] hover:text-[#141518] dark:hover:text-white hover:bg-black/[0.045] dark:hover:bg-white/[0.06] transition-colors"
          >
            <PanelLeftClose className="w-4 h-4" aria-hidden="true" />
          </button>
        )}
      </div>

      {/* Primary Add Source Action / Read-Only Notice (unified 12px horizontal rail inset) */}
      <div className="p-3 space-y-2.5 shrink-0">
        {isDemoWorkspace ? (
          <div className="relative">
            <Squircle
              as="div"
              radius={12}
              surface="card"
              className="p-3 bg-[#F8F7F4] dark:bg-[#0B0B0D] space-y-2"
            >
              <div className="flex items-center gap-2 text-xs font-medium text-[#3F3F46] dark:text-[#D4D4D8]">
                <Lock className="w-3.5 h-3.5 text-[#71717A] shrink-0" aria-hidden="true" />
                <span>Read-only demo notebook</span>
              </div>
              <p className="text-[11px] text-[#71717A] dark:text-[#8E92A4] leading-relaxed">
                Sign in to upload your own PDFs (up to 40 MB · 500p · 40 OCR pages).
              </p>
              <div className="relative pt-0.5">
                <Squircle
                  as="button"
                  radius={9}
                  surface="keycap"
                  type="button"
                  onClick={onPromptSignIn}
                  aria-label="Sign in to upload PDFs"
                  className="w-full py-1.5 px-3 text-xs font-medium text-[#141518] dark:text-[#F4F4F5] bg-white dark:bg-[#141417] hover:bg-black/[0.03] dark:hover:bg-[#1B1B1F] active:translate-y-[0.5px] transition-all"
                >
                  Sign in to add sources
                </Squircle>
              </div>
            </Squircle>
          </div>
        ) : (
          <div className="space-y-2">
            <div className="relative">
              <Squircle
                as="button"
                radius={12}
                surface="keycap"
                type="button"
                onClick={onOpenUploadModal}
                className="w-full py-2.5 px-3.5 bg-white dark:bg-[#111114] hover:bg-[#FAF7F0] dark:hover:bg-[#161518] text-xs font-semibold text-[#141518] dark:text-[#F4F4F5] inline-flex items-center justify-center gap-2 active:translate-y-[0.5px] transition-all"
              >
                <Plus className="w-4 h-4 text-[#A66A14] dark:text-[#E2A44D]" aria-hidden="true" />
                Upload PDF
              </Squircle>
            </div>

            <div className="flex items-center justify-between gap-2 px-0.5 text-[11px] text-[#71717A] dark:text-[#8E92A4]">
              <span>Drop PDF anywhere · tag as</span>
              <label htmlFor="quick-doc-type" className="sr-only">
                Default document type for dropped PDF
              </label>
              <select
                id="quick-doc-type"
                value={dropDocType}
                onChange={(e) => setDropDocType(e.target.value as DocType)}
                className="px-1.5 py-0.5 text-[11px] font-medium bg-transparent border border-black/[0.08] dark:border-white/[0.12] rounded-md text-[#27272A] dark:text-[#D4D4D8] focus:outline-none focus:border-[#D4943A]"
              >
                <option value="syllabus" className="dark:bg-[#0A0A0B]">syllabus</option>
                <option value="notes" className="dark:bg-[#0A0A0B]">notes</option>
                <option value="pyq" className="dark:bg-[#0A0A0B]">pyq</option>
                <option value="other" className="dark:bg-[#0A0A0B]">other</option>
              </select>
            </div>
          </div>
        )}

        {dropError && (
          <div className="relative">
            <Squircle
              radius={13}
              surface="danger"
              role="alert"
              className="p-2.5 bg-red-500/10 text-[11px] text-red-700 dark:text-red-300 space-y-1"
            >
              <div className="flex items-start gap-1.5">
                <AlertCircle className="w-3.5 h-3.5 shrink-0 mt-0.5" aria-hidden="true" />
                <span>{dropError}</span>
              </div>
              <button
                type="button"
                onClick={() => setDropError(null)}
                className="text-[11px] font-medium underline"
              >
                Dismiss
              </button>
            </Squircle>
          </div>
        )}
      </div>

      {/* Select All Row */}
      {readySources.length > 0 && (
        <div className="px-3.5 pb-2 flex items-center justify-between text-[11px] text-[#71717A] dark:text-[#8E92A4] shrink-0">
          <button
            type="button"
            onClick={onSelectAllReady}
            className="hover:text-[#141518] dark:hover:text-white transition-colors tabular-nums"
          >
            {allReadySelected
              ? `All ${readySources.length} active for Q&A`
              : `${effectiveSelectedCount} of ${readySources.length} active · Select all`}
          </button>
        </div>
      )}

      {/* Scrollable Sources List (exact 12px horizontal rail inset matching notice card) */}
      <div className="flex-1 overflow-y-auto px-3 pb-3 space-y-1.5 min-h-0">
        {sources.length === 0 ? (
          <div className="py-10 px-4 text-center space-y-2">
            <FileText
              className="w-6 h-6 text-[#A1A1AA] dark:text-[#3F4354] mx-auto"
              aria-hidden="true"
            />
            <p className="text-xs text-[#71717A] dark:text-[#8E92A4]">
              No PDF sources yet.
            </p>
          </div>
        ) : (
          sources.map((source) => {
            const isReady = source.status === 'ready';
            const isChecked =
              isReady &&
              (selectedSourceIds === null ||
                selectedSourceIds.includes(source.id));
            const isViewing = activeViewerSourceId === source.id;
            const isInProgress =
              source.status === 'pending' ||
              source.status === 'parsing' ||
              source.status === 'indexing';
            const progressPct = computeIngestionPercent(
              source.processed_pages,
              source.total_pages,
              source.status,
            );

            return (
              <div
                key={source.id}
                className={`relative group rounded-[12px] px-3 py-2.5 transition-colors ${
                  isViewing
                    ? ''
                    : 'hover:bg-black/[0.03] dark:hover:bg-white/[0.035]'
                }`}
              >
                {isViewing && (
                  <motion.div
                    layoutId="active-source-surface"
                    transition={{ type: 'spring', stiffness: 460, damping: 36 }}
                    aria-hidden="true"
                    className="pointer-events-none absolute inset-0"
                  >
                    <Squircle
                      radius={12}
                      surface="keycap"
                      className="w-full h-full bg-[#F4F3EF] dark:bg-[#131316]"
                    />
                  </motion.div>
                )}
                <div className="relative z-10 flex items-start gap-2.5">
                  <button
                    type="button"
                    onClick={() => onOpenSourceInViewer(source.id)}
                    className="flex items-start gap-2.5 min-w-0 flex-1 text-left"
                    title={`Open ${source.filename} in PDF viewer`}
                  >
                    <ArchivalSheetIcon
                      docType={source.doc_type}
                      isViewing={isViewing}
                      isMultiPage={(source.total_pages ?? 1) > 1}
                    />
                    <div className="min-w-0 flex-1 space-y-0.5">
                      <div
                        className={`text-xs truncate ${
                          isViewing
                            ? 'font-semibold text-[#141518] dark:text-[#FAFAFA]'
                            : 'font-medium text-[#27272A] dark:text-[#E4E4E7]'
                        }`}
                      >
                        {source.filename}
                      </div>
                      <div className="flex items-center flex-wrap gap-1.5 text-[11px] text-[#71717A] dark:text-[#8E92A4]">
                        <span>{DOC_TYPE_LABELS[source.doc_type]}</span>
                        <span aria-hidden="true">·</span>
                        <span className="font-mono tabular-nums">
                          {source.total_pages ? `${source.total_pages}p` : '—'}
                        </span>
                        <span aria-hidden="true">·</span>
                        <StatusChip status={source.status} />
                      </div>
                      {isReady && (source.extraction_summary.ocr_pages ?? 0) > 0 && (
                        <div className="text-[10px] text-[#8F5B12] dark:text-[#E2A44D]/80 tabular-nums">
                          {source.extraction_summary.embedded_pages ?? 0} embedded ·{' '}
                          {source.extraction_summary.ocr_pages} OCR
                        </div>
                      )}
                    </div>
                  </button>

                  <div className="flex items-center gap-1 pt-1 shrink-0">
                    <input
                      type="checkbox"
                      checked={isChecked}
                      disabled={!isReady}
                      onChange={() => onToggleSelectSource(source.id)}
                      aria-label={`Include ${source.filename} in Q&A`}
                      className="h-3.5 w-3.5 rounded accent-[#D4943A] border-black/20 dark:border-white/20 disabled:opacity-35 cursor-pointer"
                    />
                  </div>
                </div>

                {/* Live page ingestion bar */}
                {isInProgress && (
                  <div className="relative z-10 mt-2 flex items-center gap-2 pl-8">
                    <div className="flex-1 h-1.5 bg-[#E6E4DD] dark:bg-[#0D0D10] rounded-full overflow-hidden aura-gauge-track">
                      <div
                        className="h-full bg-gradient-to-r from-[#D4943A] to-[#F0BE6D] rounded-full transition-all duration-300"
                        style={{ width: `${progressPct}%` }}
                      />
                    </div>
                    <span className="text-[10px] font-mono text-[#71717A] tabular-nums whitespace-nowrap">
                      {source.processed_pages}/{source.total_pages ?? '?'}
                    </span>
                  </div>
                )}

                {/* Error & Action Row for owned sources */}
                {source.status === 'failed' && source.error_message && (
                  <p className="relative z-10 mt-1.5 pl-8 text-[11px] text-red-600 dark:text-red-400 leading-snug">
                    {source.error_message}
                  </p>
                )}

                {!isDemoWorkspace && source.status !== 'deleting' && (
                  <div className="relative z-10 mt-1.5 pl-8 flex items-center gap-2 opacity-80 group-hover:opacity-100">
                    {source.status === 'failed' && source.retryable && (
                      <button
                        type="button"
                        onClick={() => void onRetrySource(source.id)}
                        aria-label={`Retry ingestion for ${source.filename}`}
                        className="inline-flex items-center gap-1 text-[11px] font-medium text-[#A66A14] dark:text-[#E2A44D] hover:underline"
                      >
                        <RotateCcw className="w-3 h-3" aria-hidden="true" />
                        Retry
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => void onDeleteSource(source.id)}
                      aria-label={`Delete source ${source.filename}`}
                      className="inline-flex items-center gap-1 text-[11px] text-[#71717A] hover:text-red-500 transition-colors"
                    >
                      <Trash2 className="w-3 h-3" aria-hidden="true" />
                      Remove
                    </button>
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>

      {/* Quiet Quota Footer for Authenticated Users */}
      {!isDemoWorkspace && (
        <div className="px-4 py-3 border-t border-black/[0.05] dark:border-white/[0.06] space-y-1.5 shrink-0">
          <div className="flex items-center justify-between text-[11px] text-[#71717A] dark:text-[#8E92A4] tabular-nums">
            <span>
              {quotaUsage.sourceCount}/{UPLOAD_LIMITS.MAX_USER_SOURCES} sources
            </span>
            <span>
              {formatBytes(quotaUsage.storageBytes)}/{UPLOAD_LIMITS.MAX_USER_STORAGE_MB} MB
            </span>
          </div>
          <div className="h-1.5 bg-[#E6E4DD] dark:bg-[#0D0D10] rounded-full overflow-hidden aura-gauge-track">
            <div
              className="h-full bg-gradient-to-r from-[#D4943A] to-[#F0BE6D] rounded-full transition-all"
              style={{
                width: `${Math.min(
                  100,
                  Math.max(
                    3,
                    Math.round(
                      (quotaUsage.sourceCount / UPLOAD_LIMITS.MAX_USER_SOURCES) * 100,
                    ),
                  ),
                )}%`,
              }}
            />
          </div>
        </div>
      )}
      </Squircle>
    </div>
  );
});
