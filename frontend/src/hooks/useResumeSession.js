import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useAuth } from "../context/AuthContext";
import { useInterview } from "../context/InterviewContext";
import { API_BASE } from "../lib/api";
import { getResumeStep } from "../lib/sessions";

// Reopen an unfinished session at the stage its status says it reached.
export default function useResumeSession() {
  const { getToken } = useAuth();
  const { setSessionId, setAssessment, setEvaluation } = useInterview();
  const navigate = useNavigate();
  const [resumingId, setResumingId] = useState(null);

  const resumeSession = async (session) => {
    const step = getResumeStep(session.status);
    if (!step || resumingId) return;

    setSessionId(session.id);
    if (step.path === "/quiz") setAssessment(session.mcq_quiz || null);

    if (step.finalize) {
      setResumingId(session.id);
      try {
        const token = await getToken();
        const response = await fetch(
          `${API_BASE}/api/v1/evaluate/${encodeURIComponent(session.id)}`,
          { method: "POST", headers: { Authorization: `Bearer ${token}` } }
        );
        if (!response.ok) {
          const data = await response.json().catch(() => ({}));
          throw new Error(data.detail || "Could not generate feedback.");
        }
        const payload = await response.json();
        setEvaluation(payload?.data || null);
      } catch (error) {
        // /feedback retries the evaluation and shows its own error state.
        console.error("Finalize session failed:", error);
      } finally {
        setResumingId(null);
      }
    }

    navigate(step.path);
  };

  return { resumeSession, resumingId };
}
