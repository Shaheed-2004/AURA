import {
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { AlertCircle, BookOpenCheck, FileText, FolderOpen, MessageSquare, X } from 'lucide-react';
import {
  ApiClientError,
  workspaceUsage,
  type AuraApiClient,
  type UploadSourceOptions,
} from '../api/client';
import { DEMO_WORKSPACE_ID, getAuraApiClient } from '../api/mockAdapter';
import type {
  ActiveCitationTarget,
  AuthUser,
  ChatMessage,
  Conversation,
  CurriculumAudit,
  DocType,
  PreferredProvider,
  SourceDocument,
  Workspace,
} from '../types/contracts';
import { DeleteDialog, type DeleteRequest } from '../components/DeleteDialog';
import { ChatPanel } from '../components/ChatPanel';
import {
  DraggableSegmentedControl,
  type SegmentedItem,
} from '../components/DraggableSegmentedControl';
import { PdfViewerPane } from '../components/PdfViewerPane';
import { PrivacyBanner } from '../components/PrivacyBanner';
import { SourcesPanel } from '../components/SourcesPanel';
import { SpacesHome } from '../components/SpacesHome';
import { Squircle } from '../components/Squircle';
import { TopBar } from '../components/TopBar';
import { warmAllStudioArtworks } from '../utils/subjectArtwork';
import { getGeneratedDemoPdfs } from '../utils/samplePdfs';
import {
  invalidateCachedPdfDocument,
  invalidateWorkspacePdfs,
  prewarmPdfSource,
  clearPdfCache,
} from '../utils/pdfDocumentCache';

const STUDIO_TAB_OPTIONS: readonly SegmentedItem<'chat' | 'audit'>[] = [
  { value: 'chat', label: 'Chat' },
  { value: 'audit', label: 'Curriculum Audit' },
];

const MOBILE_PANE_OPTIONS: readonly SegmentedItem<'sources' | 'studio' | 'pdf'>[] = [
  { value: 'sources', label: 'Sources' },
  { value: 'studio', label: 'Studio' },
  { value: 'pdf', label: 'PDF Viewer' },
];

const loadAuthModal = () =>
  import('../components/AuthModal').then((m) => ({ default: m.AuthModal }));
const loadUploadModal = () =>
  import('../components/UploadModal').then((m) => ({ default: m.UploadModal }));
const loadCurriculumAuditPanel = () =>
  import('../components/CurriculumAuditPanel').then((m) => ({
    default: m.CurriculumAuditPanel,
  }));

const AuthModal = lazy(loadAuthModal);
const UploadModal = lazy(loadUploadModal);
const CurriculumAuditPanel = lazy(loadCurriculumAuditPanel);

type AppView = 'home' | 'studio';
type StudioTab = 'chat' | 'audit';
type MobilePane = 'sources' | 'studio' | 'pdf';
type ThemeMode = 'dark' | 'light';

function readInitialTheme(): ThemeMode {
  if (typeof window === 'undefined') return 'dark';
  try {
    const saved = window.localStorage.getItem('aura-theme');
    if (saved === 'light' || saved === 'dark') return saved;
  } catch {
    // Ignore storage read issues
  }
  return document.documentElement.classList.contains('dark') ? 'dark' : 'light';
}

function isTerminalAuditPollError(error: unknown): boolean {
  return (
    error instanceof ApiClientError &&
    error.status >= 400 &&
    error.status < 500 &&
    error.status !== 408 &&
    error.status !== 429
  );
}

export function WorkspacePage() {
  const apiClient: AuraApiClient = useMemo(() => getAuraApiClient(), []);

  /* Theme (Defaults to Nocturne Obsidian Dark Mode with instant Alabaster Light Mode toggle) */
  const [theme, setTheme] = useState<ThemeMode>(readInitialTheme);

  useEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark');
    try {
      window.localStorage.setItem('aura-theme', theme);
    } catch {
      // Ignore storage write issues
    }
  }, [theme]);

  const toggleTheme = useCallback(() => {
    setTheme((prev) => (prev === 'dark' ? 'light' : 'dark'));
  }, []);

  /* Session & Workspaces */
  const [user, setUser] = useState<AuthUser | null>(null);
  const [demoWorkspace, setDemoWorkspace] = useState<Workspace | null>(null);
  const [ownedWorkspaces, setOwnedWorkspaces] = useState<Workspace[]>([]);
  const [activeWorkspaceId, setActiveWorkspaceId] = useState<string | null>(null);
  const quotaUsage = useMemo(() => workspaceUsage(ownedWorkspaces), [ownedWorkspaces]);
  const [pendingDelete, setPendingDelete] = useState<DeleteRequest | null>(null);

  /* Navigation & UI Chrome */
  const [view, setView] = useState<AppView>('home');
  const [privacyDismissed, setPrivacyDismissed] = useState(false);
  const [startupError, setStartupError] = useState(false);
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [uploadModalOpen, setUploadModalOpen] = useState(false);
  const [uploadOnboarding, setUploadOnboarding] = useState(false);
  const [pendingSpaceName, setPendingSpaceName] = useState<string | null>(null);
  const [sourcesCollapsed, setSourcesCollapsed] = useState(false);
  const [studioTab, setStudioTab] = useState<StudioTab>('chat');
  const [mobilePane, setMobilePane] = useState<MobilePane>('studio');
  const [studioWidthPct, setStudioWidthPct] = useState<number>(50);
  const splitContainerRef = useRef<HTMLDivElement>(null);

  /* Sources */
  const [sources, setSources] = useState<SourceDocument[]>([]);
  /** null means all ready sources are active; string[] is an explicit subset (may be empty) */
  const [selectedSourceIds, setSelectedSourceIds] = useState<string[] | null>(null);

  /* PDF Viewer */
  const [viewerSourceId, setViewerSourceId] = useState<string | null>(null);
  const [viewerPage, setViewerPage] = useState<number>(1);
  const [activeCitation, setActiveCitation] = useState<ActiveCitationTarget | null>(
    null,
  );

  /* Chat & SSE */
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [activeConversationId, setActiveConversationId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isStreaming, setIsStreaming] = useState(false);
  const [streamStatus, setStreamStatus] = useState<string | null>(null);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [preferredProvider, setPreferredProvider] = useState<PreferredProvider>('default');
  const [allowWebSearch, setAllowWebSearch] = useState(false);
  const abortControllerRef = useRef<AbortController | null>(null);

  /* Curriculum Audit */
  const [activeAudit, setActiveAudit] = useState<CurriculumAudit | null>(null);
  const [loadingAudit, setLoadingAudit] = useState(false);
  const [runningAudit, setRunningAudit] = useState(false);
  const [auditError, setAuditError] = useState<string | null>(null);
  const [auditPollDelayMs, setAuditPollDelayMs] = useState<number | null>(null);
  const [signOutError, setSignOutError] = useState<string | null>(null);
  const auditRequestRef = useRef(0);

  const activeWorkspace = useMemo(() => {
    if (!activeWorkspaceId) return demoWorkspace;
    if (demoWorkspace && activeWorkspaceId === demoWorkspace.id) return demoWorkspace;
    return (
      ownedWorkspaces.find((w) => w.id === activeWorkspaceId) ?? demoWorkspace
    );
  }, [activeWorkspaceId, demoWorkspace, ownedWorkspaces]);

  const isDemoWorkspace = Boolean(activeWorkspace?.is_demo ?? true);

  useEffect(() => {
    if (isDemoWorkspace) {
      setPreferredProvider('default');
      setAllowWebSearch(false);
    }
  }, [isDemoWorkspace]);

  /* Eagerly decode studio artworks & warm demo PDFs / secondary chunks while idle */
  useEffect(() => {
    warmAllStudioArtworks('computer_science');

    const warmSecondary = () => {
      void getGeneratedDemoPdfs().catch(() => {});
      void loadCurriculumAuditPanel().catch(() => {});
      void loadAuthModal().catch(() => {});
      void loadUploadModal().catch(() => {});
    };

    const g = globalThis as typeof globalThis & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      cancelIdleCallback?: (id: number) => void;
    };

    if (g.requestIdleCallback && g.cancelIdleCallback) {
      const idleId = g.requestIdleCallback(warmSecondary, { timeout: 600 });
      const cancelIdle = g.cancelIdleCallback;
      return () => cancelIdle(idleId);
    }
    const timer = globalThis.setTimeout(warmSecondary, 180);
    return () => globalThis.clearTimeout(timer);
  }, []);

  /* Bootstrap Demo Workspace & existing auth session */
  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const [demoSession, authSession] = await Promise.all([
          apiClient.getDemoSession(),
          apiClient.getAuthSession().catch(() => null),
        ]);
        if (!active) return;

        const demoWs = await apiClient.getWorkspace(demoSession.workspace.id);
        if (!active) return;
        setDemoWorkspace(demoWs);
        setActiveWorkspaceId(demoWs.id);

        if (authSession?.user) {
          setUser(authSession.user);
          const { items } = await apiClient.listWorkspaces();
          if (active) {
            setOwnedWorkspaces(items);
          }
        }
      } catch {
        if (active) setStartupError(true);
      }
    })();

    return () => {
      active = false;
    };
  }, [apiClient]);

  /* Load workspace sources and conversations when active workspace changes */
  useEffect(() => {
    if (!activeWorkspaceId) return;
    let active = true;

    abortControllerRef.current?.abort();
    abortControllerRef.current = null;
    setIsStreaming(false);
    setStreamStatus(null);
    setStreamError(null);
    setSources([]);
    setViewerSourceId(null);
    setConversations([]);
    setSelectedSourceIds(null);
    setActiveCitation(null);
    setViewerPage(1);
    setMessages([]);
    setActiveConversationId(null);

    void (async () => {
      try {
        const { items: srcList } = await apiClient.listSources(activeWorkspaceId);
        if (!active) return;

        setSources(srcList);
        // Default PDF viewer to notes or first available source
        const preferredPdf =
          srcList.find((s) => s.doc_type === 'notes' && s.status === 'ready') ??
          srcList.find((s) => s.status === 'ready') ??
          srcList[0] ??
          null;
        setViewerSourceId(preferredPdf?.id ?? null);

        // Eagerly spin up PDF.js worker + parse + render Page 1 while user is still on SpacesHome
        if (apiClient.isOfflineDemo && preferredPdf?.status === 'ready') {
          prewarmPdfSource(apiClient, activeWorkspaceId, preferredPdf.id);
        }
        const secondaryReady = srcList.filter(
          (s) => s.status === 'ready' && s.id !== preferredPdf?.id,
        );
        if (apiClient.isOfflineDemo && secondaryReady.length > 0) {
          globalThis.setTimeout(() => {
            if (!active) return;
            for (const s of secondaryReady.slice(0, 2)) {
              prewarmPdfSource(apiClient, activeWorkspaceId, s.id);
            }
          }, 260);
        }

        if (activeWorkspaceId !== DEMO_WORKSPACE_ID) {
          const { items: convs } = await apiClient.listConversations(activeWorkspaceId);
          if (!active) return;
          setConversations(convs);
          if (convs.length > 0) {
            setActiveConversationId(convs[0].id);
            const msgPage = await apiClient.listMessages(
              activeWorkspaceId,
              convs[0].id,
            );
            if (active) setMessages(msgPage.items);
          }
        } else {
          setConversations([]);
        }
      } catch (error) {
        if (active) {
          setStreamError(error instanceof Error ? error.message : 'Unable to load the workspace.');
        }
      }
    })();

    return () => {
      active = false;
    };
  }, [apiClient, activeWorkspaceId]);

  /* Poll sources while any source is ingesting or deleting */
  const hasTransientSource = sources.some(
    (s) =>
      s.status === 'pending' ||
      s.status === 'parsing' ||
      s.status === 'indexing' ||
      s.status === 'deleting',
  );

  useEffect(() => {
    if (!activeWorkspaceId || !hasTransientSource) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    const delay = apiClient.isOfflineDemo ? 400 : 5_000;
    const poll = async () => {
      try {
        const { items } = await apiClient.listSources(activeWorkspaceId);
        if (!active) return;
        if (!items.some(s => ['pending', 'parsing', 'indexing', 'deleting'].includes(s.status))) {
          if (activeWorkspaceId !== DEMO_WORKSPACE_ID) {
            const wsList = await apiClient.listWorkspaces();
            if (active) {
              setOwnedWorkspaces(wsList.items);
            }
          }
          if (active) setSources(items);
          return;
        }
        setSources(items);
        timer = setTimeout(poll, delay);
      } catch (error) {
        const retry = error instanceof ApiClientError ? error.retryAfterSeconds : undefined;
        if (active) timer = setTimeout(poll, Math.max(delay, (retry ?? 10) * 1000));
      }
    };
    timer = setTimeout(poll, delay);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [apiClient, activeWorkspaceId, hasTransientSource]);

  useEffect(() => {
    const request = ++auditRequestRef.current;
    setActiveAudit(null);
    setAuditError(null);
    setAuditPollDelayMs(null);
    setRunningAudit(false);
    setLoadingAudit(Boolean(activeWorkspaceId));
    if (!activeWorkspaceId) return;
    void (async () => {
      try {
        const { items } = await apiClient.listCurriculumAudits(activeWorkspaceId);
        if (!items.length || request !== auditRequestRef.current) return;
        const audit = await apiClient.getCurriculumAudit(activeWorkspaceId, items[0].id);
        if (request === auditRequestRef.current) {
          setActiveAudit(audit);
          setRunningAudit(audit.status === 'processing');
        }
      } catch (err) {
        if (request === auditRequestRef.current) {
          setAuditError(err instanceof Error ? err.message : 'Unable to load curriculum audits.');
        }
      } finally {
        if (request === auditRequestRef.current) setLoadingAudit(false);
      }
    })();
    return () => { auditRequestRef.current += 1; };
  }, [apiClient, activeWorkspaceId]);

  const processingAuditId = activeAudit?.status === 'processing'
    && activeAudit.workspace_id === activeWorkspaceId ? activeAudit.id : null;

  useEffect(() => {
    if (!activeWorkspaceId || !processingAuditId) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    let consecutiveErrors = 0;
    const interval = apiClient.isOfflineDemo ? 500 : 5_000;
    const poll = async () => {
      try {
        const updated = await apiClient.getCurriculumAudit(activeWorkspaceId, processingAuditId);
        if (!active) return;
        consecutiveErrors = 0;
        setActiveAudit(updated);
        if (updated.status === 'processing') timer = setTimeout(poll, interval);
        else {
          setAuditPollDelayMs(null);
          setRunningAudit(false);
        }
      } catch (error) {
        if (!active) return;
        if (isTerminalAuditPollError(error)) {
          setAuditPollDelayMs(null);
          setActiveAudit(null);
          setRunningAudit(false);
          setAuditError(error instanceof Error ? error.message : 'Unable to get audit results.');
          return;
        }
        consecutiveErrors += 1;
        const backoff = Math.min(30_000, interval * 2 ** Math.min(consecutiveErrors - 1, 3));
        const retryAfterMs =
          error instanceof ApiClientError && error.retryAfterSeconds
            ? error.retryAfterSeconds * 1_000
            : 0;
        timer = setTimeout(poll, Math.max(backoff, retryAfterMs));
      }
    };
    timer = setTimeout(poll, auditPollDelayMs ?? interval);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [apiClient, activeWorkspaceId, auditPollDelayMs, processingAuditId]);

  /* Navigation & Space Entry Handlers */
  const handleGoHome = useCallback(() => {
    abortControllerRef.current?.abort();
    abortControllerRef.current = null;
    setIsStreaming(false);
    setStreamStatus(null);
    setUploadModalOpen(false);
    setUploadOnboarding(false);
    setView('home');
  }, []);

  const handleOpenSpace = useCallback((workspace: Workspace) => {
    setActiveWorkspaceId(workspace.id);
    setStudioTab('chat');
    setMobilePane('studio');
    setView('studio');
    if (!workspace.is_demo && workspace.source_count === 0) {
      setUploadOnboarding(true);
      setUploadModalOpen(true);
    } else {
      setUploadOnboarding(false);
      setUploadModalOpen(false);
    }
  }, []);

  const handlePrefetchSpace = useCallback(
    (workspace: Workspace) => {
      if (!apiClient.isOfflineDemo || workspace.source_count === 0) return;
      void apiClient
        .listSources(workspace.id)
        .then(({ items }) => {
          const preferred =
            items.find((s) => s.doc_type === 'notes' && s.status === 'ready') ??
            items.find((s) => s.status === 'ready');
          if (preferred) {
            prewarmPdfSource(apiClient, workspace.id, preferred.id);
          }
        })
        .catch(() => {});
    },
    [apiClient],
  );

  const handleSelectWorkspace = useCallback(
    (workspaceId: string) => {
      const target =
        demoWorkspace && demoWorkspace.id === workspaceId
          ? demoWorkspace
          : ownedWorkspaces.find((w) => w.id === workspaceId) ?? null;
      setActiveWorkspaceId(workspaceId);
      setView('studio');
      if (target && !target.is_demo && target.source_count === 0) {
        setUploadOnboarding(true);
        setUploadModalOpen(true);
      } else {
        setUploadOnboarding(false);
      }
    },
    [demoWorkspace, ownedWorkspaces],
  );

  /* Workspace Handlers */
  const handleCreateWorkspace = useCallback(
    async (name: string) => {
      const created = await apiClient.createWorkspace(name);
      setOwnedWorkspaces((prev) => [created, ...prev]);
      setActiveWorkspaceId(created.id);
      setStudioTab('chat');
      setMobilePane('studio');
      setView('studio');
      setUploadOnboarding(true);
      setUploadModalOpen(true);
    },
    [apiClient],
  );

  /* Auth Handlers */
  const handleSignIn = useCallback(
    async (email: string, password: string, mode: 'signin' | 'signup') => {
      const session =
        mode === 'signin'
          ? await apiClient.signInWithEmail(email, password)
          : await apiClient.signUpWithEmail(email, password);
      setSignOutError(null);
      setUser(session.user);
      const { items } = await apiClient.listWorkspaces();
      setOwnedWorkspaces(items);

      if (pendingSpaceName) {
        const nameToCreate = pendingSpaceName;
        setPendingSpaceName(null);
        await handleCreateWorkspace(nameToCreate);
        return;
      }

      if (view === 'studio' && items.length > 0 && activeWorkspaceId === DEMO_WORKSPACE_ID) {
        setActiveWorkspaceId(items[0].id);
      }
    },
    [
      activeWorkspaceId,
      apiClient,
      handleCreateWorkspace,
      pendingSpaceName,
      view,
    ],
  );

  const handleSignOut = useCallback(async () => {
    setSignOutError(null);
    try {
      await apiClient.signOut();
      clearPdfCache();
      setMessages([]);
      if (activeWorkspaceId !== demoWorkspace?.id) setSources([]);
      setUser(null);
      setOwnedWorkspaces([]);
      setPendingSpaceName(null);
      setUploadModalOpen(false);
      setUploadOnboarding(false);
      if (demoWorkspace) {
        setActiveWorkspaceId(demoWorkspace.id);
      }
      setView('home');
    } catch (err) {
      setSignOutError(
        err instanceof Error
          ? err.message
          : 'Could not complete sign-out with Neon Auth. Please try again.',
      );
    }
  }, [activeWorkspaceId, apiClient, demoWorkspace]);

  const handleDeleteWorkspace = useCallback(
    async (workspaceId: string) => {
      await apiClient.deleteWorkspace(workspaceId);
      invalidateWorkspacePdfs(workspaceId);
      setOwnedWorkspaces((prev) => {
        const nextOwned = prev.filter((w) => w.id !== workspaceId);
        if (activeWorkspaceId === workspaceId) {
          setActiveWorkspaceId(nextOwned[0]?.id ?? demoWorkspace?.id ?? null);
        }
        return nextOwned;
      });
    },
    [activeWorkspaceId, apiClient, demoWorkspace],
  );

  /* Source Handlers */
  const handleToggleSelectSource = useCallback(
    (sourceId: string) => {
      const readyIds = sources.filter((s) => s.status === 'ready').map((s) => s.id);
      setSelectedSourceIds((prev) => {
        const current = prev === null ? readyIds : prev;
        if (current.includes(sourceId)) {
          return current.filter((id) => id !== sourceId);
        }
        const next = [...current, sourceId];
        return next.length === readyIds.length ? null : next;
      });
    },
    [sources],
  );

  const handleSelectAllReady = useCallback(() => {
    setSelectedSourceIds(null);
  }, []);

  const handleUploadSource = useCallback(
    async (file: File, docType: DocType, options?: UploadSourceOptions) => {
      if (!activeWorkspaceId) return;
      const created = await apiClient.uploadSource(
        activeWorkspaceId,
        file,
        docType,
        options,
      );
      setSources((prev) => [created, ...prev]);
      setViewerSourceId(created.id);
      setViewerPage(1);
      setActiveCitation(null);
      setUploadOnboarding(false);
      // The upload already succeeded. Reconcile totals when ingestion finishes.
      setOwnedWorkspaces((previous) => previous.map((workspace) =>
        workspace.id === activeWorkspaceId
          ? {
              ...workspace,
              source_count: workspace.source_count + 1,
              storage_used_bytes: workspace.storage_used_bytes + created.size_bytes,
            }
          : workspace,
      ));
    },
    [activeWorkspaceId, apiClient],
  );

  const handleRetrySource = useCallback(
    async (sourceId: string) => {
      if (!activeWorkspaceId) return;
      const updated = await apiClient.retrySource(activeWorkspaceId, sourceId);
      setSources((prev) => prev.map((s) => (s.id === sourceId ? updated : s)));
    },
    [activeWorkspaceId, apiClient],
  );

  const handleDeleteSource = useCallback(
    async (sourceId: string) => {
      if (!activeWorkspaceId) return;
      await apiClient.deleteSource(activeWorkspaceId, sourceId);
      invalidateCachedPdfDocument(activeWorkspaceId, sourceId);
      setSources((prev) => {
        const next = prev.map((s) =>
          s.id === sourceId ? { ...s, status: 'deleting' as const } : s,
        );
        setViewerSourceId((currentViewerId) => {
          if (currentViewerId !== sourceId) return currentViewerId;
          const fallback = next.find(
            (s) => s.id !== sourceId && s.status === 'ready',
          );
          return fallback?.id ?? null;
        });
        return next;
      });
      setSelectedSourceIds((prev) =>
        prev === null ? null : prev.filter((id) => id !== sourceId),
      );
      setActiveCitation((prev) => (prev?.source_id === sourceId ? null : prev));
    },
    [activeWorkspaceId, apiClient],
  );

  /* Citation Navigation Handler (Chat & Curriculum Audit -> PDF Viewer) */
  const handleCitationClick = useCallback((target: ActiveCitationTarget) => {
    setViewerSourceId(target.source_id);
    setViewerPage(target.page_start);
    setActiveCitation(target);
    setMobilePane('pdf');
  }, []);

  /* Stable UI & Viewer Callbacks (keeps memoized TopBar, SourcesPanel & PdfViewerPane idle during chat streaming) */
  const handleOpenAuthModal = useCallback(() => setAuthModalOpen(true), []);
  const handleCloseAuthModal = useCallback(() => {
    setAuthModalOpen(false);
    setPendingSpaceName(null);
  }, []);
  const handleCloseUploadModal = useCallback(() => {
    setUploadModalOpen(false);
    setUploadOnboarding(false);
  }, []);
  const handleShowPrivacy = useCallback(() => setPrivacyDismissed(false), []);
  const handleDismissPrivacy = useCallback(() => setPrivacyDismissed(true), []);
  const handleToggleCollapseSources = useCallback(
    () => setSourcesCollapsed((c) => !c),
    [],
  );
  const handleOpenSourceInViewer = useCallback((sourceId: string) => {
    setViewerSourceId(sourceId);
    setViewerPage(1);
    setActiveCitation(null);
    setMobilePane('pdf');
  }, []);
  const handleOpenUploadModal = useCallback(() => {
    setUploadOnboarding(false);
    setUploadModalOpen(true);
  }, []);
  const handleViewerSelectSource = useCallback((id: string) => {
    setViewerSourceId(id);
    setViewerPage(1);
    setActiveCitation(null);
  }, []);
  const handleViewerPageChange = useCallback((page: number) => {
    setViewerPage(page);
  }, []);
  const handleClearCitation = useCallback(() => setActiveCitation(null), []);
  const handleRequestAuthForSpace = useCallback((pendingName: string) => {
    setPendingSpaceName(pendingName);
    setAuthModalOpen(true);
  }, []);
  const handleStopStreaming = useCallback(() => {
    abortControllerRef.current?.abort();
  }, []);

  /* Chat & SSE Handlers */
  const handleSelectConversation = useCallback(
    async (conversationId: string) => {
      if (!activeWorkspaceId || isDemoWorkspace) return;
      setActiveConversationId(conversationId);
      setStreamError(null);
      const page = await apiClient.listMessages(activeWorkspaceId, conversationId);
      setMessages(page.items);
    },
    [activeWorkspaceId, apiClient, isDemoWorkspace],
  );

  const handleSelectConversationVoid = useCallback(
    (id: string) => {
      void handleSelectConversation(id);
    },
    [handleSelectConversation],
  );

  const handleNewConversation = useCallback(() => {
    abortControllerRef.current?.abort();
    abortControllerRef.current = null;
    setIsStreaming(false);
    setStreamStatus(null);
    setStreamError(null);
    setActiveConversationId(null);
    setMessages([]);
  }, []);

  const handleDeleteConversation = useCallback(
    async (conversationId: string) => {
      if (!activeWorkspaceId || isDemoWorkspace) return;
      await apiClient.deleteConversation(activeWorkspaceId, conversationId);
      const next = conversations.filter((c) => c.id !== conversationId);
      setConversations(next);
      if (activeConversationId === conversationId) {
        if (next.length > 0) {
          await handleSelectConversation(next[0].id);
        } else {
          setActiveConversationId(null);
          setMessages([]);
        }
      }
    },
    [
      activeConversationId,
      activeWorkspaceId,
      apiClient,
      conversations,
      handleSelectConversation,
      isDemoWorkspace,
    ],
  );

  const handleDeleteUserMessage = useCallback(
    async (messageId: string) => {
      if (!activeWorkspaceId || !activeConversationId || isDemoWorkspace) return;
      await apiClient.deleteUserMessage(
        activeWorkspaceId,
        activeConversationId,
        messageId,
      );
      setMessages((prev) => prev.filter((m) => m.id !== messageId));
    },
    [activeConversationId, activeWorkspaceId, apiClient, isDemoWorkspace],
  );

  const handleSendQuestion = useCallback(
    async (question: string, useWebSearch = allowWebSearch) => {
      if (!activeWorkspaceId || isStreaming || abortControllerRef.current) return;
      if (selectedSourceIds !== null && selectedSourceIds.length === 0) {
        setStreamError('Select at least one ready source checkbox before asking a question.');
        return;
      }

    setStreamError(null);
    setIsStreaming(true);
    setStreamStatus('Preparing request…');

    const tempUserId = `user-${Date.now()}`;
    const tempAssistantId = `asst-${Date.now()}`;
    const now = new Date().toISOString();

    const userMsg: ChatMessage = {
      id: tempUserId,
      conversation_id: isDemoWorkspace ? null : activeConversationId,
      role: 'user',
      content: question,
      citations_json: [],
      retrieval_trace_json: [],
      abstained: false,
      created_at: now,
    };

    const assistantPlaceholder: ChatMessage = {
      id: tempAssistantId,
      conversation_id: isDemoWorkspace ? null : activeConversationId,
      role: 'assistant',
      content: '',
      original_question: question,
      citations_json: [],
      retrieval_trace_json: [],
      abstained: false,
      created_at: now,
    };

    setMessages((prev) => [...prev, userMsg, assistantPlaceholder]);

    const controller = new AbortController();
    abortControllerRef.current = controller;

    try {
      await apiClient.streamQuestion(
        activeWorkspaceId,
        {
          question,
          conversation_id: isDemoWorkspace ? null : activeConversationId,
          selected_source_ids:
            selectedSourceIds !== null ? selectedSourceIds : undefined,
          ...(!isDemoWorkspace && {
            allow_web_search: useWebSearch,
            preferred_provider: preferredProvider,
          }),
        },
        (evt) => {
          if (controller.signal.aborted) return;
          switch (evt.event) {
            case 'status':
              setStreamStatus(evt.data.message);
              if (evt.data.stage === 'generating' && /\bweb\b/i.test(evt.data.message)) {
                setMessages((prev) =>
                  prev.map((m) =>
                    m.id === tempAssistantId
                      ? { ...m, grounding_mode: 'web_fallback' }
                      : m,
                  ),
                );
              }
              break;
            case 'token':
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === tempAssistantId
                    ? { ...m, content: m.content + evt.data.text }
                    : m,
                ),
              );
              break;
            case 'citations':
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === tempAssistantId
                    ? { ...m, citations_json: evt.data.items }
                    : m,
                ),
              );
              break;
            case 'web_citations':
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === tempAssistantId
                    ? { ...m, grounding_mode: evt.data.grounding_mode, web_citations_json: evt.data.items }
                    : m,
                ),
              );
              break;
            case 'retrieval_trace':
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === tempAssistantId
                    ? { ...m, retrieval_trace_json: evt.data.items }
                    : m,
                ),
              );
              break;
            case 'abstained':
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === tempAssistantId
                    ? {
                        ...m,
                        abstained: true,
                        grounding_mode: 'abstained',
                        abstention_reason: evt.data.reason,
                        content: evt.data.message,
                      }
                    : m,
                ),
              );
              break;
            case 'error':
              setStreamError(evt.data.message);
              break;
            case 'done':
              if (evt.data.conversation_id && !isDemoWorkspace) {
                setActiveConversationId(evt.data.conversation_id);
                void apiClient
                  .listConversations(activeWorkspaceId)
                  .then((res) => setConversations(res.items));
              }
              setMessages((prev) =>
                prev.map((m) => {
                  if (m.id === tempUserId && evt.data.user_message_id) {
                    return {
                      ...m,
                      id: evt.data.user_message_id,
                      conversation_id: evt.data.conversation_id,
                    };
                  }
                  if (m.id === tempAssistantId) {
                    return {
                      ...m,
                      id: evt.data.assistant_message_id ?? m.id,
                      conversation_id: evt.data.conversation_id,
                      abstained: evt.data.abstained,
                      grounding_mode: evt.data.grounding_mode ?? m.grounding_mode,
                    };
                  }
                  return m;
                }),
              );
              break;
          }
        },
        controller.signal,
      );
    } catch (err) {
      if (abortControllerRef.current === controller && !controller.signal.aborted) {
        const msg =
          err instanceof ApiClientError || err instanceof Error
            ? err.message
            : 'Unable to complete response stream.';
        setStreamError(msg);
        // Remove empty assistant placeholder if failure occurred before any output
        setMessages((prev) =>
          prev.filter((m) => !(m.id === tempAssistantId && !m.content)),
        );
      }
    } finally {
      if (abortControllerRef.current === controller) {
        setIsStreaming(false);
        setStreamStatus(null);
        abortControllerRef.current = null;
      }
    }
  },
    [
      activeConversationId,
      activeWorkspaceId,
      apiClient,
      isDemoWorkspace,
      isStreaming,
      selectedSourceIds,
      allowWebSearch,
      preferredProvider,
    ],
  );

  const handleRetryWithWebSearch = useCallback(
    (question: string) => handleSendQuestion(question, true),
    [handleSendQuestion],
  );

  /* Curriculum Audit Runner */
  const handleRunAudit = useCallback(
    async (syllabusSourceId: string, comparisonSourceIds: string[]) => {
      if (!activeWorkspaceId || isDemoWorkspace) return;
      const request = ++auditRequestRef.current;
      const interval = apiClient.isOfflineDemo ? 500 : 5_000;
      setLoadingAudit(false);
      setAuditError(null);
      setAuditPollDelayMs(null);
      setRunningAudit(true);
      try {
        const accepted = await apiClient.createCurriculumAudit(activeWorkspaceId, {
          syllabus_source_id: syllabusSourceId,
          comparison_source_ids: comparisonSourceIds,
        });
        if (request !== auditRequestRef.current) return;
        const now = new Date().toISOString();
        setActiveAudit({
          id: accepted.audit_id,
          workspace_id: activeWorkspaceId,
          syllabus_source_id: syllabusSourceId,
          comparison_source_ids: comparisonSourceIds,
          status: 'processing',
          topics: [],
          error_code: null,
          error_message: null,
          created_at: now,
          updated_at: now,
        });
        try {
          const initial = await apiClient.getCurriculumAudit(
            activeWorkspaceId,
            accepted.audit_id,
          );
          if (request !== auditRequestRef.current) return;
          setActiveAudit(initial);
          setRunningAudit(initial.status === 'processing');
        } catch (pollErr) {
          if (request !== auditRequestRef.current) return;
          if (!isTerminalAuditPollError(pollErr)) {
            const retryAfterMs =
              pollErr instanceof ApiClientError && pollErr.retryAfterSeconds
                ? pollErr.retryAfterSeconds * 1_000
                : 0;
            setAuditPollDelayMs(Math.max(interval, retryAfterMs));
            setRunningAudit(true);
          } else {
            setActiveAudit(null);
            setRunningAudit(false);
            setAuditError(
              pollErr instanceof Error
                ? pollErr.message
                : 'Unable to get audit results.',
            );
          }
        }
      } catch (err) {
        if (request !== auditRequestRef.current) return;
        setRunningAudit(false);
        setAuditError(
          err instanceof Error ? err.message : 'Unable to start curriculum audit.',
        );
      }
    },
    [activeWorkspaceId, apiClient, isDemoWorkspace],
  );

  const requestSpaceDeletion = async (id: string) => {
    const space = ownedWorkspaces.find((item) => item.id === id);
    if (!space || space.is_demo) return;
    setPendingDelete({
      title: 'Delete study space?',
      description: `“${space.name}” and all its PDFs, conversations and audits will be removed.`,
      remove: () => handleDeleteWorkspace(id),
    });
  };

  /* Desktop Split-Pane Resizing between Center Studio and Right PDF Reader */
  const startResize = useCallback((e: React.MouseEvent) => {
    e.preventDefault();
    const container = splitContainerRef.current;
    if (!container) return;
    const rect = container.getBoundingClientRect();
    const prevUserSelect = document.body.style.userSelect;
    document.body.style.userSelect = 'none';

    const onMove = (moveEvt: MouseEvent) => {
      const relX = moveEvt.clientX - rect.left;
      const pct = Math.max(36, Math.min(64, (relX / rect.width) * 100));
      setStudioWidthPct(pct);
    };
    const onUp = () => {
      document.body.style.userSelect = prevUserSelect;
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  }, []);

  return (
    <div className="h-dvh flex flex-col bg-[#F3F2EE] dark:bg-black text-[#141518] dark:text-[#F4F4F5] overflow-hidden">
      {pendingDelete && (
        <DeleteDialog request={pendingDelete} onClose={() => setPendingDelete(null)} />
      )}
      <TopBar
        view={view}
        isOfflineDemo={apiClient.isOfflineDemo}
        theme={theme}
        onToggleTheme={toggleTheme}
        user={user}
        demoWorkspace={demoWorkspace}
        ownedWorkspaces={ownedWorkspaces}
        activeWorkspace={activeWorkspace}
        privacyDismissed={privacyDismissed}
        onGoHome={handleGoHome}
        onSelectWorkspace={handleSelectWorkspace}
        onCreateWorkspace={handleCreateWorkspace}
        onDeleteWorkspace={requestSpaceDeletion}
        onOpenAuthModal={handleOpenAuthModal}
        onSignOut={handleSignOut}
        onShowPrivacy={handleShowPrivacy}
      />

      {!privacyDismissed && (
        <PrivacyBanner offline={apiClient.isOfflineDemo} onDismiss={handleDismissPrivacy} />
      )}
      {startupError && (
        <div role="alert" className="px-5 py-2 text-sm text-center">
          AURA could not load the workspace. The service may still be starting.{' '}
          <button className="underline" onClick={() => window.location.reload()}>Retry</button>
        </div>
      )}

      {signOutError && (
        <div className="mx-3 sm:mx-5 mb-2 shrink-0 relative z-30">
          <Squircle
            as="div"
            radius={14}
            surface="danger"
            role="alert"
            className="bg-red-500/10 px-3.5 py-2 flex items-center justify-between gap-3 text-xs text-red-700 dark:text-red-300"
          >
            <div className="flex items-center gap-2 min-w-0">
              <AlertCircle className="w-4 h-4 shrink-0" aria-hidden="true" />
              <span className="leading-snug">{signOutError}</span>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <button
                type="button"
                onClick={() => void handleSignOut()}
                className="px-2.5 py-1 rounded-lg bg-red-600 text-white hover:bg-red-700 font-medium transition-colors whitespace-nowrap"
              >
                Retry Sign Out
              </button>
              <button
                type="button"
                onClick={() => setSignOutError(null)}
                aria-label="Dismiss sign-out error"
                className="p-1 text-red-700/80 dark:text-red-300/80 hover:text-red-900 dark:hover:text-white rounded-lg transition-colors"
              >
                <X className="w-3.5 h-3.5" aria-hidden="true" />
              </button>
            </div>
          </Squircle>
        </div>
      )}

      {view === 'home' ? (
        <SpacesHome
          user={user}
          demoWorkspace={demoWorkspace}
          ownedWorkspaces={ownedWorkspaces}
          onOpenSpace={handleOpenSpace}
          onPrefetchSpace={handlePrefetchSpace}
          onCreateSpace={handleCreateWorkspace}
          onDeleteSpace={requestSpaceDeletion}
          onRequestAuthForSpace={handleRequestAuthForSpace}
          onOpenAuthModal={handleOpenAuthModal}
        />
      ) : (
        <>
          {/* Mobile / Narrow-Screen Draggable Segmented Switcher (< lg) */}
          <div className="lg:hidden shrink-0 px-3 sm:px-4 pb-2.5">
            <DraggableSegmentedControl
              value={mobilePane}
              options={MOBILE_PANE_OPTIONS}
              onChange={setMobilePane}
              role="tablist"
              ariaLabel="Workspace view switcher"
              radius={14}
              fullWidth
              wellClassName="p-[3px] bg-[#E8E6DF] dark:bg-[#09090B] flex items-center"
              pillClassName="rounded-[11px] aura-brushed-trim"
              buttonClassName="flex-1 h-8 px-2.5 rounded-[11px] text-xs font-medium inline-flex items-center justify-center gap-1.5 transition-colors whitespace-nowrap"
              activeTextClassName="text-[#141518] dark:text-[#F4F4F5]"
              inactiveTextClassName="text-[#71717A] dark:text-[#8E92A4]"
              renderContent={(item) => {
                const Icon =
                  item.value === 'sources'
                    ? FolderOpen
                    : item.value === 'studio'
                      ? MessageSquare
                      : FileText;
                const badge =
                  item.value === 'sources'
                    ? sources.length
                    : item.value === 'pdf' && viewerSourceId
                      ? `p.${viewerPage}`
                      : null;
                return (
                  <>
                    <Icon className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                    <span>{item.label}</span>
                    {badge !== null && (
                      <span className="font-mono text-[10px] text-[#71717A] dark:text-[#9CA3AF] tabular-nums">
                        {badge}
                      </span>
                    )}
                  </>
                );
              }}
            />
          </div>

      {/* Main 3-Panel NotebookLM-Inspired Floating Studio */}
      <main className="flex-1 flex min-h-0 px-3 sm:px-4 pb-3 sm:pb-4 gap-3 overflow-hidden">
        {/* Panel 1: Dedicated Collapsible Sources Rail */}
        <div
          className={`${
            mobilePane === 'sources' ? 'flex' : 'hidden'
          } lg:flex flex-col min-h-0 shrink-0 w-full ${
            sourcesCollapsed ? 'lg:w-14' : 'lg:w-[272px] xl:w-[288px]'
          } transition-[width] duration-200`}
        >
          <SourcesPanel
            sources={sources}
            isDemoWorkspace={isDemoWorkspace}
            selectedSourceIds={selectedSourceIds}
            activeViewerSourceId={viewerSourceId}
            quotaUsage={quotaUsage}
            collapsed={sourcesCollapsed}
            onToggleCollapse={handleToggleCollapseSources}
            onToggleSelectSource={handleToggleSelectSource}
            onSelectAllReady={handleSelectAllReady}
            onOpenSourceInViewer={handleOpenSourceInViewer}
            onOpenUploadModal={handleOpenUploadModal}
            onQuickDropUpload={handleUploadSource}
            onRetrySource={handleRetrySource}
            onDeleteSource={async (id) => {
              const source = sources.find((item) => item.id === id);
              if (!source) return;
              setPendingDelete({
                title: 'Remove PDF?',
                description: `“${source.filename}” will be removed from this space. Saved citations may no longer open.`,
                remove: () => handleDeleteSource(id),
              });
            }}
            onPromptSignIn={handleOpenAuthModal}
          />
        </div>

        {/* Panels 2 & 3: Resizable Center Study Studio + Right Archival PDF Viewer */}
        <div
          ref={splitContainerRef}
          className={`${
            mobilePane === 'sources' ? 'hidden lg:flex' : 'flex'
          } flex-1 min-w-0 min-h-0 overflow-hidden`}
        >
          {/* Panel 2: Center Study Studio (Chat | Curriculum Audit) with Lisse G2 Corners */}
          <div
            style={{ ['--studio-pane-width' as string]: `${studioWidthPct}%` }}
            className={`${
              mobilePane === 'studio' ? 'flex' : 'hidden'
            } lg:flex relative flex-col min-h-0 min-w-0 w-full lg:w-[var(--studio-pane-width)]`}
          >
            <Squircle
              as="section"
              radius={22}
              surface="panel"
              aria-label="Study studio"
              className="flex flex-col flex-1 min-h-0 min-w-0 bg-white dark:bg-[#050505] overflow-hidden"
            >
              {/* Studio Header: exact 52px horizon + concentric 10px inset (22px -> 12px -> 9px) */}
              <div className="h-[52px] px-2.5 border-b border-black/[0.06] dark:border-white/[0.08] flex items-center justify-between gap-2 shrink-0 bg-white dark:bg-[#050505]">
                <DraggableSegmentedControl
                  value={studioTab}
                  options={STUDIO_TAB_OPTIONS}
                  onChange={setStudioTab}
                  role="tablist"
                  ariaLabel="Study workspace modes"
                  radius={12}
                  wellClassName="h-8 p-[3px] bg-[#EFEDE7] dark:bg-[#09090B] inline-flex items-center"
                  pillClassName="rounded-[9px] aura-brushed-trim"
                  buttonClassName="h-[26px] px-3 rounded-[9px] text-xs font-semibold inline-flex items-center gap-1.5 transition-colors whitespace-nowrap focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#D4943A]"
                  activeTextClassName="text-[#141518] dark:text-[#F4F4F5]"
                  inactiveTextClassName="text-[#71717A] dark:text-[#8E92A4] hover:text-[#27272A] dark:hover:text-[#D4D4D8]"
                  renderContent={(tab, active) => {
                    const Icon =
                      tab.value === 'chat' ? MessageSquare : BookOpenCheck;
                    return (
                      <>
                        <Icon
                          className={`w-3.5 h-3.5 ${
                            active ? 'text-[#A66A14] dark:text-[#E2A44D]' : ''
                          }`}
                          aria-hidden="true"
                        />
                        <span>{tab.label}</span>
                      </>
                    );
                  }}
                />

                <span className="hidden xl:inline-flex items-center gap-1.5 pr-1.5 text-[11px] font-medium text-[#71717A] dark:text-[#8E92A4] truncate">
                  {studioTab === 'chat'
                    ? 'Grounded Q&A'
                    : 'Syllabus Coverage'}
                </span>
              </div>

            <div
              className={
                studioTab === 'chat'
                  ? 'flex flex-col flex-1 min-h-0'
                  : 'hidden'
              }
            >
              <ChatPanel
                theme={theme}
                workspaceId={activeWorkspaceId}
                workspaceName={activeWorkspace?.name ?? null}
                isDemoWorkspace={isDemoWorkspace}
                sources={sources}
                selectedSourceIds={selectedSourceIds}
                conversations={conversations}
                activeConversationId={activeConversationId}
                messages={messages}
                isStreaming={isStreaming}
                streamStatus={streamStatus}
                streamError={streamError}
                onSelectConversation={handleSelectConversationVoid}
                onNewConversation={handleNewConversation}
                onDeleteConversation={async (id) => setPendingDelete({
                  title: 'Delete conversation?',
                  description: 'All messages in this conversation will be removed.',
                  remove: () => handleDeleteConversation(id),
                })}
                onDeleteUserMessage={async (id) => setPendingDelete({
                  title: 'Delete question?',
                  description: 'Your question will be removed from this conversation.',
                  remove: () => handleDeleteUserMessage(id),
                })}
                onSendQuestion={handleSendQuestion}
                preferredProvider={isDemoWorkspace ? 'default' : preferredProvider}
                allowWebSearch={!isDemoWorkspace && allowWebSearch}
                onChangePreferredProvider={setPreferredProvider}
                onToggleWebSearch={setAllowWebSearch}
                onRetryWithWebSearch={handleRetryWithWebSearch}
                onStopStreaming={handleStopStreaming}
                onCitationClick={handleCitationClick}
              />
            </div>

            {studioTab === 'audit' && (
              <Suspense fallback={null}>
                <CurriculumAuditPanel
                  isDemoWorkspace={isDemoWorkspace}
                  sources={sources}
                  activeAudit={activeAudit}
                  loadingAudit={loadingAudit}
                  runningAudit={runningAudit}
                  auditError={auditError}
                  onRunAudit={handleRunAudit}
                  onCitationClick={handleCitationClick}
                  onPromptSignIn={handleOpenAuthModal}
                />
              </Suspense>
            )}
            </Squircle>
          </div>

          {/* Minimal Anodized Split-Pane Handle (Desktop only) */}
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize study studio and PDF viewer panes"
            tabIndex={0}
            onMouseDown={startResize}
            onKeyDown={(e) => {
              if (e.key === 'ArrowLeft') setStudioWidthPct((w) => Math.max(36, w - 3));
              if (e.key === 'ArrowRight') setStudioWidthPct((w) => Math.min(64, w + 3));
            }}
            className="hidden lg:flex w-3 shrink-0 cursor-col-resize items-center justify-center group focus-visible:outline-none"
          >
            <span
              aria-hidden="true"
              className="w-[4px] h-9 rounded-full aura-brushed-metal border border-black/[0.08] dark:border-white/[0.12] group-hover:h-12 group-hover:border-[#D4943A]/60 group-focus-visible:border-[#D4943A] transition-all duration-150"
            />
          </div>

          {/* Panel 3: Archival PDF.js Viewer */}
          <div
            className={`${
              mobilePane === 'pdf' ? 'flex' : 'hidden'
            } lg:flex flex-col flex-1 min-h-0 min-w-0`}
          >
            <PdfViewerPane
              apiClient={apiClient}
              workspaceId={activeWorkspaceId}
              sources={sources}
              activeSourceId={viewerSourceId}
              activePage={viewerPage}
              activeCitation={activeCitation}
              theme={theme}
              onSelectSource={handleViewerSelectSource}
              onPageChange={handleViewerPageChange}
              onClearCitation={handleClearCitation}
            />
          </div>
        </div>
      </main>
        </>
      )}

      {/* Modals surfaced strictly on demand */}
      {authModalOpen && (
        <Suspense fallback={null}>
          <AuthModal
            isOpen={authModalOpen}
            isOfflineDemo={apiClient.isOfflineDemo}
            onClose={handleCloseAuthModal}
            onSignIn={handleSignIn}
          />
        </Suspense>
      )}

      {uploadModalOpen && (
        <Suspense fallback={null}>
          <UploadModal
            isOpen={uploadModalOpen}
            isOfflineDemo={apiClient.isOfflineDemo}
            workspaceName={activeWorkspace?.name ?? null}
            isOnboarding={uploadOnboarding}
            quotaUsage={quotaUsage}
            onClose={handleCloseUploadModal}
            onUpload={handleUploadSource}
          />
        </Suspense>
      )}
    </div>
  );
}
