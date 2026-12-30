// Preparation tracks offered on /prep-path. The selected track pre-fills the
// workspace form; every field stays editable there. `experience` must match one
// of the workspace's EXPERIENCE_LEVELS.
export const TRACKS = [
  {
    id: "backend-fastapi",
    label: "Backend / FastAPI",
    tagline: "APIs, data modeling, async Python and service design.",
    topics: ["Python", "FastAPI", "SQL", "System design"],
    jobTitle: "Backend Engineer (Python / FastAPI)",
    experience: "Mid-Level",
    jdText: `We are hiring a Backend Engineer to design and run Python services built with FastAPI.

Responsibilities:
- Design, build and document REST APIs with FastAPI and Pydantic
- Model relational data and write efficient SQL queries and migrations
- Implement authentication, authorization and input validation
- Write automated tests and improve reliability, logging and monitoring
- Containerize and deploy services through CI/CD pipelines

Requirements:
- Strong Python, including async/await and type hints
- Experience with FastAPI or a similar web framework, and PostgreSQL
- Understanding of caching, message queues and concurrency
- Solid grasp of data structures, algorithms and system design trade-offs`,
  },
  {
    id: "fullstack-react-node",
    label: "Full-Stack React + Node",
    tagline: "React interfaces backed by Node.js APIs, end to end.",
    topics: ["React", "Node.js", "REST", "Databases"],
    jobTitle: "Full Stack Developer (React / Node.js)",
    experience: "Mid-Level",
    jdText: `We are hiring a Full Stack Developer to build product features end to end with React and Node.js.

Responsibilities:
- Build accessible, responsive interfaces with React and modern JavaScript or TypeScript
- Design and implement Node.js/Express REST APIs
- Model data in PostgreSQL or MongoDB and optimize queries
- Manage client state, data fetching and performance
- Write unit and integration tests and take part in code reviews

Requirements:
- Strong JavaScript fundamentals: closures, promises and the event loop
- Production experience with React hooks and Node.js
- Understanding of authentication, HTTP, caching and web security
- Solid grasp of data structures, algorithms and system design basics`,
  },
  {
    id: "ai-ml-engineering",
    label: "AI / ML Engineering",
    tagline: "Model development, evaluation and production ML systems.",
    topics: ["Python", "ML fundamentals", "LLMs", "MLOps"],
    jobTitle: "AI / ML Engineer",
    experience: "Mid-Level",
    jdText: `We are hiring an AI/ML Engineer to take machine learning systems from prototype to production.

Responsibilities:
- Build, train and evaluate models with Python, scikit-learn and PyTorch
- Develop data and feature pipelines and track experiments
- Build LLM applications using retrieval, prompting and structured evaluation
- Serve models behind APIs and monitor latency, cost and drift
- Communicate results and trade-offs to product stakeholders

Requirements:
- Strong Python and SQL
- Solid grasp of statistics, overfitting, regularization and evaluation metrics
- Familiarity with transformers, embeddings and vector search
- Experience deploying models with Docker and cloud services`,
  },
  {
    id: "custom",
    label: "Custom Resume + JD",
    tagline: "Bring your own target role and job description.",
    topics: ["Any role", "Your JD"],
    jobTitle: "",
    experience: "Mid-Level",
    jdText: "",
  },
];

export const CUSTOM_TRACK_ID = "custom";

export function getTrack(id) {
  return TRACKS.find((track) => track.id === id) || null;
}
