// The Cross-connects page: the Instructor's view of the Cross-connects and the
// External Interfaces of the running Labs. A list on the left names every
// Cross-connect with its Labs, its DUPLICATE badge and its Uplink, and lists the
// running Labs on none under Not connected. The chosen Cross-connect is drawn large
// on the right, its Labs fanned out from it, with its member table and actions
// below. The Cross-connects tab, which sits after Overview, shows it.
//
// This file keeps the page's state, its polling and its actions; the model, the list, the
// drawing, the Matrix and the Details panel are modules of their own.

import {
    disconnectCrossConnect, getCrossConnects, getDashboard, removeCrossConnect, removeCrossConnectUplink,
    setCrossConnectHub, setCrossConnectMemberCarrier, setCrossConnectPassDhcpRa, setCrossConnectUplinkEnabled,
} from '../services/api.js';
import { showConfirmModal } from '../utils/modal.js';
import { selectCrossConnectsTab, selectGroupTab } from '../ui/tabstrip.js';
import { openActionMenu } from './cross-connects-menu.js';
import {
    actionButton, detailFromBody, detailFromResponse, memberKey, plural, rebuild, setError,
} from './cross-connects-common.js';
import { openMembershipDialog } from './membership-dialog.js';
import { openFarEndConfig, openUplinkDialog } from './uplink-dialog.js';
import {
    RING_FOUND, buildModel, crossConnectKey, crossConnectName, groupName, isSpare, labIsOff,
} from './cross-connects-model.js';
import { renderList, renderNotConnected, setListStop } from './cross-connects-list.js';
import {
    MATRIX_FILTERS, drawMatrix, hideMatrix, labsWhere, matrixHeadKey, matrixNode,
} from './cross-connects-matrix.js';
import {
    clearDrawing, draw, drawnItem, drawnNode, firstDrawnNode, forgetDrawing, requestFit, wireZoomControls,
} from './cross-connects-canvas.js';
import { renderDetails, syncTableScroll, toggleDetailsFold } from './cross-connects-details.js';

// The Overview polls the same listing on this interval.
const POLL_MS = 10000;
// The alert region that shows this page's refusals.
const ERROR_ID = 'cross-connects-error';
// Why *Add Uplink…* is disabled while this server has no Uplink address: the same words the server refuses with.
const UPLINK_ADDRESS_FIRST = "Set this server's Uplink address in Server settings first";
// The hover text that tells a menu's Disconnect from its Disable.
const DISCONNECT_HINT = 'Take this Lab off the Cross-connect';
const DISABLE_HINT = "Cut this Lab's link, like unplugging its cable. It stays on the Cross-connect.";
const ENABLE_HINT = "Restore this Lab's link";
const DISABLE_UPLINK_HINT = "Stop this Uplink's traffic. Its settings are kept.";
const ENABLE_UPLINK_HINT = 'Turn this Uplink back on with the same settings';
const HUB_HINT = 'Turn on for one server only: the one all the others connect to';

let pollTimer = null;
let shown = false;
let listing = null;
let lastListing = '';
let model = null;
// The Cross-connect the page draws, by name; the first one while none is chosen.
let chosen = null;
// Lab Example id -> its catalogue name.
let exampleNames = {};
// The Cross-connect, by name, whose item the page focuses once it is drawn: set by openCrossConnectsPage, cleared on the next draw.
let pendingFocus = null;

// Whether the canvas shows the Matrix instead of the drawing, and which Labs it lists; both kept for
// as long as the page is open, and none saved.
let matrixOn = false;
let matrixFilter = 'all';

// Open the page on the Cross-connect `name`, or on the one it has when `name` is null.
// The Group details' link, the Cross-connect column and the Lab Topology's outside marker all come here.
export function openCrossConnectsPage(name = null) {
    if (name) {
        showCrossConnect(name);
        pendingFocus = name;
    }
    selectCrossConnectsTab();
    if (shown && listing) renderCrossConnectsPage();
}

// Focus the pending item if the view just drawn has it; either way it is spent, so it never fires on a later draw.
function focusPending() {
    if (!pendingFocus) return;
    const node = matrixOn ? matrixNode(matrixHeadKey(pendingFocus)) : drawnNode(crossConnectKey(pendingFocus));
    pendingFocus = null;
    node?.focus({ preventScroll: true });
}

