// The Cross-connects page's drawing: the chosen Cross-connect with its Uplinks on the left and its
// Labs fanned out to the right, in d3, zoomable, with a roving Tab stop over its items.

/* global d3 */
import {
    SPARE_WORD, UPLINK_TONES, crossConnectKey, crossConnectName, duplicateLines, groupName, groupsOf, hasDuplicate,
    labIsOff, memberLineDetail, shorten, uplinkName, uplinkPill, uplinkState, uplinkTone,
} from './cross-connects-model.js';
import { ZOOM_EXTENT } from '../topology/fit-rule.js';
import { rovingTarget, setRovingStop } from '../ui/roving-focus.js';

// The drawing, in its own units: the Uplink on the left, the Cross-connect's icon at the
// centre, and its Labs fanned out to the right.
const BOX_W = 170;
const BOX_H = 56;
const ICON_R = 30;
const PILL_H = 40;
const UPLINK_X = -250;
// The vertical gap between one Uplink's pill and the next, room for the badge above and the state word below.
const UPLINK_GAP_Y = 96;
const LAB_X = 250;
const LAB_GAP_Y = 84;
// More Labs than this on one Cross-connect are drawn as a bus; up to the most columns of Labs.
const BUS_LABS_FROM = 6;
const BUS_MAX_COLUMNS = 6;
// The bus's extra gap at the trunk, the gap between two columns of boxes, and where the riser sits in it.
const TRUNK_GAP = 10;
const COLUMN_GAP = 70;
const RISER_SHARE = 0.4;
// A bus has one column for each this many Labs, rounded up.
const BUS_LABS_PER_COLUMN = 5;
// A member line's pointer target across, wide enough for a finger (WCAG 2.5.8).
const MEMBER_LINE_HIT = 24;
// A bus Lab's DISABLED badge on a cut line sits this far beyond its box's edge, to its centre: clear of the box.
const BUS_LINE_BADGE_GAP = 10;
// Room round the items' centres when fitting: the widest item's half width, and the badge and name above and below.
const FIT_MARGIN_X = 130;
const FIT_MARGIN_Y = 80;

// ------------------------------------------------------------------ layout

// The drawing of a Cross-connect: its Uplinks on the left, one above the next, its icon at the centre, and each Lab
// fanned out to the right, in the order of their Groups. Returns item key -> {x, y}. Past BUS_LABS_FROM Labs they
// stand in columns instead, as a bus: a trunk from the icon, a riser in the gutter left of each column, and each Lab's
// {column, riserX} says which; the columns are one per BUS_LABS_PER_COLUMN Labs, at most BUS_MAX_COLUMNS, so a Lab
// keeps its place whatever the canvas size.
function layoutOf(cc) {
    const groups = groupsOf(cc);
    if (groups.length < BUS_LABS_FROM) return layoutWithColumns(cc, groups, 0);
    return layoutWithColumns(cc, groups, Math.min(BUS_MAX_COLUMNS, Math.ceil(groups.length / BUS_LABS_PER_COLUMN)));
}

// `columns` 0 is the plain fan; otherwise the bus in that many columns, filled in Group order.
function layoutWithColumns(cc, groups, columns) {
    const at = new Map([[crossConnectKey(cc.name), { x: 0, y: 0 }]]);
    cc.uplinks.forEach((uplink, i) => at.set(`uplink:${cc.name}:${uplink.vni}`, {
        x: UPLINK_X,
        y: (i - (cc.uplinks.length - 1) / 2) * UPLINK_GAP_Y,
    }));
    if (!columns) {
        groups.forEach((group, i) => at.set(`group:${group}`, {
            x: LAB_X,
            y: (i - (groups.length - 1) / 2) * LAB_GAP_Y,
        }));
        return at;
    }
    const perColumn = Math.ceil(groups.length / columns);
    const near = LAB_GAP_Y / 2 + TRUNK_GAP;
    groups.forEach((group, i) => {
        const column = Math.floor(i / perColumn);
        const j = i % perColumn;
        const inColumn = Math.min(perColumn, groups.length - column * perColumn);
        const above = Math.ceil(inColumn / 2);
        const x = LAB_X + column * (BOX_W + COLUMN_GAP);
        at.set(`group:${group}`, {
            x,
            y: j < above ? -(near + (above - 1 - j) * LAB_GAP_Y) : near + (j - above) * LAB_GAP_Y,
            column,
            riserX: x - BOX_W / 2 - COLUMN_GAP * RISER_SHARE,
        });
    });
    at.bus = true;
    return at;
}

