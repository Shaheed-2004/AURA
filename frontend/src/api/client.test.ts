import assert from 'node:assert/strict';
import test from 'node:test';
import { ApiClientError, HttpAuraApiClient, extractJwtSub, workspaceUsage } from './client';

const API = 'https://api.example.test/api';
const NEON = 'https://auth.example.test/auth';
const OLD_JWT = 'header.old.signature';
const NEW_JWT = 'header.new.signature';
const SESSION = { user: { id: 'owner', email: 'person@example.test' } };

test('restores a cookie session, refreshes an expired JWT, and signs out of Neon', async (t) => {
  let sessions = 0;
  let signedOut = false;
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (url === `${NEON}/get-session`) {
      assert.equal(options.credentials, 'include');
      sessions += 1;
      return Response.json({}, {
        headers: { 'set-auth-jwt': sessions === 1 ? OLD_JWT : NEW_JWT },
      });
    }
    if (url === `${NEON}/sign-out`) {
      signedOut = true;
      assert.equal(options.method, 'POST');
      assert.equal(options.credentials, 'include');
      return new Response(null, { status: 204 });
    }
    assert.equal(url, `${API}/auth/session`);
    const token = new Headers(options.headers).get('Authorization');
    assert.equal(token, sessions === 1 ? `Bearer ${OLD_JWT}` : `Bearer ${NEW_JWT}`);
    return sessions === 1 ? new Response(null, { status: 401 }) : Response.json(SESSION);
  });
  const client = new HttpAuraApiClient(API, NEON);
  assert.deepEqual(await client.getAuthSession(), SESSION);
  assert.equal(sessions, 2);
  await client.signOut();
  assert.equal(signedOut, true);
});

test('email signup sends the required name and exchanges an opaque token through Neon', async (t) => {
  const paths: string[] = [];
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    paths.push(url);
    if (url.startsWith(NEON)) assert.equal(options.credentials, 'include');
    if (url === `${NEON}/sign-up/email`) {
      assert.deepEqual(JSON.parse(String(options.body)), {
        email: SESSION.user.email, password: 'fixture-password', name: 'person',
      });
      return Response.json({ token: 'opaque-session-token' });
    }
    if (url === `${NEON}/get-session`) return Response.json({});
    if (url === `${NEON}/token`) return Response.json({ token: NEW_JWT });
    assert.equal(new Headers(options.headers).get('Authorization'), `Bearer ${NEW_JWT}`);
    return Response.json(SESSION);
  });
  const client = new HttpAuraApiClient(API, NEON);
  assert.deepEqual(await client.signUpWithEmail(SESSION.user.email, 'fixture-password'), SESSION);
  assert.deepEqual(paths, [
    `${NEON}/sign-up/email`, `${NEON}/get-session`, `${NEON}/token`, `${API}/auth/session`,
  ]);
});

test('stream and file requests replay once with a refreshed bearer', async (t) => {
  const apiCalls: string[] = [];
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (url === `${NEON}/get-session`) {
      return Response.json({}, { headers: { 'set-auth-jwt': NEW_JWT } });
    }
    apiCalls.push(url);
    if (new Headers(options.headers).get('Authorization') === `Bearer ${OLD_JWT}`) {
      return new Response(null, { status: 401 });
    }
    assert.equal(new Headers(options.headers).get('Authorization'), `Bearer ${NEW_JWT}`);
    if (url.endsWith('/questions')) {
      assert.equal(JSON.parse(String(options.body)).allow_web_search, true);
      return new Response(
        'event: web_citations\ndata: {"request_id":"request","grounding_mode":"web_fallback","items":[]}\n\n',
      );
    }
    return new Response(new Uint8Array([37, 80, 68, 70]));
  });
  const client = new HttpAuraApiClient(API, NEON);
  client.setAccessToken(OLD_JWT);
  const stream: string[] = [];
  await client.streamQuestion(
    'workspace', { question: 'Question?', conversation_id: null, allow_web_search: true },
    (event) => stream.push(event.event),
  );
  assert.deepEqual(stream, ['web_citations']);
  client.setAccessToken(OLD_JWT);
  assert.deepEqual(await client.getSourceFileData('workspace', 'source'), new Uint8Array([37, 80, 68, 70]));
  assert.deepEqual(apiCalls.map((url) => url.split('/').at(-1)), ['questions', 'questions', 'file', 'file']);
});

