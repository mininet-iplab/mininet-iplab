// The membership dialog: every External Interface that can be connected, grouped by
// Lab and ticked to make a new Cross-connect or to set the members of one that
// exists. A Lab's box ticks all its free External Interfaces; a Lab with several opens
// to tick them one by one, and Labs whose Interfaces are all on other Cross-connects
// fold into one closing row. A new Cross-connect may hold one Lab. Each tick asks the server's
// preview what the Cross-connect would hold and shows its duplicates in words; the
// confirm reads as what it will do and submits only once that review has been
// shown. If the Labs changed since, the server answers 409 with the duplicates as
// they stand, the review is drawn again, and the confirm waits for a second press.
// The confirm is never disabled: pressed before it can submit, it says why.
//
// A role="dialog" modal whose focus is trapped inside it and returned to the
// control that opened it.

import { escapeHtml } from '../utils/dom.js';
import { trapFocus } from '../utils/focus-trap.js';
import { createCrossConnect, previewCrossConnectMembers, setCrossConnectMembers } from '../services/api.js';
import { detailFromBody, memberKey, plural, setError } from './cross-connects-common.js';

const ERROR_ID = 'membership-error';

let trap = null;
let session = null;

const rowId = entry => memberKey(entry.key, entry.node, entry.interface);

// Show `message` in the dialog's alert region, or clear it with ''. A refusal the server says is
// about the name (`field` is 'name') also marks the name field: aria-invalid, and the alert added
// to what describes it, so the message is read with the field.
function showError(message, refusedField = null) {
    setError(ERROR_ID, message);
    const field = document.getElementById('membership-name');
    const invalid = !!message && !session?.editing && refusedField === 'name';
    const described = (field.getAttribute('aria-describedby') || '').split(' ')
        .filter(token => token && token !== ERROR_ID);
    if (invalid) described.push(ERROR_ID);
    if (described.length) field.setAttribute('aria-describedby', described.join(' '));
    else field.removeAttribute('aria-describedby');
    if (invalid) field.setAttribute('aria-invalid', 'true');
    else field.removeAttribute('aria-invalid');
}
const label = entry => `${entry.group}/${entry.node}/${entry.interface}`;

// Open the dialog over `interfaces`, every External Interface that can be connected
// ({key, group, node, interface, addresses, on}). `name` is the Cross-connect
// whose members are being set, or null for a new one; `ticked` lists the Groups whose
// Interfaces start ticked besides the current members; `uplink` says the Cross-connect
// has an Uplink, so the dialog states the limit of the duplicate check; `lostWhenEmptied`
// names what else goes if saving empties it (Uplinks, the hub mark). `onDone` receives
// {name, groups, removed} once the dialog has closed.
export function openMembershipDialog({ name = null, interfaces, ticked = [], uplink = false, lostWhenEmptied = '', onDone }) {
    const modal = document.getElementById('membership-modal');
    if (!modal) return;
    const editing = name !== null;
    session = {
        name,
        editing,
        rows: interfaces,
        ticked: new Set(interfaces
            .filter(entry => !isLocked(entry, name)
                && ((editing && entry.on === name) || ticked.includes(entry.group)))
            .map(rowId)),
        preview: null,
        // What the rows show: the Labs opened to their Interfaces, whether the closing row of Labs only on other
        // Cross-connects is open, the filter and ticked only.
        view: { open: new Set(), foldedOpen: false, filter: '', tickedOnly: false },
        // Where the duplicate check stands: null when none is running or it has passed, 'pending' or 'failed'.
        check: null,
        // The server's last refusal of the preview, {detail, field}; a refusal naming a field is shown again on confirm. null when none.
        refusal: null,
        // Whether a save is in flight, so a second press waits for it instead of saving twice.
        saving: false,
        request: 0,
        // What saving with nothing ticked also removes (Uplinks, the hub mark), in words, or ''.
        lostWhenEmptied,
        onDone,
    };
    document.getElementById('membership-modal-title').textContent = editing
        ? `Members of ${name}` : 'New Cross-connect';
    const input = document.getElementById('membership-name');
    const fixed = document.getElementById('membership-name-fixed');
    const nameLabel = document.getElementById('membership-name-label');
    nameLabel.textContent = editing ? 'Cross-connect' : 'Cross-connect name';
    if (editing) nameLabel.removeAttribute('for');
    else nameLabel.htmlFor = 'membership-name';
    input.hidden = editing;
    input.value = '';
    fixed.hidden = !editing;
    fixed.textContent = editing ? name : '';
    document.getElementById('membership-uplink-note').hidden = !uplink;
    showError('');
    document.getElementById('membership-filter').value = '';
    document.getElementById('membership-ticked-only').checked = false;
    wire();
    renderRows();
    modal.style.display = 'flex';
    trap = trapFocus(modal, { onClose: closeMembershipDialog });
    if (editing) document.querySelector('#membership-rows input:not([disabled])')?.focus();
    else input.focus();
    refresh();
}

