import { Routes, Route, Navigate } from "react-router-dom";
import ProtectedRoute from "./components/ProtectedRoute";
import Login from "./pages/Login";
import Welcome from "./pages/Welcome";
import PrepPath from "./pages/PrepPath";
import Workspace from "./pages/Workspace";
import Profile from "./pages/Profile";
import Quiz from "./pages/Quiz";
import CodingAssessment from "./pages/CodingAssessment";
import LiveInterview from "./pages/LiveInterview";
import Feedback from "./pages/Feedback";
import History from "./pages/History";
export default function App() {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/welcome" replace />} />
      <Route path="/login" element={<Login />} />

      {/* Post-login overview → track selection → workspace */}
      <Route
        path="/welcome"
        element={
          <ProtectedRoute>
            <Welcome />
          </ProtectedRoute>
        }
      />
      <Route
        path="/prep-path"
        element={
          <ProtectedRoute>
            <PrepPath />
          </ProtectedRoute>
        }
      />

      {/* Interview stage 1 — resume and job description */}
      <Route
        path="/workspace"
        element={
          <ProtectedRoute>
            <Workspace />
          </ProtectedRoute>
        }
      />

      {/* Former URLs of the workspace */}
      <Route path="/dashboard" element={<Navigate to="/workspace" replace />} />
      <Route path="/setup" element={<Navigate to="/workspace" replace />} />
      
      <Route
        path="/profile"
        element={
          <ProtectedRoute>
            <Profile />
          </ProtectedRoute>
        }
      />
      <Route
        path="/quiz"
        element={
          <ProtectedRoute>
            <Quiz />
          </ProtectedRoute>
        }
      />
      <Route
        path="/interview"
        element={
          <ProtectedRoute>
            <LiveInterview />
          </ProtectedRoute>
        }
      />
      {/* --- ADD THIS NEW ROUTE --- */}
      <Route
        path="/coding"
        element={
          <ProtectedRoute>
            <CodingAssessment />
          </ProtectedRoute>
        }
      />
      {/* -------------------------- */}
      <Route
        path="/feedback"
        element={
          <ProtectedRoute>
            <Feedback />
          </ProtectedRoute>
        }
      />
      <Route
        path="/history"
        element={
          <ProtectedRoute>
            <History />
          </ProtectedRoute>
        }
      />

      <Route path="*" element={<Navigate to="/welcome" replace />} />
    </Routes>
  );
}