test('uploadSource builds a fresh FormData on 401 JWT refresh and retry', async (t) => {
  const bodies: FormData[] = [];
  const authHeaders: Array<string | null> = [];
  const expectedDoc = {
    id: 'src-1',
    workspace_id: 'ws-1',
    filename: 'drive.pdf',
    doc_type: 'notes',
    status: 'pending',
    total_pages: null,
    processed_pages: 0,
    size_bytes: 12,
    extraction_summary: {},
    error_code: null,
    error_message: null,
    retryable: false,
    created_at: '2026-11-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
  };

  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (url === `${NEON}/get-session`) {
      return Response.json({}, { headers: { 'set-auth-jwt': NEW_JWT } });
    }
    assert.equal(url, `${API}/workspaces/ws-1/sources`);
    assert.equal(options.method, 'POST');
    assert.ok(options.body instanceof FormData);
    bodies.push(options.body);
    const auth = new Headers(options.headers).get('Authorization');
    authHeaders.push(auth);
    if (auth === `Bearer ${OLD_JWT}`) {
      return new Response(null, { status: 401 });
    }
    return Response.json(expectedDoc, { status: 202 });
  });

  const client = new HttpAuraApiClient(API, NEON);
  client.setAccessToken(OLD_JWT);
  const file = new File([new Uint8Array([37, 80, 68, 70, 45, 49, 46, 55])], 'drive.pdf', {
    type: 'application/pdf',
  });

  const result = await client.uploadSource('ws-1', file, 'notes');
  assert.deepEqual(result, expectedDoc);
  assert.deepEqual(authHeaders, [`Bearer ${OLD_JWT}`, `Bearer ${NEW_JWT}`]);
  assert.equal(bodies.length, 2);
  assert.notEqual(bodies[0], bodies[1]);

  const retriedFile = bodies[1].get('file');
  assert.ok(retriedFile instanceof File);
  assert.equal(retriedFile.name, 'drive.pdf');
  assert.equal(bodies[1].get('doc_type'), 'notes');
});

test('an invalid refreshed JWT produces one final 401', async (t) => {
  let requests = 0;
  let refreshes = 0;
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    if (url === `${NEON}/get-session`) {
      refreshes += 1;
      return Response.json({}, { headers: { 'set-auth-jwt': NEW_JWT } });
    }
    requests += 1;
    return new Response(null, { status: 401 });
  });
  const client = new HttpAuraApiClient(API, NEON);
  client.setAccessToken(OLD_JWT);
  await assert.rejects(client.listWorkspaces(), (error) => error instanceof ApiClientError && error.status === 401);
  assert.equal(requests, 2);
  assert.equal(refreshes, 1);
});

function makeJwt(sub: string, jti = '1'): string {
  const encode = (obj: unknown) =>
    Buffer.from(JSON.stringify(obj), 'utf8').toString('base64url');
  return `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode({ sub, jti })}.signature`;
}

test('401 on Alice POST /workspaces is not replayed when Neon refresh returns Bob JWT', async (t) => {
  const aliceJwt = makeJwt('user-alice');
  const bobJwt = makeJwt('user-bob');
  assert.equal(extractJwtSub(aliceJwt), 'user-alice');
  assert.equal(extractJwtSub(bobJwt), 'user-bob');
  assert.equal(extractJwtSub('not-a-jwt'), null);

  const workspacePosts: Array<{ url: string; auth: string | null }> = [];
  let refreshes = 0;
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (url === `${NEON}/get-session`) {
      refreshes += 1;
      return Response.json({}, { headers: { 'set-auth-jwt': bobJwt } });
    }
    workspacePosts.push({
      url,
      auth: new Headers(options.headers).get('Authorization'),
    });
    return new Response(null, { status: 401 });
  });

  const client = new HttpAuraApiClient(API, NEON);
  client.setAccessToken(aliceJwt);

  await assert.rejects(
    client.createWorkspace('Alice Space'),
    (error) =>
      error instanceof ApiClientError &&
      error.status === 401 &&
      error.code === 'ACCOUNT_CHANGED' &&
      error.retryable === false,
  );
  assert.equal(refreshes, 1);
  assert.deepEqual(workspacePosts, [
    { url: `${API}/workspaces`, auth: `Bearer ${aliceJwt}` },
  ]);
});

test('failed Neon sign-out throws ApiClientError SIGNOUT_FAILED without dropping session', async (t) => {
  const aliceJwt = makeJwt('user-alice');
  t.mock.method(globalThis, 'fetch', async (url: string) => {
    if (url === `${NEON}/sign-out`) {
      return new Response(null, { status: 500 });
    }
    throw new Error(`Unexpected fetch to ${url}`);
  });

  const client = new HttpAuraApiClient(API, NEON);
  client.setAccessToken(aliceJwt);

  await assert.rejects(
    client.signOut(),
    (error) =>
      error instanceof ApiClientError &&
      error.status === 500 &&
      error.code === 'SIGNOUT_FAILED' &&
      error.retryable === true,
  );

  // Also verify network errors throw SIGNOUT_FAILED
  t.mock.method(globalThis, 'fetch', async () => {
    throw new TypeError('Network failure');
  });
  await assert.rejects(
    client.signOut(),
    (error) =>
      error instanceof ApiClientError &&
      error.code === 'SIGNOUT_FAILED' &&
      error.retryable === true,
  );
});

