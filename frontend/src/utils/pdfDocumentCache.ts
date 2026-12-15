import * as pdfjsLib from 'pdfjs-dist';
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url';
import type { AuraApiClient } from '../api/client';

// Configure PDF.js worker once globally for both eager pre-warming and live viewing
pdfjsLib.GlobalWorkerOptions.workerSrc = pdfWorkerUrl;

export interface CachedPageBitmap {
  canvas: HTMLCanvasElement;
  cssWidth: number;
  cssHeight: number;
}

export interface FirstPageSnapshot {
  canvas: HTMLCanvasElement;
  baseWidth: number;
  baseHeight: number;
}

interface CachedDocEntry {
  doc: pdfjsLib.PDFDocumentProxy;
  loadingTask: pdfjsLib.PDFDocumentLoadingTask;
  firstPageSnapshot: FirstPageSnapshot | null;
}

const MAX_CACHED_DOCS = 8;
const MAX_CACHED_PAGE_BITMAPS = 24;

const docCache = new Map<string, CachedDocEntry>();
const docInFlight = new Map<string, Promise<pdfjsLib.PDFDocumentProxy>>();
const snapshotInFlight = new Set<string>();
const pageBitmapCache = new Map<string, CachedPageBitmap>();

let generation = 0;

export function clearPdfCache(): void {
  generation++;
  for (const entry of docCache.values()) void entry.loadingTask.destroy().catch(() => {});
  docCache.clear();
  docInFlight.clear();
  snapshotInFlight.clear();
  pageBitmapCache.clear();
}

export function makeDocCacheKey(workspaceId: string, sourceId: string): string {
  return `${workspaceId}::${sourceId}`;
}

function touchDocLru(key: string, entry: CachedDocEntry): void {
  if (docCache.has(key)) docCache.delete(key);
  docCache.set(key, entry);
  while (docCache.size > MAX_CACHED_DOCS) {
    const oldestKey = docCache.keys().next().value;
    if (!oldestKey) break;
    const evicted = docCache.get(oldestKey);
    docCache.delete(oldestKey);
    if (evicted) {
      void evicted.loadingTask.destroy().catch(() => {});
    }
  }
}

export function getCachedPdfDocumentSync(
  workspaceId: string | null,
  sourceId: string | null,
): pdfjsLib.PDFDocumentProxy | null {
  if (!workspaceId || !sourceId) return null;
  const key = makeDocCacheKey(workspaceId, sourceId);
  const entry = docCache.get(key);
  if (!entry) return null;
  touchDocLru(key, entry);
  return entry.doc;
}

export function getCachedFirstPageSnapshotSync(
  workspaceId: string | null,
  sourceId: string | null,
): FirstPageSnapshot | null {
  if (!workspaceId || !sourceId) return null;
  const entry = docCache.get(makeDocCacheKey(workspaceId, sourceId));
  return entry?.firstPageSnapshot ?? null;
}

export function getCachedPageBitmap(key: string): CachedPageBitmap | undefined {
  const hit = pageBitmapCache.get(key);
  if (!hit) return undefined;
  pageBitmapCache.delete(key);
  pageBitmapCache.set(key, hit);
  return hit;
}

export function putCachedPageBitmap(key: string, entry: CachedPageBitmap): void {
  if (pageBitmapCache.has(key)) pageBitmapCache.delete(key);
  pageBitmapCache.set(key, entry);
  while (pageBitmapCache.size > MAX_CACHED_PAGE_BITMAPS) {
    const oldestKey = pageBitmapCache.keys().next().value;
    if (oldestKey) pageBitmapCache.delete(oldestKey);
    else break;
  }
}

export function invalidateWorkspacePdfs(workspaceId: string): void {
  const prefix = workspaceId + '::';
  for (const key of new Set([...docCache.keys(), ...docInFlight.keys()])) {
    if (key.startsWith(prefix)) invalidateCachedPdfDocument(workspaceId, key.slice(prefix.length));
  }
}