// The rectangle the drawing is fitted to: its items' centres and the room round them.
function boundsOf(layout) {
    const points = [...layout.values()];
    const xs = points.map(p => p.x);
    const ys = points.map(p => p.y);
    return [Math.min(...xs) - FIT_MARGIN_X, Math.max(...xs) + FIT_MARGIN_X,
        Math.min(...ys) - FIT_MARGIN_Y, Math.max(...ys) + FIT_MARGIN_Y];
}

// The scale at which the whole of `layout` fits a canvas of `size`, no larger than the zoom extent allows.
function fitScale(layout, size) {
    const [x0, x1, y0, y1] = boundsOf(layout);
    return Math.min(size.width / (x1 - x0), size.height / (y1 - y0), ZOOM_EXTENT[1]);
}

// How far apart a bus Lab's `count` member line stubs stand: within its box's height, and no wider than a pointer target.
const stubStep = count => Math.min(MEMBER_LINE_HIT, BOX_H / count);

// Where a member line's stub sits above or below its Lab's centre on a bus: a Lab's stubs share the box's height.
function stubOffset(cc, member) {
    const mine = cc.members.filter(item => item.group === member.group);
    return (mine.indexOf(member) - (mine.length - 1) / 2) * stubStep(mine.length);
}

// The vertical centre of a bus DISABLED badge on a cut line, beyond its box's edge on the stub's side, for a box grown by `grow`.
const lineBadgeY = (spot, side, grow) => spot.y + side * (BOX_H * grow / 2 + BUS_LINE_BADGE_GAP);

// ------------------------------------------------------------------ drawing

// A bus's boxes grow no more than this on zoom-out, so its risers and stubs stay clear of them.
const BUS_MAX_GROW = 1.1;
// A DISABLED badge on a box's top border keeps clear of the box's right end.
const BUS_BADGE_X = BOX_W / 2 - 46;
// The gap kept between the fitted drawing and the canvas's overlay controls, in pixels.
const OVERLAY_AIR = 6;
// Fit shrinks the drawing by this much a step, at most this many steps, until it clears those controls.
const FIT_SHRINK = 0.96;
const FIT_SHRINK_STEPS = 30;
// Names are cut with an ellipsis past these many characters at their own size.
const NAME_CHARS = 18;
const LAB_CHARS = 24;
// Names are 15 units tall and a Lab's line 12; when the drawing is zoomed out they grow in
// drawing units so the Lab's line stays at least 11 px on screen (the authoring canvas's rule).
const NAME_UNITS = 15;
const LAB_UNITS = 12;
const MIN_NAME_PX = 11;

// The drawing's tab stop, moved by the arrow keys.
let rovingKey = null;
// What the drawing is: its layout and its items by key, once drawn.
let drawn = null;
let svg = null;
let zoom = null;
let zoomState = null;
let fitPending = false;
// Whether the Instructor has zoomed or panned: until then a resize refits the drawing.
let userMoved = false;
let resizeObserver = null;

/** The drawn item `key`'s record ({kind, detail, ...}) and its node, once drawn. */
export const drawnItem = key => drawn?.items?.get(key);
export const drawnNode = key => drawn?.nodes?.get(key) || null;
/** The drawn node of the first item in the Tab order, once drawn. */
export const firstDrawnNode = () => drawn?.nodes?.get(drawn?.order?.[0]) || null;

/**
 * Ask for the drawing to be fitted to the canvas the next time it is drawn.
 *
 * @param {boolean} [moved] - True when the Instructor's own zoom and pan are forgotten too.
 */
export function requestFit(moved = false) {
    zoomState = null;
    fitPending = true;
    if (moved) userMoved = false;
}

