// The shape of an External Interface's stub and its connector symbol, shared by the
// Lab Topology and the authoring canvas so both draw the same picture.

// The radius of a Node, where a stub starts (both canvases draw Nodes this size).
export const EXTERNAL_NODE_RADIUS = 30;
// The stub's length from its Node's edge to its connector symbol.
export const EXTERNAL_STUB_LENGTH = 72;
// Radians between two External Interfaces on one Node, so their connectors do not touch.
export const EXTERNAL_SPREAD = 0.5;
// The side of the connector symbol, a small port square.
export const EXTERNAL_CONNECTOR_SIZE = 12;
// The radius of a Node's + handle, which the authoring canvas draws to the Node's right.
export const NODE_HANDLE_RADIUS = 12;
// How far apart the directions tried for a stub are, in radians, and the room kept round shapes.
export const ANGLE_STEP = Math.PI / 12;
export const CLEARANCE = 6;

// Where an External Interface's name sits beside its stub: a point along the stub from its
// Node, lifted off the stub's upper side. Both canvases place the name here.
export function stubLabelPoint(x0, y0, x1, y1) {
    const dx = x1 - x0;
    const dy = y1 - y0;
    const length = Math.hypot(dx, dy) || 1;
    let nx = dy / length;
    let ny = -dx / length;
    if (ny > 0) {
        nx = -nx;
        ny = -ny;
    }
    return { x: x0 + dx * 0.4 + nx * 9, y: y0 + dy * 0.4 + ny * 9 };
}

// Draws the connector symbol into a group that is already rotated to point outward: a port
// square with an arrow pointing away from the Node.
export function drawConnector(group) {
    group.append('rect').attr('class', 'external-connector-port')
        .attr('x', -EXTERNAL_CONNECTOR_SIZE / 2).attr('y', -EXTERNAL_CONNECTOR_SIZE / 2)
        .attr('width', EXTERNAL_CONNECTOR_SIZE).attr('height', EXTERNAL_CONNECTOR_SIZE).attr('rx', 2);
    group.append('path').attr('class', 'external-connector-arrow')
        .attr('d', 'M -3 0 H 3 M 0 -3 L 3 0 L 0 3');
}

// The rotation, in degrees, that turns a connector group to point along a stub.
export function connectorRotation(x0, y0, x1, y1) {
    return Math.atan2(y1 - y0, x1 - x0) * 180 / Math.PI;
}

export function inflate(rect, by) {
    return { x0: rect.x0 - by, y0: rect.y0 - by, x1: rect.x1 + by, y1: rect.y1 + by };
}

export function rectsHit(a, b) {
    return a.x0 < b.x1 && b.x0 < a.x1 && a.y0 < b.y1 && b.y0 < a.y1;
}

export function rectHasPoint(rect, point) {
    return point.x >= rect.x0 && point.x <= rect.x1 && point.y >= rect.y0 && point.y <= rect.y1;
}

// Points along a segment, every few units, to test it against rectangles and other segments.
export function along(from, to) {
    const steps = Math.max(1, Math.ceil(Math.hypot(to.x - from.x, to.y - from.y) / 4));
    return Array.from({ length: steps + 1 }, (_, n) => ({
        x: from.x + (to.x - from.x) * n / steps,
        y: from.y + (to.y - from.y) * n / steps,
    }));
}
