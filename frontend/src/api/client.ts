import type {
  ApiErrorBody,
  AuditSummary,
  AuthSessionResponse,
  Conversation,
  CreateAuditAccepted,
  CreateAuditRequestBody,
  CurriculumAudit,
  DemoSessionResponse,
  DocType,
  HealthResponse,
  MessagesPageResponse,
  QuestionRequestBody,
  QuestionSseEvent,
  SourceDeleteAccepted,
  SourceDocument,
  Workspace,
} from '../types/contracts';
import { parseSseBuffer } from '../utils/validation';

export class ApiClientError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryable: boolean;
  readonly requestId: string;
  readonly retryAfterSeconds?: number;
  readonly details?: Record<string, unknown>;

  constructor(
    status: number,
    body: ApiErrorBody,
    retryAfterSeconds?: number,
  ) {
    super(body.message);
    this.name = 'ApiClientError';
    this.status = status;
    this.code = body.code;
    this.retryable = body.retryable;
    this.requestId = body.request_id;
    this.retryAfterSeconds = retryAfterSeconds;
    this.details = body.details;
  }
}

export type UploadPhase = 'uploading' | 'processing';

export interface UploadSourceOptions {
  onUploadPhase?: (phase: UploadPhase) => void;
  /** Optional offline demo simulation hint (ignored by live HTTP backend). */
  simulateOcrPages?: number;
  simulateFailure?: boolean;
}

export interface AuraApiClient {
  readonly isOfflineDemo: boolean;

  /* Health & Sessions */
  getHealth(): Promise<HealthResponse>;
  getDemoSession(): Promise<DemoSessionResponse>;
  getAuthSession(): Promise<AuthSessionResponse | null>;

  /* Neon Auth client boundary */
  signInWithEmail(email: string, password: string): Promise<AuthSessionResponse>;
  signUpWithEmail(email: string, password: string): Promise<AuthSessionResponse>;
  signOut(): Promise<void>;

  /* Workspaces */
  listWorkspaces(): Promise<{ items: Workspace[] }>;
  createWorkspace(name: string): Promise<Workspace>;
  getWorkspace(workspaceId: string): Promise<Workspace>;
  renameWorkspace(workspaceId: string, name: string): Promise<Workspace>;
  deleteWorkspace(workspaceId: string): Promise<void>;

  /* Sources */
  listSources(workspaceId: string): Promise<{ items: SourceDocument[] }>;
  getSource(workspaceId: string, sourceId: string): Promise<SourceDocument>;
  uploadSource(
    workspaceId: string,
    file: File,
    docType: DocType,
    options?: UploadSourceOptions,
  ): Promise<SourceDocument>;
  retrySource(workspaceId: string, sourceId: string): Promise<SourceDocument>;
  deleteSource(workspaceId: string, sourceId: string): Promise<SourceDeleteAccepted>;
  getSourceFileData(workspaceId: string, sourceId: string): Promise<Uint8Array>;
  getUserQuotaUsage(): Promise<{ sourceCount: number; storageBytes: number }>;

  /* Conversations & Messages */
  listConversations(workspaceId: string): Promise<{ items: Conversation[] }>;
  createConversation(workspaceId: string, title?: string | null): Promise<Conversation>;
  deleteConversation(workspaceId: string, conversationId: string): Promise<void>;
  listMessages(
    workspaceId: string,
    conversationId: string,
    params?: { limit?: number; before?: string },
  ): Promise<MessagesPageResponse>;
  deleteUserMessage(
    workspaceId: string,
    conversationId: string,
    messageId: string,
  ): Promise<void>;

  /* Q&A SSE Stream */
  streamQuestion(
    workspaceId: string,
    body: QuestionRequestBody,
    onEvent: (event: QuestionSseEvent) => void,
    signal?: AbortSignal,
  ): Promise<void>;

  /* Curriculum Audit */
  listCurriculumAudits(workspaceId: string): Promise<{ items: AuditSummary[] }>;
  getCurriculumAudit(workspaceId: string, auditId: string): Promise<CurriculumAudit>;
  createCurriculumAudit(
    workspaceId: string,
    body: CreateAuditRequestBody,
  ): Promise<CreateAuditAccepted>;
}

export function workspaceUsage(workspaces: readonly Workspace[]) {
  return workspaces.reduce(
    (usage, workspace) => {
      if (!workspace.is_demo) {
        usage.sourceCount += workspace.source_count;
        usage.storageBytes += workspace.storage_used_bytes;
      }
      return usage;
    },
    { sourceCount: 0, storageBytes: 0 },
  );
}