export function invalidateCachedPdfDocument(
  workspaceId: string | null,
  sourceId: string | null,
): void {
  if (!workspaceId || !sourceId) return;
  const key = makeDocCacheKey(workspaceId, sourceId);
  const entry = docCache.get(key);
  if (entry) {
    docCache.delete(key);
    void entry.loadingTask.destroy().catch(() => {});
  }
  docInFlight.delete(key);
  snapshotInFlight.delete(key);

  const prefix = `${sourceId}:`;
  for (const k of Array.from(pageBitmapCache.keys())) {
    if (k.startsWith(prefix)) {
      pageBitmapCache.delete(k);
    }
  }
}

async function renderFirstPageSnapshot(
  key: string,
  doc: pdfjsLib.PDFDocumentProxy,
): Promise<void> {
  if (typeof document === 'undefined') return;
  const existing = docCache.get(key);
  if (!existing || existing.firstPageSnapshot || snapshotInFlight.has(key)) {
    return;
  }
  snapshotInFlight.add(key);
  try {
    const page = await doc.getPage(1);
    const baseViewport = page.getViewport({ scale: 1 });
    if (baseViewport.width <= 0 || baseViewport.height <= 0) return;

    // Render at a crisp studio-ready width (~560 CSS px * DPR) so first paint is sharp on desktop & mobile
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const targetCssWidth = 560;
    const scale = targetCssWidth / baseViewport.width;
    const viewport = page.getViewport({ scale });

    const offscreen = document.createElement('canvas');
    offscreen.width = Math.max(1, Math.floor(viewport.width * dpr));
    offscreen.height = Math.max(1, Math.floor(viewport.height * dpr));
    const ctx = offscreen.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    await page.render({
      canvas: offscreen,
      canvasContext: ctx,
      viewport,
    }).promise;

    const latest = docCache.get(key);
    if (latest && latest.doc === doc) {
      latest.firstPageSnapshot = {
        canvas: offscreen,
        baseWidth: baseViewport.width,
        baseHeight: baseViewport.height,
      };
    }
  } catch {
    // Non-fatal prewarm failure; live viewer will render normally
  } finally {
    snapshotInFlight.delete(key);
  }
}

/**
 * Loads (or returns cached) PDFDocumentProxy and keeps it warm across navigation
 * and source switches so opening a space renders Page 1 immediately.
 */
export async function loadCachedPdfDocument(
  apiClient: AuraApiClient,
  workspaceId: string,
  sourceId: string,
  options?: { forceReload?: boolean; warmSnapshot?: boolean },
): Promise<pdfjsLib.PDFDocumentProxy> {
  const key = makeDocCacheKey(workspaceId, sourceId);

  if (options?.forceReload) {
    invalidateCachedPdfDocument(workspaceId, sourceId);
  }

  const cached = docCache.get(key);
  if (cached) {
    touchDocLru(key, cached);
    if (options?.warmSnapshot && !cached.firstPageSnapshot) {
      void renderFirstPageSnapshot(key, cached.doc);
    }
    return cached.doc;
  }

  const existingPromise = docInFlight.get(key);
  if (existingPromise) {
    return existingPromise;
  }

  const started = generation;
  const promise = (async () => {
    const bytes = await apiClient.getSourceFileData(workspaceId, sourceId);
    const loadingTask = pdfjsLib.getDocument({ data: bytes });
    try {
      const doc = await loadingTask.promise;
      if (started !== generation || !docInFlight.has(key)) throw new Error('PDF closed.');
      touchDocLru(key, {
        doc,
        loadingTask,
        firstPageSnapshot: null,
      });
      if (options?.warmSnapshot) {
        void renderFirstPageSnapshot(key, doc);
      }
      return doc;
    } catch (err) {
      void loadingTask.destroy().catch(() => {});
      throw err;
    }
  })();

  docInFlight.set(key, promise);
  try {
    return await promise;
  } finally {
    if (docInFlight.get(key) === promise) {
      docInFlight.delete(key);
    }
  }
}

/**
 * Eagerly spawns the PDF.js worker, parses the PDF document, and pre-renders Page 1
 * in offscreen memory while the user is still browsing SpacesHome or reading another source.
 */
export function prewarmPdfSource(
  apiClient: AuraApiClient,
  workspaceId: string,
  sourceId: string,
): void {
  if (typeof window === 'undefined') return;
  void loadCachedPdfDocument(apiClient, workspaceId, sourceId, {
    warmSnapshot: true,
  }).catch(() => {});
}