// Show the page and poll the listing while it is shown; hide it and stop polling otherwise.
export function setCrossConnectsPageShown(visible) {
    const page = document.getElementById('cross-connects-page');
    if (page) page.style.display = visible ? '' : 'none';
    if (visible === shown) return;
    shown = visible;
    if (visible) {
        const create = document.getElementById('cross-connects-new');
        if (create) create.onclick = () => openMembership({ name: null, ticked: [] });
        wireViewbar();
        requestFit(true);
        lastListing = '';
        void refreshCrossConnectsPage();
        pollTimer = setInterval(refreshCrossConnectsPage, POLL_MS);
    } else {
        clearInterval(pollTimer);
        pollTimer = null;
    }
}

// The Uplinks a ring was found through that the page has already announced, as `name:vni`.
const ringAnnounced = new Set();

// Announce each Uplink the listing shows Disabled for a ring that has not been announced yet; forget those that are no longer.
function announceRingFound() {
    const found = new Map();
    for (const cc of listing?.cross_connects || []) {
        for (const uplink of cc.uplinks || []) {
            if (uplink.disabled && uplink.disabled_reason === RING_FOUND) found.set(`${cc.name}:${uplink.vni}`, [cc.name, uplink.vni]);
        }
    }
    for (const key of [...ringAnnounced]) if (!found.has(key)) ringAnnounced.delete(key);
    for (const [key, [name, vni]] of found) {
        if (ringAnnounced.has(key)) continue;
        ringAnnounced.add(key);
        announce(`Ring found on ${name}: Uplink VNI ${vni} was Disabled`);
    }
}

// The Uplinks the page has announced as spares, as `name:vni`.
const spareAnnounced = new Set();

// Announce each Uplink the listing newly shows as a spare, and each spare that carries the class again; forget those gone.
function announceSpares() {
    const spares = new Map();
    const present = new Set();
    for (const cc of listing?.cross_connects || []) {
        for (const uplink of cc.uplinks || []) {
            const key = `${cc.name}:${uplink.vni}`;
            present.add(key);
            if (isSpare(uplink)) spares.set(key, [cc.name, uplink.vni]);
        }
    }
    for (const key of [...spareAnnounced]) {
        if (spares.has(key)) continue;
        spareAnnounced.delete(key);
        if (!present.has(key)) continue;
        const [name, vni] = [key.slice(0, key.lastIndexOf(':')), key.slice(key.lastIndexOf(':') + 1)];
        announce(`Uplink VNI ${vni} on ${name} is carrying the class again`);
    }
    for (const [key, [name, vni]] of spares) {
        if (spareAnnounced.has(key)) continue;
        spareAnnounced.add(key);
        announce(`Uplink VNI ${vni} on ${name} is a spare, blocked by RSTP`);
    }
}

// The newest request for the listing; the reply to an older one is dropped.
let refreshId = 0;

async function refreshCrossConnectsPage() {
    const requestId = ++refreshId;
    try {
        const [res, dashboard] = await Promise.all([getCrossConnects(), getDashboard()]);
        if (!shown || !res.ok) return;
        const names = dashboard.ok ? (await dashboard.json()).example_names || {} : exampleNames;
        const read = await res.json();
        // A slow poll must not redraw what an action has changed since.
        if (requestId !== refreshId) return;
        exampleNames = names;
        listing = read;
        announceRingFound();
        announceSpares();
        // The same listing leaves the drawing as it is: polling never re-lays it out.
        const text = JSON.stringify([listing, exampleNames]);
        if (text === lastListing) return;
        lastListing = text;
        renderCrossConnectsPage();
    } catch (_) { /* network error: keep what the page shows */ }
}
// ------------------------------------------------------------------ list and drawing

// Choose a Cross-connect by name: it is drawn, its details follow, and the drawing fits the canvas.
function showCrossConnect(name) {
    chosen = name;
    setListStop(name);
    requestFit();
}

function chooseCrossConnect(name) {
    showCrossConnect(name);
    renderCrossConnectsPage();
}

// The menu of a Group on no Cross-connect: to connect it to one, to a new one, or to open its Lab.
function openGroupMenu(group, button) {
    setError(ERROR_ID, '');
    const box = button.getBoundingClientRect();
    openActionMenu({
        label: `Actions for ${group.group}`,
        detail: groupName(group, model),
        list: menuEntries({ kind: 'group', group }),
        at: { x: box.left, y: box.bottom },
        returnFocusTo: () => button,
    });
}

