import { useMemo, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  FileSearch,
  Info,
  Loader2,
  Lock,
  Play,
  XCircle,
} from 'lucide-react';
import type {
  ActiveCitationTarget,
  AuditCitation,
  AuditTopic,
  CurriculumAudit,
  SourceDocument,
  TopicCoverageStatus,
} from '../types/contracts';
import { Squircle } from './Squircle';
import {
  DraggableSegmentedControl,
  type SegmentedItem,
} from './DraggableSegmentedControl';

const AUDIT_FILTER_OPTIONS: readonly SegmentedItem<'all' | TopicCoverageStatus>[] = [
  { value: 'all', label: 'All' },
  { value: 'covered', label: 'Covered' },
  { value: 'weak', label: 'Weak' },
  { value: 'missing', label: 'Missing' },
];

interface CurriculumAuditPanelProps {
  isDemoWorkspace: boolean;
  sources: SourceDocument[];
  activeAudit: CurriculumAudit | null;
  loadingAudit: boolean;
  runningAudit: boolean;
  auditError: string | null;
  onRunAudit: (
    syllabusSourceId: string,
    comparisonSourceIds: string[],
  ) => Promise<void>;
  onCitationClick: (target: ActiveCitationTarget) => void;
  onPromptSignIn: () => void;
}

function TopicStatusBadge({ status }: { status: TopicCoverageStatus }) {
  switch (status) {
    case 'covered':
      return (
        <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700 dark:text-emerald-400 bg-emerald-500/10 border border-emerald-500/20 px-2 py-0.5 rounded-md whitespace-nowrap">
          <CheckCircle2 className="w-3 h-3" aria-hidden="true" />
          covered
        </span>
      );
    case 'weak':
      return (
        <span className="inline-flex items-center gap-1 text-[11px] font-medium text-amber-700 dark:text-amber-300 bg-amber-500/10 border border-amber-500/25 px-2 py-0.5 rounded-md whitespace-nowrap">
          <AlertTriangle className="w-3 h-3" aria-hidden="true" />
          weak
        </span>
      );
    case 'missing':
      return (
        <span className="inline-flex items-center gap-1 text-[11px] font-medium text-red-700 dark:text-red-400 bg-red-500/10 border border-red-500/20 px-2 py-0.5 rounded-md whitespace-nowrap">
          <XCircle className="w-3 h-3" aria-hidden="true" />
          missing
        </span>
      );
  }
}

