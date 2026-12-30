// 🌐 Dynamic Backend URL Routing
// Powered by Vite environment variables injected via Docker Compose

// Vite variables are injected during the frontend image build. Empty values
// intentionally fall back to the current Caddy origin for same-origin deploys.
export const API_BASE = import.meta.env.VITE_API_URL || window.location.origin;

// For WebSockets, we dynamically swap http/https for ws/wss based on the API_BASE
export const WS_BASE = API_BASE.replace(/^http/, "ws");

// Call the backend as the signed-in user. Returns the JSON body, or throws an
// Error with the server's explanation when the request is refused.
export async function apiRequest(getToken, path, { method = "GET", body } = {}) {
  const token = await getToken();
  const response = await fetch(`${API_BASE}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(body !== undefined && { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(
      typeof data?.detail === "string"
        ? data.detail
        : `Request failed (${response.status}).`
    );
  }
  return data;
}
