import { splitAnswer } from "./api/citations";
import type { PersonReason } from "./api/types";
import CitationChip from "./Chip";
import Icon from "./Icon";
import type { ChipContext } from "./Lookups";

// The answer's "Why these people" note (evidence.people): each person the answer names, tied
// to the cited facts behind them. Under the answer, closed until clicked.

/** Text with citation tags, the tags shown as chips like in the answer. */
function CitedText({ text, chips }: { text: string; chips: ChipContext }) {
  return (
    <>
      {splitAnswer(text, chips.citations).map((part, i) =>
        part.type === "text" ? (
          <span key={i}>{part.text}</span>
        ) : (
          <CitationChip
            key={i}
            citation={part.citation}
            active={chips.selectedId === part.citation.ref_id}
            onClick={chips.onToggle && (() => chips.onToggle?.(part.citation.ref_id))}
          />
        ),
      )}
    </>
  );
}

export default function WhyThesePeople({ people, chips }: { people: PersonReason[]; chips: ChipContext }) {
  if (people.length === 0) return null;
  const contributors = new Map(
    Object.values(chips.citations)
      .filter((c) => c.kind === "contributor")
      .map((c) => [c.ref_id, c]),
  );

  return (
    <details className="people-note">
      <summary>
        <Icon name="users" />
        <span>Why these people</span>
        <span className="people-note-count">{people.length}</span>
        <Icon name="chevron" />
      </summary>
      <ul>
        {people.map((person, i) => {
          const citation = person.contributor_id ? contributors.get(person.contributor_id) : undefined;
          return (
            <li key={i}>
              <span className="people-note-name">
                {citation ? (
                  <CitationChip
                    citation={citation}
                    active={chips.selectedId === citation.ref_id}
                    onClick={chips.onToggle && (() => chips.onToggle?.(citation.ref_id))}
                    named
                  />
                ) : (
                  <strong>{person.name}</strong>
                )}
              </span>
              <span className="people-note-reason">
                <CitedText text={person.reason} chips={chips} />
              </span>
            </li>
          );
        })}
      </ul>
      <p className="people-note-foot">These notes describe activity in the cited facts, never anyone’s skill or worth.</p>
    </details>
  );
}
