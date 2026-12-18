// The Cross-connects page's Matrix: every Lab that can be connected a row and every
// Cross-connect a column, a chip for each External Interface where it is connected.

import { el, rebuild } from './cross-connects-common.js';
import { crossConnectName, groupsOf, uplinkState } from './cross-connects-model.js';
import { uplinkWord } from './cross-connects-list.js';
import { rovingTarget, setRovingStop } from '../ui/roving-focus.js';

// The Matrix's tab stop, kept for as long as the page is open, and its buttons by focus key, once drawn.
let matrixKey = null;
let matrixNodes = new Map();

// The focus keys of a column header and of a chip.
export const matrixHeadKey = name => `h:${name}`;
const matrixChipKey = (group, cc, entry) => `c:${group.group}:${cc.name}:${entry.node}:${entry.interface}`;

/** The Matrix's button for the focus key `key`, once drawn. */
export const matrixNode = key => matrixNodes.get(key) || null;

// The Labs the filters count: those with an External Interface that `test` picks.
export const labsWhere = (m, test) => m.connectable.filter(g => m.interfaces.some(i => i.group === g.group && test(i)));

export const MATRIX_FILTERS = [
    ['all', 'All', () => true],
    ['not-connected', 'Not connected', i => !i.on],
    ['disabled', 'Disabled', i => i.disabled],
];

// A column header's name: the Cross-connect as the drawing names it, then one clause per Uplink.
function matrixHeadName(cc) {
    return `${crossConnectName(cc)}${cc.uplinks.map(u => `; Uplink to ${u.far_end}: ${uplinkState(u)}`).join('')}`;
}

function matrixHead(cc, index, page) {
    const th = el('th', undefined, cc.name === page.chosen ? 'chosen' : '');
    th.scope = 'col';
    const key = matrixHeadKey(cc.name);
    const button = el('button', `${cc.name} (${groupsOf(cc).length})${cc.uplinks.length ? ' ⇄' : ''}`,
        'cross-connects-matrix-head');
    button.type = 'button';
    button.dataset.col = String(index);
    button.dataset.focusKey = key;
    button.setAttribute('aria-label', matrixHeadName(cc));
    if (cc.name === page.chosen) {
        button.setAttribute('aria-current', 'true');
        button.setAttribute('aria-haspopup', 'menu');
    }
    button.onclick = () => (cc.name === page.chosen
        ? page.onCrossConnectMenu(cc, button, () => matrixNode(key))
        : page.onChoose(cc.name));
    matrixNodes.set(key, button);
    th.append(button);
    for (const uplink of cc.uplinks) {
        const line = el('span', undefined, 'cross-connects-matrix-uplink');
        line.append(`→ ${uplink.far_end} `, uplinkWord(uplink));
        th.append(line);
    }
    return th;
}

function matrixChip(group, cc, index, entry, page) {
    const key = matrixChipKey(group, cc, entry);
    const name = `${group.group} ${entry.interface} on ${cc.name}: ${entry.disabled ? 'disabled' : 'connected'}`;
    const chip = el('button', entry.disabled ? `${entry.interface} · Disabled` : entry.interface,
        `cross-connects-matrix-chip${entry.disabled ? ' disabled' : ''}`);
    chip.type = 'button';
    chip.title = name;
    chip.setAttribute('aria-label', name);
    chip.setAttribute('aria-haspopup', 'menu');
    chip.dataset.col = String(index);
    chip.dataset.focusKey = key;
    chip.onclick = () => page.onChipMenu({ group, cc, button: chip, key });
    matrixNodes.set(key, chip);
    return chip;
}

// A row: the Lab named, and after it the External Interfaces it has on no Cross-connect; a chip in the column of each
// Cross-connect it is on.
function matrixRow(m, group, page) {
    const tr = document.createElement('tr');
    const head = el('th', group.group);
    head.scope = 'row';
    const mine = m.interfaces.filter(i => i.group === group.group);
    const spare = mine.filter(i => !i.on).map(i => i.interface);
    if (spare.length) head.append(el('span', ` · ${spare.join(', ')} not connected`, 'cross-connects-muted'));
    tr.append(head);
    m.crossConnects.forEach((cc, index) => {
        const cell = el('td', undefined, cc.name === page.chosen ? 'chosen' : '');
        for (const entry of mine.filter(i => i.on === cc.name)) cell.append(matrixChip(group, cc, index, entry, page));
        tr.append(cell);
    });
    return tr;
}

