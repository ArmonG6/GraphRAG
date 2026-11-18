import type { Citation } from "./api/types";

/**
 * A citation tag rendered as a clickable chip; clicking it selects the fact in the graph.
 * named: show a person's or file's name too, where no sentence around the chip names them.
 * Without onClick (an answer still streaming in) it can't be clicked or tabbed to.
 */
export default function CitationChip({
  citation,
  active,
  onClick,
  named = false,
  className,
}: {
  citation: Citation;
  active: boolean;
  onClick?: () => void;
  named?: boolean;
  className?: string;
}) {
  return (
    <button
      className={`chip chip-${citation.kind}${named ? " named" : ""}${active ? " active" : ""}${className ? ` ${className}` : ""}`}
      onClick={onClick}
      title={citation.title}
      aria-label={`${citation.kind}: ${citation.title}`}
      tabIndex={onClick ? undefined : -1}
    >
      <ChipLabel citation={citation} named={named} />
    </button>
  );
}

// The answer already names each person, file and component in words, so their chips
// show only an icon; commits and PRs show their short ID.
function ChipLabel({ citation, named }: { citation: Citation; named: boolean }) {
  switch (citation.kind) {
    case "commit":
      return <>{citation.ref_id.slice(0, 7)}</>;
    case "pr":
      return <>#{citation.ref_id.split("#").pop()}</>;
    case "row":
      return <>{citation.label.replace(/^Row/, "row ")}</>;
    case "issue":
      // The issue key, as people write it: SCRUM-52. The site is in the tooltip.
      return <>{citation.title || citation.ref_id.split("/").pop()}</>;
    case "component":
      // Named, like a commit's short SHA: several folder icons in a row couldn't be told apart.
      return (
        <>
          <ChipIcon kind="component" />
          {citation.title || citation.ref_id.split(":").pop()}
        </>
      );
    default:
      return named ? (
        <>
          <ChipIcon kind={citation.kind} />
          {citation.title}
        </>
      ) : (
        <ChipIcon kind={citation.kind} />
      );
  }
}

function ChipIcon({ kind }: { kind: "contributor" | "component" | "file" }) {
  return (
    <svg viewBox="0 0 16 16" aria-hidden>
      {kind === "contributor" ? (
        <>
          <circle cx="8" cy="5" r="2.75" />
          <path d="M2.75 14c.6-2.9 2.6-4.5 5.25-4.5s4.65 1.6 5.25 4.5" />
        </>
      ) : kind === "file" ? (
        <>
          <path d="M4 1.75h5l3 3v9.5H4z" />
          <path d="M9 1.75v3h3" />
        </>
      ) : (
        <path d="M1.75 4.25h4.5l1.5 1.5h6.5v8H1.75z" />
      )}
    </svg>
  );
}