function closeMembershipDialog() {
    const modal = document.getElementById('membership-modal');
    if (modal) modal.style.display = 'none';
    session = null;
    if (trap) { trap.release(); trap = null; }
}

// An Interface on another Cross-connect cannot be ticked here.
function isLocked(entry, name) {
    return !!entry.on && entry.on !== name;
}

function members() {
    return session.rows.filter(entry => session.ticked.has(rowId(entry)))
        .map(entry => ({ key: entry.key, node: entry.node, interface: entry.interface }));
}

// The status column: another Cross-connect's name, *duplicate*, *member*, or what the tick does.
function statusOf(entry) {
    if (isLocked(entry, session.name)) return `on ${entry.on}`;
    const ticked = session.ticked.has(rowId(entry));
    const duplicate = ticked && (session.preview?.duplicates || [])
        .some(flag => flag.members.includes(label(entry)));
    if (duplicate) return 'duplicate';
    if (session.editing && entry.on === session.name) return 'member';
    return ticked ? 'connecting' : '—';
}

const labsOf = rows => [...new Set(rows.map(entry => entry.group))];
// A Lab's row has an id, so the folded row's button can say which rows it opens.
const labId = lab => `membership-lab-${labsOf(session.rows).indexOf(lab)}`;
const entriesOf = lab => session.rows.filter(entry => entry.group === lab);
const freeOf = lab => entriesOf(lab).filter(entry => !isLocked(entry, session.name));
// An Interface's addresses on one line joined by a dot, as the details panel shows them; an IPv6 address may break after a colon.
const addressLines = entry => `<span class="cross-connect-address-line">${entry.addresses
    .map(address => escapeHtml(address).replace(/:/g, ':<wbr>')).join('\u00a0·\u00a0')}</span>`;

// Whether the filter text is found in a Lab's Group, an Interface or an address.
function matchesFilter(lab) {
    const text = session.view.filter;
    if (!text) return true;
    return entriesOf(lab).some(entry => `${entry.group} ${entry.interface} ${entry.addresses.join(' ')}`
        .toLowerCase().includes(text));
}

function visibleLab(lab) {
    if (session.view.tickedOnly && !entriesOf(lab).some(entry => session.ticked.has(rowId(entry)))) return false;
    return matchesFilter(lab);
}