// What the drawing asks of the page: its menus, its controls and its size.
const canvasPage = {
    openItemMenu: (key, at) => openItemMenu(key, at),
    wireControls: () => wireControls(),
    isShown: () => shown,
    onResize: syncTableScroll,
};

// What the Matrix asks of the page, read when it is drawn.
const matrixPage = () => ({
    chosen,
    filter: matrixFilter,
    onChoose: chooseCrossConnect,
    onCrossConnectMenu: openCrossConnectMenu,
    onChipMenu: openChipMenu,
});

// The Cross-connects page's whole render: the list, Not connected, the chosen drawing and its details.
function renderCrossConnectsPage() {
    model = buildModel(listing, exampleNames);
    const empty = document.getElementById('cross-connects-empty');
    const body = document.getElementById('cross-connects-body');
    const note = document.getElementById('cross-connects-hidden');
    const nothing = model.connectable.length === 0;
    if (empty) empty.hidden = !nothing;
    if (body) body.hidden = nothing;
    const create = document.getElementById('cross-connects-new');
    if (create) create.disabled = nothing;
    if (note) {
        note.hidden = nothing || model.hidden.length === 0;
        note.textContent = model.hidden.length
            ? `${plural(model.hidden.length, 'Group')} not shown: ${model.hidden.map(g => g.group).join(', ')}. `
                + 'Their Labs are not running or have no External Interface.'
            : '';
    }
    if (nothing) {
        pendingFocus = null;
        forgetDrawing();
        return;
    }
    if (!model.crossConnects.some(cc => cc.name === chosen)) showCrossConnect(model.crossConnects[0]?.name ?? null);
    renderList(model, { chosen, onChoose: chooseCrossConnect });
    renderNotConnected(model, {
        onNew: group => openMembership({ name: null, ticked: [group.group] }),
        onConnect: openGroupMenu,
    });
    const cc = model.crossConnects.find(item => item.name === chosen) || null;
    renderViewbar(model, cc);
    if (matrixOn) {
        clearDrawing();
        drawMatrix(model, cc, matrixPage());
        wireControls();
    } else {
        hideMatrix();
        draw(model, cc, canvasPage);
    }
    renderDetails(model, cc);
    focusPending();
}

// The *Diagram | Matrix* choice: it re-renders the page, and a return to the drawing refits it.
function wireViewbar() {
    const choose = on => {
        if (on === matrixOn) return;
        matrixOn = on;
        if (!on) requestFit(true);
        if (listing) renderCrossConnectsPage();
    };
    const bind = (id, on) => {
        const button = document.getElementById(id);
        if (button) button.onclick = () => choose(on);
    };
    bind('cross-connects-view-diagram', false);
    bind('cross-connects-view-matrix', true);
}

// The canvas's own bar: the view choice, and in the Matrix the filters and the chosen Cross-connect's actions.
function renderViewbar(m, cc) {
    for (const [id, on] of [['cross-connects-view-diagram', !matrixOn], ['cross-connects-view-matrix', matrixOn]]) {
        document.getElementById(id)?.setAttribute('aria-pressed', String(on));
    }
    const filters = document.getElementById('cross-connects-filters');
    const actions = document.getElementById('cross-connects-actions');
    if (!filters || !actions) return;
    filters.hidden = !matrixOn;
    actions.hidden = !matrixOn || !cc;
    if (!matrixOn) return;
    rebuild(filters, MATRIX_FILTERS.map(([key, word, test]) => {
        const button = actionButton(`${word} (${labsWhere(m, test).length})`, '', () => {
            matrixFilter = key;
            renderCrossConnectsPage();
        });
        button.setAttribute('aria-pressed', String(matrixFilter === key));
        button.dataset.focusKey = key;
        return button;
    }));
    if (cc) {
        actions.textContent = `${cc.name} actions…`;
        actions.onclick = () => openCrossConnectMenu(cc, actions, () => actions);
    }
}

// The details toggle and the zoom buttons.
function wireControls() {
    const toggle = document.getElementById('cross-connects-details-toggle');
    if (toggle) toggle.onclick = toggleDetailsFold;
    wireZoomControls();
}

