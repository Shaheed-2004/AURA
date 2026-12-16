import type {
  QuestionSseEvent,
  SourceDocument,
} from '../types/contracts';

/** Configured limits from CONTRACTS.md Section 5 */
export const UPLOAD_LIMITS = {
  MAX_UPLOAD_MB: 40,
  MAX_UPLOAD_BYTES: 40 * 1024 * 1024,
  MAX_PDF_PAGES: 500,
  MAX_OCR_PAGES: 40,
  MAX_USER_STORAGE_MB: 100,
  MAX_USER_STORAGE_BYTES: 100 * 1024 * 1024,
  MAX_USER_SOURCES: 10,
} as const;

export const OCR_PAGE_LIMIT_RECOVERY_MESSAGE =
  'This PDF has more scanned pages than this free demo can process. Upload chapters separately or provide a searchable PDF.';

export interface UploadValidationInput {
  filename: string;
  mimeType: string;
  sizeBytes: number;
  pageCount?: number | null;
  ocrPageCount?: number | null;
  currentUserSourceCount: number;
  currentUserStorageBytes: number;
}

export interface UploadValidationError {
  code:
    | 'INVALID_FILE_TYPE'
    | 'FILE_TOO_LARGE'
    | 'PDF_PAGE_LIMIT_EXCEEDED'
    | 'OCR_PAGE_LIMIT_EXCEEDED'
    | 'USER_SOURCE_QUOTA_EXCEEDED'
    | 'USER_STORAGE_QUOTA_EXCEEDED';
  message: string;
}

const ALLOWED_PDF_MIME_TYPES = new Set([
  '',
  'application/pdf',
  'application/x-pdf',
  'application/octet-stream',
]);

export function validatePdfUpload(
  input: UploadValidationInput,
): UploadValidationError | null {
  const lowerName = input.filename.trim().toLowerCase();
  const normalizedMime = input.mimeType.split(';')[0].trim().toLowerCase();
  const isPdfMime = ALLOWED_PDF_MIME_TYPES.has(normalizedMime);
  if (!lowerName.endsWith('.pdf') || !isPdfMime) {
    return {
      code: 'INVALID_FILE_TYPE',
      message: 'Only PDF documents (.pdf) are supported.',
    };
  }

  if (input.sizeBytes <= 0) {
    return {
      code: 'INVALID_FILE_TYPE',
      message: 'The selected PDF file appears to be empty.',
    };
  }

  if (input.sizeBytes > UPLOAD_LIMITS.MAX_UPLOAD_BYTES) {
    return {
      code: 'FILE_TOO_LARGE',
      message: `File exceeds the ${UPLOAD_LIMITS.MAX_UPLOAD_MB} MB upload limit (${formatBytes(input.sizeBytes)}). Split the document into smaller chapters and try again.`,
    };
  }

  if (input.currentUserSourceCount >= UPLOAD_LIMITS.MAX_USER_SOURCES) {
    return {
      code: 'USER_SOURCE_QUOTA_EXCEEDED',
      message: `Active source quota reached (${UPLOAD_LIMITS.MAX_USER_SOURCES} sources max per account). Delete an existing source before uploading another.`,
    };
  }

  if (
    input.currentUserStorageBytes + input.sizeBytes >
    UPLOAD_LIMITS.MAX_USER_STORAGE_BYTES
  ) {
    return {
      code: 'USER_STORAGE_QUOTA_EXCEEDED',
      message: `Uploading this file would exceed your ${UPLOAD_LIMITS.MAX_USER_STORAGE_MB} MB account storage quota (${formatBytes(input.currentUserStorageBytes)} currently used).`,
    };
  }

  if (
    typeof input.pageCount === 'number' &&
    input.pageCount > UPLOAD_LIMITS.MAX_PDF_PAGES
  ) {
    return {
      code: 'PDF_PAGE_LIMIT_EXCEEDED',
      message: `This PDF has ${input.pageCount} pages, exceeding the ${UPLOAD_LIMITS.MAX_PDF_PAGES}-page limit. Upload chapters separately.`,
    };
  }

  if (
    typeof input.ocrPageCount === 'number' &&
    input.ocrPageCount > UPLOAD_LIMITS.MAX_OCR_PAGES
  ) {
    return {
      code: 'OCR_PAGE_LIMIT_EXCEEDED',
      message: OCR_PAGE_LIMIT_RECOVERY_MESSAGE,
    };
  }

  return null;
}

/**
 * Validates selected_source_ids against ready sources in the active workspace.
 * Empty/omitted selection means all ready sources in the workspace.
 */
export function resolveSelectedReadySources(
  sources: SourceDocument[],
  selectedSourceIds?: string[],
): { valid: true; sources: SourceDocument[] } | { valid: false; code: 'INVALID_SOURCE_SELECTION'; message: string } {
  const readySources = sources.filter((s) => s.status === 'ready');
  if (!selectedSourceIds || selectedSourceIds.length === 0) {
    return { valid: true, sources: readySources };
  }
  const sourceById = new Map(sources.map((s) => [s.id, s]));
  const resolved: SourceDocument[] = [];
  for (const id of selectedSourceIds) {
    const match = sourceById.get(id);
    if (!match || match.status !== 'ready') {
      return {
        valid: false,
        code: 'INVALID_SOURCE_SELECTION',
        message: 'One or more selected sources are unavailable or not yet ready.',
      };
    }
    resolved.push(match);
  }
  return { valid: true, sources: resolved };
}

