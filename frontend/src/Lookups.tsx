import { useState } from "react";
import type { Citation, Evidence, ToolCall } from "./api/types";
import CitationChip from "./Chip";
import Icon from "./Icon";

// The evidence pack's lookups (backend/app/llm/evidence.py), shown under the answer's steps in
// "How this answer was found": what each lookup was asked, what it returned, and a check that
// every fact the answer cites came from one of them.

// The tools in backend/app/llm/agent_tools.py, in words.
const TOOL_LABELS: Record<string, string> = {
  search_commits_by_topic: "Searched commits by meaning",
  search_prs_by_topic: "Searched pull requests by meaning",
  search_issues_by_topic: "Searched Jira issues",
  issues_for_person: "Looked up the person's Jira issues",
  get_experts_for_component: "Looked up the component's experts",
  get_component_contributors: "Looked up the component's contributors",
  get_contributor_activity: "Looked up the person's activity",
  run_cypher: "Ran a read-only graph query",
};

/** What the lookups need to show cited IDs as chips that select the fact, as in the answer. */
export interface ChipContext {
  citations: Record<string, Citation>;
  selectedId: string | null;
  /** Selects (or unselects) a fact by its ref_id, as clicking a chip in the answer does.
   *  Missing while the answer streams in: there's no graph to select in yet. */
  onToggle?: (refId: string) => void;
}

export function formatMs(ms: number): string {
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`;
}

function plural(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}

// A readable short form of an ID nobody cited: short SHA, "#42", or the part after "owner/repo:".
function shortId(id: string): string {
  if (/^[0-9a-f]{40}$/i.test(id)) return id.slice(0, 7);
  if (id.startsWith("github:")) return id;
  if (id.startsWith("email:")) return id.slice("email:".length);
  if (id.includes("#")) return `#${id.split("#").pop()}`;
  if (id.includes(":")) return id.slice(id.indexOf(":") + 1);
  return id;
}

// A lookup's returned IDs name rows "row 1"; a row citation's ref_id is just "1".
function idOf(citation: Citation): string {
  return citation.kind === "row" ? `row ${citation.ref_id}` : citation.ref_id;
}

function citedById(citations: Record<string, Citation>): Map<string, Citation> {
  return new Map(Object.values(citations).map((c) => [idOf(c), c]));
}

/** "Why?": opens a reason, closed until asked for. */
export function WhyButton({ open, onClick }: { open: boolean; onClick: () => void }) {
  return (
    <button className="why-button" aria-expanded={open} onClick={onClick}>
      Why?
    </button>
  );
}

/** One lookup: its tool, inputs, result count, time, any error, the IDs it returned, and why it was made. */
function Lookup({ call, chips }: { call: ToolCall; chips: ChipContext }) {
  const [showAll, setShowAll] = useState(false);
  const [showWhy, setShowWhy] = useState(false);
  const byId = citedById(chips.citations);
  // Cited IDs first, as chips: they're what the answer rests on. The rest wait behind "+N more".
  const cited = call.returned_ids.filter((id) => byId.has(id));
  const others = call.returned_ids.filter((id) => !byId.has(id));
  const { query, ...inputs } = call.inputs;

  return (
    <div className={`lookup${call.error ? " failed" : ""}`}>
      <div className="lookup-head">
        <span className="lookup-title">{TOOL_LABELS[call.tool] ?? call.tool}</span>
        <code className="lookup-tool">{call.tool}</code>
        <span className="lookup-meta">
          {call.error ? "failed" : plural(call.result_count, "result")} · {formatMs(call.duration_ms)}
        </span>
        {/* Answers saved before lookups had reasons have none. */}
        {call.reason && <WhyButton open={showWhy} onClick={() => setShowWhy((s) => !s)} />}
      </div>
      {showWhy && <p className="why-text">{call.reason}</p>}

      {Object.keys(inputs).length > 0 && (
        <p className="lookup-inputs">
          {Object.entries(inputs).map(([name, value]) => (
            <span key={name}>
              <span className="lookup-input-name">{name}</span>{" "}
              {typeof value === "string" ? `“${value}”` : JSON.stringify(value)}
            </span>
          ))}
        </p>
      )}
      {typeof query === "string" && <pre className="lookup-query">{query}</pre>}

      {call.error && (
        <p className="lookup-error">
          <Icon name="alert" />
          {call.error}
        </p>
      )}

      {call.returned_ids.length > 0 && (
        <p className="lookup-ids">
          <span className="lookup-ids-label">Returned</span>
          {cited.map((id) => {
            const citation = byId.get(id)!;
            return (
              <CitationChip
                key={id}
                citation={citation}
                active={chips.selectedId === citation.ref_id}
                onClick={chips.onToggle && (() => chips.onToggle?.(citation.ref_id))}
                named
              />
            );
          })}
          {showAll &&
            others.map((id) => (
              <code key={id} className="lookup-id" title={`${id} (not cited in the answer)`}>
                {shortId(id)}
              </code>
            ))}
          {others.length > 0 && (
            <button className="lookup-more" aria-expanded={showAll} onClick={() => setShowAll((s) => !s)}>
              {showAll ? "Show fewer" : cited.length > 0 ? `+${others.length} more` : `Show ${plural(others.length, "ID")}`}
            </button>
          )}
        </p>
      )}
    </div>
  );
}

/** The lookups one step made, under that step. */
export function StepLookups({ calls, chips }: { calls: ToolCall[]; chips: ChipContext }) {
  if (calls.length === 0) return null;
  return (
    <div className="lookups">
      {calls.map((call, i) => (
        <Lookup key={i} call={call} chips={chips} />
      ))}
    </div>
  );
}

/** The last line: every cited fact came from a lookup, or which ones didn't; or why nothing was looked up. */
export function EvidenceCheck({ evidence, chips }: { evidence: Evidence; chips: ChipContext }) {
  if (evidence.tool_calls.length === 0) {
    return <p className="evidence-check">{evidence.empty_reason ?? "Nothing was looked up for this question."}</p>;
  }
  if (evidence.untraced.length === 0) {
    return (
      <p className="evidence-check ok">
        <Icon name="check" />
        Every fact the answer cites was returned by one of these lookups.
      </p>
    );
  }
  return (
    <p className="evidence-check warn">
      <Icon name="alert" />
      {plural(evidence.untraced.length, "cited fact")} {evidence.untraced.length === 1 ? "wasn’t" : "weren’t"} returned
      by any lookup:
      {evidence.untraced.map((label) => {
        const citation = chips.citations[label];
        return citation ? (
          <CitationChip
            key={label}
            citation={citation}
            active={chips.selectedId === citation.ref_id}
            onClick={chips.onToggle && (() => chips.onToggle?.(citation.ref_id))}
            named
          />
        ) : (
          <code key={label} className="lookup-id">
            {label}
          </code>
        );
      })}
    </p>
  );
}