function isJwt(token: unknown): token is string {
  return typeof token === 'string' && /^[\w-]+\.[\w-]+\.[\w-]+$/.test(token);
}

/** Decode the `sub` claim from a JWT's base64url payload without external dependencies. */
export function extractJwtSub(token: string): string | null {
  const parts = token.split('.');
  if (parts.length !== 3 || !parts[1]) return null;
  try {
    const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), '=');
    const binary = atob(padded);
    const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
    const payload = JSON.parse(new TextDecoder().decode(bytes)) as { sub?: unknown };
    return typeof payload?.sub === 'string' && payload.sub.length > 0 ? payload.sub : null;
  } catch {
    return null;
  }
}

type FetchApiInit = RequestInit & {
  bodyFactory?: () => BodyInit;
  onUploadPhase?: UploadSourceOptions['onUploadPhase'];
};

// Fetch only exposes response completion. XHR also reports when the request body is sent.
function sendUpload(url: string, headers: Headers, body: FormData, onPhase: (phase: UploadPhase) => void) {
  return new Promise<Response>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.upload.onload = () => onPhase('processing');
    xhr.open('POST', url);
    headers.forEach((value, name) => xhr.setRequestHeader(name, value));
    xhr.onerror = () => reject(new TypeError('PDF upload failed. Check your connection and try again.'));
    xhr.onabort = () => reject(new DOMException('Upload cancelled.', 'AbortError'));
    xhr.onload = () => {
      const responseHeaders = new Headers();
      const retryAfter = xhr.getResponseHeader('Retry-After');
      if (retryAfter) responseHeaders.set('Retry-After', retryAfter);
      resolve(new Response(xhr.responseText || null, {
        status: xhr.status,
        statusText: xhr.statusText,
        headers: responseHeaders,
      }));
    };
    onPhase('uploading');
    xhr.send(body);
  });
}

/**
 * Production HTTP client implementing CONTRACTS.md REST & SSE paths.
 * Activated when VITE_OFFLINE_DEMO_MODE is false and VITE_API_BASE_URL is set.
 */
export class HttpAuraApiClient implements AuraApiClient {
  readonly isOfflineDemo = false;
  private readonly baseUrl: string;
  private readonly neonUrl?: string;
  private accessToken: string | null = null;
  private authGeneration = 0;
  private refreshing: Promise<string | null> | null = null;
  private signingOut = false;

  constructor(baseUrl: string, neonUrl = import.meta.env?.VITE_NEON_AUTH_URL as string | undefined) {
    this.baseUrl = baseUrl.replace(/\/+$/, '');
    this.neonUrl = neonUrl?.trim().replace(/\/+$/, '');
  }

  setAccessToken(token: string | null): void {
    this.accessToken = token;
    this.authGeneration += 1;
    this.refreshing = null;
  }

  private async fetchApi(path: string, init: FetchApiInit = {}): Promise<Response> {
    const { bodyFactory, onUploadPhase, ...baseInit } = init;
    const token = this.accessToken;
    const generation = this.authGeneration;
    const send = (bearer: string | null) => {
      const headers = new Headers(baseInit.headers);
      if (bearer) headers.set('Authorization', `Bearer ${bearer}`);
      const body = bodyFactory ? bodyFactory() : baseInit.body;
      const url = this.baseUrl + path;
      if (onUploadPhase && body instanceof FormData) {
        return sendUpload(url, headers, body, onUploadPhase);
      }
      return fetch(url, { ...baseInit, headers, body });
    };
    const response = await send(token);
    if (response.status !== 401 || !token || !this.neonUrl || generation !== this.authGeneration) {
      return response;
    }

    const originalSub = extractJwtSub(token);
    const renewed = this.accessToken && this.accessToken !== token
      ? this.accessToken
      : await this.refreshAccessToken(originalSub);
    baseInit.signal?.throwIfAborted();
    if (!renewed) return response;

    const refreshedSub = extractJwtSub(renewed);
    if (originalSub !== refreshedSub) {
      void response.body?.cancel().catch(() => {});
      this.setAccessToken(null);
      throw new ApiClientError(401, {
        code: 'ACCOUNT_CHANGED',
        message: 'Your session changed in another tab. Reload the page and sign in again.',
        retryable: false,
        request_id: crypto.randomUUID(),
      });
    }
    if (generation !== this.authGeneration) return response;

    void response.body?.cancel().catch(() => {});
    return send(renewed);
  }

