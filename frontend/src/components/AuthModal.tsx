import { useEffect, useState } from 'react';
import { Lock, X } from 'lucide-react';
import { motion } from 'motion/react';
import { ApiClientError } from '../api/client';
import { Squircle } from './Squircle';

interface AuthModalProps {
  isOpen: boolean;
  isOfflineDemo: boolean;
  onClose: () => void;
  onSignIn: (email: string, password: string, mode: 'signin' | 'signup') => Promise<void>;
}

export function AuthModal({
  isOpen,
  isOfflineDemo,
  onClose,
  onSignIn,
}: AuthModalProps) {
  const [mode, setMode] = useState<'signin' | 'signup'>('signin');
  const [email, setEmail] = useState(isOfflineDemo ? 'student@example.com' : '');
  const [password, setPassword] = useState(isOfflineDemo ? 'demo-password' : '');
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!isOpen) {
      if (!isOfflineDemo) setPassword('');
      setError(null);
      return;
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isOpen, onClose, isOfflineDemo]);

  if (!isOpen) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    if (!email.trim() || !password.trim()) {
      setError('Enter both email and password to continue.');
      return;
    }
    setLoading(true);
    try {
      await onSignIn(email, password, mode);
      onClose();
    } catch (err) {
      if (err instanceof ApiClientError) {
        setError(err.message);
      } else {
        setError('Unable to sign in right now. Please try again.');
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/45 dark:bg-black/70 backdrop-blur-sm flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="auth-modal-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <motion.div
        initial={{ opacity: 0, scale: 0.97, y: 8 }}
        animate={{ opacity: 1, scale: 1, y: 0 }}
        transition={{ duration: 0.18, ease: [0.16, 1, 0.3, 1] }}
        className="relative w-full max-w-md"
      >
        <Squircle
          radius={22}
          surface="modal"
          className="w-full bg-white dark:bg-[#09090B] overflow-hidden"
        >
        <div className="px-6 pt-6 pb-4 border-b border-black/[0.06] dark:border-white/[0.06] flex items-start justify-between gap-4">
          <div>
            <h2
              id="auth-modal-title"
              className="font-serif text-2xl font-medium tracking-tight text-[#141518] dark:text-[#FAFAFA]"
            >
              {mode === 'signin' ? 'Enter your studio' : 'Create your studio'}
            </h2>
            <p className="text-xs text-[#71717A] dark:text-[#9CA3AF] mt-1">
              {isOfflineDemo ? 'Local simulation · Use the sample credentials' : 'Neon Auth · Private spaces and saved conversations'}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close sign in dialog"
            className="p-1.5 text-[#71717A] hover:text-[#141518] dark:hover:text-white rounded-lg transition-colors"
          >
            <X className="w-4 h-4" aria-hidden="true" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="p-6 space-y-4">
          {isOfflineDemo && (
            <div className="relative">
              <Squircle
                radius={13}
                surface="card"
                className="px-3.5 py-2.5 bg-[#F4F3EF] dark:bg-[#121215] text-xs text-[#52525B] dark:text-[#A1A1AA] leading-relaxed"
              >
                <span className="font-mono text-[11px] font-medium text-[#A66A14] dark:text-[#E2A44D]">
                  OFFLINE_DEMO_MODE
                </span>{' '}
                simulates sign-in, uploads, processing, chat and audits in memory. Do not enter a real password.
              </Squircle>
            </div>
          )}

          <div className="space-y-1.5">
            <label
              htmlFor="neon-auth-email"
              className="block text-xs font-medium text-[#3F3F46] dark:text-[#D4D4D8]"
            >
              Email address
            </label>
            <input
              id="neon-auth-email"
              type="email"
              autoComplete="username"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="name@university.edu"
              className="w-full px-3.5 py-2.5 text-sm bg-[#F8F7F4] dark:bg-black text-[#141518] dark:text-[#F4F4F5] border border-black/10 dark:border-white/12 rounded-xl focus:outline-none focus:border-[#D4943A] focus:ring-2 focus:ring-[#D4943A]/20 transition-all"
            />
          </div>

          <div className="space-y-1.5">
            <label
              htmlFor="neon-auth-password"
              className="block text-xs font-medium text-[#3F3F46] dark:text-[#D4D4D8]"
            >
              Password
            </label>
            <input
              id="neon-auth-password"
              type="password"
              autoComplete={mode === 'signup' ? 'new-password' : 'current-password'}
              required
              minLength={mode === 'signup' ? 8 : 1}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="w-full px-3.5 py-2.5 text-sm bg-[#F8F7F4] dark:bg-black text-[#141518] dark:text-[#F4F4F5] border border-black/10 dark:border-white/12 rounded-xl focus:outline-none focus:border-[#D4943A] focus:ring-2 focus:ring-[#D4943A]/20 transition-all"
            />
          </div>

          {error && (
            <div className="relative">
              <Squircle
                radius={13}
                surface="danger"
                role="alert"
                className="px-3.5 py-2.5 text-xs text-red-700 dark:text-red-300 bg-red-500/10"
              >
                {error}
              </Squircle>
            </div>
          )}

          <div className="relative">
            <Squircle
              as="button"
              radius={12}
              surface="solid"
              type="submit"
              disabled={loading}
              className="w-full py-2.5 px-4 text-sm font-semibold text-white dark:text-[#111215] bg-[#141518] dark:bg-[#E2A44D] hover:bg-[#27272A] dark:hover:bg-[#EBB364] transition-colors disabled:opacity-50"
            >
              {loading
                ? 'Authenticating…'
                : mode === 'signin'
                  ? 'Continue with Neon Auth'
                  : 'Create Account with Neon Auth'}
            </Squircle>
          </div>

          <div className="pt-3 border-t border-black/[0.06] dark:border-white/[0.06] flex items-center justify-between text-xs text-[#71717A] dark:text-[#8E92A4]">
            <span className="inline-flex items-center gap-1.5">
              <Lock className="w-3.5 h-3.5" aria-hidden="true" />
              JWKS bearer token
            </span>
            <button
              type="button"
              onClick={() => {
                setMode((m) => (m === 'signin' ? 'signup' : 'signin'));
                setError(null);
              }}
              className="font-medium text-[#A66A14] dark:text-[#E2A44D] hover:underline"
            >
              {mode === 'signin' ? 'Need an account?' : 'Have an account?'}
            </button>
          </div>
        </form>
        </Squircle>
      </motion.div>
    </div>
  );
}
