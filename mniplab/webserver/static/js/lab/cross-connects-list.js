// The Cross-connects page's list: one entry for each Cross-connect with its Labs, its DUPLICATE
// word and its Uplinks, and under it the running Labs that are on none (Not connected).

import { actionButton, plural, rebuild } from './cross-connects-common.js';
import { UPLINK_TONES, groupsOf, hasDuplicate, uplinkTone } from './cross-connects-model.js';
import { rovingTarget } from '../ui/roving-focus.js';

// A list entry names every Lab up to this many, and only the first LIST_LABS_NAMED past it.
const LIST_LABS_FULL = 5;
const LIST_LABS_NAMED = 4;

// The list's tab stop, moved by the arrow keys, by name.
let rovingName = null;

/** Make the entry `name` the list's one Tab stop. */
export function setListStop(name) {
    rovingName = name;
    for (const option of document.querySelectorAll('#cross-connects-list [role="option"]')) {
        option.tabIndex = option.dataset.name === name ? 0 : -1;
    }
}

// One Uplink's line of a list entry: its far end, then its state in a word, up with a green dot.
function uplinkListLine(uplink) {
    const line = document.createElement('p');
    line.className = 'cross-connects-option-uplink';
    line.append(`→ ${uplink.far_end} · `, uplinkWord(uplink));
    return line;
}

function optionFor(m, cc, { stop, chosen, onChoose }) {
    const option = document.createElement('li');
    option.className = 'cross-connects-option';
    option.setAttribute('role', 'option');
    option.setAttribute('aria-selected', String(cc.name === chosen));
    option.dataset.name = cc.name;
    option.dataset.focusKey = cc.name;
    option.tabIndex = cc.name === stop ? 0 : -1;
    option.addEventListener('focus', () => setListStop(cc.name));
    option.addEventListener('click', () => onChoose(cc.name));
    const head = document.createElement('p');
    head.className = 'cross-connects-option-head';
    head.append(cc.name);
    if (hasDuplicate(cc)) {
        head.append(' ', Object.assign(document.createElement('span'), {
            className: 'cross-connects-duplicate-word', textContent: 'DUPLICATE',
        }));
    }
    option.append(head);
    const groups = groupsOf(cc);
    const shownGroups = groups.length > LIST_LABS_FULL ? groups.slice(0, LIST_LABS_NAMED) : groups;
    for (const group of shownGroups) {
        const member = cc.members.find(item => item.group === group);
        option.append(Object.assign(document.createElement('p'), {
            className: 'cross-connects-option-lab',
            textContent: `${group}: ${m.label(member.example)}`,
        }));
    }
    if (shownGroups.length < groups.length) {
        option.append(Object.assign(document.createElement('p'), {
            className: 'cross-connects-option-lab',
            textContent: `+${groups.length - shownGroups.length} more · ${plural(groups.length, 'Lab')}`,
        }));
    }
    for (const uplink of cc.uplinks) option.append(uplinkListLine(uplink));
    return option;
}

/**
 * The single-select list of Cross-connects: arrows move, Enter or Space choose, a click or tap chooses.
 *
 * @param {object} m - The page's model.
 * @param {{chosen: string|null, onChoose: Function}} page - The chosen Cross-connect's name, and
 *     what choosing another does.
 */
export function renderList(m, { chosen, onChoose }) {
    const list = document.getElementById('cross-connects-list');
    if (!list) return;
    const stop = m.crossConnects.some(cc => cc.name === rovingName) ? rovingName : chosen;
    list.onkeydown = event => {
        const options = [...list.querySelectorAll('[role="option"]')];
        const at = options.indexOf(event.target.closest('[role="option"]'));
        if (at < 0) return;
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            onChoose(options[at].dataset.name);
            return;
        }
        const to = rovingTarget(event.key, at, options.length, { axes: 'vertical' });
        if (to === null) return;
        event.preventDefault();
        options[to].focus();
    };
    rebuild(list, m.crossConnects.map(cc => optionFor(m, cc, { stop, chosen, onChoose })));
    const empty = document.getElementById('cross-connects-list-empty');
    if (empty) empty.hidden = m.crossConnects.length > 0;
}

function unconnectedItem(m, group, { onNew, onConnect }) {
    const item = document.createElement('li');
    item.className = 'cross-connects-unconnected-item';
    const name = document.createElement('p');
    name.append(Object.assign(document.createElement('strong'), { textContent: `${group.group}:` }),
        ` ${m.label(group.example)}, ${group.status}`);
    const ports = m.free.filter(entry => entry.group === group.group).map(entry => entry.interface);
    const detail = Object.assign(document.createElement('p'), {
        className: 'cross-connects-muted',
        textContent: `External Interface ${ports.join(', ')}`,
    });
    const create = actionButton('New Cross-connect…', 'dashboard-action', () => onNew(group));
    create.dataset.focusKey = `new:${group.group}`;
    const connect = actionButton('Connect to…', 'dashboard-action', button => onConnect(group, button));
    connect.dataset.focusKey = `connect:${group.group}`;
    connect.setAttribute('aria-haspopup', 'menu');
    const actions = document.createElement('div');
    actions.className = 'cross-connects-details-actions';
    actions.append(create, connect);
    item.append(name, detail, actions);
    return item;
}

/**
 * The running Labs with an External Interface on no Cross-connect, each with its own actions.
 *
 * @param {object} m - The page's model.
 * @param {{onNew: Function, onConnect: Function}} actions - What *New Cross-connect…* does with
 *     the Group, and what *Connect to…* does with the Group and its button.
 */
export function renderNotConnected(m, actions) {
    const section = document.getElementById('cross-connects-unconnected');
    const list = document.getElementById('cross-connects-unconnected-list');
    if (!section || !list) return;
    const groups = m.connectable.filter(group => m.free.some(entry => entry.group === group.group));
    section.hidden = groups.length === 0;
    rebuild(list, groups.map(group => unconnectedItem(m, group, actions)));
}

/**
 * An Uplink's state in a word: its tone's word in its tone's colour, up with a green dot.
 *
 * @param {object} uplink - One Uplink of a Cross-connect.
 * @returns {HTMLSpanElement} The word.
 */
export function uplinkWord(uplink) {
    const tone = uplinkTone(uplink);
    const word = document.createElement('span');
    word.className = `cross-connects-word-${tone}`;
    const text = UPLINK_TONES[tone].word(uplink);
    if (tone === 'up') {
        const dot = document.createElement('span');
        dot.className = 'cross-connects-dot';
        dot.setAttribute('aria-hidden', 'true');
        dot.textContent = '● ';
        word.append(dot, text);
    } else {
        word.textContent = text;
    }
    return word;
}
