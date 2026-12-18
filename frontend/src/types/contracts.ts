/**
 * Authoritative TypeScript types strictly mirroring CONTRACTS.md.
 */

export type SourceStatus =
  | 'pending'
  | 'parsing'
  | 'indexing'
  | 'ready'
  | 'failed'
  | 'deleting';

export type DocType = 'syllabus' | 'notes' | 'pyq' | 'other';

export type ChunkContentType = 'text' | 'table' | 'formula' | 'mixed';

export type ExtractionMethod = 'embedded' | 'ocr';

export type MessageRole = 'user' | 'assistant';

export type AuditStatus = 'processing' | 'ready' | 'failed';

export type TopicCoverageStatus = 'covered' | 'weak' | 'missing';

export type SseStage = 'rewriting' | 'retrieving' | 'generating' | 'saving';

export interface ApiErrorBody {
  code: string;
  message: string;
  retryable: boolean;
  request_id: string;
  details?: Record<string, unknown>;
}

export interface ApiErrorEnvelope {
  error: ApiErrorBody;
}

export interface HealthResponse {
  status: 'ok';
  version: string;
}

export interface AuthUser {
  id: string;
  email: string | null;
}

export interface AuthSessionResponse {
  user: AuthUser;
}

export interface DemoSessionResponse {
  demo: true;
  workspace: {
    id: string;
    name: string;
  };
  read_only: true;
  persistent_chat: false;
}

export interface Workspace {
  id: string;
  name: string;
  is_demo: boolean;
  source_count: number;
  storage_used_bytes: number;
  created_at: string;
  updated_at: string;
}

export interface ExtractionSummary {
  embedded_pages?: number;
  ocr_pages?: number;
}

export interface SourceDocument {
  id: string;
  workspace_id: string;
  filename: string;
  doc_type: DocType;
  status: SourceStatus;
  total_pages: number | null;
  processed_pages: number;
  size_bytes: number;
  extraction_summary: ExtractionSummary;
  error_code: string | null;
  error_message: string | null;
  retryable: boolean;
  created_at: string;
  updated_at: string;
}

export interface SourceDeleteAccepted {
  id: string;
  status: 'deleting';
}

export interface Conversation {
  id: string;
  workspace_id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface CitationItem {
  chunk_id: string;
  source_id: string;
  source_name: string;
  page_start: number;
  page_end: number;
  excerpt: string;
  extraction_method: ExtractionMethod;
}

export interface RetrievalTraceItem {
  chunk_id: string;
  source_name: string;
  page_start: number;
  dense_rank: number | null;
  lexical_rank: number | null;
  rrf_score: number;
  extraction_method: ExtractionMethod;
}

export type GroundingMode = 'sources' | 'abstained' | 'web_fallback';
export type PreferredProvider = 'default' | 'groq' | 'gemini';
export type WebCitationItem = { title: string; url: string };

export interface ChatMessage {
  id: string;
  conversation_id: string | null;
  role: MessageRole;
  content: string;
  citations_json: CitationItem[];
  retrieval_trace_json: RetrievalTraceItem[];
  abstained: boolean;
  grounding_mode?: GroundingMode;
  web_citations_json?: WebCitationItem[];
  abstention_reason?: string | null;
  original_question?: string | null;
  rewritten_question?: string | null;
  created_at: string;
}

export interface MessagesPageResponse {
  items: ChatMessage[];
  next_before: string | null;
}

export interface QuestionRequestBody {
  question: string;
  conversation_id: string | null;
  selected_source_ids?: string[];
  allow_web_search?: boolean;
  preferred_provider?: PreferredProvider;
}

/* ---------- SSE Event Payloads (CONTRACTS.md Section 4) ---------- */

export interface SseStatusData {
  request_id: string;
  stage: SseStage;
  message: string;
}

export interface SseTokenData {
  request_id: string;
  text: string;
}

export interface SseCitationsData {
  request_id: string;
  items: CitationItem[];
}

export interface SseWebCitationsData {
  request_id: string;
  grounding_mode: 'web_fallback';
  items: WebCitationItem[];
}

export interface SseRetrievalTraceData {
  request_id: string;
  items: RetrievalTraceItem[];
}

export interface SseAbstainedData {
  request_id: string;
  abstained: true;
  reason: string;
  message: string;
}

export interface SseErrorData {
  request_id: string;
  code: string;
  message: string;
  retryable: boolean;
}

export interface SseDoneData {
  request_id: string;
  conversation_id: string | null;
  user_message_id: string | null;
  assistant_message_id: string | null;
  abstained: boolean;
  grounding_mode?: GroundingMode;
}

export type QuestionSseEvent =
  | { event: 'status'; data: SseStatusData }
  | { event: 'token'; data: SseTokenData }
  | { event: 'citations'; data: SseCitationsData }
  | { event: 'web_citations'; data: SseWebCitationsData }
  | { event: 'retrieval_trace'; data: SseRetrievalTraceData }
  | { event: 'abstained'; data: SseAbstainedData }
  | { event: 'error'; data: SseErrorData }
  | { event: 'done'; data: SseDoneData };

/* ---------- Curriculum Audit (CONTRACTS.md Section 3) ---------- */

export interface CreateAuditRequestBody {
  syllabus_source_id: string;
  comparison_source_ids: string[];
}

export interface CreateAuditAccepted {
  audit_id: string;
  status: 'processing';
}

export interface AuditCitation {
  source_id: string;
  source_name: string;
  doc_type: 'notes' | 'pyq';
  evidence_kind?: 'question' | 'mention' | 'explanation';
  page_start: number;
  page_end: number;
  chunk_id: string;
  excerpt: string;
  extraction_method?: ExtractionMethod;
}

export interface AuditTopic {
  module: string | null;
  topic: string;
  status: TopicCoverageStatus;
  coverage_score: number;
  citations: AuditCitation[];
}

export interface CurriculumAudit {
  id: string;
  workspace_id: string;
  syllabus_source_id: string;
  comparison_source_ids: string[];
  status: AuditStatus;
  topics: AuditTopic[];
  error_code: string | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
}

export interface AuditSummary {
  id: string;
  workspace_id: string;
  syllabus_source_id: string;
  status: AuditStatus;
  topic_count: number;
  error_code: string | null;
  created_at: string;
  updated_at: string;
}

/* ---------- UI Navigation Target for PDF Viewer ---------- */

export interface ActiveCitationTarget {
  source_id: string;
  source_name: string;
  page_start: number;
  page_end: number;
  excerpt: string;
  extraction_method: ExtractionMethod;
  chunk_id: string;
  /** Timestamp/nonce to force re-navigation even if same citation clicked twice */
  triggered_at: number;
}
