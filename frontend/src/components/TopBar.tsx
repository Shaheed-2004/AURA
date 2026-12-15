import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import { createPortal } from 'react-dom';
import { motion } from 'motion/react';
import {
  Check,
  ChevronDown,
  LayoutGrid,
  Lock,
  LogOut,
  Moon,
  Plus,
  ShieldCheck,
  Sun,
  Trash2,
  User,
} from 'lucide-react';
import type { AuthUser, Workspace } from '../types/contracts';
import { Squircle } from './Squircle';
import brandAdLogoUrl from '../assets/images/brand_ad_logo.webp';

interface TopBarProps {
  view: 'home' | 'studio';
  isOfflineDemo: boolean;
  theme: 'dark' | 'light';
  onToggleTheme: () => void;
  user: AuthUser | null;
  demoWorkspace: Workspace | null;
  ownedWorkspaces: Workspace[];
  activeWorkspace: Workspace | null;
  privacyDismissed: boolean;
  onGoHome: () => void;
  onSelectWorkspace: (workspaceId: string) => void;
  onCreateWorkspace: (name: string) => Promise<void>;
  onDeleteWorkspace: (workspaceId: string) => Promise<void>;
  onOpenAuthModal: () => void;
  onSignOut: () => Promise<void>;
  onShowPrivacy: () => void;
}