// One Lab: a single row for a Lab with one External Interface, else a Lab row and, opened, a row each.
function labRows(lab) {
    const rows = session.rows.map((entry, index) => ({ entry, index })).filter(({ entry }) => entry.group === lab);
    const free = freeOf(lab);
    const locked = free.length === 0;
    const klass = `membership-lab${locked ? ' membership-locked' : ''}`;
    if (rows.length === 1) {
        const { entry } = rows[0];
        return `<tr class="${klass}" id="${labId(lab)}" data-lab="${escapeHtml(lab)}">
            <td><input type="checkbox" data-index="${rows[0].index}" ${locked ? 'disabled' : ''}
                aria-label="${escapeHtml(`${lab} ${entry.interface}`)}"></td>
            <th scope="row"><span>${escapeHtml(`${lab} ${entry.interface}`)}</span>${addressLines(entry)}</th>
            <td class="membership-status" data-status="${escapeHtml(lab)}"></td></tr>`;
    }
    const open = session.view.open.has(lab);
    const head = `<tr class="${klass}" id="${labId(lab)}" data-lab="${escapeHtml(lab)}">
        <td><input type="checkbox" data-lab-box="${escapeHtml(lab)}" ${locked ? 'disabled' : ''}
            aria-label="${escapeHtml(`${lab}, all free External Interfaces`)}"></td>
        <th scope="row"><button type="button" class="membership-toggle" data-open="${escapeHtml(lab)}"
            aria-expanded="${open}" aria-label="${escapeHtml(`Interfaces of ${lab}`)}"><span aria-hidden="true">${open ? '▾' : '▸'}</span></button>${escapeHtml(lab)}
            <span class="membership-lab-count" data-count="${escapeHtml(lab)}"></span></th>
        <td class="membership-status" data-status="${escapeHtml(lab)}"></td></tr>`;
    if (!open) return head;
    return head + rows.map(({ entry, index }) => `<tr class="membership-interface${isLocked(entry, session.name) ? ' membership-locked' : ''}">
        <td><input type="checkbox" data-index="${index}" ${isLocked(entry, session.name) ? 'disabled' : ''}
            aria-label="${escapeHtml(`${entry.group} ${entry.interface}`)}"></td>
        <th scope="row"><span>${escapeHtml(entry.interface)}</span>${addressLines(entry)}</th>
        <td class="membership-status" data-index="${index}"></td></tr>`).join('');
}

function renderRows() {
    const body = document.getElementById('membership-rows');
    if (!session.rows.length) {
        body.innerHTML = '<tr><td colspan="3">No running Lab has an External Interface.</td></tr>';
        renderSummary();
        return;
    }
    const shown = labsOf(session.rows).filter(visibleLab);
    const folded = shown.filter(lab => freeOf(lab).length === 0);
    const labs = shown.filter(lab => freeOf(lab).length > 0);
    // Filter text holds the folded row open, so the button waits; the Instructor's own choice returns when it is cleared.
    const forced = !!session.view.filter;
    const open = forced || session.view.foldedOpen;
    const closing = folded.length
        ? `<tr><td></td><td colspan="2"><button type="button" class="membership-toggle" data-folded
            aria-expanded="${open}"${open ? ` aria-controls="${folded.map(labId).join(' ')}"` : ''} ${forced ? 'disabled' : ''}><span aria-hidden="true">${open ? '▾' : '▸'}</span>${plural(folded.length, 'Lab')} only on other Cross-connects</button></td></tr>`
            + (open ? folded.map(labRows).join('') : '')
        : '';
    body.innerHTML = (labs.map(labRows).join('') + closing)
        || '<tr><td colspan="3">No Lab matches.</td></tr>';
    renderStatuses();
}

// A Lab's free Interfaces, and how many of them are ticked.
function tickCount(lab) {
    const free = freeOf(lab);
    return { free, on: free.filter(entry => session.ticked.has(rowId(entry))).length };
}

// Redraw the ticks, the status words, the counts and the summary, without replacing a focused checkbox.
function renderStatuses() {
    for (const box of document.querySelectorAll('#membership-rows input[data-lab-box]')) {
        const { free, on } = tickCount(box.dataset.labBox);
        box.checked = free.length > 0 && on === free.length;
        box.indeterminate = on > 0 && on < free.length;
    }
    for (const box of document.querySelectorAll('#membership-rows input[data-index]')) {
        box.checked = session.ticked.has(rowId(session.rows[Number(box.dataset.index)]));
    }
    for (const cell of document.querySelectorAll('#membership-rows .membership-status')) {
        if (cell.dataset.index !== undefined) {
            cell.textContent = statusOf(session.rows[Number(cell.dataset.index)]);
        } else {
            const words = [...new Set(entriesOf(cell.dataset.status).map(statusOf))].filter(word => word !== '—');
            cell.textContent = words.join(', ') || '—';
        }
    }
    for (const span of document.querySelectorAll('#membership-rows [data-count]')) {
        const { free, on } = tickCount(span.dataset.count);
        // A Lab with none free (all on other Cross-connects) reads its total.
        span.textContent = on > 0 && on < free.length
            ? `${on}/${free.length} Interfaces` : plural(free.length || entriesOf(span.dataset.count).length, 'Interface');
    }
    renderSummary();
}

