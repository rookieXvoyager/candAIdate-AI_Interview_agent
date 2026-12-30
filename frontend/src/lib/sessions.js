// Pure helpers for reading `sessions` documents.

export const STATUS_META = {
  pending_mcq: { label: "Assessment pending", cls: "bg-amber-500/15 text-amber-300 border-amber-500/30" },
  pending_assessment: { label: "Assessment pending", cls: "bg-amber-500/15 text-amber-300 border-amber-500/30" },
  pending_coding: { label: "Coding Pending", cls: "bg-violet-500/15 text-violet-300 border-violet-500/30" },
  pending_interview: { label: "Ready for Interview", cls: "bg-sky-500/15 text-sky-300 border-sky-500/30" },
  ready_for_evaluation: { label: "Awaiting feedback", cls: "bg-sky-500/15 text-sky-300 border-sky-500/30" },
  in_progress: { label: "Interview in progress", cls: "bg-violet-500/15 text-violet-300 border-violet-500/30" },
  completed: { label: "Completed", cls: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30" },
};

// Where an unfinished session picks up. `finalize` sessions have already used
// their interview, so they go through evaluation instead of the voice round.
const RESUME_STEPS = {
  pending_mcq: { path: "/quiz", action: "Resume Assessment" },
  pending_assessment: { path: "/quiz", action: "Resume Assessment" },
  pending_coding: { path: "/coding", action: "Continue Coding" },
  pending_interview: { path: "/interview", action: "Continue Interview" },
  ready_for_evaluation: { path: "/feedback", action: "Finalize & View Result", finalize: true },
  in_progress: { path: "/feedback", action: "Finalize & View Result", finalize: true },
};

export function getResumeStep(status) {
  return RESUME_STEPS[status] || null;
}

export function formatDate(ts) {
  try {
    const d = ts?.toDate ? ts.toDate() : null;
    if (!d) return "—";
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  } catch {
    return "—";
  }
}

export function scoreColor(score) {
  if (score == null) return "text-slate-500";
  if (score >= 75) return "text-emerald-300";
  if (score >= 50) return "text-amber-300";
  return "text-rose-300";
}

const SECTIONS = [
  { key: "mcq", label: "MCQ" },
  { key: "coding", label: "Coding" },
  { key: "interview", label: "Voice interview" },
];

function firstNonEmpty(...lists) {
  return lists.find((list) => Array.isArray(list) && list.length > 0) || [];
}

function uniqueText(items, limit) {
  const seen = new Set();
  const result = [];
  for (const item of items) {
    if (typeof item !== "string" || !item.trim()) continue;
    const key = item.trim().toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    result.push(item.trim());
    if (result.length === limit) break;
  }
  return result;
}

// Summarize evaluated sessions (newest first) for the Readiness Roadmap.
// Returns null when nothing has been scored yet.
export function buildReadiness(sessions) {
  const scored = sessions.filter((s) => s.score != null);
  if (scored.length === 0) return null;

  const sections = SECTIONS.map(({ key, label }) => {
    const values = scored
      .map((s) => s.score_breakdown?.[key])
      .filter((part) => part && part.attempted !== false)
      .map((part) => Number(part.raw_score))
      .filter(Number.isFinite);
    return {
      key,
      label,
      average: values.length
        ? Math.round(values.reduce((sum, v) => sum + v, 0) / values.length)
        : null,
    };
  });

  return {
    count: scored.length,
    average: Math.round(
      scored.reduce((sum, s) => sum + Number(s.score), 0) / scored.length
    ),
    sections,
    strengths: uniqueText(
      scored.flatMap((s) =>
        firstNonEmpty(s.overall_feedback?.key_strengths, s.strengths)
      ),
      4
    ),
    weaknesses: uniqueText(
      scored.flatMap((s) =>
        firstNonEmpty(s.overall_feedback?.priority_improvements, s.weaknesses)
      ),
      4
    ),
  };
}