// A menu opened beside `button` of the Matrix: `menu` is {label, detail, list}, and `returnTo` gives what takes focus back.
function openMenuBeside(button, menu, returnTo) {
    setError(ERROR_ID, '');
    const box = button.getBoundingClientRect();
    openActionMenu({ ...menu, at: { x: box.left, y: box.bottom }, returnFocusTo: returnTo });
}

// A Cross-connect's menu, opened beside `button`; `returnTo` gives what takes focus back when it closes.
function openCrossConnectMenu(cc, button, returnTo) {
    openMenuBeside(button, {
        label: `Actions for ${cc.name}`, detail: crossConnectName(cc), list: crossConnectEntries(cc),
    }, returnTo);
}

// The menu a Lab's box opens on a Cross-connect, opened by its chip `{group, cc, button, key}` in the Matrix.
function openChipMenu({ group, cc, button, key }) {
    openMenuBeside(button, {
        label: menuLabel({ kind: 'group', group, cc }),
        detail: `${groupName(group, model)}${labIsOff(cc, group.group) ? ', disabled' : ''}`,
        list: groupEntries(group, cc),
    }, () => matrixNode(key));
}

// ------------------------------------------------------------------ menus and actions

let statusTimer = null;

// The result of an action, next to the page header.
function announce(text) {
    const status = document.getElementById('cross-connects-status');
    if (!status) return;
    status.textContent = text;
    clearTimeout(statusTimer);
    statusTimer = setTimeout(() => { status.textContent = ''; }, 8000);
}

// Reread the listing now, so the drawing shows what the action did.
async function refreshNow() {
    lastListing = '';
    await refreshCrossConnectsPage();
}

// Reread the listing now, for Server settings, which changes the Uplink address the menu and dialog read.
// Hidden, the page reads the listing when it is next shown, so nothing is asked for now.
export function refreshCrossConnectsPageNow() {
    return shown ? refreshNow() : Promise.resolve();
}

// The name of a drawn item's menu: what it acts on, from the item's own record.
function menuLabel(item) {
    switch (item.kind) {
        case 'xc': return `Actions for ${item.cc.name}`;
        case 'uplink': return `Actions for ${item.cc.name}'s Uplink VNI ${item.uplink.vni}`;
        case 'memberLine': return `Actions for ${item.member.group}'s ${item.member.interface} on ${item.member.node}`;
        default: return `Actions for ${item.group.group} connected to ${item.cc.name}`;
    }
}

// Open the menu of the item `key`: at the pointer, or beside the item for the keyboard.
function openItemMenu(key, at) {
    const item = drawnItem(key);
    const node = drawnNode(key);
    if (!item || !node) return;
    setError(ERROR_ID, '');
    let where = at;
    if (!where) {
        const box = node.getBoundingClientRect();
        where = { x: box.left + box.width / 2, y: box.top + box.height / 2 };
    }
    openActionMenu({
        label: menuLabel(item),
        detail: item.detail,
        list: menuEntries(item),
        at: where,
        returnFocusTo: () => drawnNode(key),
    });
}

const entry = (label, run, extra = {}) => ({ label, enabled: true, reason: '', run, ...extra });

function menuEntries(item) {
    if (item.kind === 'xc') return crossConnectEntries(item.cc);
    if (item.kind === 'uplink') return uplinkEntries(item.cc, item.uplink);
    if (item.kind === 'memberLine') {
        const { member, cc } = item;
        return [
            entry('Disconnect', () => disconnectMembers([member], cc), { title: DISCONNECT_HINT }),
            member.disabled
                ? entry('Enable', () => setCarriers([member], cc.name, true), { title: ENABLE_HINT })
                : entry('Disable', () => setCarriers([member], cc.name, false), { title: DISABLE_HINT }),
            entry('Open Lab', () => openLab(member.group)),
        ];
    }
    if (item.cc) return groupEntries(item.group, item.cc);
    return connectEntries(item.group);
}

// A Lab's box on a Cross-connect: its Disconnect, Disable and Enable reach only the External
// Interfaces the Lab has on that Cross-connect, never its others on another.
function groupEntries(group, cc) {
    const connected = model.interfaces.filter(i => i.group === group.group && i.on === cc.name);
    const allDisabled = connected.every(member => member.disabled);
    return [
        entry('Disconnect', () => disconnectMembers(connected, cc), { title: DISCONNECT_HINT }),
        allDisabled
            ? entry('Enable', () => setCarriers(connected, cc.name, true), { title: ENABLE_HINT })
            : entry('Disable', () => setCarriers(connected, cc.name, false), { title: DISABLE_HINT }),
        entry('Open Lab', () => openLab(group.group)),
    ];
}

