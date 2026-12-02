"use client";

import {
  Background,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useMemo } from "react";
import { shortPath } from "@/lib/api";
import type { GraphDetail, GraphRef } from "@/lib/types";

const SHOW = 10; // per side; the rest collapse into a "+N more" node
const COL = 330;
const ROW = 64;

type FnData = { ref?: GraphRef; more?: number; role: "caller" | "center" | "callee"; onPick?: (r: GraphRef) => void };
type FnNode = Node<FnData, "fn">;

function FnNodeView({ data }: NodeProps<FnNode>) {
  const { ref, more, role, onPick } = data;
  const base = "w-[250px] rounded-lg border px-3 py-2 text-left font-mono text-xs shadow-sm";
  if (more !== undefined) {
    return (
      <div className={`${base} border-dashed border-line bg-surface text-muted`}>
        <Handle type="target" position={Position.Left} className="!opacity-0" />
        + {more} more
        <Handle type="source" position={Position.Right} className="!opacity-0" />
      </div>
    );
  }
  if (!ref) return null;
  const tone =
    role === "center"
      ? "border-accent bg-surface ring-2 ring-accent/30"
      : ref.is_test
        ? "border-line bg-surface-2 opacity-70"
        : "border-line bg-surface hover:border-accent";
  return (
    <button type="button" onClick={() => onPick?.(ref)} className={`${base} ${tone} cursor-pointer`} title={ref.path}>
      <Handle type="target" position={Position.Left} className="!opacity-0" />
      <div className="truncate font-semibold text-ink">{ref.name}</div>
      <div className="truncate text-[11px] text-muted">
        {shortPath(ref.path)}:{ref.line ?? ref.start}
        {ref.is_test ? " · test" : ""}
        {ref.how?.startsWith("reference") ? " · passed as value" : ""}
        {ref.how === "ambiguous" || ref.how === "override" ? " · uncertain" : ""}
      </div>
      <Handle type="source" position={Position.Right} className="!opacity-0" />
    </button>
  );
}

const nodeTypes = { fn: FnNodeView };

/** Callers → function → callees. Clicking any function asks the parent to re-centre on it. */
export function CallGraph({ detail, onPick, height = 440 }: { detail: GraphDetail; onPick?: (r: GraphRef) => void; height?: number }) {
  const { nodes, edges } = useMemo(() => {
    const nodes: FnNode[] = [];
    const edges: Edge[] = [];
    const column = (items: GraphRef[], role: "caller" | "callee", x: number) => {
      const shown = items.slice(0, items.length > SHOW ? SHOW - 1 : SHOW);
      const total = shown.length + (items.length > shown.length ? 1 : 0);
      const top = -((total - 1) * ROW) / 2;
      shown.forEach((ref, i) => {
        const id = `${role}-${i}`;
        nodes.push({ id, type: "fn", position: { x, y: top + i * ROW }, data: { ref, role, onPick } });
        edges.push(
          role === "caller"
            ? { id: `e-${id}`, source: id, target: "center", markerEnd: { type: MarkerType.ArrowClosed } }
            : { id: `e-${id}`, source: "center", target: id, markerEnd: { type: MarkerType.ArrowClosed } },
        );
      });
      if (items.length > shown.length) {
        const id = `${role}-more`;
        nodes.push({ id, type: "fn", position: { x, y: top + shown.length * ROW }, data: { more: items.length - shown.length, role } });
      }
    };
    nodes.push({ id: "center", type: "fn", position: { x: COL, y: 0 }, data: { ref: detail.symbol, role: "center", onPick } });
    column(detail.callers.concat(detail.tested_by), "caller", 0);
    column(detail.calls, "callee", COL * 2);
    return { nodes, edges };
  }, [detail, onPick]);

  return (
    <div style={{ height }} className="overflow-hidden rounded-xl border border-line bg-bg">
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        fitView
        fitViewOptions={{ padding: 0.15 }}
        minZoom={0.3}
        proOptions={{ hideAttribution: true }}
        nodesConnectable={false}
      >
        <Background gap={20} />
        <Controls showInteractive={false} />
      </ReactFlow>
    </div>
  );
}

export function GraphSummary({ detail }: { detail: GraphDetail }) {
  const { symbol, callers, tested_by, calls, impact } = detail;
  return (
    <p className="text-sm text-muted">
      <a href={symbol.url} target="_blank" rel="noopener" className="font-mono text-accent">
        {symbol.path}:{symbol.start}
      </a>{" "}
      · {callers.length} caller{callers.length === 1 ? "" : "s"} · {tested_by.length} test{tested_by.length === 1 ? "" : "s"} ·
      calls {calls.length} · changing it can affect <strong className="text-ink">{impact.non_test}</strong> definition
      {impact.non_test === 1 ? "" : "s"} in {impact.files} file{impact.files === 1 ? "" : "s"}
    </p>
  );
}
