import test from 'node:test';
import assert from 'node:assert/strict';
import {
  OCR_PAGE_LIMIT_RECOVERY_MESSAGE,
  UPLOAD_LIMITS,
  chunkStreamTokens,
  computeIngestionPercent,
  findMatchingTextSpanIndices,
  materializePdfFile,
  parseSseBuffer,
  resolveSelectedReadySources,
  validatePdfUpload,
} from './validation';
import { detectSubjectDomain } from './subjectDomain';
import {
  DIGITAL_SIGNATURE_ERROR_MESSAGE,
  compressPdfLossless,
  hasPdfDigitalSignature,
} from './pdfCompress';
import type { SourceDocument } from '../types/contracts';

test('validatePdfUpload accepts valid PDF within all limits and quotas', () => {
  const err = validatePdfUpload({
    filename: 'CS701_Notes.pdf',
    mimeType: 'application/pdf',
    sizeBytes: 2 * 1024 * 1024,
    pageCount: 24,
    ocrPageCount: 3,
    currentUserSourceCount: 2,
    currentUserStorageBytes: 10 * 1024 * 1024,
  });
  assert.equal(err, null);
});

test('validatePdfUpload accepts Android/cloud PDF MIME types like octet-stream and x-pdf', () => {
  for (const mimeType of ['application/octet-stream', 'application/x-pdf', '']) {
    const err = validatePdfUpload({
      filename: 'Drive_Notes.pdf',
      mimeType,
      sizeBytes: 1024 * 1024,
      currentUserSourceCount: 0,
      currentUserStorageBytes: 0,
    });
    assert.equal(err, null, `expected MIME type "${mimeType}" to be accepted`);
  }
});

test('materializePdfFile produces an independent in-memory File preserving metadata and bytes', async () => {
  const rawBytes = new TextEncoder().encode('%PDF-1.7\n1 0 obj\n<<>>\nendobj\n');
  const source = new File([rawBytes], 'Cloud_Lecture.pdf', {
    type: 'application/octet-stream',
    lastModified: 1700000000000,
  });

  const materialized = await materializePdfFile(source);
  assert.notEqual(materialized, source);
  assert.equal(materialized.name, 'Cloud_Lecture.pdf');
  assert.equal(materialized.type, 'application/octet-stream');
  assert.equal(materialized.lastModified, 1700000000000);
  assert.deepEqual(new Uint8Array(await materialized.arrayBuffer()), rawBytes);

  const untyped = new File([rawBytes], 'Untyped.pdf', { type: '' });
  const materializedUntyped = await materializePdfFile(untyped);
  assert.equal(materializedUntyped.type, 'application/pdf');
});

test('validatePdfUpload rejects files exceeding 40 MB', () => {
  const err = validatePdfUpload({
    filename: 'textbook.pdf',
    mimeType: 'application/pdf',
    sizeBytes: UPLOAD_LIMITS.MAX_UPLOAD_BYTES + 1,
    pageCount: 120,
    ocrPageCount: 0,
    currentUserSourceCount: 0,
    currentUserStorageBytes: 0,
  });
  assert.equal(err?.code, 'FILE_TOO_LARGE');
});

test('validatePdfUpload rejects files exceeding 500 total pages', () => {
  const err = validatePdfUpload({
    filename: 'huge_book.pdf',
    mimeType: 'application/pdf',
    sizeBytes: 15 * 1024 * 1024,
    pageCount: 501,
    ocrPageCount: 0,
    currentUserSourceCount: 0,
    currentUserStorageBytes: 0,
  });
  assert.equal(err?.code, 'PDF_PAGE_LIMIT_EXCEEDED');
});

test('validatePdfUpload rejects files exceeding 40 OCR pages with exact recovery copy', () => {
  const err = validatePdfUpload({
    filename: 'scanned_handout.pdf',
    mimeType: 'application/pdf',
    sizeBytes: 8 * 1024 * 1024,
    pageCount: 65,
    ocrPageCount: 41,
    currentUserSourceCount: 1,
    currentUserStorageBytes: 5 * 1024 * 1024,
  });
  assert.equal(err?.code, 'OCR_PAGE_LIMIT_EXCEEDED');
  assert.equal(err?.message, OCR_PAGE_LIMIT_RECOVERY_MESSAGE);
});