// A Lab on no Cross-connect, or with an External Interface free: to connect it to one, or to a new one.
function connectEntries(group) {
    return [
        ...model.crossConnects.map(cc => entry(`Add to ${cc.name}…`, () => openMembership({
            name: cc.name, ticked: [group.group],
        }))),
        entry('New Cross-connect…', () => openMembership({ name: null, ticked: [group.group] })),
        entry('Open Lab', () => openLab(group.group)),
    ];
}

function crossConnectEntries(cc) {
    // Without this server's Uplink address there is nothing for a far end to send to, so the item waits.
    const addressSet = !!listing?.uplink_address;
    return [
        entry('Edit members…', () => openMembership({ name: cc.name, ticked: [] })),
        entry('Add Uplink…', () => addUplink(cc),
            addressSet ? {} : { enabled: false, reason: UPLINK_ADDRESS_FIRST }),
        ...(cc.rstp ? [entry('This server is the hub', () => setHub(cc, !cc.hub),
            { checked: cc.hub, title: HUB_HINT })] : []),
        entry('Remove…', () => confirmRemove(cc), { danger: true }),
    ];
}

// One Uplink's menu: its far end settings, Disable or Enable, the DHCP and RA flag of equipment, and Remove Uplink.
function uplinkEntries(cc, uplink) {
    const list = [
        entry('Uplink…', () => openFarEndConfig({
            name: cc.name, uplink, uplinkAddress: listing?.uplink_address ?? null,
        })),
        uplink.disabled
            ? entry('Enable Uplink', () => setUplinkEnabled(cc, uplink, true), { title: ENABLE_UPLINK_HINT })
            : entry('Disable Uplink', () => setUplinkEnabled(cc, uplink, false), { title: DISABLE_UPLINK_HINT }),
    ];
    if (uplink.kind === 'equipment') {
        list.push(entry('Pass DHCP and Router Advertisements', () => setPassDhcpRa(cc.name, uplink.vni, !uplink.pass_dhcp_ra),
            { checked: !!uplink.pass_dhcp_ra }));
    }
    list.push(entry('Remove Uplink', () => confirmRemoveUplink(cc, uplink), { danger: true }));
    return list;
}

// The Uplink dialog, adding an Uplink to a Cross-connect beside any it has.
function addUplink(cc) {
    openUplinkDialog({
        name: cc.name,
        uplinkAddress: listing?.uplink_address ?? null,
        onDone: (name, uplink) => {
            announce(`Added a VXLAN Uplink to ${name}: ${uplink.kind} ${uplink.far_end}, VNI ${uplink.vni}`);
            return refreshNow();
        },
    });
}

function openLab(group) {
    void selectGroupTab(group);
}

// The membership dialog: for a new Cross-connect, or the members of `name`.
function openMembership({ name, ticked }) {
    if (!model) return;
    openMembershipDialog({
        name,
        interfaces: model.interfaces,
        uplink: !!model.crossConnects.find(cc => cc.name === name)?.uplinks.length,
        lostWhenEmptied: lostWithCrossConnect(model.crossConnects.find(cc => cc.name === name)),
        ticked,
        onDone: ({ name: made, groups, removed }) => {
            if (removed) announce(`Disconnected every Lab from ${made}; it is gone`);
            else if (name) announce(`Saved the members of ${made}: ${groups.join(', ')}`);
            else announce(`Made Cross-connect ${made}, connecting ${groups.join(', ')}`);
            if (!removed) showCrossConnect(made);
            return refreshNow().then(() => focusAfter(removed ? null : crossConnectKey(made)));
        },
    });
}

// Put keyboard focus on an item once the drawing is redrawn, or on the first one.
function focusAfter(key) {
    const node = drawnNode(key) || firstDrawnNode();
    node?.focus({ preventScroll: true });
}

