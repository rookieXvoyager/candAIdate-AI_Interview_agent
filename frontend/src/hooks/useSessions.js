import { useEffect, useState } from "react";
import { collection, query, where, getDocs, doc, getDoc } from "firebase/firestore";
import { db, isFirebaseConfigured } from "../firebase";
import { useAuth } from "../context/AuthContext";

// Load the signed-in user's sessions, newest first, merged with the score and
// feedback from each linked evaluation.
export default function useSessions() {
  const { currentUser } = useAuth();
  const [sessions, setSessions] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!currentUser || !isFirebaseConfigured || !db) {
      setLoading(false);
      return;
    }

    let active = true;

    (async () => {
      try {
        // Filter by uid only (no orderBy) to avoid needing a composite index.
        const q = query(collection(db, "sessions"), where("uid", "==", currentUser.uid));
        const snap = await getDocs(q);
        const rows = await Promise.all(
          snap.docs.map(async (d) => {
            const row = { id: d.id, ...d.data() };
            if (!row.evaluation_id) return row;
            try {
              const evalSnap = await getDoc(doc(db, "evaluations", row.evaluation_id));
              if (!evalSnap.exists()) return row;
              const evaluation = evalSnap.data();
              return {
                ...row,
                score: evaluation.score ?? row.score,
                score_breakdown: evaluation.score_breakdown ?? row.score_breakdown,
                overall_feedback: evaluation.overall_feedback ?? row.overall_feedback,
                strengths: evaluation.strengths,
                weaknesses: evaluation.weaknesses,
              };
            } catch {
              return row; // The session is still useful without its evaluation.
            }
          })
        );

        rows.sort((a, b) => (b.createdAt?.toMillis?.() ?? 0) - (a.createdAt?.toMillis?.() ?? 0));
        if (active) setSessions(rows);
      } catch (err) {
        console.error("Session fetch error:", err);
        if (active) setError("Couldn't load your past sessions.");
      } finally {
        if (active) setLoading(false);
      }
    })();

    return () => {
      active = false;
    };
  }, [currentUser]);

  return { sessions, setSessions, loading, error };
}
