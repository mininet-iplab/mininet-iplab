// External Interfaces on the authoring canvas: each is a short stub from its Node to a
// connector symbol, labelled with its short name and drawn as the Lab Topology draws its
// connector, but with no state: a draft is never on a Cross-connect. A Canvas draft's own
// are edited in the Node dialog; a script's are drawn read-only, as its Nodes are.
// The stub's and the connector's shape are the Lab Topology's, from external-geometry.js.
import {
    EXTERNAL_NODE_RADIUS, EXTERNAL_SPREAD, EXTERNAL_STUB_LENGTH, EXTERNAL_CONNECTOR_SIZE,
    NODE_HANDLE_RADIUS, ANGLE_STEP, CLEARANCE, stubLabelPoint, drawConnector, connectorRotation,
    inflate, rectsHit, rectHasPoint, along,
} from '../topology/external-geometry.js';

// The interface's name as a reader names it on its Node: "eth1" for "r1-eth1".
export function shortNameOf(entry) {
    const dash = entry.interface.lastIndexOf('-');
    return dash < 0 ? entry.interface : entry.interface.slice(dash + 1);
}

// The accessible name of a stub, which the Selection's button for it shares.
function labelOf(entry) {
    const suffix = entry.readOnly ? (entry.fromCode ? ', from Code section, read-only' : ', read-only') : '';
    return `External Interface ${shortNameOf(entry)} on ${entry.nodeName}: `
        + `connected to a Cross-connect when the Lab runs${suffix}`;
}

// The label's size in units: its letters at 7 wide, 14 tall.
const LABEL_CHAR_WIDTH = 7;
const LABEL_HEIGHT = 14;

function distanceToSegment(point, from, to) {
    const dx = to.x - from.x;
    const dy = to.y - from.y;
    const squared = dx * dx + dy * dy || 1;
    const t = Math.max(0, Math.min(1, ((point.x - from.x) * dx + (point.y - from.y) * dy) / squared));
    return Math.hypot(point.x - (from.x + t * dx), point.y - (from.y + t * dy));
}

// The space a stub at `angle` from `at` takes: its line's points, its connector and its label.
function shapeOf(entry, at, angle) {
    const ex = Math.cos(angle);
    const ey = Math.sin(angle);
    const start = { x: at.x + ex * EXTERNAL_NODE_RADIUS, y: at.y + ey * EXTERNAL_NODE_RADIUS };
    const end = { x: at.x + ex * EXTERNAL_STUB_LENGTH, y: at.y + ey * EXTERNAL_STUB_LENGTH };
    const middle = stubLabelPoint(start.x, start.y, end.x, end.y);
    const labelWidth = shortNameOf(entry).length * LABEL_CHAR_WIDTH;
    const half = EXTERNAL_CONNECTOR_SIZE / 2;
    return {
        start,
        end,
        points: along(start, end),
        connector: { x0: end.x - half, y0: end.y - half, x1: end.x + half, y1: end.y + half },
        label: { x0: middle.x - labelWidth / 2, y0: middle.y - LABEL_HEIGHT / 2,
            x1: middle.x + labelWidth / 2, y1: middle.y + LABEL_HEIGHT / 2 },
    };
}

// Whether a shape runs through a Node (its own too, past the stub's start), its own + handle,
// a Link or another stub.
function isBlocked(shape, ownAt, nodePoints, linkSegments, placed) {
    const rects = [shape.connector, shape.label].map(rect => inflate(rect, CLEARANCE / 2));
    const handle = { x: ownAt.x + EXTERNAL_NODE_RADIUS, y: ownAt.y };
    if (shape.points.some(p => Math.hypot(p.x - handle.x, p.y - handle.y) < NODE_HANDLE_RADIUS + CLEARANCE)
        || rectHasPoint(inflate(shape.label, NODE_HANDLE_RADIUS), handle)) return true;
    for (const point of nodePoints) {
        const body = { x0: point.x - EXTERNAL_NODE_RADIUS - CLEARANCE, y0: point.y - EXTERNAL_NODE_RADIUS - CLEARANCE,
            x1: point.x + EXTERNAL_NODE_RADIUS + CLEARANCE, y1: point.y + EXTERNAL_NODE_RADIUS + CLEARANCE };
        if (rects.some(rect => rectsHit(rect, body))) return true;
        if ((point.x !== ownAt.x || point.y !== ownAt.y) && shape.points.some(p => rectHasPoint(body, p))) return true;
    }
    for (const [from, to] of linkSegments) {
        const hit = point => distanceToSegment(point, from, to) < CLEARANCE;
        if (shape.points.some(hit)) return true;
        for (const rect of rects) {
            const edges = [[rect.x0, rect.y0], [rect.x1, rect.y0], [rect.x1, rect.y1], [rect.x0, rect.y1]];
            if (edges.some(([x, y], n) => along({ x, y }, { x: edges[(n + 1) % 4][0], y: edges[(n + 1) % 4][1] }).some(hit))
                || rectHasPoint(rect, from) || rectHasPoint(rect, to)) return true;
        }
    }
    return placed.some(other => rects.some(rect => rectsHit(rect, inflate(other.connector, CLEARANCE / 2))
            || rectsHit(rect, inflate(other.label, CLEARANCE / 2)))
        || shape.points.some(p => rectHasPoint(inflate(other.connector, CLEARANCE / 2), p)
            || rectHasPoint(inflate(other.label, CLEARANCE / 2), p)
            || other.points.some(q => Math.hypot(p.x - q.x, p.y - q.y) < CLEARANCE)));
}