// What else goes when a Cross-connect does: its Uplinks and the hub mark. Empty when it has neither.
function lostWithCrossConnect(cc) {
    if (!cc) return '';
    const parts = [];
    if (cc.uplinks.length) parts.push(cc.uplinks.length === 1 ? 'Uplink' : `${cc.uplinks.length} Uplinks`);
    if (cc.hub) parts.push('hub setting');
    const verb = parts.length > 1 || cc.uplinks.length > 1 ? 'are' : 'is';
    return parts.length ? `Its ${parts.join(' and ')} ${verb} removed too.` : '';
}

// Disconnect `members` from `cc`. Taking off its last Lab removes the Cross-connect, so when
// that also removes Uplinks or the hub mark, ask first.
function disconnectMembers(members, cc) {
    const leaving = new Set(members.map(m => memberKey(m.key, m.node, m.interface)));
    const empties = cc.members.every(m => leaving.has(memberKey(m.key, m.node, m.interface)));
    const lost = empties ? lostWithCrossConnect(cc) : '';
    const run = () => forEachMember(members, member => disconnectMember(member, cc.name));
    if (!lost) return run();
    showConfirmModal({
        title: `Disconnect the last Lab from ${cc.name}?`,
        message: `This removes Cross-connect ${cc.name}. ${lost}`,
        confirmText: 'Disconnect',
        cancelText: 'Cancel',
        danger: true,
        onConfirm: run,
    });
    return undefined;
}

// Run `act` on each External Interface in turn, then show every refusal: a later success hides none.
// `act` returns what was refused, or '' when nothing was.
async function forEachMember(members, act) {
    setError(ERROR_ID, '');
    const refusals = [];
    for (const member of members) refusals.push(await act(member));
    setError(ERROR_ID, refusals.filter(Boolean).join(' '));
    focusAfter(null);
}

// Disconnect one External Interface from `from`, the Cross-connect it is drawn on, and say so.
// Returns the refusal, or ''.
async function disconnectMember(member, from) {
    let refusal = '';
    try {
        const res = await disconnectCrossConnect(from, { key: member.key, node: member.node, interface: member.interface });
        if (res.ok) announce(`Disconnected ${member.group} ${member.interface} from ${from}`);
        else refusal = await detailFromResponse(res, `Could not disconnect ${member.node} ${member.interface} from ${from}.`);
    } catch (_) {
        refusal = `Could not disconnect ${member.node} ${member.interface} from ${from}. Try again.`;
    }
    await refreshNow();
    return refusal;
}

function setCarriers(members, from, up) {
    return forEachMember(members, member => setCarrier(member, from, up));
}

// Cut or restore one Lab's carrier on its Cross-connect: the Lab stays a member, its host end goes down or up.
// Returns the refusal, or ''.
async function setCarrier(member, from, up) {
    let refusal = '';
    const verb = up ? 'enable' : 'disable';
    try {
        const target = { key: member.key, node: member.node, interface: member.interface };
        const res = await setCrossConnectMemberCarrier(target, up);
        if (res.ok) announce(`${up ? 'Enabled' : 'Disabled'} ${member.group} ${member.interface} on ${from}`);
        else refusal = await detailFromResponse(res, `Could not ${verb} ${member.node} ${member.interface} on ${from}.`);
    } catch (_) {
        refusal = `Could not ${verb} ${member.node} ${member.interface} on ${from}. Try again.`;
    }
    await refreshNow();
    return refusal;
}

// Cut or restore a Cross-connect's Uplink: its traffic stops or starts, and its far end, VNI and options are kept.
async function setUplinkEnabled(cc, uplink, up) {
    setError(ERROR_ID, '');
    const verb = up ? 'enable' : 'disable';
    try {
        const res = await setCrossConnectUplinkEnabled(cc.name, uplink.vni, up);
        if (res.ok) announce(`${up ? 'Enabled' : 'Disabled'} the Uplink on ${cc.name} (VNI ${uplink.vni})`);
        else setError(ERROR_ID, await detailFromResponse(res, `Could not ${verb} the Uplink on ${cc.name}.`));
    } catch (_) {
        setError(ERROR_ID, `Could not ${verb} the Uplink on ${cc.name}. Try again.`);
    }
    await refreshNow();
    focusAfter(`uplink:${cc.name}:${uplink.vni}`);
}

