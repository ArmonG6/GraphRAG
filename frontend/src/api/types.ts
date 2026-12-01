// Mirrors backend/app/llm/context.py. Keep the two in sync: if a field changes
// there, change it here.

export type CitationKind = "contributor" | "commit" | "pr" | "component" | "file" | "issue" | "row";

export type NodeKind = "topic" | "contributor" | "commit" | "pr" | "component" | "file";

export type EdgeType =
  | "MATCHED" // Topic -> Commit/PR (vector search hit)          {similarity}
  | "AUTHORED" // Contributor -> Commit
  | "OPENED" // Contributor -> PR
  | "REVIEWED" // Contributor -> PR                               {states}
  | "INCLUDES" // PR -> Commit
  | "MODIFIES" // Commit -> File
  | "TOUCHES" // Commit/PR -> Component
  | "EXPERT_IN" // Contributor -> Component                        {score, ...}
  | "CONTRIBUTED_TO"; // Contributor -> Component, unranked activity {commit_count, review_count}

/** The sources a question may be answered from (backend/app/api.py Selection). */
export interface ChatSelection {
  /** Repositories, "owner/name". */
  repos: string[];
  /** Jira projects, "<site>/<PROJECTKEY>", e.g. "acme.atlassian.net/SCRUM". */
  jira_projects: string[];
}

/** What a tag like [Commit1] really points to. */
export interface Citation {
  /** Tag without brackets, e.g. "Commit1". */
  label: string;
  kind: CitationKind;
  /** Real ID: contributor_id, full SHA, pr_key ("owner/repo#N"), component_key, file_key, or row index. */
  ref_id: string;
  /** Short readable name, e.g. "Ada Park" or a commit message. */
  title: string;
}

/** A node in the graph explorer. `id` is the real ID. */
export interface PathNode {
  id: string;
  kind: NodeKind;
  label: string;
}

/** A relationship in the graph explorer, between two PathNode ids. */
export interface PathEdge {
  source: string;
  target: string;
  type: EdgeType;
  properties: Record<string, unknown>;
}

export interface ChatTurn {
  role: "user" | "assistant";
  content: string;
}

export interface ChatRequest {
  question: string;
  /** Earlier turns, oldest first, for follow-up questions. */
  history?: ChatTurn[];
  /** The sources picked in the header. Missing or empty means every source. */
  selection?: ChatSelection;
}

export interface ChatResponse {
  /** Final answer, citing facts with tags like [Commit1]. */
  answer: string;
  /** Tag (without brackets) -> Citation. */
  citations: Record<string, Citation>;
  nodes: PathNode[];
  edges: PathEdge[];
  /** Items cut per section to fit the size limit, e.g. {commits: 4}. */
  omitted: Record<string, number>;
  /** A follow-up rewritten to stand on its own, as the answer read it; null or missing when answered as asked. */
  understood_as?: string | null;
  /** Every lookup made for the question. Missing on answers saved before it existed. */
  evidence?: Evidence;
}

// --- Evidence pack (backend/app/llm/evidence.py) -------------------------------------------

/** How the question was looked up. */
export type Route =
  | "topical" // a topic: search commits and pull requests by meaning
  | "structural" // names a person or component: look them up in the graph
  | "query" // counts, ranks, compares or asks what-if: a read-only query written for it
  | "unsupported"; // not about the repository: refused

/** One retrieval call made for the question: a tool from backend/app/llm/agent_tools.py. */
export interface ToolCall {
  /** search_commits_by_topic, search_prs_by_topic, get_experts_for_component,
   *  get_component_contributors, get_contributor_activity or run_cypher. */
  tool: string;
  /** Why the call was made, in one short sentence. */
  reason: string;
  /** The pipeline step that made it, as in ProgressStep.step, e.g. "retrieve_topical". */
  step: string;
  /** The arguments it was called with. Never holds keys, passwords or connection settings. */
  inputs: Record<string, unknown>;
  /** How many results came back. */
  result_count: number;
  /** IDs of everything returned (commit SHAs, contributor_ids, component_keys, pr_keys, file_keys;
   *  query rows as "row 1", "row 2", ...), so every citation can be traced to the call that produced it. */
  returned_ids: string[];
  duration_ms: number;
  /** Why the call failed, e.g. "syntax: Invalid input 'RETRUN'"; null if it didn't. */
  error: string | null;
}

/** One line of the answer's "Why these people" note. */
export interface PersonReason {
  name: string;
  /** From the line's [Contributor] tag, if it has one. */
  contributor_id: string | null;
  /** The evidence, with citation tags like the answer's, e.g. "3 of the matching commits [Commit1]." */
  reason: string;
}

export interface Evidence {
  route: Route;
  /** The classifier's one-sentence reason for the route. */
  route_reason: string | null;
  /** In the order they were made. Empty when nothing was looked up. */
  tool_calls: ToolCall[];
  /** Why nothing was looked up, when tool_calls is empty. */
  empty_reason: string | null;
  /** Tags the answer cites that no lookup returned. Empty when every citation traces to a call. */
  untraced: string[];
  /** The answer's "Why these people" note, split off the answer: each person it names, tied to cited facts. */
  people: PersonReason[];
}

// Live progress from POST /chat/stream (backend/app/llm/progress.py): one JSON object per line.

/** A pipeline step that has finished. */
export interface ProgressStep {
  /** Pipeline node, e.g. "classify". */
  step: string;
  /** What was done, for the person asking, e.g. "Understood your question". */
  label: string;
  /** What it found, e.g. 'looking for work on "shallow clone"'. May be empty. */
  detail: string;
  seconds: number;
}

export type ProgressEvent =
  /** `next`: the step now running, shown as in progress; null when nothing is left. */
  | { type: "start"; next: string }
  /** `lookups`: the step's own lookups; `reason`: why the question took its route (classify only).
   *  Both let the chat show them while the answer streams in, before `evidence` arrives with it. */
  | ({ type: "step"; next: string | null; lookups?: ToolCall[]; reason?: string } & ProgressStep)
  /** A follow-up rewritten to stand on its own, as the answer will read it (ChatResponse.understood_as). */
  | { type: "understood"; question: string }
  /** The tags the answer may cite, sent once before its text starts. */
  | { type: "citations"; citations: Record<string, Citation> }
  /** The next piece of the answer as the model writes it. A draft: the "answer" event replaces it. */
  | { type: "token"; text: string }
  | { type: "answer"; response: ChatResponse }
  | { type: "error"; message: string };