export function CurriculumAuditPanel({
  isDemoWorkspace,
  sources,
  activeAudit,
  loadingAudit,
  runningAudit,
  auditError,
  onRunAudit,
  onCitationClick,
  onPromptSignIn,
}: CurriculumAuditPanelProps) {
  const readySyllabi = useMemo(
    () => sources.filter((s) => s.status === 'ready' && s.doc_type === 'syllabus'),
    [sources],
  );
  const readyComparisons = useMemo(
    () =>
      sources.filter(
        (s) =>
          s.status === 'ready' &&
          (s.doc_type === 'notes' || s.doc_type === 'pyq'),
      ),
    [sources],
  );

  const [selectedSyllabusId, setSelectedSyllabusId] = useState<string>('');
  /** null means default (all ready comparisons selected); [] means user explicitly unchecked all */
  const [selectedComparisonIds, setSelectedComparisonIds] = useState<string[] | null>(null);
  const [statusFilter, setStatusFilter] = useState<'all' | TopicCoverageStatus>('all');

  const effectiveSyllabusId =
    selectedSyllabusId && readySyllabi.some((s) => s.id === selectedSyllabusId)
      ? selectedSyllabusId
      : (readySyllabi[0]?.id ?? '');

  const effectiveComparisonIds =
    selectedComparisonIds !== null
      ? selectedComparisonIds.filter((id) =>
          readyComparisons.some((c) => c.id === id),
        )
      : readyComparisons.map((c) => c.id);

  const toggleComparison = (id: string) => {
    setSelectedComparisonIds((prev) => {
      const base =
        prev === null
          ? readyComparisons.map((c) => c.id)
          : prev.filter((x) => readyComparisons.some((c) => c.id === x));
      if (base.includes(id)) {
        return base.filter((x) => x !== id);
      }
      return [...base, id];
    });
  };

  const groupedModules = useMemo(() => {
    if (!activeAudit || activeAudit.status !== 'ready') return [];
    const filtered =
      statusFilter === 'all'
        ? activeAudit.topics
        : activeAudit.topics.filter((t) => t.status === statusFilter);

    const groups = new Map<string, AuditTopic[]>();
    for (const topic of filtered) {
      const key = topic.module ?? 'General Syllabus Topics';
      const arr = groups.get(key) ?? [];
      arr.push(topic);
      groups.set(key, arr);
    }
    return Array.from(groups.entries());
  }, [activeAudit, statusFilter]);

  const counts = useMemo(() => {
    const topics = activeAudit?.topics ?? [];
    const total = topics.length;
    const covered = topics.filter((t) => t.status === 'covered').length;
    const weak = topics.filter((t) => t.status === 'weak').length;
    const missing = topics.filter((t) => t.status === 'missing').length;
    return { total, covered, weak, missing };
  }, [activeAudit]);

  const handleAuditCitationClick = (c: AuditCitation) => {
    onCitationClick({
      source_id: c.source_id,
      source_name: c.source_name,
      page_start: c.page_start,
      page_end: c.page_end,
      excerpt: c.excerpt,
      extraction_method: c.extraction_method ?? 'embedded',
      chunk_id: c.chunk_id,
      triggered_at: Date.now(),
    });
  };

  return (
    <div className="flex-1 overflow-y-auto px-5 sm:px-6 py-5 space-y-5">
      {/* Audit Runner / Read-only Demo Bar */}
      {isDemoWorkspace ? (
        <div className="relative">
          <Squircle
            radius={18}
            surface="card"
            className="bg-[#FAF9F7] dark:bg-[#0B0B0D] p-4 flex flex-wrap items-center justify-between gap-3"
          >
            <div className="flex items-start gap-2.5 min-w-0">
              <Lock
                className="w-4 h-4 text-[#71717A] shrink-0 mt-0.5"
                aria-hidden="true"
              />
              <div className="space-y-0.5">
                <p className="text-xs font-semibold text-[#141518] dark:text-[#F4F4F5]">
                  Pre-seeded Read-Only Curriculum Audit
                </p>
                <p className="text-xs text-[#71717A] dark:text-[#9CA3AF]">
                  Comparing{' '}
                  <span className="text-[#27272A] dark:text-[#D4D4D8] font-medium">
                    CS701_Syllabus_2026.pdf
                  </span>{' '}
                  against lecture notes. Running new audits is disabled in Demo mode.
                </p>
              </div>
            </div>
            <div className="flex items-center gap-2.5 shrink-0">
              <button
                type="button"
                disabled
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-[#71717A] bg-black/[0.04] dark:bg-white/[0.04] border border-black/[0.06] dark:border-white/[0.06] rounded-xl cursor-not-allowed whitespace-nowrap"
              >
                <Play className="w-3 h-3" aria-hidden="true" />
                Run Audit (Read-only)
              </button>
              <button
                type="button"
                onClick={onPromptSignIn}
                aria-label="Sign in to run curriculum audits"
                className="text-xs font-medium text-[#A66A14] dark:text-[#E2A44D] hover:underline whitespace-nowrap"
              >
                Sign in
              </button>
            </div>
          </Squircle>
        </div>
      ) : (
        <div className="relative">
          <Squircle
            radius={18}
            surface="card"
            className="bg-[#FAF9F7] dark:bg-[#0B0B0D] p-4 space-y-3.5"
          >
            <div className="flex items-center justify-between gap-2">
              <h2 className="font-serif text-lg font-medium text-[#141518] dark:text-[#FAFAFA]">
                Curriculum Coverage Analyzer
              </h2>
              <div className="relative shrink-0">
                <Squircle
                  as="button"
                  radius={12}
                  surface="solid"
                  type="button"
                  disabled={
                    runningAudit ||
                    !effectiveSyllabusId ||
                    effectiveComparisonIds.length === 0
                  }
                  onClick={() =>
                    void onRunAudit(effectiveSyllabusId, effectiveComparisonIds)
                  }
                  className="inline-flex items-center gap-1.5 px-3.5 py-1.5 text-xs font-semibold text-white dark:text-[#111215] bg-[#141518] dark:bg-[#E2A44D] hover:bg-[#27272A] dark:hover:bg-[#EBB364] transition-colors disabled:opacity-40 whitespace-nowrap"
                >
                  {runningAudit ? (
                    <>
                      <Loader2 className="w-3.5 h-3.5 animate-spin" aria-hidden="true" />
                      Auditing…
                    </>
                  ) : (
                    <>
                      <Play className="w-3.5 h-3.5" aria-hidden="true" />
                      Run Audit
                    </>
                  )}
                </Squircle>
              </div>
            </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
            <div className="space-y-1.5">
              <label
                htmlFor="audit-syllabus-select"
                className="block font-medium text-[#3F3F46] dark:text-[#D4D4D8]"
              >
                Syllabus (<code className="font-mono">syllabus</code>)
              </label>
              {readySyllabi.length === 0 ? (
                <p className="text-[#71717A] py-1.5">
                  Upload a ready PDF tagged <code className="font-mono">syllabus</code>.
                </p>
              ) : (
                <select
                  id="audit-syllabus-select"
                  value={effectiveSyllabusId}
                  onChange={(e) => setSelectedSyllabusId(e.target.value)}
                  className="w-full px-3 py-2 bg-white dark:bg-[#050505] border border-black/10 dark:border-white/12 rounded-xl text-[#141518] dark:text-[#F4F4F5] focus:outline-none focus:border-[#D4943A]"
                >
                  {readySyllabi.map((s) => (
                    <option key={s.id} value={s.id} className="dark:bg-[#0A0A0B]">
                      {s.filename}
                    </option>
                  ))}
                </select>
              )}
            </div>

            <div className="space-y-1.5">
              <span className="block font-medium text-[#3F3F46] dark:text-[#D4D4D8]">
                Comparison (<code className="font-mono">notes</code> /{' '}
                <code className="font-mono">pyq</code>)
              </span>
              {readyComparisons.length === 0 ? (
                <p className="text-[#71717A] py-1.5">
                  Upload at least one ready <code className="font-mono">notes</code> or{' '}
                  <code className="font-mono">pyq</code> PDF.
                </p>
              ) : (
                <div className="space-y-1.5 max-h-24 overflow-y-auto border border-black/[0.08] dark:border-white/[0.1] rounded-xl p-2.5 bg-white dark:bg-[#050505]">
                  {readyComparisons.map((src) => {
                    const checked = effectiveComparisonIds.includes(src.id);
                    return (
                      <label
                        key={src.id}
                        className="flex items-center gap-2 text-xs text-[#27272A] dark:text-[#E4E4E7] cursor-pointer"
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleComparison(src.id)}
                          className="h-3.5 w-3.5 rounded accent-[#D4943A]"
                        />
                        <span className="truncate">{src.filename}</span>
                        <span className="font-mono text-[10px] text-[#71717A]">
                          {src.doc_type}
                        </span>
                      </label>
                    );
                  })}
                </div>
              )}
            </div>
          </div>

          </Squircle>
        </div>
      )}

      {auditError && (
        <div className="relative">
          <Squircle
            radius={13}
            surface="danger"
            role="alert"
            className="px-3.5 py-2.5 bg-red-500/10 flex items-start gap-2 text-xs text-red-700 dark:text-red-300"
          >
            <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" aria-hidden="true" />
            <span>{auditError}</span>
          </Squircle>
        </div>
      )}

      {/* Loading / Processing */}
      {(loadingAudit || activeAudit?.status === 'processing') && (
        <div className="relative">
          <Squircle
            radius={18}
            surface="card"
            className="bg-[#FAF9F7] dark:bg-[#0B0B0D] p-10 text-center space-y-2.5"
          >
            <Loader2
              className="w-5 h-5 animate-spin text-[#A66A14] dark:text-[#E2A44D] mx-auto"
              aria-hidden="true"
            />
            <p className="text-sm font-medium text-[#141518] dark:text-[#F4F4F5]">
              Auditing syllabus coverage…
            </p>
            <p className="text-xs text-[#71717A] dark:text-[#9CA3AF]">
              Evaluating semantic and lexical evidence across selected notes &amp; PYQs.
            </p>
          </Squircle>
        </div>
      )}

      {/* Failed */}
      {activeAudit?.status === 'failed' && (
        <div className="relative">
          <Squircle
            radius={18}
            surface="danger"
            role="alert"
            className="bg-red-500/10 p-4 flex items-start gap-2.5 text-xs text-red-700 dark:text-red-300"
          >
            <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" aria-hidden="true" />
            <div>
              <p className="font-semibold">Curriculum audit failed</p>
              <p className="mt-0.5">
                {activeAudit.error_message ??
                  'An unexpected error occurred while analyzing coverage.'}
              </p>
            </div>
          </Squircle>
        </div>
      )}

      {/* Empty Authenticated State */}
      {!loadingAudit && !activeAudit && !isDemoWorkspace && (
        <div className="relative">
          <Squircle
            radius={18}
            surface="card"
            className="bg-[#FAF9F7] dark:bg-[#0B0B0D] p-10 text-center space-y-2"
          >
            <p className="font-serif text-lg font-medium text-[#141518] dark:text-[#FAFAFA]">
              Ready to map your syllabus
            </p>
            <p className="text-xs text-[#71717A] dark:text-[#9CA3AF] max-w-sm mx-auto leading-relaxed">
              Run an audit above to identify covered, weak, and missing topics with
              exact-page citations across your coursework.
            </p>
          </Squircle>
        </div>
      )}

      {/* Ready Results */}
      {activeAudit?.status === 'ready' && (
        <div className="space-y-5">
          {/* Proportional Coverage Summary Bar + Filter Tabs */}
          <div className="relative">
            <Squircle
              radius={18}
              surface="card"
              className="bg-[#FAF9F7] dark:bg-[#0B0B0D] p-4 space-y-3.5"
            >
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center flex-wrap gap-2.5 text-xs tabular-nums">
                  <span className="font-semibold text-[#141518] dark:text-[#F4F4F5]">
                    {counts.total} topics
                  </span>
                  <span className="text-black/20 dark:text-white/20" aria-hidden="true">
                    ·
                  </span>
                  <span className="text-emerald-700 dark:text-emerald-400 font-medium">
                    {counts.covered} covered
                  </span>
                  <span className="text-black/20 dark:text-white/20" aria-hidden="true">
                    ·
                  </span>
                  <span className="text-amber-700 dark:text-amber-300 font-medium">
                    {counts.weak} weak
                  </span>
                  <span className="text-black/20 dark:text-white/20" aria-hidden="true">
                    ·
                  </span>
                  <span className="text-red-700 dark:text-red-400 font-medium">
                    {counts.missing} missing
                  </span>
                </div>

                <DraggableSegmentedControl
                  value={statusFilter}
                  options={AUDIT_FILTER_OPTIONS}
                  onChange={setStatusFilter}
                  role="group"
                  ariaLabel="Filter topics by coverage status"
                  radius={12}
                  wellClassName="p-1 bg-black/[0.045] dark:bg-[#050507] inline-flex items-center"
                  pillClassName="rounded-[8px] aura-brushed-trim"
                  buttonClassName="px-2.5 py-1 text-[11px] font-medium rounded-[8px] capitalize transition-colors whitespace-nowrap focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#D4943A]"
                  activeTextClassName="text-[#141518] dark:text-white"
                  inactiveTextClassName="text-[#71717A] dark:text-[#9CA3AF] hover:text-[#141518] dark:hover:text-white"
                  renderContent={(item) => <span>{item.label}</span>}
                />
              </div>

            {/* Proportional Coverage Ratio Strip */}
            {counts.total > 0 && (
              <div
                className="h-1.5 w-full rounded-full overflow-hidden flex gap-0.5 bg-black/[0.05] dark:bg-white/[0.05]"
                aria-hidden="true"
              >
                {counts.covered > 0 && (
                  <div
                    className="h-full bg-emerald-500/80 rounded-full"
                    style={{ width: `${(counts.covered / counts.total) * 100}%` }}
                  />
                )}
                {counts.weak > 0 && (
                  <div
                    className="h-full bg-amber-400/85 rounded-full"
                    style={{ width: `${(counts.weak / counts.total) * 100}%` }}
                  />
                )}
                {counts.missing > 0 && (
                  <div
                    className="h-full bg-red-500/75 rounded-full"
                    style={{ width: `${(counts.missing / counts.total) * 100}%` }}
                  />
                )}
              </div>
            )}

            <div className="flex items-start gap-2 text-[11px] text-[#71717A] dark:text-[#8E92A4]">
              <Info className="w-3.5 h-3.5 shrink-0 mt-0.5" aria-hidden="true" />
              <span>
                <strong className="font-medium text-[#3F3F46] dark:text-[#D4D4D8]">
                  Experimental coverage score:
                </strong>{' '}
                Questions and headings alone count as weak evidence. Coverage is an estimate.
              </span>
            </div>
            </Squircle>
          </div>

          {/* Grouped Modules */}
          {groupedModules.map(([moduleName, topics]) => (
            <section
              key={moduleName}
              aria-label={moduleName}
              className="space-y-2"
            >
              <h3 className="px-1 font-serif text-[15px] font-medium text-[#141518] dark:text-[#F4F4F5]">
                {moduleName}
              </h3>

              <div className="relative">
                <Squircle
                  as="ul"
                  radius={18}
                  surface="card"
                  className="divide-y divide-black/[0.05] dark:divide-white/[0.06] bg-[#FAF9F7] dark:bg-[#0B0B0D] overflow-hidden"
                >
                {topics.map((item) => (
                  <li
                    key={`${moduleName}-${item.topic}`}
                    className="px-4 py-3.5 space-y-2"
                  >
                    <div className="flex items-start justify-between gap-3">
                      <span className="text-[13.5px] font-medium text-[#18181B] dark:text-[#F4F4F5] leading-snug">
                        {item.topic}
                      </span>
                      <div className="flex items-center gap-2.5 shrink-0">
                        <span
                          className="font-mono text-[11px] text-[#71717A] dark:text-[#8E92A4] tabular-nums whitespace-nowrap"
                          title="Experimental coverage score (not a calibrated probability)"
                        >
                          exp. {item.coverage_score.toFixed(2)}
                        </span>
                        <TopicStatusBadge status={item.status} />
                      </div>
                    </div>

                    {item.status === 'missing' ? (
                      <p className="text-xs text-[#71717A] dark:text-[#8E92A4] italic">
                        No supporting citations found in the selected comparison sources.
                      </p>
                    ) : (
                      item.citations.length > 0 && (
                        <div className="flex flex-wrap gap-1.5">
                          {item.citations.map((cit) => {
                            const displayName =
                              cit.source_name.length > 24
                                ? `${cit.source_name.slice(0, 24).trimEnd()}...`
                                : cit.source_name;
                            return (
                              <button
                                key={`${item.topic}-${cit.chunk_id}`}
                                type="button"
                                onClick={() => handleAuditCitationClick(cit)}
                                className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-medium bg-[#E2A44D]/12 dark:bg-[#E2A44D]/[0.11] text-[#8F5B12] dark:text-[#F6C87E] border border-[#D4943A]/25 hover:bg-[#E2A44D]/22 dark:hover:bg-[#E2A44D]/[0.2] transition-all"
                                title={cit.source_name}
                              >
                                {cit.extraction_method === 'ocr' ? (
                                  <FileSearch
                                    className="w-3 h-3 shrink-0"
                                    aria-hidden="true"
                                  />
                                ) : (
                                  <BookOpen
                                    className="w-3 h-3 shrink-0"
                                    aria-hidden="true"
                                  />
                                )}
                                <span className="text-left break-words">
                                  {cit.evidence_kind === 'question' && (
                                    cit.doc_type === 'pyq' ? 'Asked in past papers · ' : 'Question · '
                                  )}
                                  {cit.evidence_kind === 'explanation' && 'Explained in your material · '}
                                  {cit.evidence_kind === 'mention' && 'Related match · '}
                                  [{displayName}, p. {cit.page_start}]
                                </span>
                                {cit.extraction_method === 'ocr' && (
                                  <span className="font-mono text-[10px] px-1 rounded bg-[#D4943A]/20 text-[#7A4B0B] dark:text-[#FDE6C4]">
                                    OCR
                                  </span>
                                )}
                              </button>
                            );
                          })}
                        </div>
                      )
                    )}
                  </li>
                ))}
                </Squircle>
              </div>
            </section>
          ))}
        </div>
      )}
    </div>
  );
}