async function setHub(cc, hub) {
    setError(ERROR_ID, '');
    let done = '';
    try {
        const res = await setCrossConnectHub(cc.name, hub);
        if (res.ok) done = hub ? `${cc.name} is marked as this server's hub` : `${cc.name} is no longer marked as the hub`;
        else setError(ERROR_ID, await detailFromResponse(res, `Could not change the hub mark on ${cc.name}.`));
    } catch (_) {
        setError(ERROR_ID, `Could not change the hub mark on ${cc.name}. Try again.`);
    }
    // As for the DHCP and RA flag: read first, so a menu opened after the announcement shows the mark.
    await refreshNow();
    if (done) announce(done);
}

async function setPassDhcpRa(name, vni, value) {
    setError(ERROR_ID, '');
    let done = '';
    try {
        const res = await setCrossConnectPassDhcpRa(name, vni, value);
        if (res.ok) {
            done = value
                ? `DHCP and Router Advertisements passed across the Uplink on ${name}`
                : `DHCP and Router Advertisements filtered on the Uplink on ${name}`;
        } else {
            setError(ERROR_ID, await detailFromResponse(res, `Could not change DHCP and Router Advertisements on ${name}.`));
        }
    } catch (_) {
        setError(ERROR_ID, `Could not change DHCP and Router Advertisements on ${name}. Try again.`);
    }
    // The listing is read before the result is announced, so a menu opened once the
    // announcement shows the flag as it now stands.
    await refreshNow();
    if (done) announce(done);
}

// Remove disconnects every member, so it asks first, naming how many Labs it disconnects
// and the Uplinks and hub mark that go with it.
function confirmRemove(cc) {
    const count = new Set(cc.members.map(member => member.key)).size;
    const lost = lostWithCrossConnect(cc);
    showConfirmModal({
        title: `Remove Cross-connect ${cc.name}?`,
        message: `This disconnects ${plural(count, 'Lab')} from ${cc.name}. Their External Interfaces lose carrier.`
            + (lost ? ` ${lost}` : ''),
        confirmText: 'Remove',
        cancelText: 'Cancel',
        danger: true,
        onConfirm: async () => {
            try {
                const res = await removeCrossConnect(cc.name);
                if (res.ok) {
                    const data = await res.json();
                    announce(`Removed ${cc.name}; ${plural(data.labs_disconnected, 'Lab')} disconnected`);
                } else {
                    const data = await res.json().catch(() => ({}));
                    setError(ERROR_ID, detailFromBody(data, `Could not remove ${cc.name}.`));
                    if (typeof data.labs_disconnected === 'number') {
                        announce(`Part of ${cc.name} removed; ${plural(data.labs_disconnected, 'Lab')} disconnected`);
                    }
                }
            } catch (_) {
                setError(ERROR_ID, `Could not remove ${cc.name}. Try again.`);
            }
            await refreshNow();
            focusAfter(null);
        },
    });
}

// Removing an Uplink cuts the far end off, and asks first, saying the members' MTU returns to 1500.
function confirmRemoveUplink(cc, uplink) {
    const last = cc.uplinks.length === 1;
    // The members take the smallest MTU of the Uplinks left, so it can rise.
    const mtuLeft = Math.min(...cc.uplinks.filter(other => other.vni !== uplink.vni).map(other => other.mtu));
    const mtuNote = !last && mtuLeft !== cc.memberMtu ? ` Members' MTU becomes ${mtuLeft}.` : '';
    showConfirmModal({
        title: `Remove the Uplink from ${cc.name}?`,
        message: last
            ? `This cuts ${uplink.far_end} off ${cc.name}. Every member's MTU returns to 1500.`
            : `This cuts ${uplink.far_end} off ${cc.name}. The other Uplinks keep carrying it.${mtuNote}`,
        confirmText: 'Remove Uplink',
        cancelText: 'Cancel',
        danger: true,
        onConfirm: async () => {
            try {
                const res = await removeCrossConnectUplink(cc.name, uplink.vni);
                if (res.ok) announce(last ? `Removed the Uplink from ${cc.name}; members back to MTU 1500` : `Removed the Uplink to ${uplink.far_end} from ${cc.name}`);
                else setError(ERROR_ID, await detailFromResponse(res, `Could not remove the Uplink from ${cc.name}.`));
            } catch (_) {
                setError(ERROR_ID, `Could not remove the Uplink from ${cc.name}. Try again.`);
            }
            await refreshNow();
            focusAfter(crossConnectKey(cc.name));
        },
    });
}