/** Take the drawing off the canvas while the Matrix shows. */
export function clearDrawing() {
    const canvas = document.getElementById('cross-connects-canvas');
    d3.select(canvas).select('svg.cross-connects-svg').remove();
    const none = document.getElementById('cross-connects-none');
    if (none) none.hidden = true;
    svg = null;
    drawn = null;
}

/** Forget the drawing, as the page does when there is nothing to draw. */
export function forgetDrawing() {
    drawn = null;
}

/** Bind the zoom buttons and Fit. */
export function wireZoomControls() {
    const bind = (id, run) => {
        const button = document.getElementById(id);
        if (button) button.onclick = run;
    };
    bind('cross-connects-zoom-in', () => svg.call(zoom.scaleBy, 1.25));
    bind('cross-connects-zoom-out', () => svg.call(zoom.scaleBy, 0.8));
    bind('cross-connects-fit', fit);
}

// The shared lines of a bus, drawn beneath the stubs: the trunk from the icon, and a riser per column.
function drawBus(layer, cc, layout) {
    const labs = groupsOf(cc).map(group => layout.get(`group:${group}`));
    const line = (x1, y1, x2, y2) => layer.append('line').attr('class', 'cross-connects-bus')
        .attr('aria-hidden', 'true').attr('x1', x1).attr('y1', y1).attr('x2', x2).attr('y2', y2);
    line(ICON_R, 0, Math.max(...labs.map(lab => lab.riserX)), 0);
    for (const riserX of new Set(labs.map(lab => lab.riserX))) {
        const ys = cc.members.map(member => ({ spot: layout.get(`group:${member.group}`), member }))
            .filter(({ spot }) => spot.riserX === riserX).map(({ spot, member }) => spot.y + stubOffset(cc, member));
        line(riserX, Math.min(0, ...ys), riserX, Math.max(0, ...ys));
    }
}

// A badge on `parent`, as the selection of its group.
function badge(parent, text, offsetX, offsetY, tip, variant) {
    const width = text.length * 7 + 12;
    const g = parent.append('g').attr('class', `cross-connects-badge cross-connects-badge-${variant}`)
        .attr('aria-hidden', 'true')
        .attr('transform', `translate(${offsetX},${offsetY})`);
    g.append('rect').attr('class', 'cross-connects-badge-bg')
        .attr('x', -width / 2).attr('y', -9).attr('width', width).attr('height', 18).attr('rx', 4);
    g.append('text').attr('class', 'cross-connects-badge-text').text(text);
    g.append('title').text(tip);
    return g;
}

// A neutral Cross-connect icon: an outlined circle with two opposed arrows, drawn in 24 units and scaled to fit the disc.
const ICON_PATH = 'M5 9H19M15 5L19 9L15 13M19 15H5M9 11L5 15L9 19';

/**
 * Draw `cc`, the chosen Cross-connect of the model `m`, on the canvas, or the empty note when it is null.
 *
 * @param {object} m - The page's model.
 * @param {object|null} cc - The chosen Cross-connect.
 * @param {{openItemMenu: Function, wireControls: Function, isShown: Function, onResize: Function}} page -
 *     What a click or key on an item does, the controls to rebind, whether the page shows, and what a resize also updates.
 */