// The Matrix's one Tab stop.
function setMatrixStop(key) {
    matrixKey = key;
    setRovingStop(matrixNodes, key);
}

// Arrows move between headers and chips, Home and End to a row's ends; Enter and Space press the button as they are.
function onMatrixKeydown(event) {
    const button = event.target.closest?.('button[data-col]');
    if (!button) return;
    const lines = [...event.currentTarget.querySelectorAll('tr')].map(tr => [...tr.querySelectorAll('button[data-col]')]);
    const row = lines.findIndex(line => line.includes(button));
    const line = lines[row];
    const at = line.indexOf(button);
    let next;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        const step = event.key === 'ArrowDown' ? 1 : -1;
        let to = row + step;
        // A Lab with no chip has nothing to stop on.
        while (lines[to] && !lines[to].length) to += step;
        const col = Number(button.dataset.col);
        next = lines[to]?.reduce((best, item) => (Math.abs(item.dataset.col - col) < Math.abs(best.dataset.col - col)
            ? item : best));
    } else {
        const to = rovingTarget(event.key, at, line.length, { axes: 'horizontal' });
        if (to === null) return;
        next = line[to];
    }
    event.preventDefault();
    next?.focus();
}

/**
 * Draw the Matrix: headers choose a Cross-connect; chips open their Lab's menu.
 *
 * @param {object} m - The page's model.
 * @param {object|null} cc - The chosen Cross-connect.
 * @param {{chosen: string|null, filter: string, onChoose: Function, onCrossConnectMenu: Function,
 *     onChipMenu: Function}} page - The chosen name, the filter, and what a header or chip does.
 */
export function drawMatrix(m, cc, page) {
    const canvas = document.getElementById('cross-connects-canvas');
    let wrap = document.getElementById('cross-connects-matrix');
    if (!wrap) {
        wrap = el('div', undefined, 'cross-connects-matrix');
        wrap.id = 'cross-connects-matrix';
        canvas.append(wrap);
    }
    wrap.hidden = false;
    canvas.classList.add('matrix-on');
    const { scrollTop, scrollLeft } = wrap;
    matrixNodes = new Map();
    const test = MATRIX_FILTERS.find(([key]) => key === page.filter)[2];
    const rows = labsWhere(m, test);
    const table = el('table', undefined, 'cross-connects-matrix-table');
    table.setAttribute('role', 'grid');
    table.setAttribute('aria-label', 'Cross-connects matrix');
    const headRow = document.createElement('tr');
    const corner = el('th', 'Lab');
    corner.scope = 'col';
    headRow.append(corner, ...m.crossConnects.map((item, index) => matrixHead(item, index, page)));
    table.createTHead().append(headRow);
    table.createTBody().append(...rows.map(group => matrixRow(m, group, page)));
    table.addEventListener('keydown', onMatrixKeydown);
    table.addEventListener('focusin', event => {
        const key = event.target.dataset?.focusKey;
        if (key && matrixNodes.has(key)) setMatrixStop(key);
    });
    const stop = matrixNodes.has(matrixKey) ? matrixKey : matrixHeadKey(cc?.name);
    setMatrixStop(matrixNodes.has(stop) ? stop : [...matrixNodes.keys()][0]);
    rebuild(wrap, rows.length ? [table] : [table, el('p', 'No Lab matches.', 'cross-connects-muted')]);
    wrap.scrollTop = scrollTop;
    wrap.scrollLeft = scrollLeft;
}

/** Put the Matrix away while the drawing shows. */
export function hideMatrix() {
    const wrap = document.getElementById('cross-connects-matrix');
    if (wrap) wrap.hidden = true;
    document.getElementById('cross-connects-canvas')?.classList.remove('matrix-on');
}