  private async requestJson<T>(path: string, init: FetchApiInit = {}): Promise<T> {
    const headers = new Headers(init.headers);
    if (!(init.body instanceof FormData) && !init.bodyFactory) {
      headers.set('Content-Type', 'application/json');
    }
    const response = await this.fetchApi(path, { ...init, headers });

    if (response.status === 204) {
      return undefined as T;
    }

    if (!response.ok) {
      const retryAfterRaw = response.headers.get('Retry-After');
      const retryAfter = retryAfterRaw ? Number.parseInt(retryAfterRaw, 10) : undefined;
      let errBody: ApiErrorBody = {
        code: `HTTP_${response.status}`,
        message: response.statusText || 'Request failed.',
        retryable: response.status >= 500 || response.status === 429,
        request_id: 'unknown',
      };
      try {
        const parsed = await response.json();
        if (parsed?.error) {
          errBody = parsed.error;
        }
      } catch {
        // Use default envelope
      }
      throw new ApiClientError(
        response.status,
        errBody,
        Number.isFinite(retryAfter) ? retryAfter : undefined,
      );
    }

    return (await response.json()) as T;
  }

  getHealth(): Promise<HealthResponse> {
    return this.requestJson('/health');
  }

  getDemoSession(): Promise<DemoSessionResponse> {
    return this.requestJson('/demo/session');
  }

  private async fetchNeonAuthJwt(): Promise<
    | { status: 'ok'; token: string }
    | { status: 'unauthenticated' }
    | { status: 'transient' }
  > {
    if (!this.neonUrl) return { status: 'unauthenticated' };
    const options: RequestInit = { credentials: 'include', cache: 'no-store' };
    let session: Response;
    try {
      session = await fetch(`${this.neonUrl}/get-session`, options);
    } catch {
      return { status: 'transient' };
    }
    if (session.status >= 500 || session.status === 429) {
      return { status: 'transient' };
    }
    if (!session.ok) return { status: 'unauthenticated' };
    const headerJwt = session.headers.get('set-auth-jwt');
    if (isJwt(headerJwt)) return { status: 'ok', token: headerJwt };

    let tokenResponse: Response;
    try {
      tokenResponse = await fetch(`${this.neonUrl}/token`, options);
    } catch {
      return { status: 'transient' };
    }
    if (tokenResponse.status >= 500 || tokenResponse.status === 429) {
      return { status: 'transient' };
    }
    if (!tokenResponse.ok) return { status: 'unauthenticated' };
    try {
      const data = await tokenResponse.json();
      return isJwt(data?.token)
        ? { status: 'ok', token: data.token }
        : { status: 'unauthenticated' };
    } catch {
      return { status: 'transient' };
    }
  }

  private refreshAccessToken(expectedSub?: string | null): Promise<string | null> {
    if (this.signingOut) return Promise.resolve(null);
    if (!this.refreshing) {
      const generation = this.authGeneration;
      this.refreshing = this.fetchNeonAuthJwt()
        .then((outcome) => {
          if (generation !== this.authGeneration) return null;
          if (outcome.status === 'transient') {
            return null;
          }
          if (outcome.status === 'unauthenticated') {
            this.accessToken = null;
            return null;
          }
          const { token } = outcome;
          if (expectedSub !== undefined && extractJwtSub(token) !== expectedSub) {
            return token;
          }
          this.accessToken = token;
          return token;
        })
        .finally(() => {
          if (generation === this.authGeneration) this.refreshing = null;
        });
    }
    return this.refreshing;
  }