/**
 * Place each External Interface's stub.
 *
 * Each stub points outward from the middle of the Nodes, so it never runs back across
 * the canvas; two External Interfaces on one Node fan apart. A direction that would put
 * the stub, its connector, its label or the Node's + handle on a Link, a Node or another
 * stub is turned aside, in steps, to the nearest one that does not: on a row of Nodes the
 * stubs point up or down.
 *
 * @param {Array<{id: string, nodeId: string}>} entries The External Interfaces to place.
 * @param {(nodeId: string) => {x: number, y: number}} position A Node's position.
 * @param {Array<{id: string, name: string}>} nodes The canvas's Nodes.
 * @param {Array<{ends: Array<{node_id: string}>}>} [links] The canvas's Links.
 * @returns {Array<object>} Each entry, with nodeName, and x0 and y0 at its Node's edge and x1 and y1 at its connector.
 */
export function placeStubs(entries, position, nodes, links = []) {
    const points = nodes.map(node => position(node.id));
    const names = new Map(nodes.map(node => [node.id, node.name]));
    const count = Math.max(points.length, 1);
    const cx = points.reduce((sum, point) => sum + point.x, 0) / count;
    const cy = points.reduce((sum, point) => sum + point.y, 0) / count;
    const linkSegments = links
        .map(link => [position(link.ends[0].node_id), position(link.ends[1].node_id)])
        .filter(([from, to]) => from && to);
    const perNode = new Map();
    entries.forEach(entry => perNode.set(entry.nodeId, (perNode.get(entry.nodeId) || 0) + 1));
    const seen = new Map();
    const placed = [];
    return entries.map(entry => {
        const slot = seen.get(entry.nodeId) || 0;
        seen.set(entry.nodeId, slot + 1);
        const spread = (slot - (perNode.get(entry.nodeId) - 1) / 2) * EXTERNAL_SPREAD;
        const at = position(entry.nodeId);
        const ux = at.x - cx;
        const uy = at.y - cy;
        const base = (Math.hypot(ux, uy) < 1 ? -Math.PI / 2 : Math.atan2(uy, ux)) + spread;
        let shape = shapeOf(entry, at, base);
        for (let turn = 0; turn <= 12 && isBlocked(shape, at, points, linkSegments, placed); turn++) {
            const candidates = [turn, -turn].map(n => shapeOf(entry, at, base + n * ANGLE_STEP));
            const free = candidates.find(candidate => !isBlocked(candidate, at, points, linkSegments, placed));
            if (free) {
                shape = free;
                break;
            }
        }
        placed.push(shape);
        return { ...entry, nodeName: names.get(entry.nodeId), x0: shape.start.x, y0: shape.start.y,
            x1: shape.end.x, y1: shape.end.y };
    });
}

/**
 * Draw the stubs and their connectors into a layer, one focusable item each.
 *
 * The item's tab stop, focus and keys belong to the canvas, which owns them with the
 * Nodes and Links; this draws them and reports a click or a double click.
 *
 * @param {d3.Selection} layer The layer that holds the stubs.
 * @param {Array<object>} stubs From placeStubs.
 * @param {object} handlers
 * @param {(stub: object) => void} handlers.click The stub was clicked.
 * @param {(stub: object) => void} handlers.open The stub was double clicked.
 */
export function drawExternalStubs(layer, stubs, handlers) {
    const items = layer.selectAll('g.external-interface').data(stubs, d => d.id);
    items.exit().remove();
    const enter = items.enter().append('g')
        .attr('class', 'external-interface')
        .attr('role', 'button')
        .on('click', (event, d) => {
            event.stopPropagation();
            handlers.click(d);
        })
        .on('dblclick', (event, d) => handlers.open(d));
    enter.append('line').attr('class', 'external-stub');
    enter.append('text').attr('class', 'external-stub-label').attr('dy', -5);
    const marker = enter.append('g').attr('class', 'external-marker');
    drawConnector(marker.append('g').attr('class', 'external-connector'));
    enter.append('title');

    const all = enter.merge(items)
        .attr('data-external-id', d => d.id)
        .attr('aria-label', d => labelOf(d))
        .attr('aria-haspopup', d => (d.readOnly ? null : 'dialog'))
        .attr('aria-describedby', d => (d.readOnly ? 'canvas-read-only-hint' : 'canvas-item-hint'))
        .classed('read-only', d => d.readOnly)
        .classed('from-code', d => d.fromCode);
    all.select('.external-stub')
        .attr('x1', d => d.x0).attr('y1', d => d.y0)
        .attr('x2', d => d.x1).attr('y2', d => d.y1);
    all.select('.external-stub-label')
        .each(function (d) {
            const at = stubLabelPoint(d.x0, d.y0, d.x1, d.y1);
            d3.select(this).attr('x', at.x).attr('y', at.y);
        })
        .text(d => shortNameOf(d));
    all.select('.external-marker').attr('transform', d => `translate(${d.x1},${d.y1})`);
    all.select('.external-connector').attr('transform', d => `rotate(${connectorRotation(d.x0, d.y0, d.x1, d.y1)})`);
    all.select('title').text(d => (d.addresses?.length ? `${labelOf(d)}; ${d.addresses.join(', ')}` : labelOf(d)));
}