/**
 * Parses an incremental UTF-8 SSE chunk buffer into typed QuestionSseEvent frames.
 */
export function parseSseBuffer(buffer: string): {
  events: QuestionSseEvent[];
  remainder: string;
} {
  const normalized = buffer.replace(/\r\n/g, '\n');
  const blocks = normalized.split('\n\n');
  const remainder = blocks.pop() ?? '';
  const events: QuestionSseEvent[] = [];

  for (const block of blocks) {
    const trimmed = block.trim();
    if (!trimmed) continue;
    let eventName = '';
    const dataLines: string[] = [];

    for (const line of trimmed.split('\n')) {
      if (line.startsWith(':')) continue;
      if (line.startsWith('event:')) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trimStart());
      }
    }

    if (!eventName || dataLines.length === 0) continue;
    try {
      const parsed = JSON.parse(dataLines.join('\n'));
      events.push({ event: eventName, data: parsed } as QuestionSseEvent);
    } catch {
      // Ignore malformed JSON frames safely
    }
  }

  return { events, remainder };
}

/**
 * Computes which text-layer span indices match a cited excerpt on a PDF page.
 * Handles whitespace normalization and fuzzy multi-span contiguous matching.
 */
export function findMatchingTextSpanIndices(
  spanTexts: string[],
  excerpt: string,
): number[] {
  const norm = (s: string) =>
    s
      .toLowerCase()
      .replace(/[^\p{L}\p{N}\s]+/gu, ' ')
      .replace(/\s+/g, ' ')
      .trim();

  const target = norm(excerpt);
  if (!target || spanTexts.length === 0) return [];

  // Build normalized concatenated page string with span index ranges
  const ranges: Array<{ idx: number; start: number; end: number }> = [];
  let cursor = 0;
  const parts: string[] = [];

  for (let i = 0; i < spanTexts.length; i++) {
    const piece = norm(spanTexts[i]);
    if (!piece) continue;
    if (parts.length > 0) {
      parts.push(' ');
      cursor += 1;
    }
    const start = cursor;
    parts.push(piece);
    cursor += piece.length;
    ranges.push({ idx: i, start, end: cursor });
  }

  const fullText = parts.join('');
  if (!fullText) return [];

  // Try exact normalized substring first, then a shorter leading phrase
  let matchStart = fullText.indexOf(target);
  let matchLen = target.length;

  if (matchStart === -1) {
    const words = target.split(' ').filter((w) => w.length > 2);
    const windowSize = Math.min(6, words.length);
    if (windowSize >= 2) {
      for (let i = 0; i <= words.length - windowSize; i++) {
        const probe = words.slice(i, i + windowSize).join(' ');
        const pos = fullText.indexOf(probe);
        if (pos !== -1) {
          matchStart = pos;
          matchLen = Math.min(target.length, fullText.length - pos);
          break;
        }
      }
    }
  }

  if (matchStart !== -1) {
    const matchEnd = matchStart + matchLen;
    return ranges
      .filter((r) => r.end > matchStart && r.start < matchEnd)
      .map((r) => r.idx);
  }

  // Fallback: match spans containing >= 2 significant keywords from the excerpt
  const keywords = Array.from(
    new Set(target.split(' ').filter((w) => w.length >= 5)),
  );
  if (keywords.length === 0) return [];

  const matched: number[] = [];
  for (let i = 0; i < spanTexts.length; i++) {
    const s = norm(spanTexts[i]);
    if (!s) continue;
    const hits = keywords.filter((kw) => s.includes(kw)).length;
    if (hits >= 2 || (keywords.length === 1 && hits === 1)) {
      matched.push(i);
    }
  }
  return matched;
}

/**
 * Materializes a File (such as an Android cloud-storage content:// URI handle)
 * into an independent in-memory File while the picker permission is fresh.
 */
export async function materializePdfFile(file: File): Promise<File> {
  const bytes = await file.arrayBuffer();
  return new File([bytes], file.name, {
    type: file.type || 'application/pdf',
    lastModified: file.lastModified,
  });
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb.toFixed(1)} KB`;
  const mb = kb / 1024;
  return `${mb.toFixed(1)} MB`;
}

export function computeIngestionPercent(
  processedPages: number,
  totalPages: number | null,
  status: SourceDocument['status'],
): number {
  if (status === 'ready') return 100;
  if (status === 'pending') return 6;
  if (totalPages === null || totalPages <= 0) return status === 'parsing' ? 18 : 65;
  const clamped = Math.max(0, Math.min(processedPages, totalPages));
  return Math.round((clamped / totalPages) * 100);
}

/**
 * Splits markdown into streaming token deltas without dropping whitespace or newlines.
 */
export function chunkStreamTokens(text: string, chunkSize = 24): string[] {
  if (!text) return [];
  const chunks: string[] = [];
  for (let i = 0; i < text.length; i += chunkSize) {
    chunks.push(text.slice(i, i + chunkSize));
  }
  return chunks;
}

