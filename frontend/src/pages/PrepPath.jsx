import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  ArrowRight,
  BrainCircuit,
  Check,
  FileText,
  Layers,
  PlayCircle,
  Route as RouteIcon,
  Server,
} from "lucide-react";
import { useInterview } from "../context/InterviewContext";
import useSessions from "../hooks/useSessions";
import useResumeSession from "../hooks/useResumeSession";
import { TRACKS, CUSTOM_TRACK_ID } from "../lib/tracks";
import {
  STATUS_META,
  buildReadiness,
  formatDate,
  getResumeStep,
  scoreColor,
} from "../lib/sessions";
import AppShell from "../components/AppShell";
import Spinner from "../components/Spinner";

const TRACK_ICONS = {
  "backend-fastapi": Server,
  "fullstack-react-node": Layers,
  "ai-ml-engineering": BrainCircuit,
  custom: FileText,
};

// Progress held only in this tab: a reviewed profile that has no session yet, or
// the current session when past sessions could not be loaded.
function getLocalProgress(interview, loadFailed) {
  const { profile, sessionId, assessment, mcqResult, codingResult, evaluation } = interview;
  if (!sessionId) {
    return profile
      ? { path: "/profile", action: "Continue Review", label: "Profile ready to review", title: profile.primary_domain }
      : null;
  }
  if (!loadFailed || evaluation) return null;
  if (codingResult) return { path: "/interview", action: "Continue Interview", label: "Ready for Interview" };
  if (mcqResult) return { path: "/coding", action: "Continue Coding", label: "Coding Pending" };
  if (assessment) return { path: "/quiz", action: "Resume Assessment", label: "Assessment pending" };
  return null;
}

function ResumeCard({ sessions, loadFailed }) {
  const interview = useInterview();
  const navigate = useNavigate();
  const { resumeSession, resumingId } = useResumeSession();

  const local = getLocalProgress(interview, loadFailed);
  const unfinished = sessions.filter((s) => getResumeStep(s.status));
  const session = local ? null : unfinished[0];
  if (!local && !session) return null;

  const title = local?.title || session?.targetRole || "Interview session";
  const label = local?.label || STATUS_META[session.status].label;
  const action = local?.action || getResumeStep(session.status).action;
  const others = unfinished.length - (session ? 1 : 0);

  return (
    <section className="card mb-6 flex flex-col gap-4 border-brand-500/40 p-5 sm:flex-row sm:items-center sm:justify-between">
      <div className="flex min-w-0 items-start gap-4">
        <PlayCircle className="mt-0.5 h-6 w-6 flex-none text-brand-400" aria-hidden="true" />
        <div className="min-w-0">
          <h2 className="font-semibold text-white">Resume Active Session</h2>
          <p className="mt-1 break-words text-sm text-slate-300">{title}</p>
          <p className="mt-0.5 text-xs text-slate-400">
            {label}
            {session?.createdAt && ` · started ${formatDate(session.createdAt)}`}
          </p>
          {others > 0 && (
            <Link to="/history" className="mt-1 inline-block text-xs font-medium text-brand-400 hover:text-white">
              {others} more unfinished in History
            </Link>
          )}
        </div>
      </div>
      <button
        type="button"
        onClick={() => (local ? navigate(local.path) : resumeSession(session))}
        disabled={resumingId != null}
        className="btn-primary w-full flex-none sm:w-auto"
      >
        {resumingId != null && <Spinner className="h-4 w-4" />}
        {action}
      </button>
    </section>
  );
}

