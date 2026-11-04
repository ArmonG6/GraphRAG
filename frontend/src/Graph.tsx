import { useCallback, useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { createPortal } from "react-dom";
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

const MIN_ZOOM = 0.3;
const MAX_ZOOM = 6;
const ZOOM_STEP = 1.25;

interface Props {
  nodes: PathNode[];
  edges: PathEdge[];
  selectedId: string | null;
  onSelect: (id: string | null) => void;
}

interface DrawnEdge {
  key: number;
  d: string;
  labelX: number;
  labelY: number;
  labelAnchor: "start" | "middle" | "end";
  label: string;
  type: string; // EXPERT_IN, CONTRIBUTED_TO, ...: styled per type (see .graph-edge.type-* in styles.css)
  active: boolean;
  faded: boolean;
}

// Line styles explained in the legend, when the graph has them.
const EDGE_LEGEND: [type: string, label: string][] = [
  ["EXPERT_IN", "expert in"],
  ["CONTRIBUTED_TO", "contributed to"],
];

interface Layout {
  width: number;
  height: number;
  columns: NodeKind[];
  pos: Map<string, { x: number; y: number; col: number }>;
  edges: DrawnEdge[];
  edgeTypes: Set<string>;
  connected: Set<string>;
}

/** Layered diagram of the graph path behind an answer: one column per node kind. */
export default function Graph({ nodes, edges, selectedId, onSelect }: Props) {
  const [enlarged, setEnlarged] = useState(false);
  const close = useCallback(() => setEnlarged(false), []);
  if (nodes.length === 0) return null;

  const layout = computeLayout(nodes, edges, selectedId);

  return (
    <div className="graph">
      <svg viewBox={`0 0 ${layout.width} ${layout.height}`} role="img" aria-label="Graph of the facts behind this answer">
        <GraphContent
          layout={layout}
          nodes={nodes}
          selectedId={selectedId}
          onNodeClick={(id) => onSelect(id === selectedId ? null : id)}
        />
      </svg>

      <div className="graph-foot">
        <Legend columns={layout.columns} edgeTypes={layout.edgeTypes} />
        <button type="button" className="graph-button" onClick={() => setEnlarged(true)}>
          Enlarge graph
        </button>
      </div>

      {enlarged && (
        <GraphModal layout={layout} nodes={nodes} selectedId={selectedId} onSelect={onSelect} onClose={close} />
      )}
    </div>
  );
}

function computeLayout(nodes: PathNode[], edges: PathEdge[], selectedId: string | null): Layout {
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

  // Edge shapes, computed once: lines are drawn under the nodes, labels on top.
  const drawn = edges.flatMap((edge, i): DrawnEdge[] => {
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
    // Only the selected node's lines are labelled. They all meet at that node, so labels at their
    // middles pile up near it; beside the node at each line's other end they are a row apart.
    let labelAnchor: DrawnEdge["labelAnchor"] = "middle";
    if (active) {
      const farIsSource = edge.target === selectedId;
      const [farX, farY, away] = farIsSource ? [x1, y1, dir] : [x2, y2, -dir];
      labelX = farX + away * 6;
      labelY = farY - 6;
      labelAnchor = away > 0 ? "start" : "end";
    }
    return [{ key: i, d, labelX, labelY, labelAnchor, label: edgeLabel(edge), type: edge.type, active, faded }];
  });

  const edgeTypes = new Set(drawn.map((e) => e.type));
  return { width, height, columns, pos, edges: drawn, edgeTypes, connected };
}

/** The lines, nodes and labels, drawn into whichever <svg> holds them. */
function GraphContent({
  layout,
  nodes,
  selectedId,
  onNodeClick,
}: {
  layout: Layout;
  nodes: PathNode[];
  selectedId: string | null;
  onNodeClick?: (id: string) => void;
}) {
  const dimmed = (id: string) => selectedId !== null && !layout.connected.has(id);
  const edgeClass = (e: DrawnEdge) =>
    `graph-edge type-${e.type.toLowerCase()}${e.active ? " active" : ""}${e.faded ? " faded" : ""}`;

  return (
    <>
      {layout.edges.map((e) => (
        <g key={e.key} className={edgeClass(e)}>
          <path d={e.d} />
        </g>
      ))}

      {nodes.map((node) => {
        const p = layout.pos.get(node.id)!;
        const label = node.label.length > MAX_LABEL ? `${node.label.slice(0, MAX_LABEL - 1)}…` : node.label;
        return (
          <g
            key={node.id}
            data-node-id={node.id}
            className={`graph-node kind-${node.kind}${node.id === selectedId ? " selected" : ""}${dimmed(node.id) ? " faded" : ""}`}
            transform={`translate(${p.x} ${p.y})`}
            onClick={onNodeClick && (() => onNodeClick(node.id))}
          >
            <title>{`${KIND_LABEL[node.kind]}: ${node.label}`}</title>
            <rect width={NODE_W} height={NODE_H} rx={NODE_H / 2} />
            <text x={NODE_W / 2} y={NODE_H / 2} textAnchor="middle" dominantBaseline="central">
              {label}
            </text>
          </g>
        );
      })}

      {/* Labels only on the selected node's edges: with every edge labelled they pile up where lines meet. */}
      {layout.edges
        .filter((e) => e.active)
        .map((e) => (
          <g key={e.key} className={edgeClass(e)}>
            <text x={e.labelX} y={e.labelY} textAnchor={e.labelAnchor}>
              {e.label}
            </text>
          </g>
        ))}
    </>
  );
}

function Legend({ columns, edgeTypes }: { columns: NodeKind[]; edgeTypes: Set<string> }) {
  return (
    <div className="graph-legend">
      {columns.map((kind) => (
        <span key={kind}>
          <i className={`dot kind-${kind}`} />
          {KIND_LABEL[kind]}
        </span>
      ))}
      {EDGE_LEGEND.filter(([type]) => edgeTypes.has(type)).map(([type, label]) => (
        <span key={type}>
          {/* Drawn with the same classes as the real lines, so the key always matches them. */}
          <svg className={`legend-line graph-edge type-${type.toLowerCase()}`} viewBox="0 0 22 8" aria-hidden>
            <path d="M1 4 H21" />
          </svg>
          {label}
        </span>
      ))}
    </div>
  );
}

interface View {
  k: number;
  x: number;
  y: number;
}

const FIT: View = { k: 1, x: 0, y: 0 };

/** Full-screen copy of the graph: drag to move around, scroll or use the buttons to zoom, click a node to select it. */
function GraphModal({
  layout,
  nodes,
  selectedId,
  onSelect,
  onClose,
}: {
  layout: Layout;
  nodes: PathNode[];
  selectedId: string | null;
  onSelect: (id: string | null) => void;
  onClose: () => void;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const [view, setView] = useState<View>(FIT);
  const drag = useRef<{ pointerId: number; lastX: number; lastY: number; moved: number; nodeId: string | null } | null>(
    null,
  );

  // Escape closes, and the page behind stays still while the graph is open.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      window.removeEventListener("keydown", onKey);
      document.body.style.overflow = overflow;
    };
  }, [onClose]);

  // React's wheel listener is passive, so zooming needs a native one that can stop the page scrolling.
  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) return;
    const el: SVGSVGElement = svg;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const delta = e.deltaMode === WheelEvent.DOM_DELTA_LINE ? e.deltaY * 33 : e.deltaY;
      const at = toSvgPoint(el, e.clientX, e.clientY);
      setView((v) => zoomAt(v, at, Math.exp(-delta * 0.002)));
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, []);

  function onPointerDown(e: ReactPointerEvent<SVGSVGElement>) {
    if (e.button !== 0) return;
    const nodeId = (e.target as Element).closest("[data-node-id]")?.getAttribute("data-node-id") ?? null;
    drag.current = { pointerId: e.pointerId, lastX: e.clientX, lastY: e.clientY, moved: 0, nodeId };
    e.currentTarget.setPointerCapture(e.pointerId);
  }

  function onPointerMove(e: ReactPointerEvent<SVGSVGElement>) {
    const d = drag.current;
    if (!d || d.pointerId !== e.pointerId) return;
    const dx = e.clientX - d.lastX;
    const dy = e.clientY - d.lastY;
    d.lastX = e.clientX;
    d.lastY = e.clientY;
    d.moved += Math.abs(dx) + Math.abs(dy);
    const scale = e.currentTarget.getScreenCTM()?.a ?? 1; // screen pixels per graph unit
    setView((v) => ({ ...v, x: v.x + dx / scale, y: v.y + dy / scale }));
  }

  // A press that barely moved is a click: select the node under it, or clear the selection.
  function onPointerUp(e: ReactPointerEvent<SVGSVGElement>) {
    const d = drag.current;
    if (!d || d.pointerId !== e.pointerId) return;
    drag.current = null;
    if (d.moved < 5) onSelect(d.nodeId === selectedId ? null : d.nodeId);
  }

  const center = { x: layout.width / 2, y: layout.height / 2 };
  const zoomBy = (factor: number) => setView((v) => zoomAt(v, center, factor));
  const selected = nodes.find((n) => n.id === selectedId);

  return createPortal(
    <div className="graph-modal" onClick={onClose}>
      <div
        className="graph-modal-panel"
        role="dialog"
        aria-modal="true"
        aria-label="Enlarged graph"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="graph-modal-bar">
          <span className="graph-modal-selected">
            {selected ? `${KIND_LABEL[selected.kind]}: ${selected.label}` : "Click a node to highlight its connections"}
          </span>
          <button type="button" className="graph-button" onClick={() => zoomBy(ZOOM_STEP)} aria-label="Zoom in">
            +
          </button>
          <button type="button" className="graph-button" onClick={() => zoomBy(1 / ZOOM_STEP)} aria-label="Zoom out">
            −
          </button>
          <button type="button" className="graph-button" onClick={() => setView(FIT)}>
            Fit
          </button>
          <button type="button" className="graph-button" onClick={onClose} autoFocus>
            Close
          </button>
        </div>

        <svg
          ref={svgRef}
          className="graph-canvas"
          viewBox={`0 0 ${layout.width} ${layout.height}`}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerUp}
          onPointerCancel={() => {
            drag.current = null;
          }}
        >
          <g transform={`translate(${view.x} ${view.y}) scale(${view.k})`}>
            <GraphContent layout={layout} nodes={nodes} selectedId={selectedId} />
          </g>
        </svg>

        <div className="graph-foot">
          <Legend columns={layout.columns} edgeTypes={layout.edgeTypes} />
          <span className="graph-hint">Drag to move · scroll to zoom · Esc to close</span>
        </div>
      </div>
    </div>,
    document.body,
  );
}

/** A screen point in the coordinates of the svg's viewBox. */
function toSvgPoint(svg: SVGSVGElement, clientX: number, clientY: number): { x: number; y: number } {
  const ctm = svg.getScreenCTM();
  return ctm ? new DOMPoint(clientX, clientY).matrixTransform(ctm.inverse()) : { x: 0, y: 0 };
}

/** Zoom by `factor`, keeping the point `at` (viewBox coordinates) where it is on screen. */
function zoomAt(view: View, at: { x: number; y: number }, factor: number): View {
  const k = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, view.k * factor));
  const ratio = k / view.k;
  return { k, x: at.x - (at.x - view.x) * ratio, y: at.y - (at.y - view.y) * ratio };
}

function edgeLabel(edge: PathEdge): string {
  const name = edge.type.toLowerCase().replace(/_/g, " ");
  const { score, similarity } = edge.properties as { score?: number; similarity?: number };
  const value = score ?? similarity;
  return typeof value === "number" ? `${name} (${value.toFixed(2)})` : name;
}