test('validatePdfUpload enforces 10-source and 100 MB user quotas', () => {
  const srcQuotaErr = validatePdfUpload({
    filename: 'extra.pdf',
    mimeType: 'application/pdf',
    sizeBytes: 1024 * 1024,
    currentUserSourceCount: 10,
    currentUserStorageBytes: 20 * 1024 * 1024,
  });
  assert.equal(srcQuotaErr?.code, 'USER_SOURCE_QUOTA_EXCEEDED');

  const storageQuotaErr = validatePdfUpload({
    filename: 'big.pdf',
    mimeType: 'application/pdf',
    sizeBytes: 25 * 1024 * 1024,
    currentUserSourceCount: 3,
    currentUserStorageBytes: 80 * 1024 * 1024,
  });
  assert.equal(storageQuotaErr?.code, 'USER_STORAGE_QUOTA_EXCEEDED');
});

test('parseSseBuffer parses multiple SSE frames and retains incomplete tail', () => {
  const chunk =
    'event: status\ndata: {"request_id":"req-1","stage":"retrieving","message":"Searching sources"}\n\n' +
    'event: token\ndata: {"request_id":"req-1","text":"Belady"}\n\n' +
    'event: token\ndata: {"request_id":"req-1","text":" partial';

  const { events, remainder } = parseSseBuffer(chunk);
  assert.equal(events.length, 2);
  assert.equal(events[0].event, 'status');
  assert.equal(events[1].event, 'token');
  if (events[1].event === 'token') {
    assert.equal(events[1].data.text, 'Belady');
  }
  assert.ok(remainder.includes('partial'));
});

test('findMatchingTextSpanIndices highlights contiguous spans matching a cited excerpt', () => {
  const spans = [
    'Page 2 - Memory Management',
    'Belady anomaly occurs under FIFO page replacement',
    'when increasing the number of page frames',
    'causes an increase in the total number of page faults.',
    'LRU and Optimal are stack algorithms and never exhibit this.',
  ];
  const indices = findMatchingTextSpanIndices(
    spans,
    'Belady anomaly occurs under FIFO page replacement when increasing the number of page frames',
  );
  assert.deepEqual(indices, [1, 2]);
});

test('resolveSelectedReadySources validates source ownership and readiness', () => {
  const base: SourceDocument = {
    id: 'src-1',
    workspace_id: 'ws-1',
    filename: 'notes.pdf',
    doc_type: 'notes',
    status: 'ready',
    total_pages: 5,
    processed_pages: 5,
    size_bytes: 12000,
    extraction_summary: { embedded_pages: 5, ocr_pages: 0 },
    error_code: null,
    error_message: null,
    retryable: false,
    created_at: '2026-11-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
  };
  const parsing: SourceDocument = { ...base, id: 'src-2', status: 'parsing' };

  const allRes = resolveSelectedReadySources([base, parsing]);
  assert.equal(allRes.valid, true);
  if (allRes.valid) {
    assert.equal(allRes.sources.length, 1);
  }

  const badRes = resolveSelectedReadySources([base, parsing], ['src-2']);
  assert.equal(badRes.valid, false);
});

test('computeIngestionPercent clamps processed_pages cleanly', () => {
  assert.equal(computeIngestionPercent(3, 5, 'parsing'), 60);
  assert.equal(computeIngestionPercent(5, 5, 'ready'), 100);
  assert.equal(computeIngestionPercent(0, null, 'pending'), 6);
});

test('chunkStreamTokens preserves double newlines and KaTeX display blocks verbatim', () => {
  const sample = 'Intro line.\n\n$$D = \\sum_{i=1}^{n} \\text{WSS}_i$$\n\n- Bullet 1\n- Bullet 2';
  const tokens = chunkStreamTokens(sample, 15);
  assert.ok(tokens.length > 1);
  assert.equal(tokens.join(''), sample);
});

test('detectSubjectDomain resolves disciplines from workspace titles, filenames, and fallback', () => {
  assert.equal(
    detectSubjectDomain({
      workspaceName: 'CS701 · Operating Systems & Algorithms (Demo)',
      sources: [{ filename: 'CS701_Syllabus_2026.pdf' }],
    }),
    'computer_science',
  );
  assert.equal(
    detectSubjectDomain({
      workspaceName: 'PHYS 401 · Quantum Mechanics',
    }),
    'physics_astronomy',
  );
  assert.equal(
    detectSubjectDomain({
      workspaceName: 'Seminar Notes',
      sources: [{ filename: 'Linear_Algebra_Topology_Week3.pdf' }],
    }),
    'mathematics',
  );
  assert.equal(
    detectSubjectDomain({
      workspaceName: 'BIO 202 · Molecular Genetics & Cell Biology',
    }),
    'biology_medicine',
  );
  assert.equal(
    detectSubjectDomain({
      workspaceName: 'HIST 310 · Renaissance Architecture & Philosophy',
    }),
    'history_humanities',
  );
  assert.equal(
    detectSubjectDomain({
      workspaceName: 'General Reading Notebook',
    }),
    'general_atelier',
  );
});



