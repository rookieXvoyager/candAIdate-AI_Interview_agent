// Helpers for the evaluation report: scores, and the links from a criterion to the
// session records it cites. `session_records` uses the ids the judge cites.

export const MAX_CRITERION_SCORE = 3;

export const CRITERIA = [
  { key: "technical_accuracy", label: "Technical accuracy" },
  { key: "tradeoff_depth", label: "Trade-off depth" },
  { key: "code_explanation_alignment", label: "Code explanation" },
  { key: "communication_clarity", label: "Communication clarity" },
];

const REFERENCES = {
  transcript_turn: { field: "turn_id", group: "transcript", label: "Turn" },
  code_line: { field: "line_number", group: "code", label: "Line" },
  judge0_test: { field: "test_case_id", group: "tests", label: "Test" },
  mcq_item: { field: "mcq_item_id", group: "mcq", label: "Question" },
};

// "turn_4" -> "4"; line numbers are already numbers.
const ordinal = (reference) => String(reference).split("_").pop();

export const recordId = (group, reference) => `record-${group}-${reference}`;

// { id, group, label } for an evidence anchor, or null if it is malformed.
export function describeAnchor(anchor) {
  const reference = REFERENCES[anchor?.source];
  const value = reference && anchor[reference.field];
  if (value == null) return null;
  return {
    id: recordId(reference.group, value),
    group: reference.group,
    label: `${reference.label} ${ordinal(value)}`,
  };
}

const asList = (value) => (Array.isArray(value) ? value : []);

// Session records grouped for display: [{ key, title, records: [{ id, ... }] }].
export function groupRecords(sessionRecords) {
  const source = sessionRecords && typeof sessionRecords === "object" ? sessionRecords : {};
  const groups = [
    {
      key: "transcript",
      title: "Interview transcript",
      records: asList(source.transcript).map((turn) => ({
        id: recordId("transcript", turn.turn_id),
        label: `Turn ${ordinal(turn.turn_id)}`,
        note: turn.speaker,
        text: turn.text,
      })),
    },
    {
      key: "code",
      title: "Submitted code",
      code: true,
      records: asList(source.submitted_code?.lines).map((line) => ({
        id: recordId("code", line.line_number),
        label: String(line.line_number),
        text: line.code,
      })),
    },
    {
      key: "tests",
      title: "Hidden test results",
      records: asList(source.judge0_tests).map((test) => ({
        id: recordId("tests", test.test_case_id),
        label: `Test ${ordinal(test.test_case_id)}`,
        text: String(test.status).replaceAll("_", " "),
      })),
    },
    {
      key: "mcq",
      title: "MCQ answers",
      records: asList(source.mcq_items).map((item) => ({
        id: recordId("mcq", item.mcq_item_id),
        label: `Question ${ordinal(item.mcq_item_id)}`,
        note: item.status,
        text: item.question,
      })),
    },
  ];
  return groups.filter((group) => group.records.length > 0);
}

// Criteria that count towards the score, in display order. The server marks
// `code_explanation_alignment` as not applicable when no code was submitted.
export function applicableCriteria(criteria) {
  const scores = criteria && typeof criteria === "object" ? criteria : {};
  return CRITERIA.filter(({ key }) => scores[key] && scores[key].applicable !== false).map(
    ({ key, label }) => {
      const score = Math.max(
        0,
        Math.min(MAX_CRITERION_SCORE, Number(scores[key].score) || 0)
      );
      return {
        key,
        label,
        score,
        reasoning: scores[key].reasoning,
        evidence: asList(scores[key].evidence),
      };
    }
  );
}

// Section contributions such as 22.5: at most two decimals, no trailing zeros.
export function formatPoints(value) {
  return String(Number((Number(value) || 0).toFixed(2)));
}