export function draw(m, cc, page) {
    const canvas = document.getElementById('cross-connects-canvas');
    const none = document.getElementById('cross-connects-none');
    // A redraw keeps keyboard focus on the item it was on.
    const focusedItem = canvas.contains(document.activeElement) ? document.activeElement.dataset?.key : null;
    d3.select(canvas).select('svg.cross-connects-svg').remove();
    if (none) none.hidden = !!cc;
    if (!cc) {
        svg = null;
        drawn = null;
        return;
    }
    // Insert before the zoom toolbar, so a Tab after the drawing reaches it first.
    svg = d3.select(canvas).insert('svg', ':first-child')
        .attr('class', 'cross-connects-svg')
        .attr('role', 'group')
        .attr('aria-label', 'Groups, External Interfaces and Cross-connects')
        // Chromium makes an <svg> its own Tab stop; the roving item is the only one.
        .attr('tabindex', -1);
    const defs = svg.append('defs');
    const pattern = defs.append('pattern').attr('id', 'cross-connects-grid')
        .attr('width', 40).attr('height', 40).attr('patternUnits', 'userSpaceOnUse');
    pattern.append('path').attr('d', 'M 40 0 L 0 0 0 40').attr('fill', 'none')
        .attr('stroke', 'var(--text-muted)').attr('stroke-width', 1)
        .attr('stroke-dasharray', '4 4').attr('opacity', 0.3);
    svg.append('rect').attr('class', 'grid-background').attr('width', '100%').attr('height', '100%')
        .attr('fill', 'url(#cross-connects-grid)').style('pointer-events', 'none');
    const root = svg.append('g').attr('class', 'cross-connects-root');
    const memberLineLayer = root.append('g').attr('class', 'cross-connects-member-lines');
    const itemLayer = root.append('g').attr('class', 'cross-connects-items');
    const layout = layoutOf(cc);
    const order = [];
    const nodes = new Map();
    const items = new Map();

    // `item` says what the key stands for, so its menu can be built: {kind, detail, ...}.
    const track = (key, selection, item) => {
        order.push(key);
        nodes.set(key, selection.node());
        items.set(key, item);
        selection.attr('data-key', key).attr('tabindex', -1).attr('role', 'button')
            .attr('aria-haspopup', 'menu');
        selection.on('focus', () => setRoving(key));
        // A click or tap opens the menu; a drag does not, as the drawing has none.
        selection.on('click', ev => page.openItemMenu(key, { x: ev.clientX, y: ev.clientY }));
        selection.on('contextmenu', ev => {
            ev.preventDefault();
            page.openItemMenu(key, { x: ev.clientX, y: ev.clientY });
        });
    };

    // The Uplinks' connectors and the member lines lie under the items they join.
    for (const uplink of cc.uplinks) {
        const tone = uplinkTone(uplink);
        const spot = layout.get(`uplink:${cc.name}:${uplink.vni}`);
        memberLineLayer.append('line')
            .attr('class', `cross-connects-stub ${UPLINK_TONES[tone].stub}`.trim())
            .attr('data-stub', cc.name).attr('data-vni', uplink.vni).attr('aria-hidden', 'true')
            .attr('x1', 0).attr('y1', 0).attr('x2', spot.x).attr('y2', spot.y);
    }
    if (layout.bus) drawBus(memberLineLayer, cc, layout);
    const memberLines = cc.members.map(member => {
        const to = layout.get(`group:${member.group}`);
        // A bus's member line is its stub alone: the trunk and risers are shared, and not a pointer target.
        const offset = layout.bus ? stubOffset(cc, member) : 0;
        const stub = layout.bus ? { x: to.riserX, y: to.y + offset, length: COLUMN_GAP * RISER_SHARE } : null;
        const item = memberLineLayer.append('g').attr('class', 'cross-connects-member-line-item')
            .attr('aria-label', memberLineDetail(cc, member));
        if (stub) {
            item.attr('data-stub-of', member.group);
        } else {
            item.attr('transform', `rotate(${Math.atan2(to.y, to.x) * 180 / Math.PI})`);
        }
        const length = stub ? stub.length : Math.hypot(to.x, to.y);
        const [x0, y0] = stub ? [stub.x, stub.y] : [0, 0];
        // A thin line has no height when level, so a band as wide as a pointer target round it gives the member line its target.
        const hit = stub ? stubStep(cc.members.filter(item => item.group === member.group).length) : MEMBER_LINE_HIT;
        item.append('rect').attr('class', 'cross-connects-member-line-hit')
            .attr('x', x0).attr('y', y0 - hit / 2).attr('width', length).attr('height', hit);
        item.append('line').attr('class', `cross-connects-member-line${member.disabled ? ' disabled' : ''}`)
            .attr('x1', x0).attr('y1', y0).attr('x2', x0 + length).attr('y2', y0);
        item.append('title').text(memberLineDetail(cc, member));
        // A cut member line carries its own word, at the middle of its line, outside the line's pointer target.
        // A Lab with every line cut carries one word on its box instead.
        if (member.disabled && !labIsOff(cc, member.group)) {
            if (layout.bus) {
                // In the row gap beyond the box on the stub's side (away from the trunk for a middle stub), against its riser.
                const side = offset === 0 ? Math.sign(to.y) || 1 : Math.sign(offset);
                badge(memberLineLayer, 'DISABLED', to.riserX, lineBadgeY(to, side, 1), memberLineDetail(cc, member), 'disabled')
                    .attr('data-badge-of', member.group).attr('data-side', side);
            } else {
                badge(memberLineLayer, 'DISABLED', to.x / 2, to.y / 2 - 12, memberLineDetail(cc, member), 'disabled');
            }
        }
        return { member, item };
    });

    // The Cross-connect first in the Tab order, then its Uplinks, its member lines and its Labs.
    const centre = layout.get(crossConnectKey(cc.name));
    const icon = itemLayer.append('g').attr('class', 'cross-connects-switch')
        .attr('transform', `translate(${centre.x},${centre.y})`)
        .attr('aria-label', crossConnectName(cc));
    icon.append('circle').attr('class', 'cross-connects-chosen-ring').attr('r', ICON_R + 7);
    icon.append('circle').attr('class', 'cross-connects-disc').attr('r', ICON_R);
    icon.append('path').attr('class', 'cross-connects-icon')
        .attr('transform', 'scale(1.5) translate(-12,-12)').attr('d', ICON_PATH);
    icon.append('text').attr('class', 'cross-connects-name').attr('text-anchor', 'middle').text(cc.name);
    icon.append('title').text(crossConnectName(cc));
    if (hasDuplicate(cc)) {
        badge(icon, 'DUPLICATE', 0, -ICON_R - 24, duplicateLines(cc).join('. '), 'duplicate');
    }
    track(crossConnectKey(cc.name), icon, { kind: 'xc', cc, detail: crossConnectName(cc) });

    for (const uplink of cc.uplinks) {
        const spot = layout.get(`uplink:${cc.name}:${uplink.vni}`);
        const [far, kind] = uplinkPill(uplink);
        const width = Math.max(far.length, kind.length) * 6.6 + 24;
        const tone = uplinkTone(uplink);
        const detail = uplinkName(uplink);
        const pill = itemLayer.append('g').attr('class', `cross-connects-uplink cross-connects-uplink-${tone}`)
            .attr('transform', `translate(${spot.x},${spot.y})`)
            .attr('aria-label', detail);
        pill.append('rect').attr('x', -width / 2).attr('y', -PILL_H / 2)
            .attr('width', width).attr('height', PILL_H).attr('rx', PILL_H / 2);
        pill.append('text').attr('class', 'cross-connects-uplink-far').attr('y', -4).text(far);
        pill.append('text').attr('class', 'cross-connects-uplink-kind').attr('y', 11).text(kind);
        pill.append('title').text(detail);
        // DOWN and DISABLED take a badge above the pill; an Uplink that is up or has no frames yet says so below it.
        if (UPLINK_TONES[tone].badge) {
            badge(pill, UPLINK_TONES[tone].word(uplink), 0, -PILL_H / 2 - 12, detail, UPLINK_TONES[tone].badge);
        } else {
            const state = pill.append('text').attr('class', `cross-connects-uplink-state cross-connects-word-${tone}`)
                .attr('text-anchor', 'middle').attr('y', PILL_H / 2 + 16);
            if (tone === 'up' || (tone === 'spare' && uplink.far_end_state === 'up')) {
                state.append('tspan').attr('class', 'cross-connects-dot').text('● ');
            }
            // A spare whose far end is down still says so, in the spare's own neutral style.
            const spareWord = uplink.far_end_state === 'up' ? SPARE_WORD : `${SPARE_WORD} · DOWN`;
            state.append('tspan').text(tone === 'spare' ? spareWord : uplinkState(uplink));
        }
        track(`uplink:${cc.name}:${uplink.vni}`, pill, { kind: 'uplink', cc, uplink, detail });
    }

    for (const { member, item } of memberLines) {
        track(`member-line:${cc.name}:${member.group}:${member.node}:${member.interface}`, item,
            { kind: 'memberLine', cc, member, detail: memberLineDetail(cc, member) });
    }

    for (const name of groupsOf(cc)) {
        const group = m.connectable.find(g => g.group === name);
        const member = cc.members.find(item => item.group === name);
        // A Lab reads DISABLED only when every one of its member lines is cut.
        const off = labIsOff(cc, name);
        const spot = layout.get(`group:${name}`);
        const label = `${groupName(group, m)}${off ? ', disabled' : ''}`;
        const g = itemLayer.append('g').attr('class', `cross-connects-group${off ? ' disabled' : ''}`)
            .attr('transform', `translate(${spot.x},${spot.y})`)
            .attr('aria-label', label);
        g.append('rect').attr('x', -BOX_W / 2).attr('y', -BOX_H / 2)
            .attr('width', BOX_W).attr('height', BOX_H).attr('rx', 8);
        g.append('text').attr('class', 'cross-connects-name').attr('text-anchor', 'middle')
            .text(shorten(name, NAME_CHARS));
        g.append('text').attr('class', 'cross-connects-lab').attr('text-anchor', 'middle')
            .text(shorten(m.label(member.example), LAB_CHARS));
        g.append('title').text(label);
        // The word sits on the top border at the box's right, clear of the box above.
        if (off) badge(g, 'DISABLED', BUS_BADGE_X, -BOX_H / 2, label, 'disabled');
        track(`group:${name}`, g, { kind: 'group', group, cc, detail: label });
    }

    drawn = { order, nodes, items, layout };
    showReadableNames(root, 1);
    svg.on('keydown', event => onKeydown(event, page));
    // The wheel zooms only with Ctrl or Cmd, so it scrolls the page otherwise; a
    // finger scrolls the page vertically and a drag on the background pans.
    zoom = d3.zoom().scaleExtent(ZOOM_EXTENT)
        .filter(ev => (ev.type === 'wheel' ? ev.ctrlKey || ev.metaKey : !ev.button))
        .on('zoom', ev => {
            zoomState = ev.transform;
            if (ev.sourceEvent) userMoved = true;
            root.attr('transform', ev.transform);
            showReadableNames(root, ev.transform.k);
        });
    svg.call(zoom).on('dblclick.zoom', null).style('touch-action', 'pan-y');
    watchCanvasSize(canvas, page);
    page.wireControls();
    if (!order.includes(rovingKey)) rovingKey = order[0];
    setRoving(rovingKey);
    if (focusedItem && nodes.has(focusedItem)) nodes.get(focusedItem).focus({ preventScroll: true });
    if (zoomState && !fitPending) {
        svg.call(zoom.transform, zoomState);
    } else {
        fitPending = false;
        requestAnimationFrame(fit);
    }
}

