import { useEffect, useMemo, useState } from "react";
import { Quote } from "lucide-react";
import {
  MAX_CRITERION_SCORE,
  applicableCriteria,
  describeAnchor,
  groupRecords,
} from "../lib/evidence";

const TONES = ["bg-rose-400", "bg-amber-400", "bg-sky-400", "bg-emerald-400"];

function ScoreSteps({ score }) {
  return (
    <div
      className="flex items-center gap-1.5"
      role="img"
      aria-label={`${score} out of ${MAX_CRITERION_SCORE}`}
    >
      {Array.from({ length: MAX_CRITERION_SCORE }, (_, step) => (
        <span
          key={step}
          className={`h-2 w-6 rounded-full ${step < score ? TONES[score] : "bg-navy-700"}`}
        />
      ))}
      <span className="ml-1 text-sm font-bold text-white">
        {score}/{MAX_CRITERION_SCORE}
      </span>
    </div>
  );
}

function Evidence({ anchor, known, onOpen }) {
  const target = describeAnchor(anchor);
  if (!target) return null;
  const quote = <span className="text-slate-400">“{anchor.quote}”</span>;

  if (!known.has(target.id)) {
    return (
      <li className="px-3 py-2 text-xs">
        <span className="mr-2 font-semibold text-slate-300">{target.label}</span>
        {quote}
      </li>
    );
  }
  return (
    <li>
      <button
        type="button"
        onClick={() => onOpen(target)}
        className="w-full rounded-lg border border-navy-700 bg-navy-950/40 px-3 py-2 text-left text-xs transition hover:border-brand-500/60 focus:outline-none focus:ring-2 focus:ring-brand-400/60"
      >
        <span className="mr-2 font-semibold text-brand-400">{target.label}</span>
        {quote}
      </button>
    </li>
  );
}

function RecordGroup({ group, open, onToggle, activeId }) {
  return (
    <div className="card overflow-hidden">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        className="flex w-full items-center justify-between px-5 py-3 text-left text-sm font-semibold text-white"
      >
        {group.title}
        <span className="text-xs font-normal text-slate-500">
          {open ? "Hide" : `Show ${group.records.length}`}
        </span>
      </button>
      {open && (
        <ol
          className={`scroll-thin max-h-96 overflow-auto border-t border-navy-700 p-3 ${
            group.code ? "font-mono text-xs" : "space-y-2 text-sm"
          }`}
        >
          {group.records.map((record) => (
            <li
              key={record.id}
              id={record.id}
              tabIndex={-1}
              className={`flex gap-3 rounded-lg px-3 focus:outline-none ${
                group.code ? "py-0.5" : "py-2"
              } ${record.id === activeId ? "bg-brand-500/20 ring-1 ring-brand-400" : ""}`}
            >
              <span
                className={`flex-none text-slate-500 ${group.code ? "w-8 text-right" : "w-24 text-xs"}`}
              >
                {record.label}
                {record.note && <span className="block capitalize">{record.note}</span>}
              </span>
              <span className="min-w-0 whitespace-pre-wrap break-words text-slate-300">
                {record.text}
              </span>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

// The 0-3 rubric scores, with evidence that opens the session record it cites.
// Renders nothing for reports saved before criteria existed.
export default function CriteriaReport({ criteria, sessionRecords }) {
  const scored = applicableCriteria(criteria);
  const groups = useMemo(() => groupRecords(sessionRecords), [sessionRecords]);
  const known = useMemo(
    () => new Set(groups.flatMap((group) => group.records.map((record) => record.id))),
    [groups]
  );
  const [openGroups, setOpenGroups] = useState({});
  // A new object per click, so the same evidence can be opened twice.
  const [active, setActive] = useState(null);

  useEffect(() => {
    const element = active && document.getElementById(active.id);
    if (!element) return;
    element.scrollIntoView({ behavior: "smooth", block: "center" });
    element.focus({ preventScroll: true });
  }, [active]);

  if (!scored.length) return null;

  const openEvidence = ({ id, group }) => {
    setOpenGroups((previous) => ({ ...previous, [group]: true }));
    setActive({ id });
  };

  return (
    <section className="mb-8">
      <h2 className="text-lg font-bold text-white">Interview Criteria</h2>
      <p className="mb-4 mt-1 text-sm text-slate-400">
        Each criterion is scored from 0 to {MAX_CRITERION_SCORE}.
        {known.size > 0 && " Select a piece of evidence to see it in your session."}
      </p>
      <div className="grid gap-4 md:grid-cols-2">
        {scored.map(({ key, label, score, reasoning, evidence }) => (
          <div key={key} className="card p-5">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <h3 className="font-semibold text-white">{label}</h3>
              <ScoreSteps score={score} />
            </div>
            <p className="text-sm leading-relaxed text-slate-300">{reasoning}</p>
            {evidence.length > 0 && (
              <>
                <h4 className="mb-2 mt-4 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500">
                  <Quote className="h-3 w-3" /> Evidence
                </h4>
                <ul className="space-y-2">
                  {evidence.map((anchor, index) => (
                    <Evidence
                      key={index}
                      anchor={anchor}
                      known={known}
                      onOpen={openEvidence}
                    />
                  ))}
                </ul>
              </>
            )}
          </div>
        ))}
      </div>

      {groups.length > 0 && (
        <div className="mt-4 space-y-3">
          {groups.map((group) => (
            <RecordGroup
              key={group.key}
              group={group}
              open={Boolean(openGroups[group.key])}
              onToggle={() =>
                setOpenGroups((previous) => ({
                  ...previous,
                  [group.key]: !previous[group.key],
                }))
              }
              activeId={active?.id}
            />
          ))}
        </div>
      )}
    </section>
  );
}
