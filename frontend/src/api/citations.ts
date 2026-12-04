import type { Citation } from "./types";

// Same tag set as TAG_PATTERN in backend/app/llm/context.py.
const TAG_RE = /\[((?:Contributor|Commit|PR|Component|File|Issue|Row)\d+)\]/g;

export type AnswerPart = { type: "text"; text: string } | { type: "citation"; citation: Citation };

/**
 * Split an answer into plain text and citation parts, so tags like [Commit1]
 * can be rendered as chips. Tags missing from `citations` stay as plain text.
 */
export function splitAnswer(answer: string, citations: Record<string, Citation>): AnswerPart[] {
  const parts: AnswerPart[] = [];
  let last = 0;
  for (const match of answer.matchAll(TAG_RE)) {
    const citation = citations[match[1]];
    if (!citation) continue;
    const start = match.index!;
    if (start > last) parts.push({ type: "text", text: answer.slice(last, start) });
    parts.push({ type: "citation", citation });
    last = start + match[0].length;
  }
  if (last < answer.length) parts.push({ type: "text", text: answer.slice(last) });
  return parts;
}