// `<k> Interfaces from <m> Labs ticked`, and when editing how many join and leave.
function renderSummary() {
    const ticked = session.rows.filter(entry => session.ticked.has(rowId(entry)));
    let text = `${plural(ticked.length, 'Interface')} from ${plural(labsOf(ticked).length, 'Lab')} ticked`;
    if (session.editing) {
        const joining = ticked.filter(entry => entry.on !== session.name).length;
        const leaving = session.rows.filter(entry => entry.on === session.name
            && !session.ticked.has(rowId(entry))).length;
        text += ` · ${joining} joining, ${leaving} leaving`;
    }
    document.getElementById('membership-summary').textContent = text;
}

function wire() {
    document.getElementById('membership-modal-close').onclick = closeMembershipDialog;
    document.getElementById('membership-cancel').onclick = closeMembershipDialog;
    document.getElementById('membership-name').oninput = () => {
        showError('');
        refresh();
    };
    const filter = document.getElementById('membership-filter');
    filter.oninput = () => {
        session.view.filter = filter.value.trim().toLowerCase();
        renderRows();
    };
    const only = document.getElementById('membership-ticked-only');
    only.onchange = () => {
        session.view.tickedOnly = only.checked;
        renderRows();
    };
    const body = document.getElementById('membership-rows');
    body.onclick = event => {
        const toggle = event.target.closest('[data-open], [data-folded]');
        if (!toggle) return;
        const folded = toggle.dataset.open === undefined;
        const key = toggle.dataset.open;
        if (folded) session.view.foldedOpen = !session.view.foldedOpen;
        else if (session.view.open.has(key)) session.view.open.delete(key);
        else session.view.open.add(key);
        renderRows();
        document.querySelector(folded ? '#membership-rows [data-folded]'
            : `#membership-rows [data-open="${CSS.escape(key)}"]`)?.focus();
    };
    body.onchange = event => {
        const box = event.target.closest('input[type="checkbox"]');
        if (!box) return;
        const entries = box.dataset.labBox !== undefined
            ? freeOf(box.dataset.labBox)
            : [session.rows[Number(box.dataset.index)]];
        for (const entry of entries) {
            if (box.checked) session.ticked.add(rowId(entry));
            else session.ticked.delete(rowId(entry));
        }
        showError('');
        refresh();
    };
    document.getElementById('membership-form').onsubmit = confirm;
}

// The confirm's words and look for what it will do. It is never disabled.
function syncConfirm() {
    const button = document.getElementById('membership-confirm');
    const preview = session.preview;
    const emptying = session.editing && session.ticked.size === 0;
    let text = session.editing ? 'Save members' : 'Make Cross-connect';
    let danger = false;
    if (emptying) {
        text = 'Disconnect every Lab';
        danger = true;
    } else if (preview?.duplicates.length) {
        text = 'Connect despite duplicates';
        danger = true;
    }
    button.textContent = text;
    button.classList.toggle('btn-danger', danger);
    button.classList.toggle('btn-primary', !danger);
}

