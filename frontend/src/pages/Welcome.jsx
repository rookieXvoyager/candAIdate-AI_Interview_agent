import { Link } from "react-router-dom";
import {
  ArrowRight,
  BarChart3,
  Code2,
  FileText,
  ListChecks,
  Mic,
  UserCheck,
} from "lucide-react";
import { useAuth } from "../context/AuthContext";
import { useInterview } from "../context/InterviewContext";
import AppShell from "../components/AppShell";

const STAGES = [
  { label: "Parse", detail: "Resume and job description become a skill profile.", icon: FileText },
  { label: "Review", detail: "Check matched skills and gaps for the role.", icon: UserCheck },
  { label: "MCQ", detail: "Answer a timed quiz built from your profile.", icon: ListChecks },
  { label: "Coding", detail: "Solve a problem against hidden test cases.", icon: Code2 },
  { label: "Voice", detail: "Talk through a live interview with the AI.", icon: Mic },
  { label: "Analytics", detail: "Get a scorecard with strengths and next steps.", icon: BarChart3 },
];

// Mirrors the server-side weights in app/api/v1/evaluate.py.
const SCORING = [
  { label: "MCQ", weight: 25, method: "Deterministic", detail: "Checked against the answer key.", bar: "bg-sky-400" },
  { label: "Coding", weight: 35, method: "Deterministic", detail: "Share of hidden test cases passed.", bar: "bg-violet-500" },
  { label: "Voice interview", weight: 40, method: "Rubric", detail: "AI review of accuracy, problem solving and clarity.", bar: "bg-emerald-400" },
];

export default function Welcome() {
  const { currentUser } = useAuth();
  const { setTrackId } = useInterview();
  const displayName =
    currentUser?.displayName || currentUser?.email?.split("@")[0] || "Candidate";

  return (
    <AppShell>
      <div className="mx-auto max-w-5xl">
        <section className="py-4 text-center sm:py-8">
          <p className="break-words text-sm font-medium text-slate-400">
            Welcome, {displayName}
          </p>
          <h1 className="mx-auto mt-3 max-w-2xl text-3xl font-bold tracking-tight text-white sm:text-4xl">
            Practice the whole interview, not just the questions
          </h1>
          <p className="mx-auto mt-4 max-w-xl text-slate-400">
            candAIdate turns your resume and a target role into a full mock
            interview, then shows you what to work on next.
          </p>
          <div className="mt-8 flex flex-col items-center justify-center gap-4 sm:flex-row">
            <Link to="/prep-path" className="btn-primary w-full px-8 sm:w-auto">
              Choose your prep path <ArrowRight className="h-4 w-4" />
            </Link>
            <Link
              to="/workspace"
              onClick={() => setTrackId(null)}
              className="rounded-lg px-3 py-2 text-sm font-semibold text-slate-400 transition hover:text-white"
            >
              Skip to Workspace
            </Link>
          </div>
        </section>

        <section className="card mt-6 p-6 sm:p-8">
          <h2 className="mb-6 text-lg font-semibold text-white">Six stages, one session</h2>
          {/* Vertical on small screens, horizontal from lg up. */}
          <ol className="lg:grid lg:grid-cols-6">
            {STAGES.map(({ label, detail, icon: Icon }, i) => (
              <li
                key={label}
                className="relative flex gap-4 pb-6 last:pb-0 lg:flex-col lg:items-center lg:gap-3 lg:px-2 lg:pb-0 lg:text-center"
              >
                {i < STAGES.length - 1 && (
                  <span
                    aria-hidden="true"
                    className="absolute bottom-0 left-5 top-10 w-px bg-navy-700 lg:bottom-auto lg:left-[calc(50%+1.25rem)] lg:top-5 lg:h-px lg:w-[calc(100%-2.5rem)]"
                  />
                )}
                <div className="flex h-10 w-10 flex-none items-center justify-center rounded-full border border-brand-500/40 bg-brand-600/15">
                  <Icon className="h-5 w-5 text-brand-400" aria-hidden="true" />
                </div>
                <div>
                  <h3 className="font-semibold text-white">
                    {i + 1}. {label}
                  </h3>
                  <p className="mt-1 text-sm text-slate-400">{detail}</p>
                </div>
              </li>
            ))}
          </ol>
        </section>

        <section className="card mt-6 p-6 sm:p-8">
          <h2 className="text-lg font-semibold text-white">How your score is built</h2>
          <p className="mt-1 max-w-2xl text-sm text-slate-400">
            Quiz and code are graded by fixed checks. Only the voice interview is
            judged by AI, and the weights are fixed rather than set by it.
          </p>
          <div className="mt-6 flex h-2.5 gap-1 overflow-hidden rounded-full" aria-hidden="true">
            {SCORING.map(({ label, weight, bar }) => (
              <div key={label} className={bar} style={{ width: `${weight}%` }} />
            ))}
          </div>
          <dl className="mt-5 grid gap-5 sm:grid-cols-3">
            {SCORING.map(({ label, weight, method, detail, bar }) => (
              <div key={label}>
                <dt className="flex items-center gap-2 text-sm font-semibold text-white">
                  <span className={`h-2 w-2 flex-none rounded-full ${bar}`} aria-hidden="true" />
                  {label} · {weight}%
                </dt>
                <dd className="mt-1 text-sm text-slate-400">
                  <span className="font-medium text-slate-300">{method}.</span> {detail}
                </dd>
              </div>
            ))}
          </dl>
        </section>
      </div>
    </AppShell>
  );
}
