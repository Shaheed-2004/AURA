import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import * as pdfjsLib from 'pdfjs-dist';
import { AnimatePresence, motion } from 'motion/react';
import {
  AlertCircle,
  ChevronLeft,
  ChevronRight,
  FileSearch,
  FileText,
  Highlighter,
  Loader2,
  RotateCcw,
  X,
} from 'lucide-react';
import type { AuraApiClient } from '../api/client';
import type { ActiveCitationTarget, SourceDocument } from '../types/contracts';
import { findMatchingTextSpanIndices } from '../utils/validation';
import { stepPdfZoom } from '../utils/pdfZoom';
import {
  getCachedFirstPageSnapshotSync,
  getCachedPageBitmap,
  getCachedPdfDocumentSync,
  loadCachedPdfDocument,
  putCachedPageBitmap,
  type CachedPageBitmap,
} from '../utils/pdfDocumentCache';
import {
  GemPaperclipBack,
  GemPaperclipFront,
  type GemClipMotionState,
} from './GemPaperclip';
import { PdfFloatingZoomHud, PdfSideScrubber } from './PdfStageControls';
import { PdfPageCurlLayer, type CurlBitmap } from './PdfPageCurl';

interface PdfViewerPaneProps {
  apiClient: AuraApiClient;
  workspaceId: string | null;
  sources: SourceDocument[];
  activeSourceId: string | null;
  activePage: number;
  activeCitation: ActiveCitationTarget | null;
  theme?: 'dark' | 'light';
  onSelectSource: (sourceId: string) => void;
  onPageChange: (page: number) => void;
  onClearCitation: () => void;
}

const FIT_ZOOM = 1.0;
const MIN_ZOOM = 0.65;
const MAX_ZOOM = 3.25;
const DOUBLE_TAP_ZOOM = 1.6;
const MAX_CACHED_PAGES = 14;

const INITIAL_CLIP_STATE: GemClipMotionState = {
  tiltX: 0,
  tiltY: 0,
  tiltZ: 0,
  glintX: 0.25,
  glintY: 0.2,
  isHovered: false,
  isFlipping: false,
  isUnclipped: false,
};

interface PeelSheetSnapshot {
  id: number;
  batchId: number;
  direction: 1 | -1;
  index: number;
  totalInBatch: number;
  snapshotCanvas: HTMLCanvasElement;
  cssWidth: number;
  cssHeight: number;
}

/**
 * Lightweight zero-reencode bitmap overlay that glides a single page cleanly off
 * the stack, or fans 2–3 sheets in a choreographed staggered riffle cascade.
 */
function PeelSheetOverlay({ sheet }: { sheet: PeelSheetSnapshot }) {
  const hostRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const c = sheet.snapshotCanvas;
    c.style.width = `${sheet.cssWidth}px`;
    c.style.height = `${sheet.cssHeight}px`;
    c.style.display = 'block';
    host.innerHTML = '';
    host.appendChild(c);
  }, [sheet]);

  const forward = sheet.direction > 0;
  const isRiffle = sheet.totalInBatch > 1;
  const idx = sheet.index;

  const targetX = isRiffle
    ? forward
      ? 26 + idx * 17
      : -(24 + idx * 16)
    : forward
      ? 24
      : -22;
  const targetY = isRiffle
    ? forward
      ? -(12 + idx * 10)
      : 11 + idx * 9
    : forward
      ? -14
      : 12;
  const targetRotate = isRiffle
    ? forward
      ? -(2.1 + idx * 1.45)
      : 1.85 + idx * 1.35
    : forward
      ? -1.8
      : 1.5;
  const targetScale = isRiffle ? 0.992 - idx * 0.007 : 0.992;

  return (
    <motion.div
      aria-hidden="true"
      data-testid={isRiffle ? `pdf-riffle-sheet-${idx}` : 'pdf-peel-sheet'}
      initial={{
        opacity: 1,
        x: 0,
        y: 0,
        rotate: 0,
        scale: 1,
      }}
      animate={{
        opacity: 0,
        x: targetX,
        y: targetY,
        rotate: targetRotate,
        scale: targetScale,
      }}
      exit={{ opacity: 0 }}
      transition={{
        delay: isRiffle ? idx * 0.055 : 0,
        duration: isRiffle ? 0.23 : 0.19,
        ease: [0.22, 1, 0.36, 1],
      }}
      style={{
        transformOrigin: '10% 5%',
        zIndex: 20 - idx,
      }}
      className="pointer-events-none absolute inset-0 rounded-[5px] overflow-hidden bg-white aura-paper-front aura-pdf-sheet-tone will-change-transform"
    >
      <div ref={hostRef} className="w-full h-full" />
      <div
        className="pointer-events-none absolute inset-0"
        style={{
          background: forward
            ? `linear-gradient(135deg, rgba(255,255,255,0) 56%, rgba(15,18,26,${
                isRiffle ? 0.065 + idx * 0.015 : 0.05
              }) 100%)`
            : `linear-gradient(315deg, rgba(255,255,255,0) 56%, rgba(15,18,26,${
                isRiffle ? 0.065 + idx * 0.015 : 0.05
              }) 100%)`,
        }}
      />
    </motion.div>
  );
}

function cloneCanvasBitmap(src: HTMLCanvasElement): HTMLCanvasElement | null {
  if (src.width === 0 || src.height === 0) return null;
  const clone = document.createElement('canvas');
  clone.width = src.width;
  clone.height = src.height;
  const ctx = clone.getContext('2d');
  if (!ctx) return null;
  ctx.drawImage(src, 0, 0);
  return clone;
}