  async getAuthSession(): Promise<AuthSessionResponse | null> {
    if (!this.accessToken && !(await this.refreshAccessToken())) return null;
    try {
      return await this.requestJson<AuthSessionResponse>('/auth/session');
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 401) return null;
      throw err;
    }
  }

  private async authenticateEmail(
    operation: 'sign-in' | 'sign-up', email: string, password: string,
  ): Promise<AuthSessionResponse> {
    if (!this.neonUrl) {
      throw new ApiClientError(503, {
        code: 'NEON_AUTH_NOT_CONFIGURED',
        message: 'VITE_NEON_AUTH_URL is not configured for live authentication.',
        retryable: false,
        request_id: crypto.randomUUID(),
      });
    }
    const signup = operation === 'sign-up';
    const res = await fetch(`${this.neonUrl}/${operation}/email`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        email,
        password,
        ...(signup ? { name: email.split('@')[0] || 'AURA user' } : {}),
      }),
    });
    if (!res.ok) {
      if (res.status === 403 && (await res.json().catch(() => null))?.code === 'INVALID_ORIGIN') {
        throw new ApiClientError(403, {
          code: 'INVALID_ORIGIN',
          message: 'Sign-in is unavailable on this domain. You can still open the read-only demo.',
          retryable: false,
          request_id: crypto.randomUUID(),
        });
      }
      throw new ApiClientError(res.status, {
        code: signup ? 'SIGNUP_FAILED' : 'AUTH_FAILED',
        message: signup
          ? 'Account creation failed. Check your details and try again.'
          : 'Sign in failed. Verify your email and password.',
        retryable: false,
        request_id: crypto.randomUUID(),
      });
    }
    const headerJwt = res.headers.get('set-auth-jwt');
    const body = isJwt(headerJwt) ? null : await res.json();
    const jwt = isJwt(headerJwt) ? headerJwt : isJwt(body?.token) ? body.token : null;
    this.setAccessToken(jwt);
    const session = await this.getAuthSession();
    if (!session) {
      throw new ApiClientError(401, {
        code: 'SESSION_INVALID',
        message: signup
          ? 'No active session was created. Check your email for a verification link, then sign in.'
          : 'Unable to validate Neon Auth session.',
        retryable: false,
        request_id: crypto.randomUUID(),
      });
    }
    return session;
  }

  signInWithEmail(email: string, password: string): Promise<AuthSessionResponse> {
    return this.authenticateEmail('sign-in', email, password);
  }

  signUpWithEmail(email: string, password: string): Promise<AuthSessionResponse> {
    return this.authenticateEmail('sign-up', email, password);
  }

  async signOut(): Promise<void> {
    this.signingOut = true;
    try {
      if (this.neonUrl) {
        let res: Response;
        try {
          res = await fetch(`${this.neonUrl}/sign-out`, { method: 'POST', credentials: 'include' });
        } catch {
          throw new ApiClientError(502, {
            code: 'SIGNOUT_FAILED',
            message: 'Could not complete sign-out with Neon Auth. Please try again.',
            retryable: true,
            request_id: crypto.randomUUID(),
          });
        }
        if (!res.ok) {
          throw new ApiClientError(res.status, {
            code: 'SIGNOUT_FAILED',
            message: 'Could not complete sign-out with Neon Auth. Please try again.',
            retryable: true,
            request_id: crypto.randomUUID(),
          });
        }
      }
      this.setAccessToken(null);
    } finally {
      this.signingOut = false;
    }
  }

  listWorkspaces(): Promise<{ items: Workspace[] }> {
    return this.requestJson('/workspaces');
  }

  createWorkspace(name: string): Promise<Workspace> {
    return this.requestJson('/workspaces', {
      method: 'POST',
      body: JSON.stringify({ name }),
    });
  }

  getWorkspace(workspaceId: string): Promise<Workspace> {
    return this.requestJson(`/workspaces/${workspaceId}`);
  }

  renameWorkspace(workspaceId: string, name: string): Promise<Workspace> {
    return this.requestJson(`/workspaces/${workspaceId}`, {
      method: 'PATCH',
      body: JSON.stringify({ name }),
    });
  }

  deleteWorkspace(workspaceId: string): Promise<void> {
    return this.requestJson(`/workspaces/${workspaceId}`, { method: 'DELETE' });
  }

  listSources(workspaceId: string): Promise<{ items: SourceDocument[] }> {
    return this.requestJson(`/workspaces/${workspaceId}/sources`);
  }

  getSource(workspaceId: string, sourceId: string): Promise<SourceDocument> {
    return this.requestJson(`/workspaces/${workspaceId}/sources/${sourceId}`);
  }

  uploadSource(
    workspaceId: string,
    file: File,
    docType: DocType,
    options?: UploadSourceOptions,
  ): Promise<SourceDocument> {
    return this.requestJson(`/workspaces/${workspaceId}/sources`, {
      method: 'POST',
      onUploadPhase: options?.onUploadPhase,
      bodyFactory: () => {
        const formData = new FormData();
        formData.append('file', file);
        formData.append('doc_type', docType);
        return formData;
      },
    });
  }

  retrySource(workspaceId: string, sourceId: string): Promise<SourceDocument> {
    return this.requestJson(`/workspaces/${workspaceId}/sources/${sourceId}/retry`, {
      method: 'POST',
    });
  }

  deleteSource(workspaceId: string, sourceId: string): Promise<SourceDeleteAccepted> {
    return this.requestJson(`/workspaces/${workspaceId}/sources/${sourceId}`, {
      method: 'DELETE',
    });
  }

  async getSourceFileData(workspaceId: string, sourceId: string): Promise<Uint8Array> {
    const res = await this.fetchApi(`/workspaces/${workspaceId}/sources/${sourceId}/file`);
    if (!res.ok) {
      throw new ApiClientError(res.status, {
        code: 'FILE_FETCH_FAILED',
        message: res.status === 503 && (await res.json().catch(() => null))?.error?.code === 'PDF_TRANSFER_LIMIT_REACHED'
          ? 'The monthly PDF transfer limit has been reached. Please retry next month.'
          : 'Could not load PDF file stream.',
        retryable: res.status >= 500,
        request_id: crypto.randomUUID(),
      });
    }
    const buf = await res.arrayBuffer();
    return new Uint8Array(buf);
  }

  async getUserQuotaUsage(): Promise<{ sourceCount: number; storageBytes: number }> {
    const { items } = await this.listWorkspaces();
    return workspaceUsage(items);
  }

  listConversations(workspaceId: string): Promise<{ items: Conversation[] }> {
    return this.requestJson(`/workspaces/${workspaceId}/conversations`);
  }

  createConversation(
    workspaceId: string,
    title?: string | null,
  ): Promise<Conversation> {
    return this.requestJson(`/workspaces/${workspaceId}/conversations`, {
      method: 'POST',
      body: JSON.stringify({ title: title ?? null }),
    });
  }

  deleteConversation(workspaceId: string, conversationId: string): Promise<void> {
    return this.requestJson(
      `/workspaces/${workspaceId}/conversations/${conversationId}`,
      { method: 'DELETE' },
    );
  }

  listMessages(
    workspaceId: string,
    conversationId: string,
    params?: { limit?: number; before?: string },
  ): Promise<MessagesPageResponse> {
    const query = new URLSearchParams();
    if (params?.limit) query.set('limit', String(params.limit));
    if (params?.before) query.set('before', params.before);
    const qs = query.toString() ? `?${query.toString()}` : '';
    return this.requestJson(
      `/workspaces/${workspaceId}/conversations/${conversationId}/messages${qs}`,
    );
  }

  deleteUserMessage(
    workspaceId: string,
    conversationId: string,
    messageId: string,
  ): Promise<void> {
    return this.requestJson(
      `/workspaces/${workspaceId}/conversations/${conversationId}/messages/${messageId}`,
      { method: 'DELETE' },
    );
  }

  async streamQuestion(
    workspaceId: string,
    body: QuestionRequestBody,
    onEvent: (event: QuestionSseEvent) => void,
    signal?: AbortSignal,
  ): Promise<void> {
    const res = await this.fetchApi(`/workspaces/${workspaceId}/questions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify(body),
      signal,
    });

    if (!res.ok) {
      let errBody: ApiErrorBody = {
        code: `HTTP_${res.status}`,
        message: 'Failed to submit question.',
        retryable: res.status >= 500 || res.status === 429,
        request_id: crypto.randomUUID(),
      };
      try {
        const parsed = await res.json();
        if (parsed?.error) errBody = parsed.error;
      } catch {
        // Fallback
      }
      throw new ApiClientError(res.status, errBody);
    }

    if (!res.body) {
      throw new ApiClientError(500, {
        code: 'EMPTY_STREAM',
        message: 'Response stream was empty.',
        retryable: true,
        request_id: crypto.randomUUID(),
      });
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const { events, remainder } = parseSseBuffer(buffer);
      buffer = remainder;
      for (const evt of events) {
        onEvent(evt);
      }
    }
  }

  listCurriculumAudits(workspaceId: string): Promise<{ items: AuditSummary[] }> {
    return this.requestJson(`/workspaces/${workspaceId}/curriculum-audits`);
  }

  getCurriculumAudit(
    workspaceId: string,
    auditId: string,
  ): Promise<CurriculumAudit> {
    return this.requestJson(
      `/workspaces/${workspaceId}/curriculum-audit/${auditId}`,
    );
  }

  createCurriculumAudit(
    workspaceId: string,
    body: CreateAuditRequestBody,
  ): Promise<CreateAuditAccepted> {
    return this.requestJson(`/workspaces/${workspaceId}/curriculum-audit`, {
      method: 'POST',
      body: JSON.stringify(body),
    });
  }
}