// Grow the names, in drawing units, so the Lab's line reads at least 11 px at scale `k`. A Group's
// box grows with its text, and the Cross-connect's name sits below its icon.
function showReadableNames(root, k) {
    const bus = !!drawn?.layout.bus;
    // A bus's boxes grow only so far: its risers and stubs lie close to them.
    const grow = Math.min(Math.max(1, MIN_NAME_PX / (LAB_UNITS * k)), bus ? BUS_MAX_GROW : Infinity);
    // Only the box itself: a badge is a group inside it, and it must keep its own size.
    root.selectAll('.cross-connects-group > rect')
        .attr('x', -BOX_W * grow / 2).attr('y', -BOX_H * grow / 2)
        .attr('width', BOX_W * grow).attr('height', BOX_H * grow).attr('rx', 8 * grow);
    // A badge sits on the box's top edge, at its right.
    root.selectAll('.cross-connects-group > .cross-connects-badge')
        .attr('transform', `translate(${BUS_BADGE_X},${-BOX_H * grow / 2})`);
    if (bus) {
        // A cut line's badge keeps clear of its box, wherever the box has grown to.
        root.selectAll('.cross-connects-member-lines > .cross-connects-badge[data-badge-of]').each(function badgeFor() {
            const spot = drawn.layout.get(`group:${this.dataset.badgeOf}`);
            d3.select(this).attr('transform', `translate(${spot.riserX},${lineBadgeY(spot, Number(this.dataset.side), grow)})`);
        });
        // A stub runs from its riser to the box's left edge, wherever the box has grown to.
        root.selectAll('.cross-connects-member-line-item[data-stub-of]').each(function stubTo() {
            const spot = drawn.layout.get(`group:${this.dataset.stubOf}`);
            const length = spot.x - BOX_W * grow / 2 - spot.riserX;
            d3.select(this).select('line').attr('x2', spot.riserX + length);
            d3.select(this).select('rect').attr('width', length);
        });
    }
    root.selectAll('.cross-connects-group .cross-connects-name')
        .style('font-size', `${NAME_UNITS * grow}px`).attr('y', -4 * grow);
    root.selectAll('.cross-connects-group .cross-connects-lab')
        .style('font-size', `${LAB_UNITS * grow}px`).attr('y', 12 * grow);
    root.selectAll('.cross-connects-switch .cross-connects-name')
        .style('font-size', `${NAME_UNITS * grow}px`).attr('y', ICON_R + 9 + NAME_UNITS * grow);
}

