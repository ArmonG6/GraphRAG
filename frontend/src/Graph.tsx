import type { NodeKind, PathEdge, PathNode } from "./api/types";

// Left-to-right columns, in the order a question usually flows through the graph.
const COLUMN_ORDER: NodeKind[] = ["topic", "contributor", "pr", "commit", "file", "component"];

const KIND_LABEL: Record<NodeKind, string> = {
  topic: "Topic",
  contributor: "Person",
  pr: "Pull request",
  commit: "Commit",
  file: "File",
  component: "Component",
};

const PAD = 16;
const COL_W = 210;
const NODE_W = 124;
const NODE_H = 24;
const ROW_GAP = 16;
const MAX_LABEL = 20;
const ARC_SPACE = 30;

interface Props {
  nodes: PathNode[];
  edges: PathEdge[];
  selectedId: string | null;
  onSelect: (id: string | null) => void;
}

/** Layered diagram of the graph path behind an answer: one column per node kind. */
export default function Graph({ nodes, edges, selectedId, onSelect }: Props) {
  if (nodes.length === 0) return null;

  const columns = COLUMN_ORDER.filter((kind) => nodes.some((n) => n.kind === kind));
  const rowsPerColumn = columns.map((kind) => nodes.filter((n) => n.kind === kind));
  const maxRows = Math.max(...rowsPerColumn.map((r) => r.length));
  const colOf = (id: string) => columns.indexOf(nodes.find((n) => n.id === id)?.kind ?? "topic");
  // Edges that skip a column arc over the top so they don't run behind nodes.
  const hasSkips = edges.some((e) => Math.abs(colOf(e.source) - colOf(e.target)) > 1);
  const arcSpace = hasSkips ? ARC_SPACE : 0;
  const bodyHeight = maxRows * NODE_H + (maxRows - 1) * ROW_GAP;
  const height = PAD * 2 + arcSpace + bodyHeight;
  const width = PAD * 2 + (columns.length - 1) * COL_W + NODE_W;

  // Position each node; shorter columns are centred vertically.
  const pos = new Map<string, { x: number; y: number; col: number }>();
  rowsPerColumn.forEach((rows, col) => {
    const colHeight = rows.length * NODE_H + (rows.length - 1) * ROW_GAP;
    const top = PAD + arcSpace + (bodyHeight - colHeight) / 2;
    rows.forEach((node, row) => {
      pos.set(node.id, { x: PAD + col * COL_W, y: top + row * (NODE_H + ROW_GAP), col });
    });
  });

  const connected = new Set<string>();
  if (selectedId) {
    connected.add(selectedId);
    for (const e of edges) {
      if (e.source === selectedId) connected.add(e.target);
      if (e.target === selectedId) connected.add(e.source);
    }
  }
  const dimmed = (id: string) => selectedId !== null && !connected.has(id);

  // Edge shapes, computed once: lines are drawn under the nodes, labels on top.
  const drawn = edges.flatMap((edge, i) => {
    const a = pos.get(edge.source);
    const b = pos.get(edge.target);
    if (!a || !b) return [];
    // Leave from the side facing the other node.
    const forward = a.col <= b.col;
    const x1 = forward ? a.x + NODE_W : a.x;
    const x2 = forward ? b.x : b.x + NODE_W;
    const y1 = a.y + NODE_H / 2;
    const y2 = b.y + NODE_H / 2;
    const dir = forward ? 1 : -1;
    let d: string;
    let labelX: number;
    let labelY: number;
    if (Math.abs(a.col - b.col) > 1) {
      const arcY = PAD / 2;
      d = `M ${x1} ${y1} C ${x1 + dir * 60} ${arcY}, ${x2 - dir * 60} ${arcY}, ${x2} ${y2}`;
      labelX = (x1 + x2) / 2;
      labelY = 0.125 * y1 + 0.75 * arcY + 0.125 * y2 - 5; // curve's midpoint, nudged up
    } else {
      const mx = (x1 + x2) / 2;
      d = `M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}`;
      labelX = mx;
      labelY = (y1 + y2) / 2 - 5;
    }
    const active = selectedId !== null && (edge.source === selectedId || edge.target === selectedId);
    const faded = selectedId !== null && !active;
    const className = `graph-edge${active ? " active" : ""}${faded ? " faded" : ""}`;
    return [{ key: i, d, labelX, labelY, label: edgeLabel(edge), className }];
  });

  return (
    <div className="graph">
      <svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label="Graph of the facts behind this answer">
        {drawn.map((e) => (
          <g key={e.key} className={e.className}>
            <path d={e.d} />
          </g>
        ))}

        {nodes.map((node) => {
          const p = pos.get(node.id)!;
          const label = node.label.length > MAX_LABEL ? `${node.label.slice(0, MAX_LABEL - 1)}…` : node.label;
          return (
            <g
              key={node.id}
              className={`graph-node kind-${node.kind}${node.id === selectedId ? " selected" : ""}${dimmed(node.id) ? " faded" : ""}`}
              transform={`translate(${p.x} ${p.y})`}
              onClick={() => onSelect(node.id === selectedId ? null : node.id)}
            >
              <title>{`${KIND_LABEL[node.kind]}: ${node.label}`}</title>
              <rect width={NODE_W} height={NODE_H} rx={NODE_H / 2} />
              <text x={NODE_W / 2} y={NODE_H / 2} textAnchor="middle" dominantBaseline="central">
                {label}
              </text>
            </g>
          );
        })}

        {drawn.map((e) => (
          <g key={e.key} className={e.className}>
            <text x={e.labelX} y={e.labelY} textAnchor="middle">
              {e.label}
            </text>
          </g>
        ))}
      </svg>

      <div className="graph-legend">
        {columns.map((kind) => (
          <span key={kind}>
            <i className={`dot kind-${kind}`} />
            {KIND_LABEL[kind]}
          </span>
        ))}
      </div>
    </div>
  );
}

function edgeLabel(edge: PathEdge): string {
  const name = edge.type.toLowerCase().replace(/_/g, " ");
  const { score, similarity } = edge.properties as { score?: number; similarity?: number };
  const value = score ?? similarity;
  return typeof value === "number" ? `${name} (${value.toFixed(2)})` : name;
}
