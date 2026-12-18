// The Cross-connects page's Details panel: the facts about the chosen Cross-connect, and nothing
// to press: every action is in an item's menu.

import { el } from './cross-connects-common.js';
import {
    UPLINK_DUPLICATE_NOTE, duplicateLines, rstpLine, uplinkStateDetail,
} from './cross-connects-model.js';

// Whether the panel is folded to its header; kept for as long as the page is open.
let detailsCollapsed = false;

/**
 * A Details table never breaks a word, so on a phone it can be wider than the panel: it then
 * scrolls sideways in its own box, which becomes a labelled keyboard stop so the keyboard can
 * reach what is off-screen. It is not a stop otherwise.
 */
export function syncTableScroll() {
    for (const scroller of document.querySelectorAll('#cross-connects-details-body .cross-connects-table-scroll')) {
        if (scroller.scrollWidth > scroller.clientWidth) {
            scroller.tabIndex = 0;
            scroller.setAttribute('role', 'region');
            scroller.setAttribute('aria-label', scroller.dataset.label);
        } else {
            scroller.removeAttribute('tabindex');
            scroller.removeAttribute('role');
            scroller.removeAttribute('aria-label');
        }
    }
}

// A table of `rows` under the column `titles`; each row's first cell is its row header.
function detailsTable(titles, rows, className) {
    const table = el('table', undefined, `cross-connects-table ${className}`);
    const head = table.createTHead().insertRow();
    for (const title of titles) {
        const th = el('th', title);
        th.scope = 'col';
        head.append(th);
    }
    const body = table.createTBody();
    for (const { cells, rowClass } of rows) {
        const row = body.insertRow();
        if (rowClass) row.className = rowClass;
        cells.forEach((cell, i) => {
            const node = el(i === 0 ? 'th' : 'td');
            if (i === 0) node.scope = 'row';
            node.append(...cell);
            row.append(node);
        });
    }
    return table;
}

// A cell's text, with a marker word after it when `word` is given.
const withWord = (text, word, className) => (word ? [text, ' ', el('span', word, className)] : [text]);

function memberTable(m, cc) {
    const duplicated = new Set([...cc.duplicates.flatMap(d => d.members), ...cc.farEnd.map(d => d.members[0])]);
    return detailsTable(['Group', 'Lab', 'Interface', 'Addresses'], cc.members.map(member => {
        const isDuplicate = duplicated.has(member.group);
        // An IPv6 address may break after a colon, so a dual-stack row stays inside the panel.
        const addresses = member.addresses.flatMap((address, i) => {
            const line = el('span', undefined, 'cross-connects-address');
            address.split(/(?<=:)/).forEach(part => line.append(part, document.createElement('wbr')));
            return i === 0 ? [line] : [' · ', line];
        });
        return {
            rowClass: isDuplicate ? 'cross-connects-duplicate-row' : '',
            cells: [
                withWord(member.group, isDuplicate && 'DUPLICATE', 'cross-connects-duplicate-word'),
                [m.label(member.example)],
                withWord(`${member.interface} on ${member.node}`, member.disabled && 'DISABLED', 'cross-connects-word-disabled'),
                addresses,
            ],
        };
    }), 'cross-connects-members-table');
}

function uplinkTable(cc) {
    return detailsTable(['Far end', 'Kind', 'VNI', 'State'], cc.uplinks.map(uplink => ({
        cells: [
            [uplink.far_end],
            [uplink.kind === 'server' ? 'server' : 'equipment'],
            [String(uplink.vni)],
            [uplinkStateDetail(uplink)],
        ],
    })), 'cross-connects-uplinks-table');
}

// A table in its own scroller, which takes keyboard focus only when it scrolls sideways.
function scrolling(table, label) {
    const scroller = el('div', undefined, 'cross-connects-table-scroll');
    scroller.dataset.label = label;
    scroller.append(table);
    return scroller;
}

/** Fold the panel to its header, or open it, as the fold state says. */
export function syncDetailsFold() {
    const toggle = document.getElementById('cross-connects-details-toggle');
    const body = document.getElementById('cross-connects-details-body');
    const panel = document.getElementById('cross-connects-details');
    if (toggle) {
        toggle.textContent = detailsCollapsed ? 'Expand' : 'Collapse';
        toggle.setAttribute('aria-expanded', String(!detailsCollapsed));
    }
    if (body) body.hidden = detailsCollapsed;
    if (panel) panel.classList.toggle('collapsed', detailsCollapsed);
}

/** Fold the panel if it is open, and open it if it is folded. */
export function toggleDetailsFold() {
    detailsCollapsed = !detailsCollapsed;
    syncDetailsFold();
}

/**
 * Show the facts about the chosen Cross-connect `cc`.
 *
 * @param {object} m - The page's model.
 * @param {object|null} cc - The chosen Cross-connect, or null.
 */
export function renderDetails(m, cc) {
    const body = document.getElementById('cross-connects-details-body');
    if (!body || !m) return;
    const heading = document.getElementById('cross-connects-details-heading');
    if (heading) heading.textContent = cc ? `${cc.name} · Details` : 'Details';
    syncDetailsFold();
    // A refresh keeps keyboard focus on a table's scroller if it was there.
    const focusedLabel = document.activeElement?.classList?.contains('cross-connects-table-scroll')
        ? document.activeElement.dataset.label : null;
    body.replaceChildren();
    if (!cc) {
        body.append(el('p', 'Choose a Cross-connect in the list, or connect a Lab to a new one.', 'cross-connects-muted'));
        return;
    }
    body.append(scrolling(memberTable(m, cc), `${cc.name} members, scrolls sideways`));
    for (const line of duplicateLines(cc)) body.append(el('p', `${line}.`, 'cross-connects-duplicate-line'));
    if (cc.uplinks.length) {
        body.append(scrolling(uplinkTable(cc), `${cc.name} Uplinks, scrolls sideways`),
            el('p', `${UPLINK_DUPLICATE_NOTE}.`, 'cross-connects-muted'));
    }
    const facts = [];
    if (cc.memberMtu) facts.push(`MTU ${cc.memberMtu}`);
    const rstp = rstpLine(cc);
    if (rstp && !rstp.warn) facts.push(rstp.text);
    if (facts.length) body.append(el('p', facts.join(' · '), 'cross-connects-facts-line'));
    if (rstp?.warn) body.append(el('p', rstp.text, 'cross-connects-warning-line'));
    body.append(el('p', 'Click an item in the drawing, or press Enter on it, for its actions.', 'cross-connects-muted'));
    syncTableScroll();
    if (focusedLabel) {
        [...body.querySelectorAll('.cross-connects-table-scroll')]
            .find(node => node.dataset.label === focusedLabel && node.tabIndex === 0)?.focus({ preventScroll: true });
    }
}