test('parseSseBuffer retains web citations and grounding mode across partial frames', () => {
  const webCitations = {
    request_id: 'req-1',
    grounding_mode: 'web_fallback',
    items: [{ title: 'Web evidence', url: 'https://example.com/evidence' }],
  };
  const encoded = JSON.stringify(webCitations);
  const partial = parseSseBuffer(`event: web_citations\r\ndata: ${encoded.slice(0, 23)}`);
  assert.deepEqual(partial.events, []);
  const done = {
    request_id: 'req-1',
    conversation_id: 'conv-1',
    user_message_id: 'msg-1',
    assistant_message_id: 'msg-2',
    grounding_mode: 'web_fallback',
    abstained: true,
  };
  const result = parseSseBuffer(
    `${partial.remainder}${encoded.slice(23)}\r\n\r\nevent: done\r\ndata: ${JSON.stringify(done)}\r\n\r\n`,
  );
  assert.deepEqual(result, {
    events: [
      { event: 'web_citations', data: webCitations },
      { event: 'done', data: done },
    ],
    remainder: '',
  });
});

test('compressPdfLossless detects digitally signed PDFs and refuses rewriting', async () => {
  const { PDFArray, PDFDocument, PDFHexString, PDFName, PDFNumber } = await import('pdf-lib');

  const unsignedDoc = await PDFDocument.create();
  unsignedDoc.addPage();
  assert.equal(await hasPdfDigitalSignature(unsignedDoc), false);

  const signedDoc = await PDFDocument.create();
  signedDoc.addPage();
  const byteRange = PDFArray.withContext(signedDoc.context);
  byteRange.push(PDFNumber.of(0));
  byteRange.push(PDFNumber.of(100));
  byteRange.push(PDFNumber.of(200));
  byteRange.push(PDFNumber.of(50));
  const sigDict = signedDoc.context.obj({
    Type: PDFName.of('Sig'),
    Filter: PDFName.of('Adobe.PPKLite'),
    SubFilter: PDFName.of('adbe.pkcs7.detached'),
    ByteRange: byteRange,
    Contents: PDFHexString.of('00'.repeat(16)),
  });
  const sigRef = signedDoc.context.register(sigDict);

  const sigField = signedDoc.context.obj({
    FT: PDFName.of('Sig'),
    T: PDFHexString.fromText('Signature1'),
    V: sigRef,
  });
  const sigFieldRef = signedDoc.context.register(sigField);
  const acroForm = signedDoc.catalog.getOrCreateAcroForm();
  acroForm.dict.set(PDFName.of('SigFlags'), PDFNumber.of(3));
  acroForm.addField(sigFieldRef);

  const signedBytes = await signedDoc.save({ useObjectStreams: false });
  const reloadedSigned = await PDFDocument.load(signedBytes);
  assert.equal(await hasPdfDigitalSignature(reloadedSigned), true);

  const signedFile = new File([new Uint8Array(signedBytes)], 'signed.pdf', {
    type: 'application/pdf',
  });
  await assert.rejects(
    compressPdfLossless(signedFile),
    (err) => err instanceof Error && err.message === DIGITAL_SIGNATURE_ERROR_MESSAGE,
  );
});

test('compressPdfLossless allows text form fields and blank unsigned signature boxes', async () => {
  const { PDFDocument, PDFName } = await import('pdf-lib');

  const formDoc = await PDFDocument.create();
  formDoc.addPage();
  const form = formDoc.getForm();
  const textField = form.createTextField('studentName');
  textField.setText('Alice');
  const radio = form.createRadioGroup('consent');
  radio.addOptionToPage('Yes', formDoc.getPage(0), { x: 20, y: 20, width: 12, height: 12 });
  radio.select('Yes');

  const blankSigField = formDoc.context.obj({
    FT: PDFName.of('Sig'),
    T: 'AdvisorSignature',
  });
  const blankSigRef = formDoc.context.register(blankSigField);
  formDoc.catalog.getOrCreateAcroForm().addField(blankSigRef);

  const formBytes = await formDoc.save({ useObjectStreams: false });
  const reloadedForm = await PDFDocument.load(formBytes);
  assert.equal(await hasPdfDigitalSignature(reloadedForm), false);

  const formFile = new File([new Uint8Array(formBytes)], 'university-form.pdf', {
    type: 'application/pdf',
  });
  const compressed = await compressPdfLossless(formFile);
  assert.equal(compressed.file.name, 'university-form.pdf');
  assert.ok(compressed.compressedBytes > 0);
});