export const TopBar = memo(function TopBar({
  view,
  isOfflineDemo,
  theme,
  onToggleTheme,
  user,
  demoWorkspace,
  ownedWorkspaces,
  activeWorkspace,
  privacyDismissed,
  onGoHome,
  onSelectWorkspace,
  onCreateWorkspace,
  onDeleteWorkspace,
  onOpenAuthModal,
  onSignOut,
  onShowPrivacy,
}: TopBarProps) {
  const [wsOpen, setWsOpen] = useState(false);
  const [menuPos, setMenuPos] = useState<{ top: number; left: number }>({
    top: 56,
    left: 12,
  });
  const [creating, setCreating] = useState(false);
  const [newWsName, setNewWsName] = useState('');
  const [wsError, setWsError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  const syncMenuPosition = useCallback(() => {
    const trigger = dropdownRef.current;
    if (!trigger) return;
    const rect = trigger.getBoundingClientRect();
    const menuWidth = Math.min(320, window.innerWidth - 24);
    const left = Math.round(
      Math.max(12, Math.min(rect.left, window.innerWidth - menuWidth - 12)),
    );
    const top = Math.round(rect.bottom + 8);
    setMenuPos({ top, left });
  }, []);

  useLayoutEffect(() => {
    if (!wsOpen) return;
    syncMenuPosition();
    window.addEventListener('resize', syncMenuPosition);
    window.addEventListener('scroll', syncMenuPosition, true);
    return () => {
      window.removeEventListener('resize', syncMenuPosition);
      window.removeEventListener('scroll', syncMenuPosition, true);
    };
  }, [wsOpen, syncMenuPosition]);

  useEffect(() => {
    if (!wsOpen) return;
    const handleClickOutside = (e: MouseEvent) => {
      const target = e.target as Node;
      const inTrigger = dropdownRef.current?.contains(target) ?? false;
      const inMenu = menuRef.current?.contains(target) ?? false;
      if (!inTrigger && !inMenu) {
        setWsOpen(false);
        setCreating(false);
        setWsError(null);
      }
    };
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setWsOpen(false);
        setCreating(false);
        setWsError(null);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    document.addEventListener('keydown', handleKey);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('keydown', handleKey);
    };
  }, [wsOpen]);

  const handleCreateSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = newWsName.trim();
    if (!trimmed) {
      setWsError('Enter a subject or course name.');
      return;
    }
    setSubmitting(true);
    setWsError(null);
    try {
      await onCreateWorkspace(trimmed);
      setNewWsName('');
      setCreating(false);
      setWsOpen(false);
    } catch (err) {
      setWsError(err instanceof Error ? err.message : 'Could not create workspace.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <header className="relative z-40 h-14 shrink-0 px-3 sm:px-4 flex items-center justify-between gap-2 sm:gap-4 select-none">
      {/* Zone 1: Brand Emblem + Wordmark + Studio Workspace Switcher */}
      <div className="flex items-center gap-2 sm:gap-3 flex-1 md:flex-initial min-w-0">
        <button
          type="button"
          onClick={onGoHome}
          aria-label={
            view === 'studio'
              ? 'Return to all study spaces'
              : 'AURA Academic Understanding and Retrieval Assistant'
          }
          title={view === 'studio' ? 'All Spaces' : 'AURA'}
          className="flex items-center gap-2 shrink-0 rounded-xl px-1.5 py-1 -ml-1.5 hover:bg-black/[0.045] dark:hover:bg-white/[0.06] transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#D4943A]"
        >
          <Squircle
            as="span"
            radius={8.5}
            smoothing={0.82}
            surface="brand"
            className="relative w-7 h-7 shrink-0 bg-black flex items-center justify-center overflow-hidden"
          >
            <img
              src={brandAdLogoUrl}
              alt=""
              aria-hidden="true"
              loading="eager"
              decoding="sync"
              fetchPriority="high"
              className="w-[72%] h-[72%] object-contain select-none pointer-events-none"
            />
          </Squircle>
          <span className="font-serif text-[20px] font-medium tracking-tight text-[#141518] dark:text-[#F5F5F7] whitespace-nowrap">
            AURA
          </span>
        </button>

        {view === 'studio' && (
          <>
            <span
              className="text-black/15 dark:text-white/15 shrink-0 font-light"
              aria-hidden="true"
            >
              /
            </span>

            <div className="relative flex-1 md:flex-initial min-w-0" ref={dropdownRef}>
              <button
                type="button"
                onClick={() => {
                  if (!wsOpen) syncMenuPosition();
                  setWsOpen((v) => !v);
                }}
                aria-expanded={wsOpen}
                aria-haspopup="menu"
                aria-label="Switch workspace"
                className="flex items-center gap-1.5 w-full md:w-auto max-w-full sm:max-w-[290px] md:max-w-[350px] px-2.5 py-1.5 rounded-xl text-xs sm:text-[13px] font-medium text-[#27272A] dark:text-[#E4E4E7] hover:bg-black/[0.045] dark:hover:bg-white/[0.06] transition-colors overflow-hidden focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#D4943A]"
              >
                {activeWorkspace?.is_demo && (
                  <Lock
                    className="w-3.5 h-3.5 text-[#71717A] dark:text-[#71717A] shrink-0"
                    aria-hidden="true"
                  />
                )}
                <span className="truncate min-w-0">
                  {activeWorkspace?.name ?? 'Loading studio…'}
                </span>
                <ChevronDown
                  className="w-3.5 h-3.5 text-[#71717A] shrink-0"
                  aria-hidden="true"
                />
              </button>

              {wsOpen &&
                typeof document !== 'undefined' &&
                createPortal(
                  <div
                    ref={menuRef}
                    style={{ top: menuPos.top, left: menuPos.left }}
                    className="fixed z-[90] w-80 max-w-[calc(100vw-1.5rem)]"
                  >
                    <div className="relative">
                      <Squircle
                        as="div"
                        radius={20}
                        surface="modal"
                        role="menu"
                        aria-label="Workspaces"
                        className="w-full bg-white dark:bg-[#0A0A0B] py-2 backdrop-blur-xl"
                      >
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => {
                      setWsOpen(false);
                      onGoHome();
                    }}
                    className="w-full px-3.5 py-2 text-left flex items-center gap-2 text-xs font-medium text-[#52525B] dark:text-[#A1A1AA] hover:text-[#141518] dark:hover:text-white hover:bg-black/[0.035] dark:hover:bg-white/[0.045] transition-colors"
                  >
                    <LayoutGrid className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                    All Spaces
                  </button>

                  <div className="my-1.5 border-t border-black/[0.06] dark:border-white/[0.06]" />

                  <div className="px-3.5 py-1.5 text-[11px] font-medium text-[#71717A] dark:text-[#8E92A4]">
                    Curated Demo Space
                  </div>
                  {demoWorkspace && (
                    <button
                      type="button"
                      role="menuitem"
                  onClick={() => {
                    onSelectWorkspace(demoWorkspace.id);
                    setWsOpen(false);
                  }}
                  className="w-full px-3.5 py-2.5 text-left flex items-center justify-between gap-2 text-sm hover:bg-black/[0.035] dark:hover:bg-white/[0.045] transition-colors"
                >
                  <div className="min-w-0">
                    <div className="text-[13px] font-medium text-[#141518] dark:text-[#F4F4F5] truncate">
                      {demoWorkspace.name}
                    </div>
                    <div className="text-[11px] text-[#71717A] dark:text-[#8E92A4]">
                      Read-only · Ephemeral Q&amp;A
                    </div>
                  </div>
                  {activeWorkspace?.id === demoWorkspace.id && (
                    <Check
                      className="w-4 h-4 text-[#B47218] dark:text-[#E2A44D] shrink-0"
                      aria-hidden="true"
                    />
                  )}
                </button>
              )}

              <div className="my-2 border-t border-black/[0.06] dark:border-white/[0.06]" />

              <div className="px-3.5 py-1.5 flex items-center justify-between">
                <span className="text-[11px] font-medium text-[#71717A] dark:text-[#8E92A4]">
                  Personal Notebooks
                </span>
                {user && !creating && (
                  <button
                    type="button"
                    onClick={() => {
                      setCreating(true);
                      setWsError(null);
                    }}
                    className="inline-flex items-center gap-1 text-xs font-medium text-[#A66A14] dark:text-[#E2A44D] hover:opacity-80 whitespace-nowrap"
                  >
                    <Plus className="w-3.5 h-3.5" aria-hidden="true" />
                    New
                  </button>
                )}
              </div>

              {!user ? (
                <div className="px-3.5 py-2 text-xs text-[#71717A] dark:text-[#9CA3AF] space-y-2">
                  <p className="leading-relaxed">
                    Sign in with Neon Auth to create owned notebooks, upload PDFs, and
                    run curriculum audits.
                  </p>
                  <button
                    type="button"
                    onClick={() => {
                      setWsOpen(false);
                      onOpenAuthModal();
                    }}
                    className="text-xs font-medium text-[#A66A14] dark:text-[#E2A44D] hover:underline"
                  >
                    Sign in to unlock
                  </button>
                </div>
              ) : (
                <>
                  {creating && (
                    <form
                      onSubmit={handleCreateSubmit}
                      className="mx-3 my-1.5 p-2.5 space-y-2 bg-[#F4F3EF] dark:bg-[#050505] border border-black/[0.07] dark:border-white/[0.09] rounded-xl"
                    >
                      <label htmlFor="new-ws-name" className="sr-only">
                        Workspace name
                      </label>
                      <input
                        id="new-ws-name"
                        type="text"
                        value={newWsName}
                        onChange={(e) => setNewWsName(e.target.value)}
                        placeholder="e.g. PHYS 401 · Quantum Mechanics"
                        maxLength={120}
                        autoFocus
                        className="w-full px-2.5 py-1.5 text-xs bg-white dark:bg-[#0D0D0F] text-[#141518] dark:text-[#F4F4F5] border border-black/10 dark:border-white/12 rounded-lg focus:outline-none focus:border-[#D4943A]"
                      />
                      {wsError && (
                        <p className="text-[11px] text-red-600 dark:text-red-400">
                          {wsError}
                        </p>
                      )}
                      <div className="flex items-center justify-end gap-2">
                        <button
                          type="button"
                          onClick={() => {
                            setCreating(false);
                            setWsError(null);
                          }}
                          className="px-2 py-1 text-[11px] font-medium text-[#71717A] hover:text-[#141518] dark:hover:text-white"
                        >
                          Cancel
                        </button>
                        <button
                          type="submit"
                          disabled={submitting}
                          className="px-3 py-1 text-[11px] font-medium text-[#141518] bg-[#E2A44D] hover:bg-[#D4943A] rounded-lg disabled:opacity-50"
                        >
                          Create
                        </button>
                      </div>
                    </form>
                  )}

                  {ownedWorkspaces.length === 0 ? (
                    <p className="px-3.5 py-2 text-xs text-[#71717A]">
                      No personal notebooks yet.
                    </p>
                  ) : (
                    <div className="max-h-56 overflow-y-auto">
                      {ownedWorkspaces.map((ws) => (
                        <div
                          key={ws.id}
                          className="px-3.5 py-2 flex items-center justify-between gap-2 hover:bg-black/[0.035] dark:hover:bg-white/[0.045]"
                        >
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => {
                              onSelectWorkspace(ws.id);
                              setWsOpen(false);
                            }}
                            className="flex-1 text-left min-w-0"
                          >
                            <div className="text-[13px] font-medium text-[#141518] dark:text-[#F4F4F5] truncate">
                              {ws.name}
                            </div>
                            <div className="text-[11px] text-[#71717A] dark:text-[#8E92A4] tabular-nums">
                              {ws.source_count}{' '}
                              {ws.source_count === 1 ? 'source' : 'sources'}
                            </div>
                          </button>
                          <div className="flex items-center gap-1 shrink-0">
                            {activeWorkspace?.id === ws.id && (
                              <Check
                                className="w-4 h-4 text-[#B47218] dark:text-[#E2A44D]"
                                aria-hidden="true"
                              />
                            )}
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                void onDeleteWorkspace(ws.id).catch((err) => {
                                  setWsError(
                                    err instanceof Error
                                      ? err.message
                                      : 'Could not delete workspace.',
                                  );
                                });
                              }}
                              aria-label={`Delete workspace ${ws.name}`}
                              className="p-1 text-[#71717A] hover:text-red-500 rounded-md transition-colors"
                            >
                              <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </>
              )}
                      </Squircle>
                    </div>
                  </div>,
                  document.body,
                )}
            </div>
          </>
        )}
      </div>

      {/* Zone 2: Quiet Mode Indicator */}
      <div className="hidden md:flex items-center gap-3 text-xs">
        {isOfflineDemo && (
          <span
            className="font-mono text-[11px] tracking-tight text-[#8F5B12] dark:text-[#E2A44D]/90 bg-[#E2A44D]/10 dark:bg-[#E2A44D]/[0.08] border border-[#E2A44D]/25 dark:border-[#E2A44D]/20 px-2.5 py-1 rounded-full whitespace-nowrap shrink-0"
            title="Running deterministically on pre-cached local fixtures with zero external network or LLM calls"
          >
            OFFLINE_DEMO_MODE
          </span>
        )}
      </div>

      {/* Zone 3: Theme Toggle + Privacy Restore + Account */}
      <div className="flex items-center gap-1.5 sm:gap-2 shrink-0">
        {isOfflineDemo && (
          <span className="md:hidden font-mono text-[10px] text-[#8F5B12] dark:text-[#E2A44D] bg-[#E2A44D]/12 border border-[#E2A44D]/25 px-2 py-0.5 rounded-full whitespace-nowrap shrink-0">
            OFFLINE
          </span>
        )}

        {privacyDismissed && (
          <button
            type="button"
            onClick={onShowPrivacy}
            aria-label="Show privacy disclosure"
            title="Privacy disclosure"
            className="w-8 h-8 flex items-center justify-center rounded-[10px] text-[#71717A] dark:text-[#9CA3AF] hover:text-[#141518] dark:hover:text-white hover:bg-black/[0.045] dark:hover:bg-white/[0.06] transition-colors shrink-0"
          >
            <ShieldCheck className="w-4 h-4" aria-hidden="true" />
          </button>
        )}

        {/* Precision Machined Hardware Dark / Light Toggle Switch (Click or Drag) */}
        <ThemeHardwareSwitch theme={theme} onToggleTheme={onToggleTheme} />

        {user ? (
          <div className="flex items-center gap-2">
            <span className="hidden sm:inline-flex items-center gap-1.5 text-xs text-[#52525B] dark:text-[#A1A1AA] max-w-[165px] truncate pl-1">
              <User className="w-3.5 h-3.5 text-[#E2A44D] shrink-0" aria-hidden="true" />
              <span className="truncate">{user.email}</span>
            </span>
            <div className="relative">
              <Squircle
                as="button"
                radius={11}
                surface="keycap"
                type="button"
                onClick={() => void onSignOut()}
                className="h-8 inline-flex items-center gap-1.5 px-3 text-xs font-medium text-[#27272A] dark:text-[#E4E4E7] bg-white/85 dark:bg-[#111114] hover:bg-white dark:hover:bg-[#1A1A1E] active:translate-y-[0.5px] transition-all whitespace-nowrap shrink-0"
              >
                <LogOut className="w-3.5 h-3.5" aria-hidden="true" />
                Sign Out
              </Squircle>
            </div>
          </div>
        ) : (
          <div className="relative">
            <Squircle
              as="button"
              radius={11}
              surface="solid"
              type="button"
              onClick={onOpenAuthModal}
              className="h-8 inline-flex items-center px-4 text-xs font-semibold text-white dark:text-[#111215] bg-[#141518] dark:bg-[#F3F4F6] hover:bg-[#27272A] dark:hover:bg-white active:translate-y-[0.5px] transition-all whitespace-nowrap shrink-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#D4943A]"
            >
              Sign In
            </Squircle>
          </div>
        )}
      </div>
    </header>
  );
});

const THEME_PUCK_TRAVEL = 30;

const ThemeHardwareSwitch = memo(function ThemeHardwareSwitch({
  theme,
  onToggleTheme,
}: {
  theme: 'dark' | 'light';
  onToggleTheme: () => void;
}) {
  const switchRef = useRef<HTMLButtonElement | null>(null);
  const [dragPuckX, setDragPuckX] = useState<number | null>(null);
  const suppressNextClickRef = useRef(false);

  const sessionRef = useRef<{
    pointerId: number;
    startClientX: number;
    lastClientX: number;
    lastTime: number;
    velocityX: number;
    startPuckX: number;
    currentPuckX: number;
    isDragging: boolean;
  } | null>(null);

  const handlePointerDown = (e: ReactPointerEvent<HTMLButtonElement>) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    const startPuckX = theme === 'dark' ? THEME_PUCK_TRAVEL : 0;
    sessionRef.current = {
      pointerId: e.pointerId,
      startClientX: e.clientX,
      lastClientX: e.clientX,
      lastTime: performance.now(),
      velocityX: 0,
      startPuckX,
      currentPuckX: startPuckX,
      isDragging: false,
    };
  };

  const handlePointerMove = (e: ReactPointerEvent<HTMLButtonElement>) => {
    const session = sessionRef.current;
    if (!session || session.pointerId !== e.pointerId) return;

    const dx = e.clientX - session.startClientX;
    if (!session.isDragging) {
      if (Math.abs(dx) < 3) return;
      session.isDragging = true;
      suppressNextClickRef.current = true;
      try {
        switchRef.current?.setPointerCapture(e.pointerId);
      } catch {
        // Ignore if pointer capture is unavailable
      }
    }

    const now = performance.now();
    const dt = Math.max(1, now - session.lastTime);
    const instantVx = (e.clientX - session.lastClientX) / dt;
    session.velocityX = session.velocityX * 0.45 + instantVx * 0.55;
    session.lastClientX = e.clientX;
    session.lastTime = now;

    const nextX = Math.max(
      0,
      Math.min(THEME_PUCK_TRAVEL, session.startPuckX + dx),
    );
    session.currentPuckX = nextX;
    setDragPuckX(nextX);
  };

  const finishDrag = (
    e: ReactPointerEvent<HTMLButtonElement>,
    cancelled = false,
  ) => {
    const session = sessionRef.current;
    if (!session || session.pointerId !== e.pointerId) return;
    sessionRef.current = null;

    if (!session.isDragging) return;

    try {
      if (switchRef.current?.hasPointerCapture(e.pointerId)) {
        switchRef.current.releasePointerCapture(e.pointerId);
      }
    } catch {
      // Ignore already released capture
    }

    let targetDark = session.currentPuckX >= THEME_PUCK_TRAVEL / 2;
    if (!cancelled && Math.abs(session.velocityX) > 0.32) {
      targetDark = session.velocityX > 0;
    }

    setDragPuckX(null);
    if (!cancelled && targetDark !== (theme === 'dark')) {
      onToggleTheme();
    }

    globalThis.setTimeout(() => {
      suppressNextClickRef.current = false;
    }, 0);
  };

  const isDragging = dragPuckX !== null;
  const effectiveX = isDragging
    ? dragPuckX
    : theme === 'dark'
      ? THEME_PUCK_TRAVEL
      : 0;
  const previewDark = isDragging
    ? dragPuckX >= THEME_PUCK_TRAVEL / 2
    : theme === 'dark';

  return (
    <button
      ref={switchRef}
      type="button"
      role="switch"
      aria-checked={theme === 'dark'}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={(e) => finishDrag(e, false)}
      onPointerCancel={(e) => finishDrag(e, true)}
      onLostPointerCapture={(e) => finishDrag(e, false)}
      onClick={(e) => {
        if (suppressNextClickRef.current) {
          e.preventDefault();
          return;
        }
        onToggleTheme();
      }}
      aria-label={
        theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'
      }
      title={
        theme === 'dark'
          ? 'Click or drag left for Light Mode (Lamp Off)'
          : 'Click or drag right for Dark Mode (Lamp On)'
      }
      className={`group relative w-[62px] h-[32px] rounded-full aura-toggle-track shrink-0 select-none touch-none transition-all duration-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#D4943A] ${
        isDragging ? 'cursor-grabbing' : 'cursor-pointer'
      }`}
    >
      {/* Machined Satin-Aluminum / Space-Black Titanium Sliding Puck */}
      <motion.span
        aria-hidden="true"
        initial={false}
        animate={{
          x: effectiveX,
          scale: isDragging ? 0.96 : 1,
        }}
        whileTap={{ scale: 0.94 }}
        transition={
          isDragging
            ? { duration: 0 }
            : { type: 'spring', stiffness: 520, damping: 32 }
        }
        className="pointer-events-none absolute left-[3px] top-[3px] w-[26px] h-[26px] rounded-full aura-metal-puck"
      />

      {/* Sun Icon (dead-center in left 26x26 track slot) */}
      <span className="pointer-events-none absolute left-[3px] top-[3px] z-10 w-[26px] h-[26px] flex items-center justify-center">
        <Sun
          strokeWidth={2.2}
          className={`w-3.5 h-3.5 transition-all duration-150 ${
            !previewDark
              ? 'text-[#141518] scale-100'
              : 'text-[#3B2104]/60 scale-90'
          }`}
          aria-hidden="true"
        />
      </span>

      {/* Moon Icon (dead-center in right 26x26 track slot) */}
      <span className="pointer-events-none absolute right-[3px] top-[3px] z-10 w-[26px] h-[26px] flex items-center justify-center">
        <Moon
          strokeWidth={2.15}
          className={`w-3.5 h-3.5 transition-all duration-150 ${
            previewDark
              ? 'text-[#F8CE7F] drop-shadow-[0_0_5px_rgba(248,206,127,0.45)] scale-100'
              : 'text-[#5C5F69]/80 scale-90'
          }`}
          aria-hidden="true"
        />
      </span>
    </button>
  );
});