function PointList({ title, items, tone, empty }) {
  const green = tone === "green";
  return (
    <div>
      <h3 className={`mb-2 text-xs font-semibold uppercase tracking-wide ${green ? "text-emerald-300" : "text-rose-300"}`}>
        {title}
      </h3>
      {items.length === 0 ? (
        <p className="text-sm text-slate-500">{empty}</p>
      ) : (
        <ul className="space-y-2">
          {items.map((item) => (
            <li key={item} className="flex gap-2.5 text-sm leading-relaxed text-slate-300">
              <span className={`mt-2 h-1.5 w-1.5 flex-none rounded-full ${green ? "bg-emerald-400" : "bg-rose-400"}`} />
              <span className="min-w-0 break-words">{item}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function ReadinessRoadmap({ sessions, loading, error }) {
  const readiness = buildReadiness(sessions);

  let body;
  if (loading) {
    body = (
      <div className="flex items-center justify-center gap-3 py-12 text-sm text-slate-400">
        <Spinner /> Loading your sessions…
      </div>
    );
  } else if (error) {
    body = (
      <p className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-300">
        {error} You can still pick a track and start.
      </p>
    );
  } else if (!readiness) {
    body = (
      <div className="flex flex-col items-center py-8 text-center">
        <RouteIcon className="mb-3 h-8 w-8 text-slate-500" aria-hidden="true" />
        <p className="font-semibold text-slate-200">No scored sessions yet</p>
        <p className="mt-1 max-w-xs text-sm text-slate-400">
          Finish your first mock interview and your strengths and focus areas
          will appear here.
        </p>
      </div>
    );
  } else {
    body = (
      <div className="space-y-6">
        <div className="flex items-baseline gap-2">
          <span className={`text-3xl font-bold ${scoreColor(readiness.average)}`}>
            {readiness.average}
          </span>
          <span className="text-sm text-slate-400">
            average over {readiness.count} scored session{readiness.count === 1 ? "" : "s"}
          </span>
        </div>
        <div className="space-y-3">
          {readiness.sections.map(({ key, label, average }) => (
            <div key={key}>
              <div className="mb-1 flex justify-between text-sm">
                <span className="text-slate-300">{label}</span>
                <span className={average == null ? "text-slate-500" : "font-semibold text-white"}>
                  {average == null ? "Not attempted" : average}
                </span>
              </div>
              <div className="h-1.5 overflow-hidden rounded-full bg-navy-700">
                <div className="h-full rounded-full bg-brand-500" style={{ width: `${average ?? 0}%` }} />
              </div>
            </div>
          ))}
        </div>
        <PointList
          title="Work on next"
          tone="red"
          items={readiness.weaknesses}
          empty="No focus areas recorded."
        />
        <PointList
          title="Strengths"
          tone="green"
          items={readiness.strengths}
          empty="No strengths recorded yet."
        />
      </div>
    );
  }

  return (
    <section className="card p-6">
      <h2 className="mb-4 text-lg font-semibold text-white">Readiness Roadmap</h2>
      {body}
    </section>
  );
}

export default function PrepPath() {
  const { track, setTrackId } = useInterview();
  const navigate = useNavigate();
  const { sessions, loading, error } = useSessions();
  const [selectedId, setSelectedId] = useState(track?.id || TRACKS[0].id);

  const handleContinue = () => {
    setTrackId(selectedId);
    navigate("/workspace");
  };

  return (
    <AppShell>
      <div className="mx-auto max-w-5xl">
        <div className="mb-8">
          <h1 className="text-2xl font-bold tracking-tight text-white sm:text-3xl">
            Choose your preparation path
          </h1>
          <p className="mt-2 text-slate-400">
            A track fills in the role and a sample job description. You add your
            resume and can edit everything in the workspace.
          </p>
        </div>

        {!loading && <ResumeCard sessions={sessions} loadFailed={Boolean(error)} />}

        <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
          <section className="card p-6">
            <fieldset>
              <legend className="mb-4 text-lg font-semibold text-white">Track</legend>
              <div className="grid gap-3 sm:grid-cols-2">
                {TRACKS.map(({ id, label, tagline, topics }) => {
                  const Icon = TRACK_ICONS[id];
                  const selected = id === selectedId;
                  return (
                    <label
                      key={id}
                      className={`relative flex cursor-pointer flex-col rounded-xl border p-4 transition focus-within:ring-2 focus-within:ring-brand-400/60 ${
                        selected
                          ? "border-brand-500 bg-brand-600/15"
                          : "border-navy-700 bg-navy-950/40 hover:border-brand-500/60"
                      }`}
                    >
                      <input
                        type="radio"
                        name="track"
                        value={id}
                        checked={selected}
                        onChange={() => setSelectedId(id)}
                        className="sr-only"
                      />
                      <span className="flex items-center justify-between">
                        <Icon className="h-5 w-5 text-brand-400" aria-hidden="true" />
                        {selected && <Check className="h-4 w-4 text-brand-400" aria-hidden="true" />}
                      </span>
                      <span className="mt-3 font-semibold text-white">{label}</span>
                      <span className="mt-1 text-sm text-slate-400">{tagline}</span>
                      <span className="mt-3 text-xs text-slate-400">{topics.join(" · ")}</span>
                    </label>
                  );
                })}
              </div>
            </fieldset>
            <button type="button" onClick={handleContinue} className="btn-primary mt-6 w-full">
              {selectedId === CUSTOM_TRACK_ID ? "Continue with your own JD" : "Continue with this track"}
              <ArrowRight className="h-4 w-4" />
            </button>
          </section>

          <ReadinessRoadmap sessions={sessions} loading={loading} error={error} />
        </div>
      </div>
    </AppShell>
  );
}
