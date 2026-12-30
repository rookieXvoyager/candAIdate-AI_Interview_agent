import { Link } from "react-router-dom";
import { doc, updateDoc } from "firebase/firestore";
import { Award, Activity, ChevronRight, Inbox } from "lucide-react";
import { db } from "../firebase";
import useSessions from "../hooks/useSessions";
import useResumeSession from "../hooks/useResumeSession";
import { STATUS_META, formatDate, getResumeStep, scoreColor } from "../lib/sessions";
import Spinner from "./Spinner";

const CANCELLABLE = ["pending_mcq", "pending_assessment", "pending_coding"];

// Metrics and recent sessions, shown beneath the workspace setup form.
export default function SessionOverview() {
  const { sessions, setSessions, loading, error } = useSessions();
  const { resumeSession, resumingId } = useResumeSession();

  const scores = sessions.filter((s) => s.score != null).map((s) => s.score);
  const average = scores.length
    ? Math.round(scores.reduce((sum, score) => sum + score, 0) / scores.length)
    : null;
  const recentSessions = sessions.slice(0, 3);

  const endSession = async (id) => {
    try {
      await updateDoc(doc(db, "sessions", id), { status: "cancelled" });
      setSessions((current) =>
        current.map((s) => (s.id === id ? { ...s, status: "cancelled" } : s))
      );
    } catch (err) {
      console.error("End session failed:", err);
    }
  };

  return (
    <section className="mt-12">
      <div className="mb-4 flex items-center justify-between">
        <h2 className="text-lg font-semibold text-white">Recent Sessions</h2>
        <Link to="/history" className="flex items-center gap-1 text-sm font-medium text-brand-400 hover:text-white">
          View all <ChevronRight className="h-4 w-4" />
        </Link>
      </div>

      {loading ? (
        <div className="flex items-center justify-center py-10 text-slate-400">
          <Spinner />
        </div>
      ) : error ? (
        <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-300">
          {error}
        </div>
      ) : recentSessions.length === 0 ? (
        <div className="card flex flex-col items-center px-6 py-10 text-center">
          <Inbox className="mb-3 h-8 w-8 text-slate-500" />
          <p className="text-sm text-slate-400">No interviews yet.</p>
        </div>
      ) : (
        <>
          <div className="mb-4 grid grid-cols-2 gap-4">
            <div className="card p-4 sm:p-5">
              <h3 className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-slate-400">
                <Activity className="h-4 w-4 flex-none text-sky-400" /> Total Interviews
              </h3>
              <p className="mt-2 text-3xl font-bold text-white">{sessions.length}</p>
            </div>
            <div className="card p-4 sm:p-5">
              <h3 className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-slate-400">
                <Award className="h-4 w-4 flex-none text-emerald-400" /> Avg. Score
              </h3>
              <p className={`mt-2 text-3xl font-bold ${scoreColor(average)}`}>
                {average == null ? "—" : `${average}%`}
              </p>
            </div>
          </div>

          <div className="space-y-3">
            {recentSessions.map((s) => {
              const meta = STATUS_META[s.status] || {
                label: s.status || "Unknown",
                cls: "bg-navy-800 text-slate-300 border-navy-700",
              };
              const step = getResumeStep(s.status);
              return (
                <div key={s.id} className="card flex flex-wrap items-center justify-between gap-4 p-4 transition hover:border-brand-500/40">
                  <div className="min-w-0">
                    <p className="truncate font-semibold text-white">{s.targetRole || "Interview session"}</p>
                    <p className="mt-0.5 text-xs text-slate-500">{formatDate(s.createdAt)}</p>
                  </div>
                  <div className="flex flex-wrap items-center gap-3">
                    <span className={`pill border ${meta.cls}`}>{meta.label}</span>
                    {s.score != null && (
                      <p className={`text-xl font-bold leading-none ${scoreColor(s.score)}`}>{s.score}</p>
                    )}
                    {step && (
                      <button
                        type="button"
                        onClick={() => resumeSession(s)}
                        disabled={resumingId != null}
                        className="btn-primary px-3 py-2 text-xs"
                      >
                        {resumingId === s.id && <Spinner className="h-3 w-3" />}
                        {step.action}
                      </button>
                    )}
                    {CANCELLABLE.includes(s.status) && (
                      <button
                        type="button"
                        onClick={() => endSession(s.id)}
                        className="rounded-lg border border-rose-500/30 px-3 py-2 text-xs font-semibold text-rose-300"
                      >
                        End Session
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </>
      )}
    </section>
  );
}