// Whether a Lab box, an Uplink or the Cross-connect's icon lies under the canvas's overlay controls (the view
// toggle above, the zoom box below), with a little air round them.
function underOverlayControls(canvas) {
    const controls = [document.getElementById('cross-connects-viewbar'), canvas.querySelector('.canvas-controls')]
        .map(el => el?.getBoundingClientRect()).filter(rect => rect?.height);
    const items = canvas.querySelectorAll('.cross-connects-group > rect, .cross-connects-uplink, .cross-connects-disc');
    return [...items].some(item => {
        const b = item.getBoundingClientRect();
        return controls.some(c => b.left < c.right + OVERLAY_AIR && b.right > c.left - OVERLAY_AIR
            && b.top < c.bottom + OVERLAY_AIR && b.bottom > c.top - OVERLAY_AIR);
    });
}

// Fit the drawing to the canvas, enlarged up to the zoom extent's largest scale so the names read at
// their own size for a small class, then smaller until nothing lies under the canvas's overlay controls.
export function fit() {
    const canvas = document.getElementById('cross-connects-canvas');
    if (!svg || !drawn || !canvas || !canvas.clientWidth || !canvas.clientHeight) return;
    const [x0, x1, y0, y1] = boundsOf(drawn.layout);
    const place = scale => svg.call(zoom.transform, d3.zoomIdentity
        .translate(canvas.clientWidth / 2 - scale * (x0 + x1) / 2, canvas.clientHeight / 2 - scale * (y0 + y1) / 2)
        .scale(scale));
    let scale = fitScale(drawn.layout, { width: canvas.clientWidth, height: canvas.clientHeight });
    place(scale);
    for (let i = 0; i < FIT_SHRINK_STEPS && scale > ZOOM_EXTENT[0] && underOverlayControls(canvas); i++) {
        scale = Math.max(scale * FIT_SHRINK, ZOOM_EXTENT[0]);
        place(scale);
    }
    userMoved = false;
}

// Refit when the canvas changes size (a phone turning, a window resizing), until the
// Instructor has zoomed or panned.
function watchCanvasSize(canvas, page) {
    if (resizeObserver || typeof ResizeObserver === 'undefined') return;
    resizeObserver = new ResizeObserver(() => {
        if (page.isShown() && !userMoved) fit();
        if (page.isShown()) page.onResize();
    });
    resizeObserver.observe(canvas);
}

function setRoving(key) {
    rovingKey = key;
    if (!drawn?.nodes) return;
    setRovingStop(drawn.nodes, key);
}

function onKeydown(event, page) {
    const key = event.target.closest?.('[data-key]')?.dataset.key;
    if (!key || !drawn?.order) return;
    const { order, nodes } = drawn;
    switch (event.key) {
        case 'Enter':
        case ' ':
        case 'ContextMenu':
            event.preventDefault();
            page.openItemMenu(key, null);
            return;
        case 'F10':
            if (!event.shiftKey) return;
            event.preventDefault();
            page.openItemMenu(key, null);
            return;
        default:
            break;
    }
    const to = rovingTarget(event.key, order.indexOf(key), order.length);
    if (to === null) return;
    event.preventDefault();
    setRoving(order[to]);
    nodes.get(order[to]).focus();
}