// Ask the server what the Cross-connect would hold with the ticked Interfaces, and
// draw its duplicates. A reply to an older request is dropped.
async function refresh() {
    const current = session;
    const request = ++current.request;
    current.preview = null;
    current.check = null;
    current.refusal = null;
    const review = document.getElementById('membership-review');
    renderStatuses();
    syncConfirm();
    if (current.ticked.size === 0) {
        review.textContent = current.editing
            ? `No Lab ticked: saving disconnects every Lab and removes the Cross-connect.${
                current.lostWhenEmptied ? ` ${current.lostWhenEmptied}` : ''}`
            : 'Tick at least one External Interface.';
        return;
    }
    current.check = 'pending';
    review.textContent = 'Checking for duplicates…';
    const typed = document.getElementById('membership-name').value.trim();
    try {
        const res = await previewCrossConnectMembers(
            current.editing ? current.name : (typed || null), members(), current.editing ? 'replace' : 'create');
        if (session !== current || request !== current.request) return;
        if (!res.ok) {
            current.check = 'failed';
            review.textContent = '';
            const refusal = await res.json().catch(() => ({}));
            current.refusal = { detail: detailFromBody(refusal, 'Could not check for duplicates.'), field: refusal.field };
            showError(current.refusal.detail, current.refusal.field);
            return;
        }
        const data = await res.json();
        if (!current.editing && !typed) {
            const input = document.getElementById('membership-name');
            input.value = data.name;
            // Selected, so a name typed next replaces the suggestion instead of following it.
            if (document.activeElement === input) input.select();
        }
        current.check = null;
        current.preview = { name: data.name, duplicates: data.duplicates, members: members() };
        drawReview(data.duplicates);
    } catch (_) {
        if (session === current && request === current.request) {
            current.check = 'failed';
            review.textContent = '';
            showError('Could not check for duplicates. Try again.');
        }
    }
}

// A duplicate in words: its Groups, and an Interface only for a Group with two in the review.
function duplicateWords(flag) {
    const labels = flag.members.map(text => text.split('/'));
    const groups = [...new Set(labels.map(([group]) => group))];
    const named = group => {
        const mine = labels.filter(([g]) => g === group);
        const several = session.rows.filter(entry => entry.group === group && session.ticked.has(rowId(entry))).length > 1;
        return several ? mine.map(([, , iface]) => `${group} ${iface}`).join(' and ') : group;
    };
    const kind = flag.kind === 'address' ? 'address' : 'AS';
    return `${kind} ${flag.value} on ${groups.map(named).join(' and ')}`;
}

// Name each duplicate in words, so the review never relies on colour.
function drawReview(duplicates) {
    const review = document.getElementById('membership-review');
    review.textContent = duplicates.length
        ? `${plural(duplicates.length, 'duplicate')}: ${duplicates.map(duplicateWords).join('; ')}.`
        : '';
    renderStatuses();
    syncConfirm();
}

// Why the confirm cannot submit yet, in words: nothing ticked, the duplicate check still running, or it failed.
function blockedReason(current) {
    if (current.ticked.size === 0) return 'Tick at least one External Interface.';
    if (current.check === 'pending') return 'Wait for the duplicate check to finish, then press it again.';
    return 'Could not check for duplicates. Change a tick or the name to try again.';
}

async function confirm(event) {
    event.preventDefault();
    const current = session;
    if (current.saving) {
        showError('The Cross-connect is being saved.');
        return;
    }
    const emptying = current.editing && current.ticked.size === 0;
    const preview = current.preview;
    if (!emptying && !preview) {
        if (current.refusal?.field) showError(current.refusal.detail, current.refusal.field);
        else showError(blockedReason(current));
        return;
    }
    const duplicates = emptying ? [] : preview.duplicates;
    const button = document.getElementById('membership-confirm');
    current.saving = true;
    showError('');
    const body = { members: emptying ? [] : preview.members, confirm: duplicates.length > 0, seen_duplicates: duplicates };
    try {
        const res = current.editing
            ? await setCrossConnectMembers(current.name, body)
            : await createCrossConnect({ name: preview.name, ...body });
        if (res.ok) {
            const groups = [...new Set(current.rows.filter(entry => current.ticked.has(rowId(entry)))
                .map(entry => entry.group))];
            closeMembershipDialog();
            current.onDone({ name: current.name || preview.name, groups, removed: emptying });
            return;
        }
        const data = await res.json().catch(() => ({}));
        if (session !== current) return;
        // The Labs changed since the review: show the duplicates as they stand, and wait for a new confirm.
        if (res.status === 409 && data.duplicates?.length) {
            current.preview = { ...preview, duplicates: data.duplicates };
            drawReview(data.duplicates);
            showError(data.detail);
            button.focus();
            return;
        }
        showError(detailFromBody(data, 'Could not save the Cross-connect.'), data.field);
        syncConfirm();
    } catch (_) {
        if (session !== current) return;
        showError('Could not save the Cross-connect. Try again.');
        syncConfirm();
    } finally {
        current.saving = false;
    }
}