test('transient 500 and network failures on /get-session preserve bearer token for retry', async (t) => {
  const aliceJwt = makeJwt('user-alice', 'old');
  const refreshedAliceJwt = makeJwt('user-alice', 'refreshed');
  let sessionAttempt = 0;
  const authHeadersSeen: Array<string | null> = [];

  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (url === `${NEON}/get-session`) {
      sessionAttempt += 1;
      if (sessionAttempt === 1) {
        return new Response(null, { status: 500 });
      }
      if (sessionAttempt === 2) {
        throw new TypeError('Temporary network drop');
      }
      if (sessionAttempt === 3) {
        return Response.json({}, { headers: { 'set-auth-jwt': refreshedAliceJwt } });
      }
      return new Response(null, { status: 401 });
    }
    const authHeader = new Headers(options.headers).get('Authorization');
    authHeadersSeen.push(authHeader);
    if (authHeader === `Bearer ${refreshedAliceJwt}`) {
      return Response.json({ items: [] });
    }
    return new Response(null, { status: 401 });
  });

  const client = new HttpAuraApiClient(API, NEON);
  client.setAccessToken(aliceJwt);

  // 1st attempt: /get-session returns 500 -> rejects 401, but preserves aliceJwt
  await assert.rejects(
    client.listWorkspaces(),
    (error) => error instanceof ApiClientError && error.status === 401,
  );

  // 2nd attempt: /get-session throws network error -> still sends aliceJwt & preserves it
  await assert.rejects(
    client.listWorkspaces(),
    (error) => error instanceof ApiClientError && error.status === 401,
  );

  // 3rd attempt: /get-session recovers -> replays with refreshedAliceJwt and succeeds
  const res = await client.listWorkspaces();
  assert.deepEqual(res, { items: [] });
  assert.deepEqual(authHeadersSeen, [
    `Bearer ${aliceJwt}`,
    `Bearer ${aliceJwt}`,
    `Bearer ${aliceJwt}`,
    `Bearer ${refreshedAliceJwt}`,
  ]);

  // 4th attempt: confirmed 401 from /get-session DOES clear the bearer token
  client.setAccessToken(aliceJwt);
  await assert.rejects(
    client.listWorkspaces(),
    (error) => error instanceof ApiClientError && error.status === 401,
  );
  // Next request has no bearer left and does not call /get-session again
  const sessionsBefore = sessionAttempt;
  await assert.rejects(
    client.listWorkspaces(),
    (error) => error instanceof ApiClientError && error.status === 401,
  );
  assert.equal(sessionAttempt, sessionsBefore);
});

test('untrusted domain errors do not blame the password or echo provider details', async (t) => {
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ code: 'INVALID_ORIGIN', message: 'internal' }, { status: 403 }),
  );
  const client = new HttpAuraApiClient(API, NEON);
  await assert.rejects(client.signInWithEmail(SESSION.user.email, 'fixture-password'), {
    message: 'Sign-in is unavailable on this domain. You can still open the read-only demo.',
  });
});

test('quota totals use the existing workspace list and exclude the public demo', () => {
  const ws = {
    id: 'a', name: 'Lab', created_at: '', updated_at: '', is_demo: false,
    source_count: 2, storage_used_bytes: 883,
  };
  const items = [ws, { ...ws, id: 'b', source_count: 1 }, { ...ws, id: 'demo', is_demo: true }];
  assert.deepEqual(workspaceUsage(items), { sourceCount: 3, storageBytes: 1766 });
  assert.deepEqual(workspaceUsage(items.slice(1)), { sourceCount: 1, storageBytes: 883 });
  assert.deepEqual(workspaceUsage([]), { sourceCount: 0, storageBytes: 0 });
});

test('upload reports transfer completion before the server accepts or rejects the PDF', async (t) => {
  class UploadRequest {
    upload = { onload: () => {} };
    status = 202;
    statusText = '';
    responseText = '{"id":"source-1"}';
    onload = () => {};
    open(method: string, url: string) {
      assert.equal(method, 'POST');
      assert.equal(url, API + '/workspaces/ws-1/sources');
    }
    setRequestHeader(name: string, value: string) {
      assert.equal(name, 'authorization');
      assert.equal(value, 'Bearer ' + OLD_JWT);
    }
    getResponseHeader() { return '15'; }
    send(body: FormData) {
      assert.equal(body.get('doc_type'), 'notes');
      request = this;
    }
  }
  let request!: UploadRequest;
  const original = Object.getOwnPropertyDescriptor(globalThis, 'XMLHttpRequest');
  Object.defineProperty(globalThis, 'XMLHttpRequest', { configurable: true, value: UploadRequest });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'XMLHttpRequest', original);
    else Reflect.deleteProperty(globalThis, 'XMLHttpRequest');
  });

  const client = new HttpAuraApiClient(API, NEON);
  client.setAccessToken(OLD_JWT);
  const phases: string[] = [];
  const upload = () => client.uploadSource('ws-1', new File(['pdf'], 'notes.pdf'), 'notes', {
    onUploadPhase: (phase) => phases.push(phase),
  });
  const pending = upload().then((source) => {
    phases.push('accepted');
    return source;
  });
  assert.deepEqual(phases, ['uploading']);
  request.upload.onload();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(phases, ['uploading', 'processing']);
  request.onload();
  assert.equal((await pending).id, 'source-1');

  const rejected = upload();
  request.upload.onload();
  request.status = 429;
  request.responseText = '{"error":{"code":"RATE_LIMITED","message":"Try later"}}';
  request.onload();
  await assert.rejects(rejected, { status: 429, message: 'Try later', retryAfterSeconds: 15 });
});
