import { ShieldCheck, X } from 'lucide-react';
import { Squircle } from './Squircle';

interface PrivacyBannerProps {
  offline: boolean;
  onDismiss: () => void;
}

export function PrivacyBanner({ onDismiss, offline }: PrivacyBannerProps) {
  return (
    <div className="mx-3 sm:mx-5 mb-2 shrink-0 relative z-30">
      <Squircle
        as="div"
        radius={14}
        surface="card"
        role="region"
        aria-label="Data handling and privacy disclosure"
        className="bg-white/75 dark:bg-[#050505] px-3.5 py-2 flex items-center justify-between gap-3 text-xs text-[#52525B] dark:text-[#9CA3AF]"
      >
      <div className="flex items-center gap-2.5 min-w-0">
        <ShieldCheck
          className="w-3.5 h-3.5 text-[#A66A14] dark:text-[#E2A44D] shrink-0"
          aria-hidden="true"
        />
        <p className="leading-snug">
          <span className="font-medium text-[#18181B] dark:text-[#E4E4E7]">
            Privacy
          </span>{' '}
          {offline
            ? 'Offline demo. Simulated accounts, documents and answers stay in this browser. Use sample data only.'
            : 'PDFs stay in private cloud storage. Google receives extracted text and queries for embeddings. Groq or Gemini receives your question and selected excerpts. Follow-ups can include recent questions. If enabled, web search sends a standalone query. Use only material you can share.'}
        </p>
      </div>
      <button
        type="button"
        onClick={onDismiss}
        aria-label="Dismiss privacy disclosure"
        className="p-1 text-[#71717A] hover:text-[#18181B] dark:hover:text-white rounded-lg transition-colors shrink-0"
      >
        <X className="w-3.5 h-3.5" aria-hidden="true" />
      </button>
      </Squircle>
    </div>
  );
}