export const PdfViewerPane = memo(function PdfViewerPane({
  apiClient,
  workspaceId,
  sources,
  activeSourceId,
  activePage,
  activeCitation,
  theme = 'light',
  onSelectSource,
  onPageChange,
  onClearCitation,
}: PdfViewerPaneProps) {
  const [loadedDoc, setLoadedDoc] = useState<{
    sourceId: string;
    doc: pdfjsLib.PDFDocumentProxy;
  } | null>(() => {
    const cached = getCachedPdfDocumentSync(workspaceId, activeSourceId);
    return cached && activeSourceId ? { sourceId: activeSourceId, doc: cached } : null;
  });
  const pdfDoc =
    loadedDoc && loadedDoc.sourceId === activeSourceId ? loadedDoc.doc : null;
  const numPages = pdfDoc ? pdfDoc.numPages : 0;
  const [zoom, setZoom] = useState<number>(FIT_ZOOM);
  const [liveZoom, setLiveZoom] = useState<number>(FIT_ZOOM);
  const [hudHotZone, setHudHotZone] = useState(false);
  const [hudHovering, setHudHovering] = useState(false);
  const [hudFlash, setHudFlash] = useState(false);
  const [loadingDoc, setLoadingDoc] = useState(false);
  const [renderingPage, setRenderingPage] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [highlightCount, setHighlightCount] = useState(0);

  // Tactile Gem Paperclip & Single / Multi-Page Riffle Peel state
  const [clipMotion, setClipMotion] = useState<GemClipMotionState>(INITIAL_CLIP_STATE);
  const [peelSheets, setPeelSheets] = useState<PeelSheetSnapshot[]>([]);

  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const textLayerRef = useRef<HTMLDivElement | null>(null);
  const stageContainerRef = useRef<HTMLDivElement | null>(null);
  const viewportBoxRef = useRef<HTMLDivElement | null>(null);
  const renderTaskRef = useRef<pdfjsLib.RenderTask | null>(null);
  const textLayerTaskRef = useRef<pdfjsLib.TextLayer | null>(null);

  const prewarmInFlightRef = useRef<Set<string>>(new Set());

  const prevPageRef = useRef<number>(activePage);
  const prevSourceRef = useRef<string | null>(activeSourceId);
  const safePageRef = useRef<number>(1);
  const numPagesRef = useRef<number>(0);
  const zoomRef = useRef<number>(FIT_ZOOM);
  const liveZoomRef = useRef<number>(FIT_ZOOM);
  const stageSizeRef = useRef<{ width: number; height: number }>({ width: 0, height: 0 });
  const activeSourceIdRef = useRef<string | null>(activeSourceId);
  const isScrubbingRef = useRef<boolean>(false);
  const skipNextPeelRef = useRef<boolean>(false);

  // Crisp single-page-per-gesture wheel & trackpad state machine with macOS inertia absorption
  const wheelLockedRef = useRef<boolean>(false);
  const wheelAccumRef = useRef<number>(0);
  const wheelAccumDirRef = useRef<1 | -1>(1);
  const wheelAccumDecayTimerRef = useRef<number | null>(null);
  const wheelUnlockTimerRef = useRef<number | null>(null);
  const lastFlipTimeRef = useRef<number>(0);
  const lastFlipDirRef = useRef<1 | -1>(1);
  const lastWheelTimeRef = useRef<number>(0);
  const lastInnerScrollTimeRef = useRef<number>(0);
  const lockMinEmaRef = useRef<number>(Infinity);
  const lockEmaRef = useRef<number>(0);
  const lockRisingCountRef = useRef<number>(0);

  const flipTimerRef = useRef<number | null>(null);
  const sheetClearTimerRef = useRef<number | null>(null);
  const sheetSeqRef = useRef<number>(0);
  const zoomCommitTimerRef = useRef<number | null>(null);
  const hudFlashTimerRef = useRef<number | null>(null);

  const [stageSize, setStageSize] = useState<{ width: number; height: number }>({
    width: 0,
    height: 0,
  });

  useLayoutEffect(() => {
    const el = viewportBoxRef.current;
    if (!el) return;
    const measure = () => {
      const nextW = el.clientWidth;
      const nextH = el.clientHeight;
      setStageSize((prev) =>
        prev.width === nextW && prev.height === nextH
          ? prev
          : { width: nextW, height: nextH },
      );
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  useEffect(() => {
    return () => {
      if (flipTimerRef.current) window.clearTimeout(flipTimerRef.current);
      if (sheetClearTimerRef.current) window.clearTimeout(sheetClearTimerRef.current);
      if (wheelAccumDecayTimerRef.current) {
        window.clearTimeout(wheelAccumDecayTimerRef.current);
      }
      if (wheelUnlockTimerRef.current) {
        window.clearTimeout(wheelUnlockTimerRef.current);
      }
      if (zoomCommitTimerRef.current) {
        window.clearTimeout(zoomCommitTimerRef.current);
      }
      if (hudFlashTimerRef.current) {
        window.clearTimeout(hudFlashTimerRef.current);
      }
    };
  }, []);

  const activeSource = sources.find((s) => s.id === activeSourceId) ?? null;

  // Load PDF document when workspaceId or activeSourceId changes (uses persistent warm cache for 0ms mount)
  useEffect(() => {
    prewarmInFlightRef.current.clear();
    setPeelSheets([]);
    setClipMotion(INITIAL_CLIP_STATE);
    setZoom(FIT_ZOOM);
    setLiveZoom(FIT_ZOOM);
    zoomRef.current = FIT_ZOOM;
    liveZoomRef.current = FIT_ZOOM;

    if (!workspaceId || !activeSourceId) {
      setLoadedDoc(null);
      setLoadingDoc(false);
      setLoadError(null);
      return;
    }

    const forceReload = reloadNonce > 0;
    if (!forceReload) {
      const warmDoc = getCachedPdfDocumentSync(workspaceId, activeSourceId);
      if (warmDoc) {
        setLoadedDoc({ sourceId: activeSourceId, doc: warmDoc });
        setLoadingDoc(false);
        setLoadError(null);
        return;
      }
    }

    let cancelled = false;
    setLoadedDoc(null);
    setLoadingDoc(true);
    setLoadError(null);

    void (async () => {
      try {
        const doc = await loadCachedPdfDocument(
          apiClient,
          workspaceId,
          activeSourceId,
          { forceReload, warmSnapshot: false },
        );
        if (cancelled) return;
        setLoadedDoc({ sourceId: activeSourceId, doc });
      } catch (err) {
        if (!cancelled) {
          setLoadedDoc(null);
          setLoadError(
            err instanceof Error
              ? err.message
              : 'Unable to render this PDF document.',
          );
        }
      } finally {
        if (!cancelled) {
          setLoadingDoc(false);
        }
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [apiClient, workspaceId, activeSourceId, reloadNonce]);

  // Clamp activePage when document page count is loaded
  const safePage =
    numPages > 0 ? Math.max(1, Math.min(activePage, numPages)) : 1;

  safePageRef.current = safePage;
  numPagesRef.current = numPages;
  zoomRef.current = zoom;
  liveZoomRef.current = liveZoom;
  stageSizeRef.current = stageSize;
  activeSourceIdRef.current = activeSourceId;

  const flashZoomHud = useCallback(() => {
    setHudFlash(true);
    if (hudFlashTimerRef.current) window.clearTimeout(hudFlashTimerRef.current);
    hudFlashTimerRef.current = window.setTimeout(() => {
      setHudFlash(false);
      hudFlashTimerRef.current = null;
    }, 1550);
  }, []);

  const applyLiveZoom = useCallback(
    (nextRaw: number, immediateCommit = false) => {
      const clamped = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, nextRaw));
      const snapped = Math.abs(clamped - FIT_ZOOM) < 0.03 ? FIT_ZOOM : clamped;
      const roundedLive = Number(snapped.toFixed(3));
      liveZoomRef.current = roundedLive;
      setLiveZoom(roundedLive);

      if (snapped === FIT_ZOOM && immediateCommit) {
        if (hudFlashTimerRef.current) {
          window.clearTimeout(hudFlashTimerRef.current);
          hudFlashTimerRef.current = null;
        }
        setHudFlash(false);
        setHudHovering(false);
      } else {
        flashZoomHud();
      }

      if (zoomCommitTimerRef.current) {
        window.clearTimeout(zoomCommitTimerRef.current);
        zoomCommitTimerRef.current = null;
      }

      if (immediateCommit && snapped === FIT_ZOOM) {
        const committed = Number(snapped.toFixed(2));
        zoomRef.current = committed;
        setZoom(committed);
        liveZoomRef.current = committed;
        setLiveZoom(committed);
      } else {
        const delayMs = immediateCommit ? 200 : 160;
        zoomCommitTimerRef.current = window.setTimeout(() => {
          const finalClamped = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, liveZoomRef.current));
          const finalSnapped =
            Math.abs(finalClamped - FIT_ZOOM) < 0.035 ? FIT_ZOOM : finalClamped;
          const committed = Number(finalSnapped.toFixed(2));
          zoomRef.current = committed;
          liveZoomRef.current = committed;
          setZoom(committed);
          setLiveZoom(committed);
          zoomCommitTimerRef.current = null;
        }, delayMs);
      }
    },
    [flashZoomHud],
  );

  // Capture outgoing bitmap(s) BEFORE painting the destination page so both single
  // page turns and 2–3 page multi-sheet riffles animate with real printed pages.
  const triggerPeelCascade = useCallback((fromPage: number, toPage: number) => {
    const srcCanvas = canvasRef.current;
    if (!srcCanvas || srcCanvas.width === 0 || srcCanvas.height === 0) return;

    const cssWidth = parseFloat(srcCanvas.style.width) || srcCanvas.clientWidth;
    const cssHeight = parseFloat(srcCanvas.style.height) || srcCanvas.clientHeight;
    if (cssWidth <= 0 || cssHeight <= 0) return;

    const diff = toPage - fromPage;
    if (diff === 0) return;

    const direction: 1 | -1 = diff > 0 ? 1 : -1;
    const stepCount = Math.min(3, Math.abs(diff));
    const batchId = ++sheetSeqRef.current;

    const wBucket = Math.round(stageSizeRef.current.width / 16) * 16;
    const hBucket = Math.round(stageSizeRef.current.height / 16) * 16;
    const makeKey = (p: number) =>
      `${activeSourceIdRef.current ?? 'doc'}:${zoomRef.current.toFixed(2)}:${wBucket}x${hBucket}:${p}`;

    const sheets: PeelSheetSnapshot[] = [];

    for (let idx = 0; idx < stepCount; idx += 1) {
      const pageNum = fromPage + direction * idx;
      let snapshotCanvas: HTMLCanvasElement | null = null;
      let sWidth = cssWidth;
      let sHeight = cssHeight;

      if (idx === 0) {
        snapshotCanvas = cloneCanvasBitmap(srcCanvas);
      } else {
        const cached = getCachedPageBitmap(makeKey(pageNum));
        if (cached) {
          snapshotCanvas = cloneCanvasBitmap(cached.canvas);
          sWidth = cached.cssWidth;
          sHeight = cached.cssHeight;
        } else {
          // Graceful archival paper fallback if an intermediate page hasn't finished pre-warming
          const fallback = document.createElement('canvas');
          fallback.width = Math.max(1, Math.round(cssWidth));
          fallback.height = Math.max(1, Math.round(cssHeight));
          const fCtx = fallback.getContext('2d');
          if (fCtx) {
            fCtx.fillStyle = '#FCFBF8';
            fCtx.fillRect(0, 0, fallback.width, fallback.height);
            snapshotCanvas = fallback;
          }
        }
      }

      if (snapshotCanvas) {
        sheets.push({
          id: batchId * 10 + idx,
          batchId,
          direction,
          index: idx,
          totalInBatch: stepCount,
          snapshotCanvas,
          cssWidth: sWidth,
          cssHeight: sHeight,
        });
      }
    }

    if (sheets.length === 0) return;

    setPeelSheets(sheets);
    const totalOverlayMs = stepCount > 1 ? 265 + stepCount * 65 : 225;
    if (sheetClearTimerRef.current) window.clearTimeout(sheetClearTimerRef.current);
    sheetClearTimerRef.current = window.setTimeout(() => {
      setPeelSheets((curr) => (curr[0]?.batchId === batchId ? [] : curr));
    }, totalOverlayMs);

    const clipFlexMs = stepCount > 1 ? 210 + stepCount * 55 : 200;
    setClipMotion((prev) => ({ ...prev, isFlipping: true }));
    if (flipTimerRef.current) window.clearTimeout(flipTimerRef.current);
    flipTimerRef.current = window.setTimeout(() => {
      setClipMotion((prev) => ({ ...prev, isFlipping: false }));
    }, clipFlexMs);
  }, []);

  // Trigger single-page peel or staggered multi-page riffle whenever safePage changes within the same source
  // (skipped during active Vernier scrubbing or Kindle drag-to-peel handoff to avoid double animations)
  useEffect(() => {
    const sameSource = prevSourceRef.current === activeSourceId;
    const prevPage = prevPageRef.current;

    if (sameSource && prevPage !== safePage && numPages > 1) {
      if (skipNextPeelRef.current) {
        skipNextPeelRef.current = false;
      } else if (!isScrubbingRef.current) {
        triggerPeelCascade(prevPage, safePage);
      }
      if (viewportBoxRef.current && zoomRef.current > 1.03) {
        viewportBoxRef.current.scrollTop = 0;
      }
    }

    prevPageRef.current = safePage;
    prevSourceRef.current = activeSourceId;
  }, [safePage, activeSourceId, numPages, triggerPeelCascade]);

  // Fit-to-viewport scaling reserves the right-edge Vernier scrubber clearance at Fit
  // while letting viewportBoxRef span 100% edge-to-edge when zoomed in (zero right-side cutoff).
  const computeEffectiveScale = useCallback(
    (baseWidth: number, baseHeight: number) => {
      const stageW = stageSize.width;
      const stageH = stageSize.height;
      if (stageW <= 0 || stageH <= 0 || baseWidth <= 0 || baseHeight <= 0) {
        return zoom;
      }
      const isCompact = stageW < 460;
      const railReserve = numPages > 1 ? (isCompact ? 34 : 40) : 0;
      const horizPad = (isCompact ? 42 : 64) + railReserve;
      const vertPad = isCompact ? 48 : 64;

      const availW = Math.max(150, stageW - horizPad);
      const availH = Math.max(190, stageH - vertPad);
      const fitScale = Math.min(availW / baseWidth, availH / baseHeight);
      const clampedFit = Math.max(0.22, Math.min(2.4, fitScale));
      return Number((clampedFit * zoom).toFixed(4));
    },
    [stageSize.width, stageSize.height, zoom, numPages],
  );

  // Store cached page bitmap in shared LRU cache across mounts & source switches
  const putPageCache = useCallback((key: string, entry: CachedPageBitmap) => {
    putCachedPageBitmap(key, entry);
  }, []);

  // Render current page canvas (instant 0.2ms paint from cache when warm!) + text layer + pre-warm neighbors
  useEffect(() => {
    if (
      !pdfDoc ||
      loadingDoc ||
      loadError ||
      !canvasRef.current ||
      !textLayerRef.current
    ) {
      return;
    }

    let cancelled = false;
    setHighlightCount(0);

    if (renderTaskRef.current) {
      try {
        renderTaskRef.current.cancel();
      } catch {
        // Ignore cancel race
      }
      renderTaskRef.current = null;
    }
    if (textLayerTaskRef.current) {
      try {
        textLayerTaskRef.current.cancel();
      } catch {
        // Ignore cancel race
      }
      textLayerTaskRef.current = null;
    }

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const wBucket = Math.round(stageSize.width / 16) * 16;
    const hBucket = Math.round(stageSize.height / 16) * 16;
    const makeKey = (p: number) =>
      `${activeSourceId ?? 'doc'}:${zoom.toFixed(2)}:${wBucket}x${hBucket}:${p}`;

    const paintFromCache = (cached: CachedPageBitmap) => {
      const canvas = canvasRef.current;
      if (!canvas) return false;
      canvas.width = cached.canvas.width;
      canvas.height = cached.canvas.height;
      canvas.style.width = `${cached.cssWidth}px`;
      canvas.style.height = `${cached.cssHeight}px`;
      const ctx = canvas.getContext('2d');
      if (!ctx) return false;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(cached.canvas, 0, 0);
      return true;
    };

    const currentKey = makeKey(safePage);
    const cachedHit = getCachedPageBitmap(currentKey);
    let paintedPreview = false;
    if (cachedHit) {
      paintFromCache(cachedHit);
      setRenderingPage(false);
      paintedPreview = true;
    } else if (safePage === 1 && workspaceId && activeSourceId) {
      const snap = getCachedFirstPageSnapshotSync(workspaceId, activeSourceId);
      if (snap && canvasRef.current) {
        const effScale = computeEffectiveScale(snap.baseWidth, snap.baseHeight);
        const cssWidth = snap.baseWidth * effScale;
        const cssHeight = snap.baseHeight * effScale;
        const canvas = canvasRef.current;
        canvas.width = snap.canvas.width;
        canvas.height = snap.canvas.height;
        canvas.style.width = `${cssWidth}px`;
        canvas.style.height = `${cssHeight}px`;
        const ctx = canvas.getContext('2d');
        if (ctx) {
          ctx.setTransform(1, 0, 0, 1, 0, 0);
          ctx.clearRect(0, 0, canvas.width, canvas.height);
          ctx.drawImage(snap.canvas, 0, 0);
          setRenderingPage(false);
          paintedPreview = true;
        }
      }
    }
    if (!paintedPreview) {
      setRenderingPage(true);
    }

    void (async () => {
      try {
        const page = await pdfDoc.getPage(safePage);
        if (cancelled) return;

        const baseViewport = page.getViewport({ scale: 1 });
        const effectiveScale = computeEffectiveScale(
          baseViewport.width,
          baseViewport.height,
        );
        const viewport = page.getViewport({ scale: effectiveScale });
        const canvas = canvasRef.current;
        const textContainer = textLayerRef.current;
        if (!canvas || !textContainer) return;

        if (!cachedHit) {
          const offscreen = document.createElement('canvas');
          offscreen.width = Math.floor(viewport.width * dpr);
          offscreen.height = Math.floor(viewport.height * dpr);
          const offCtx = offscreen.getContext('2d');
          if (!offCtx) return;
          offCtx.setTransform(dpr, 0, 0, dpr, 0, 0);

          const task = page.render({
            canvas: offscreen,
            canvasContext: offCtx,
            viewport,
          });
          renderTaskRef.current = task;
          await task.promise;
          if (cancelled) return;

          const bitmap: CachedPageBitmap = {
            canvas: offscreen,
            cssWidth: viewport.width,
            cssHeight: viewport.height,
          };
          putPageCache(currentKey, bitmap);
          paintFromCache(bitmap);
          setRenderingPage(false);
        }

        // Render PDF.js TextLayer aligned over canvas
        textContainer.innerHTML = '';
        textContainer.style.width = `${viewport.width}px`;
        textContainer.style.height = `${viewport.height}px`;
        textContainer.style.setProperty('--scale-factor', String(viewport.scale));
        textContainer.style.setProperty(
          '--total-scale-factor',
          String(viewport.scale),
        );

        const textContent = await page.getTextContent();
        if (cancelled) return;

        const textLayer = new pdfjsLib.TextLayer({
          textContentSource: textContent,
          container: textContainer,
          viewport,
        });
        textLayerTaskRef.current = textLayer;
        await textLayer.render();
        if (cancelled) return;

        // Apply highlight when an embedded citation targets this source & page
        const matchesCurrentCitation =
          activeCitation &&
          activeCitation.source_id === activeSourceId &&
          activeCitation.page_start === safePage &&
          activeCitation.extraction_method === 'embedded' &&
          activeCitation.excerpt.trim().length > 0;

        if (matchesCurrentCitation) {
          const spans = Array.from(
            textContainer.querySelectorAll('span'),
          ) as HTMLElement[];
          const spanTexts = spans.map((el) => el.textContent ?? '');
          const indices = findMatchingTextSpanIndices(
            spanTexts,
            activeCitation.excerpt,
          );
          let firstHighlighted: HTMLElement | null = null;
          for (const idx of indices) {
            const el = spans[idx];
            if (el) {
              el.classList.add('aura-cited-highlight');
              if (!firstHighlighted) firstHighlighted = el;
            }
          }
          setHighlightCount(indices.length);
          if (firstHighlighted) {
            firstHighlighted.scrollIntoView({
              behavior: 'smooth',
              block: 'center',
            });
          }
        }

        // Silently pre-warm immediate neighbors at all zooms (and remaining pages up to
        // MAX_CACHED_PAGES at Fit zoom), yielding between pages so UI transitions
        // (scrubber fade, zoom HUD, zoomed page turns) stay smooth at 60fps.
        const isFitZoom = zoom <= 1.05;
        await new Promise((resolve) => window.setTimeout(resolve, 260));
        if (cancelled) return;

        const candidateOrder: number[] = isFitZoom
          ? [safePage + 1, safePage - 1, safePage + 2, safePage - 2]
          : [safePage + 1, safePage - 1];
        if (isFitZoom) {
          for (let p = 1; p <= Math.min(pdfDoc.numPages, MAX_CACHED_PAGES); p += 1) {
            if (p !== safePage && !candidateOrder.includes(p)) candidateOrder.push(p);
          }
        }
        const neighbors = candidateOrder.filter((p) => p >= 1 && p <= pdfDoc.numPages);
        for (const neighborPage of neighbors) {
          if (cancelled) break;
          const nKey = makeKey(neighborPage);
          if (
            getCachedPageBitmap(nKey) ||
            prewarmInFlightRef.current.has(nKey)
          ) {
            continue;
          }
          prewarmInFlightRef.current.add(nKey);
          try {
            const nPage = await pdfDoc.getPage(neighborPage);
            if (cancelled) break;
            const nBase = nPage.getViewport({ scale: 1 });
            const nEff = computeEffectiveScale(nBase.width, nBase.height);
            const nVp = nPage.getViewport({ scale: nEff });
            const nCanvas = document.createElement('canvas');
            nCanvas.width = Math.floor(nVp.width * dpr);
            nCanvas.height = Math.floor(nVp.height * dpr);
            const nCtx = nCanvas.getContext('2d');
            if (nCtx) {
              nCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
              await nPage.render({
                canvas: nCanvas,
                canvasContext: nCtx,
                viewport: nVp,
              }).promise;
              if (!cancelled) {
                putPageCache(nKey, {
                  canvas: nCanvas,
                  cssWidth: nVp.width,
                  cssHeight: nVp.height,
                });
              }
            }
          } catch {
            // Ignore background pre-warm interruptions
          } finally {
            prewarmInFlightRef.current.delete(nKey);
          }
          if (cancelled) break;
          await new Promise((resolve) => window.setTimeout(resolve, 60));
        }
      } catch (err) {
        if (!cancelled) {
          const name = err instanceof Error ? err.name : '';
          if (name !== 'RenderingCancelledException') {
            setLoadError(
              err instanceof Error ? err.message : 'Failed to render PDF page.',
            );
          }
          setRenderingPage(false);
        }
      }
    })();

    return () => {
      cancelled = true;
      if (renderTaskRef.current) {
        try {
          renderTaskRef.current.cancel();
        } catch {
          // Ignore cancel race
        }
        renderTaskRef.current = null;
      }
      if (textLayerTaskRef.current) {
        try {
          textLayerTaskRef.current.cancel();
        } catch {
          // Ignore cancel race
        }
        textLayerTaskRef.current = null;
      }
    };
  }, [
    pdfDoc,
    loadingDoc,
    loadError,
    safePage,
    zoom,
    stageSize.width,
    stageSize.height,
    activeCitation,
    activeSourceId,
    computeEffectiveScale,
    putPageCache,
  ]);

  // Unified native gesture engine on the PDF viewport:
  // 1) Trackpad & Ctrl/Cmd+Wheel pinch-to-zoom
  // 2) Safari WebKit gesturestart/gesturechange pinch-to-zoom
  // 3) Mobile two-finger pinch-to-zoom, single-finger swipe page turns (at Fit), & double-tap zoom
  // 4) Smooth 1-page-per-gesture wheel/trackpad scrolling with macOS inertia absorption
  useEffect(() => {
    const el = viewportBoxRef.current;
    if (!el) return;

    const resetAccum = () => {
      wheelAccumRef.current = 0;
      if (wheelAccumDecayTimerRef.current) {
        window.clearTimeout(wheelAccumDecayTimerRef.current);
        wheelAccumDecayTimerRef.current = null;
      }
    };

    const scheduleUnlock = (delayMs: number) => {
      if (wheelUnlockTimerRef.current) {
        window.clearTimeout(wheelUnlockTimerRef.current);
      }
      wheelUnlockTimerRef.current = window.setTimeout(() => {
        wheelLockedRef.current = false;
        lockMinEmaRef.current = Infinity;
        lockEmaRef.current = 0;
        lockRisingCountRef.current = 0;
        wheelUnlockTimerRef.current = null;
      }, delayMs);
    };

    const stageEl = stageContainerRef.current;

    const handleStageZoomWheel = (e: WheelEvent) => {
      if (!pdfDoc) return;
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      e.stopPropagation();

      // Normalize both fine trackpad pinch deltas (small pixel deltas) and discrete desktop mouse wheel notches
      const rawDelta =
        e.deltaMode === 1
          ? e.deltaY * 28
          : e.deltaMode === 2
            ? e.deltaY * 120
            : e.deltaY;
      const isDiscreteMouseNotch = Math.abs(rawDelta) >= 40;
      const factor = isDiscreteMouseNotch
        ? Math.exp(-Math.max(-45, Math.min(45, rawDelta)) * 0.0048)
        : Math.exp(-rawDelta * 0.0085);
      applyLiveZoom(liveZoomRef.current * factor);
    };

    const handleNativeWheel = (e: WheelEvent) => {
      if (!pdfDoc) return;

      // Handled at stage level above for Ctrl/Cmd + mouse wheel & trackpad pinch
      if (e.ctrlKey || e.metaKey) {
        return;
      }

      const total = numPagesRef.current;
      const current = safePageRef.current;
      if (total <= 1) return;
      if (Math.abs(e.deltaY) <= Math.abs(e.deltaX)) return;

      const now = performance.now();
      const dt = lastWheelTimeRef.current > 0 ? now - lastWheelTimeRef.current : Infinity;
      lastWheelTimeRef.current = now;

      const isAtFit = liveZoomRef.current <= 1.03;
      const fitsVertically = isAtFit || el.scrollHeight <= el.clientHeight + 28;
      const atBottom =
        fitsVertically || el.scrollTop + el.clientHeight >= el.scrollHeight - 4;
      const atTop = fitsVertically || el.scrollTop <= 4;

      const wantsNext = e.deltaY > 0 && atBottom && current < total;
      const wantsPrev = e.deltaY < 0 && atTop && current > 1;
      const atBoundary = (e.deltaY > 0 && atBottom) || (e.deltaY < 0 && atTop);

      if (fitsVertically || atBoundary) {
        e.preventDefault();
      }

      if (!wantsNext && !wantsPrev) {
        if (!fitsVertically && !atBoundary) {
          lastInnerScrollTimeRef.current = now;
        }
        resetAccum();
        return;
      }

      if (!fitsVertically && now - lastInnerScrollTimeRef.current < 135) {
        resetAccum();
        return;
      }

      const normalizedDelta =
        e.deltaMode === 1
          ? e.deltaY * 32
          : e.deltaMode === 2
            ? e.deltaY * 240
            : e.deltaY;
      const absDelta = Math.abs(normalizedDelta);
      if (absDelta < 0.75) return;
      const dir: 1 | -1 = normalizedDelta > 0 ? 1 : -1;

      if (wheelLockedRef.current) {
        const elapsedSinceFlip = now - lastFlipTimeRef.current;
        const isReversed = dir !== lastFlipDirRef.current && absDelta >= 10;

        if (absDelta < lockMinEmaRef.current) {
          lockMinEmaRef.current = absDelta;
        }

        const isIntentionalReversal = isReversed && elapsedSinceFlip >= 85;
        const isCleanPauseNewGesture = dt >= 90 && elapsedSinceFlip >= 150;
        const isFastReSwipe =
          dir === lastFlipDirRef.current &&
          elapsedSinceFlip >= 155 &&
          absDelta >= 24 &&
          absDelta >= Math.max(20, lockMinEmaRef.current * 2.15);

        if (!isIntentionalReversal && !isCleanPauseNewGesture && !isFastReSwipe) {
          if (absDelta >= 5) {
            scheduleUnlock(125);
          }
          return;
        }

        wheelLockedRef.current = false;
        lockMinEmaRef.current = Infinity;
        lockEmaRef.current = 0;
        lockRisingCountRef.current = 0;
        if (wheelUnlockTimerRef.current) {
          window.clearTimeout(wheelUnlockTimerRef.current);
          wheelUnlockTimerRef.current = null;
        }
        resetAccum();
      }

      if (wheelAccumRef.current !== 0 && wheelAccumDirRef.current !== dir) {
        wheelAccumRef.current = 0;
      }
      wheelAccumDirRef.current = dir;
      wheelAccumRef.current += normalizedDelta;

      if (wheelAccumDecayTimerRef.current) {
        window.clearTimeout(wheelAccumDecayTimerRef.current);
      }
      wheelAccumDecayTimerRef.current = window.setTimeout(() => {
        wheelAccumRef.current = 0;
        wheelAccumDecayTimerRef.current = null;
      }, 150);

      const FLIP_THRESHOLD = 22;
      if (Math.abs(wheelAccumRef.current) < FLIP_THRESHOLD) {
        return;
      }

      const step = e.shiftKey ? 2 : 1;
      const targetPage = Math.max(1, Math.min(total, current + dir * step));
      resetAccum();

      if (targetPage === current) {
        return;
      }

      wheelLockedRef.current = true;
      lastFlipTimeRef.current = now;
      lastFlipDirRef.current = dir;
      lockEmaRef.current = absDelta;
      lockMinEmaRef.current = absDelta;
      lockRisingCountRef.current = 0;
      scheduleUnlock(125);

      onPageChange(targetPage);
    };

    // Mobile & tablet two-finger pinch-to-zoom + single-finger swipe turns (at Fit) + double-tap toggle
    let pinchStartDist = 0;
    let pinchBaseZoom = FIT_ZOOM;
    let touchStartX = 0;
    let touchStartY = 0;
    let touchMoved = false;
    let swipeHandled = false;
    let lastTapTime = 0;
    let lastTapX = 0;
    let lastTapY = 0;

    const getTouchDist = (t1: Touch, t2: Touch) =>
      Math.hypot(t2.clientX - t1.clientX, t2.clientY - t1.clientY);

    const handleTouchStart = (e: TouchEvent) => {
      if (!pdfDoc) return;
      if (e.touches.length === 2) {
        pinchStartDist = getTouchDist(e.touches[0], e.touches[1]);
        pinchBaseZoom = liveZoomRef.current;
        touchMoved = true;
        swipeHandled = true;
      } else if (e.touches.length === 1) {
        const targetEl = e.target as HTMLElement | null;
        const onPeelCorner = Boolean(
          targetEl?.closest('[data-testid="pdf-peel-corner-next"], [data-testid="pdf-peel-corner-prev"]'),
        );
        pinchStartDist = 0;
        touchStartX = e.touches[0].clientX;
        touchStartY = e.touches[0].clientY;
        touchMoved = onPeelCorner;
        swipeHandled = onPeelCorner;
      }
    };

    const handleTouchMove = (e: TouchEvent) => {
      if (!pdfDoc) return;
      if (e.touches.length === 2 && pinchStartDist > 8) {
        e.preventDefault();
        const dist = getTouchDist(e.touches[0], e.touches[1]);
        applyLiveZoom(pinchBaseZoom * (dist / pinchStartDist));
        return;
      }
      if (e.touches.length === 1) {
        const dx = e.touches[0].clientX - touchStartX;
        const dy = e.touches[0].clientY - touchStartY;
        if (Math.hypot(dx, dy) > 10) touchMoved = true;

        // Single-finger vertical swipe turns page cleanly when page is fitted to screen
        if (
          !swipeHandled &&
          liveZoomRef.current <= 1.04 &&
          numPagesRef.current > 1 &&
          Math.abs(dy) >= 44 &&
          Math.abs(dy) > Math.abs(dx) * 1.25
        ) {
          e.preventDefault();
          swipeHandled = true;
          const dir: 1 | -1 = dy < 0 ? 1 : -1;
          const next = Math.max(
            1,
            Math.min(numPagesRef.current, safePageRef.current + dir),
          );
          if (next !== safePageRef.current) {
            onPageChange(next);
          }
        }
      }
    };

    const handleTouchEnd = (e: TouchEvent) => {
      if (!pdfDoc) return;
      if (e.touches.length < 2 && pinchStartDist > 0) {
        pinchStartDist = 0;
        applyLiveZoom(liveZoomRef.current, true);
        return;
      }
      if (e.touches.length === 0 && !touchMoved && e.changedTouches.length === 1) {
        const t = e.changedTouches[0];
        const targetEl = t.target as HTMLElement | null;
        if (targetEl?.closest('button, select, input, [data-testid="pdf-side-scrubber"]')) {
          return;
        }
        const now = performance.now();
        if (
          now - lastTapTime < 280 &&
          Math.hypot(t.clientX - lastTapX, t.clientY - lastTapY) < 28
        ) {
          lastTapTime = 0;
          const next =
            Math.abs(liveZoomRef.current - FIT_ZOOM) > 0.08
              ? FIT_ZOOM
              : DOUBLE_TAP_ZOOM;
          applyLiveZoom(next, true);
        } else {
          lastTapTime = now;
          lastTapX = t.clientX;
          lastTapY = t.clientY;
        }
      }
    };

    // Safari macOS / iPadOS trackpad pinch-to-zoom GestureEvents
    type WebKitGestureEvent = Event & { scale?: number };
    let gestureBaseZoom = FIT_ZOOM;
    const handleGestureStart = (e: Event) => {
      if (!pdfDoc) return;
      e.preventDefault();
      gestureBaseZoom = liveZoomRef.current;
    };
    const handleGestureChange = (e: Event) => {
      if (!pdfDoc) return;
      e.preventDefault();
      const scaleVal = (e as WebKitGestureEvent).scale;
      if (typeof scaleVal === 'number' && scaleVal > 0) {
        applyLiveZoom(gestureBaseZoom * scaleVal);
      }
    };
    const handleGestureEnd = (e: Event) => {
      if (!pdfDoc) return;
      e.preventDefault();
      applyLiveZoom(liveZoomRef.current, true);
    };

    stageEl?.addEventListener('wheel', handleStageZoomWheel, { passive: false });
    el.addEventListener('wheel', handleNativeWheel, { passive: false });
    el.addEventListener('touchstart', handleTouchStart, { passive: true });
    el.addEventListener('touchmove', handleTouchMove, { passive: false });
    el.addEventListener('touchend', handleTouchEnd, { passive: true });
    el.addEventListener('gesturestart', handleGestureStart, { passive: false } as AddEventListenerOptions);
    el.addEventListener('gesturechange', handleGestureChange, { passive: false } as AddEventListenerOptions);
    el.addEventListener('gestureend', handleGestureEnd, { passive: false } as AddEventListenerOptions);

    return () => {
      stageEl?.removeEventListener('wheel', handleStageZoomWheel);
      el.removeEventListener('wheel', handleNativeWheel);
      el.removeEventListener('touchstart', handleTouchStart);
      el.removeEventListener('touchmove', handleTouchMove);
      el.removeEventListener('touchend', handleTouchEnd);
      el.removeEventListener('gesturestart', handleGestureStart);
      el.removeEventListener('gesturechange', handleGestureChange);
      el.removeEventListener('gestureend', handleGestureEnd);
    };
  }, [pdfDoc, onPageChange, applyLiveZoom]);

  const handleZoomOut = useCallback(() => {
    applyLiveZoom(stepPdfZoom(liveZoomRef.current, -1), true);
  }, [applyLiveZoom]);

  const handleZoomIn = useCallback(() => {
    applyLiveZoom(stepPdfZoom(liveZoomRef.current, 1), true);
  }, [applyLiveZoom]);

  const handleResetFit = useCallback(() => {
    applyLiveZoom(FIT_ZOOM, true);
  }, [applyLiveZoom]);

  const handleStageDoubleClick = useCallback(
    (e: React.MouseEvent<HTMLDivElement>) => {
      if (!pdfDoc) return;
      const target = e.target as HTMLElement | null;
      if (
        target?.closest(
          'button, select, input, [data-testid="pdf-side-scrubber"], [data-testid="pdf-zoom-hud"]',
        )
      ) {
        return;
      }
      // Clear incidental browser word-selection from the double-click so the zoomed page renders cleanly
      // (single-drag text selection never triggers dblclick and remains fully selectable/copyable).
      window.getSelection()?.removeAllRanges();
      const next =
        liveZoomRef.current > 1.02 || Math.abs(liveZoomRef.current - FIT_ZOOM) > 0.08
          ? FIT_ZOOM
          : DOUBLE_TAP_ZOOM;
      applyLiveZoom(next, true);
    },
    [pdfDoc, applyLiveZoom],
  );

  const handleStagePointerMove = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      if (e.pointerType !== 'mouse') return;
      const rect = e.currentTarget.getBoundingClientRect();
      const nearBottom = rect.bottom - e.clientY <= 62;
      setHudHotZone((prev) => (prev === nearBottom ? prev : nearBottom));
    },
    [],
  );

  const handleStagePointerLeave = useCallback(() => {
    setHudHotZone(false);
  }, []);

  const handleScrubStart = useCallback(() => {
    isScrubbingRef.current = true;
    setPeelSheets([]);
  }, []);

  const handleScrubPage = useCallback(
    (page: number) => {
      onPageChange(page);
    },
    [onPageChange],
  );

  const handleScrubEnd = useCallback(() => {
    isScrubbingRef.current = false;
  }, []);

  // Kindle-style interactive corner drag-to-peel helpers
  const getCurrentCurlBitmap = useCallback((): CurlBitmap | null => {
    const c = canvasRef.current;
    if (!c || c.width === 0 || c.height === 0) return null;
    const cssWidth = parseFloat(c.style.width) || c.clientWidth;
    const cssHeight = parseFloat(c.style.height) || c.clientHeight;
    if (cssWidth <= 0 || cssHeight <= 0) return null;
    return { canvas: c, cssWidth, cssHeight };
  }, []);

  const requestNeighborBitmap = useCallback(
    async (pageNumber: number): Promise<CurlBitmap | null> => {
      if (!pdfDoc || pageNumber < 1 || pageNumber > pdfDoc.numPages) return null;
      const wBucket = Math.round(stageSizeRef.current.width / 16) * 16;
      const hBucket = Math.round(stageSizeRef.current.height / 16) * 16;
      const key = `${activeSourceIdRef.current ?? 'doc'}:${zoomRef.current.toFixed(2)}:${wBucket}x${hBucket}:${pageNumber}`;
      const hit = getCachedPageBitmap(key);
      if (hit) return hit;

      try {
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const page = await pdfDoc.getPage(pageNumber);
        const base = page.getViewport({ scale: 1 });
        const eff = computeEffectiveScale(base.width, base.height);
        const vp = page.getViewport({ scale: eff });
        const off = document.createElement('canvas');
        off.width = Math.floor(vp.width * dpr);
        off.height = Math.floor(vp.height * dpr);
        const ctx = off.getContext('2d');
        if (!ctx) return null;
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        await page.render({ canvas: off, canvasContext: ctx, viewport: vp }).promise;
        const entry: CachedPageBitmap = {
          canvas: off,
          cssWidth: vp.width,
          cssHeight: vp.height,
        };
        putPageCache(key, entry);
        return entry;
      } catch {
        return null;
      }
    },
    [pdfDoc, computeEffectiveScale, putPageCache],
  );

  const handleCurlStateChange = useCallback(
    (active: boolean) => {
      if (flipTimerRef.current) {
        window.clearTimeout(flipTimerRef.current);
        flipTimerRef.current = null;
      }
      setClipMotion((prev) => ({
        ...prev,
        isUnclipped: active,
        isHovered: false,
        isFlipping: false,
      }));
    },
    [],
  );

  const handleCurlCommitPage = useCallback(
    (targetPage: number, targetBitmap: CurlBitmap | null) => {
      skipNextPeelRef.current = true;
      setPeelSheets([]);
      if (targetBitmap && canvasRef.current) {
        const c = canvasRef.current;
        c.width = targetBitmap.canvas.width;
        c.height = targetBitmap.canvas.height;
        c.style.width = `${targetBitmap.cssWidth}px`;
        c.style.height = `${targetBitmap.cssHeight}px`;
        const ctx = c.getContext('2d');
        if (ctx) {
          ctx.setTransform(1, 0, 0, 1, 0, 0);
          ctx.clearRect(0, 0, c.width, c.height);
          ctx.drawImage(targetBitmap.canvas, 0, 0);
        }
      }
      onPageChange(targetPage);
    },
    [onPageChange],
  );

  const isCitationActiveOnPage =
    Boolean(activeCitation) &&
    activeCitation?.source_id === activeSourceId &&
    activeCitation?.page_start === safePage;

  const showOcrCallout =
    isCitationActiveOnPage && activeCitation?.extraction_method === 'ocr';

  const showEmbeddedCallout =
    isCitationActiveOnPage &&
    activeCitation?.extraction_method === 'embedded' &&
    Boolean(activeCitation?.excerpt);

  // Subtle realistic paper stack behind front page (0 on last page or 1-page PDFs, up to 3 when more pages remain)
  const remainingAfterCurrent = Math.max(0, numPages - safePage);
  const visibleBackLayers = Math.min(3, remainingAfterCurrent);
  const clipHoverFanBoost = clipMotion.isHovered ? 0.35 : 0;

  const isZoomedIn = liveZoom > 1.02 || zoom > 1.02;
  const isZoomed = Math.abs(liveZoom - FIT_ZOOM) > 0.025;
  const visualPinchScale = zoom > 0 ? liveZoom / zoom : 1;
  const showZoomHud =
    Boolean(pdfDoc) &&
    !loadingDoc &&
    !loadError &&
    (isZoomed || hudHotZone || hudHovering || hudFlash);

  return (
    <section
      aria-label="PDF document viewer"
      className="flex flex-col h-full min-h-0 bg-white dark:bg-[#050505] border border-black/[0.07] dark:border-white/[0.09] rounded-[22px] aura-panel overflow-hidden"
    >
      {/* Floating Studio Reader Header — exact 52px horizon aligned with Sources & Chat */}
      <div className="h-[52px] px-2.5 bg-white dark:bg-[#050505] border-b border-black/[0.06] dark:border-white/[0.08] flex items-center justify-between gap-2 shrink-0">
        {/* Source Picker (concentric 22px panel - 10px inset = 12px badge) */}
        <div className="flex items-center gap-2 min-w-0 flex-1">
          <span className="w-8 h-8 rounded-[12px] flex items-center justify-center aura-brushed-trim text-[#4B505B] dark:text-[#D6DAE2] border border-black/[0.1] dark:border-white/[0.15] shrink-0">
            <FileText className="w-3.5 h-3.5" aria-hidden="true" />
          </span>
          {sources.length > 0 ? (
            <>
              <label htmlFor="pdf-source-select" className="sr-only">
                Active PDF document
              </label>
              <select
                id="pdf-source-select"
                value={activeSourceId ?? ''}
                title={activeSource?.filename ?? undefined}
                onChange={(e) => {
                  if (e.target.value) onSelectSource(e.target.value);
                }}
                className="w-full min-w-[78px] max-w-[280px] h-8 text-xs font-medium text-[#141518] dark:text-[#E4E4E7] bg-transparent hover:bg-black/[0.04] dark:hover:bg-white/[0.06] rounded-[10px] px-2 focus:outline-none focus:bg-black/[0.04] dark:focus:bg-white/[0.06] truncate cursor-pointer transition-colors"
              >
                {sources.map((src) => (
                  <option
                    key={src.id}
                    value={src.id}
                    className="bg-white text-[#141518] dark:bg-[#0A0A0B] dark:text-[#F4F4F5]"
                  >
                    {src.filename}
                  </option>
                ))}
              </select>
            </>
          ) : (
            <span className="text-xs text-[#71717A] dark:text-[#8E92A4] truncate">
              No PDF selected
            </span>
          )}
        </div>

        {/* Concentric Recessed Page Navigation Well (h-8, r=12px outer -> r=9px buttons) */}
        <div className="h-8 flex items-center gap-0.5 bg-[#EFEDE7] dark:bg-[#09090B] border border-black/[0.06] dark:border-white/[0.09] rounded-[12px] p-[3px] shrink-0 aura-well">
          <button
            type="button"
            disabled={!pdfDoc || safePage <= 1}
            onClick={() => onPageChange(safePage - 1)}
            aria-label="Previous PDF page"
            className="w-[26px] h-[26px] flex items-center justify-center text-[#52525B] dark:text-[#A1A1AA] hover:text-[#141518] dark:hover:text-white hover:bg-white dark:hover:bg-[#1A1A1E] rounded-[9px] disabled:opacity-35 transition-all active:translate-y-[0.5px]"
          >
            <ChevronLeft className="w-3.5 h-3.5" aria-hidden="true" />
          </button>

          <span
            data-testid="pdf-page-indicator"
            className="px-2 text-[11px] font-mono font-medium text-[#27272A] dark:text-[#E4E4E7] tabular-nums whitespace-nowrap"
          >
            {numPages > 0 ? `Page ${safePage} / ${numPages}` : '— / —'}
          </span>

          <button
            type="button"
            disabled={!pdfDoc || safePage >= numPages}
            onClick={() => onPageChange(safePage + 1)}
            aria-label="Next PDF page"
            className="w-[26px] h-[26px] flex items-center justify-center text-[#52525B] dark:text-[#A1A1AA] hover:text-[#141518] dark:hover:text-white hover:bg-white dark:hover:bg-[#1A1A1E] rounded-[9px] disabled:opacity-35 transition-all active:translate-y-[0.5px]"
          >
            <ChevronRight className="w-3.5 h-3.5" aria-hidden="true" />
          </button>
        </div>
      </div>

      {/* OCR Citation Callout Banner (when extraction_method === 'ocr') */}
      <AnimatePresence initial={false}>
        {showOcrCallout && activeCitation && (
          <motion.div
            key="ocr-callout"
            initial={{ opacity: 0, y: -6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -6 }}
            transition={{ duration: 0.18 }}
            role="region"
            aria-label="Cited Excerpt (OCR)"
            className="px-4 py-3 bg-amber-50/95 dark:bg-[#231B0E] border-b border-amber-300/60 dark:border-amber-500/30 flex items-start justify-between gap-3 shrink-0"
          >
            <div className="flex items-start gap-2.5 min-w-0">
              <span className="p-1.5 rounded-lg bg-amber-500/15 text-amber-800 dark:text-amber-300 shrink-0 mt-0.5">
                <FileSearch className="w-3.5 h-3.5" aria-hidden="true" />
              </span>
              <div className="space-y-1 min-w-0">
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <span className="font-semibold text-amber-950 dark:text-amber-200">
                    Cited Excerpt (OCR)
                  </span>
                  <span className="font-mono text-[11px] text-amber-800 dark:text-amber-400/90 tabular-nums">
                    {activeCitation.source_name} · p. {activeCitation.page_start}
                  </span>
                </div>
                <p className="text-xs text-amber-950/90 dark:text-amber-100/90 leading-relaxed">
                  “{activeCitation.excerpt}”
                </p>
                <p className="text-[11px] text-amber-800/80 dark:text-amber-300/75">
                  Extracted via Tesseract OCR from a scanned page; exact text-layer
                  coordinates are unavailable on scanned images.
                </p>
              </div>
            </div>
            <button
              type="button"
              onClick={onClearCitation}
              aria-label="Dismiss OCR excerpt callout"
              className="p-1 text-amber-700 dark:text-amber-300 hover:text-amber-950 dark:hover:text-amber-100 rounded-lg transition-colors shrink-0"
            >
              <X className="w-3.5 h-3.5" aria-hidden="true" />
            </button>
          </motion.div>
        )}

        {/* Embedded Citation Highlight Banner */}
        {showEmbeddedCallout && activeCitation && (
          <motion.div
            key="embedded-callout"
            initial={{ opacity: 0, y: -6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -6 }}
            transition={{ duration: 0.18 }}
            role="region"
            aria-label="Highlighted cited excerpt"
            className="px-4 py-2.5 bg-[#E2A44D]/[0.1] dark:bg-[#E2A44D]/[0.1] border-b border-[#D4943A]/25 flex items-center justify-between gap-3 shrink-0 text-xs"
          >
            <div className="flex items-center gap-2 min-w-0">
              <Highlighter
                className="w-3.5 h-3.5 text-[#996010] dark:text-[#E2A44D] shrink-0"
                aria-hidden="true"
              />
              <span className="font-semibold text-[#7A4B0B] dark:text-[#F3CA84] whitespace-nowrap shrink-0">
                Cited excerpt · p. {activeCitation.page_start}
              </span>
              <span className="text-[#52525B] dark:text-[#D4D4D8] truncate">
                “{activeCitation.excerpt}”
              </span>
              {highlightCount > 0 && (
                <span className="hidden md:inline font-mono text-[10px] text-[#8F5B12] dark:text-[#E2A44D]/90 whitespace-nowrap shrink-0">
                  (highlighted)
                </span>
              )}
            </div>
            <button
              type="button"
              onClick={onClearCitation}
              aria-label="Clear citation highlight"
              className="p-1 text-[#8F5B12] dark:text-[#E2A44D] hover:text-[#141518] dark:hover:text-white rounded-lg transition-colors shrink-0"
            >
              <X className="w-3.5 h-3.5" aria-hidden="true" />
            </button>
          </motion.div>
        )}
      </AnimatePresence>

      {/* Architect's Drafting-Mat Reading Stage (Full-width scroll stage with overlaid Vernier Fader) */}
      <div
        ref={stageContainerRef}
        onPointerMove={handleStagePointerMove}
        onPointerLeave={handleStagePointerLeave}
        className="relative flex-1 min-h-0 aura-desk-stage overflow-hidden"
      >
        <div
          ref={viewportBoxRef}
          onDoubleClick={handleStageDoubleClick}
          className={`w-full h-full overscroll-contain flex ${
            isZoomed
              ? 'overflow-auto touch-pan-x touch-pan-y px-4 sm:px-6'
              : numPages > 1
                ? 'overflow-visible touch-none pl-5 sm:pl-8 pr-[46px] sm:pr-[54px]'
                : 'overflow-visible touch-none px-5 sm:px-8'
          } py-5 sm:py-6`}
        >
        {!activeSource ? (
          <div className="m-auto text-center max-w-xs space-y-2.5 py-12">
            <div className="w-11 h-11 rounded-[14px] bg-black/[0.04] dark:bg-white/[0.05] border border-black/[0.06] dark:border-white/[0.08] flex items-center justify-center mx-auto aura-keycap">
              <FileText
                className="w-5 h-5 text-[#A1A1AA] dark:text-[#71717A]"
                aria-hidden="true"
              />
            </div>
            <p className="text-sm font-medium text-[#141518] dark:text-[#E4E4E7]">
              No PDF document open
            </p>
            <p className="text-xs text-[#71717A] dark:text-[#8E92A4] leading-relaxed">
              Select a source from the left rail or click any citation pill to inspect
              its exact page here.
            </p>
          </div>
        ) : loadError ? (
          <div className="m-auto max-w-sm bg-white dark:bg-[#0B0B0D] border border-red-500/25 rounded-[16px] p-5 text-center space-y-3 shadow-lg">
            <AlertCircle
              className="w-6 h-6 text-red-500 mx-auto"
              aria-hidden="true"
            />
            <div className="space-y-1">
              <p className="text-sm font-semibold text-[#141518] dark:text-[#F4F4F5]">
                Could not load PDF document
              </p>
              <p className="text-xs text-[#71717A] dark:text-[#9CA3AF]">{loadError}</p>
            </div>
            <button
              type="button"
              onClick={() => setReloadNonce((n) => n + 1)}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 text-xs font-semibold text-white dark:text-black bg-[#141518] dark:bg-[#F3F4F6] hover:opacity-90 rounded-[10px] transition-opacity"
            >
              <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
              Retry
            </button>
          </div>
        ) : loadingDoc || !pdfDoc ? (
          <div className="m-auto flex flex-col items-center gap-2.5 py-12 text-[#71717A] dark:text-[#9CA3AF]">
            <Loader2
              className="w-5 h-5 animate-spin text-[#B47218] dark:text-[#E2A44D]"
              aria-hidden="true"
            />
            <p className="text-xs">Loading {activeSource.filename}…</p>
          </div>
        ) : (
          <div
            className="m-auto flex flex-col items-center will-change-transform"
            style={
              Math.abs(visualPinchScale - 1) > 0.002
                ? {
                    transform: `scale(${visualPinchScale.toFixed(4)})`,
                    transformOrigin: 'center center',
                  }
                : undefined
            }
          >
            {/* Physical Paper Stack Container (Anchored at the 3D Steel Gem Paperclip) */}
            <div data-testid="pdf-paper-stack" className="relative isolate">
              {/* Stacked Archival Sheets Behind Page 1 (Multi-Page PDFs) */}
              {visibleBackLayers >= 3 && (
                <div
                  aria-hidden="true"
                  data-testid="pdf-stack-sheet-3"
                  className="pointer-events-none absolute inset-0 rounded-[5px] bg-[#E3E0D8] dark:bg-[#D2CEC4] border border-black/[0.11] dark:border-black/40 aura-paper-stack-sheet z-[1] transition-transform duration-300 ease-out"
                  style={{
                    transformOrigin: '10% 5%',
                    transform: `translate3d(6px, 9px, 0) rotate(${(
                      1.55 + clipHoverFanBoost
                    ).toFixed(2)}deg)`,
                  }}
                />
              )}

              {visibleBackLayers >= 2 && (
                <div
                  aria-hidden="true"
                  data-testid="pdf-stack-sheet-2"
                  className="pointer-events-none absolute inset-0 rounded-[5px] bg-[#ECE9E1] dark:bg-[#E0DCD3] border border-black/[0.1] dark:border-black/35 aura-paper-stack-sheet z-[2] transition-transform duration-300 ease-out"
                  style={{
                    transformOrigin: '10% 5%',
                    transform: `translate3d(-4px, 6px, 0) rotate(${(
                      -1.15 - clipHoverFanBoost * 0.85
                    ).toFixed(2)}deg)`,
                  }}
                />
              )}

              {visibleBackLayers >= 1 && (
                <div
                  aria-hidden="true"
                  data-testid="pdf-stack-sheet-1"
                  className="pointer-events-none absolute inset-0 rounded-[5px] bg-[#F7F5F0] dark:bg-[#ECE9E2] border border-black/[0.09] dark:border-black/30 aura-paper-stack-sheet z-[3] transition-transform duration-300 ease-out"
                  style={{
                    transformOrigin: '10% 5%',
                    transform: `translate3d(3px, 4px, 0) rotate(${(
                      0.85 + clipHoverFanBoost * 0.65
                    ).toFixed(2)}deg)`,
                  }}
                />
              )}

              {/* Satin Silk Bookmark Ribbon peeking from top-right when viewing a cited page */}
              <AnimatePresence>
                {isCitationActiveOnPage && (
                  <motion.div
                    key="citation-ribbon"
                    aria-hidden="true"
                    initial={{ y: -12, opacity: 0 }}
                    animate={{ y: 0, opacity: 1 }}
                    exit={{ y: -12, opacity: 0 }}
                    transition={{ type: 'spring', stiffness: 360, damping: 28 }}
                    className="pointer-events-none absolute -top-[8px] right-[26px] z-[22] w-[14px] h-[30px]"
                  >
                    <svg viewBox="0 0 14 30" className="w-full h-full drop-shadow-sm">
                      <defs>
                        <linearGradient id="ribbon-gold" x1="0" y1="0" x2="1" y2="0">
                          <stop offset="0%" stopColor="#B87A1F" />
                          <stop offset="45%" stopColor="#EBB864" />
                          <stop offset="100%" stopColor="#9A6112" />
                        </linearGradient>
                      </defs>
                      <path
                        d="M 0 0 L 14 0 L 14 29 L 7 23.5 L 0 29 Z"
                        fill="url(#ribbon-gold)"
                      />
                      <path
                        d="M 2.5 0 L 2.5 26 M 11.5 0 L 11.5 26"
                        stroke="rgba(255,248,225,0.35)"
                        strokeWidth="0.6"
                      />
                    </svg>
                  </motion.div>
                )}
              </AnimatePresence>

              {/* Back Wire of the 3D Gem Paperclip (tucks BEHIND the active front sheet) */}
              <GemPaperclipBack motionState={clipMotion} theme={theme} />

              {/* Rock-Steady Front Paper Sheet (subtle warm paper softening in dark mode; crisp white in light mode) */}
              <div
                data-testid="pdf-sheet-surface"
                className="relative z-[10] bg-white rounded-[5px] aura-paper-front aura-pdf-sheet-tone ring-1 ring-black/[0.08] dark:ring-white/[0.12] overflow-hidden"
              >
                {/* Crisp archival paper top-edge sheen */}
                <div
                  aria-hidden="true"
                  className="pointer-events-none absolute inset-x-0 top-0 h-[1px] bg-white/95 z-20"
                />

                <canvas
                  ref={canvasRef}
                  data-testid="pdf-canvas"
                  className="block pointer-events-none select-none"
                />
                <div
                  ref={textLayerRef}
                  data-testid="pdf-text-layer"
                  className="aura-pdf-text-layer"
                />

                {renderingPage && (
                  <div className="pointer-events-none absolute top-3 right-3 z-20 px-2.5 py-1 bg-white/95 dark:bg-black/90 border border-black/10 dark:border-white/15 rounded-lg text-[11px] text-[#3F3F46] dark:text-[#D4D4D8] flex items-center gap-1.5 shadow-sm backdrop-blur-md">
                    <Loader2
                      className="w-3 h-3 animate-spin text-[#B47218] dark:text-[#E2A44D]"
                      aria-hidden="true"
                    />
                    Rendering p. {safePage}
                  </div>
                )}

                {/* Real-Time Kindle-Style Drag-to-Peel Corner Curl Layer (disabled while zoomed in) */}
                <PdfPageCurlLayer
                  safePage={safePage}
                  numPages={numPages}
                  enabled={
                    Boolean(pdfDoc) &&
                    !loadingDoc &&
                    !loadError &&
                    numPages > 1 &&
                    !isZoomedIn
                  }
                  getCurrentBitmap={getCurrentCurlBitmap}
                  requestNeighborBitmap={requestNeighborBitmap}
                  onPeelStateChange={handleCurlStateChange}
                  onCommitPage={handleCurlCommitPage}
                />
              </div>

              {/* Single-Page Peel or Choreographed Staggered Multi-Page Riffle Overlay */}
              <AnimatePresence>
                {peelSheets.map((sheet) => (
                  <PeelSheetOverlay key={sheet.id} sheet={sheet} />
                ))}
              </AnimatePresence>

              {/* Decorative 3D Front Loop of the Steel Gem Paperclip (pointer-events-none for clean text selection) */}
              <GemPaperclipFront motionState={clipMotion} theme={theme} />
            </div>
          </div>
        )}
        </div>

        {/* Zero-Clutter Ephemeral Zoom HUD (centered under the PDF page, hidden at Fit) */}
        <PdfFloatingZoomHud
          zoom={liveZoom}
          visible={showZoomHud}
          minZoom={MIN_ZOOM}
          maxZoom={MAX_ZOOM}
          onZoomOut={handleZoomOut}
          onZoomIn={handleZoomIn}
          onResetFit={handleResetFit}
          onPointerEnter={() => setHudHovering(true)}
          onPointerLeave={() => setHudHovering(false)}
        />

        {/* Overlaid Right-Edge Architectural Vernier Index Fader (fades out cleanly while zoomed in) */}
        {pdfDoc && !loadingDoc && !loadError && numPages > 1 && (
          <PdfSideScrubber
            safePage={safePage}
            numPages={numPages}
            hidden={isZoomedIn}
            onScrubStart={handleScrubStart}
            onScrubPage={handleScrubPage}
            onScrubEnd={handleScrubEnd}
          />
        )}
      </div>
    </section>
  );
});
