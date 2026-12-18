// The VXLAN Uplink dialog: gives a Cross-connect one tunnel to one far end, opened
// from a Cross-connect's menu on the Cross-connects page. The far end's kind is
// chosen first. The values for the far side show as they are typed, so the
// Instructor can give the other end the same VNI, port and MTU. VXLAN is
// unencrypted, and the dialog says so.
//
// A role="dialog" modal whose focus is trapped inside it and returned to the
// control that opened it. Values are checked here
// before anything is sent, and the field at fault is named and focused. A refusal
// from the server shows in the alert region, in the words the server gives.

import { trapFocus } from '../utils/focus-trap.js';
import { addCrossConnectUplink } from '../services/api.js';
import { detailFromBody, setError } from './cross-connects-common.js';

const VNI_MAX = 16777215;
const PORT_MAX = 65535;
const MTU_FLOOR = 1280;
// The form-level alert region: first in the form, focusable, and the message an invalid field points to.
const ALERT_ID = 'uplink-error';

let trap = null;
let session = null;

// The MTU a far end gets when none is given: 1430 over IPv6, 1450 over IPv4.
// Only an IPv6 address has a colon, so the colon tells the two families apart.
function defaultMtu(farEnd) {
    return farEnd.includes(':') ? 1430 : 1450;
}

// Open the dialog to give the Cross-connect `name` an Uplink. `uplinkAddress` is
// this server's Uplink address, or null when it is not set. `onDone` receives the
// Cross-connect's name and the Uplink the server made, once the Uplink exists.
export function openUplinkDialog({ name, uplinkAddress, onDone }) {
    const modal = document.getElementById('uplink-modal');
    if (!modal) return;
    session = { name, uplinkAddress, onDone, pending: false };
    document.getElementById('uplink-modal-title').textContent = `Add VXLAN Uplink to ${name}`;
    document.getElementById('uplink-form').reset();
    clearInvalid();
    setError(ALERT_ID, '');
    syncFilterRow();
    renderServerAddress(uplinkAddress);
    renderValues();
    wire();
    modal.style.display = 'flex';
    trap = trapFocus(modal, { onClose: closeUplinkDialog });
    document.querySelector('input[name="uplink-kind"]:checked').focus();
}

// Open the dialog straight on the far-end view of an existing Uplink, from the Cross-connect's
// menu. `uplink` is the Uplink as the listing gives it, and `uplinkAddress` this server's Uplink
// address, or null when it is not set. An equipment Uplink's view holds its device configs; a
// server Uplink's holds the values the far server needs, read-only.
export function openFarEndConfig({ name, uplink, uplinkAddress }) {
    const modal = document.getElementById('uplink-modal');
    if (!modal) return;
    wire();
    modal.style.display = 'flex';
    trap = trapFocus(modal, { onClose: closeUplinkDialog });
    if (uplink.kind === 'server') showServerFarEnd(name, uplink, uplinkAddress);
    else showFarEnd(name, uplink.snippets);
}

function closeUplinkDialog() {
    const modal = document.getElementById('uplink-modal');
    if (modal) modal.style.display = 'none';
    session = null;
    document.getElementById('uplink-form').hidden = false;
    document.getElementById('uplink-configure').hidden = true;
    document.getElementById('uplink-server-view').hidden = true;
    if (trap) { trap.release(); trap = null; }
    // The Cross-connect's item may have been redrawn while the dialog was
    // open; focus then falls to the body, and the page's New button takes it instead.
    if (document.activeElement === document.body) {
        document.getElementById('cross-connects-new')?.focus();
    }
}

function wire() {
    document.getElementById('uplink-modal-close').onclick = closeUplinkDialog;
    document.getElementById('uplink-cancel').onclick = closeUplinkDialog;
    document.getElementById('uplink-done').onclick = closeUplinkDialog;
    document.getElementById('uplink-server-done').onclick = closeUplinkDialog;
    document.getElementById('uplink-copy').onclick = copySnippet;
    document.getElementById('uplink-device').onchange = renderSnippet;
    const form = document.getElementById('uplink-form');
    form.onsubmit = submit;
    // Any edit clears the last refusal, and the far side's values follow what is typed.
    form.oninput = onEdit;
    form.onchange = onEdit;
}

function onEdit() {
    setError(ALERT_ID, '');
    clearInvalid();
    syncFilterRow();
    renderValues();
}

// The Pass DHCP and Router Advertisements flag is asked only of equipment: a server Uplink carries every message.
function syncFilterRow() {
    const kind = document.querySelector('input[name="uplink-kind"]:checked').value;
    document.getElementById('uplink-filter-row').hidden = kind !== 'equipment';
}

// What the form holds, as typed. Numbers stay text until they are checked.
function readValues() {
    return {
        kind: document.querySelector('input[name="uplink-kind"]:checked').value,
        farEnd: document.getElementById('uplink-far-end').value.trim(),
        vni: document.getElementById('uplink-vni').value.trim(),
        port: document.getElementById('uplink-port').value.trim(),
        mtu: document.getElementById('uplink-mtu').value.trim(),
        passDhcpRa: document.getElementById('uplink-pass-dhcp-ra').checked,
    };
}

// The first value the server would refuse for its shape, as the field that holds
// it and what to say, or null when every value is usable.
function firstProblem(values) {
    const isWhole = text => /^\d+$/.test(text);
    if (!values.farEnd) {
        return { field: 'uplink-far-end', message: "Type the far end's address, IPv4 or IPv6." };
    }
    if (!isWhole(values.vni) || Number(values.vni) < 1 || Number(values.vni) > VNI_MAX) {
        return { field: 'uplink-vni', message: `VNI must be a whole number from 1 to ${VNI_MAX}.` };
    }
    if (!isWhole(values.port) || Number(values.port) < 1 || Number(values.port) > PORT_MAX) {
        return { field: 'uplink-port', message: 'UDP port must be a whole number from 1 to 65535.' };
    }
    if (values.mtu) {
        const ceiling = defaultMtu(values.farEnd);
        if (!isWhole(values.mtu) || Number(values.mtu) < MTU_FLOOR || Number(values.mtu) > ceiling) {
            return {
                field: 'uplink-mtu',
                message: `MTU must be a whole number from ${MTU_FLOOR} to ${ceiling} for this far end.`,
            };
        }
    }
    return null;
}

// The request body for the values, with an empty MTU sent as null: the server's default.
// The flag is sent as false for a server Uplink, which the server refuses to set.
function bodyOf(values) {
    return {
        kind: values.kind,
        far_end: values.farEnd,
        vni: Number(values.vni),
        port: Number(values.port),
        mtu: values.mtu ? Number(values.mtu) : null,
        pass_dhcp_ra: values.kind === 'equipment' && values.passDhcpRa,
    };
}

async function submit(event) {
    event.preventDefault();
    const current = session;
    if (!current || current.pending) return;
    const values = readValues();
    const problem = firstProblem(values);
    if (problem) {
        setError(ALERT_ID, problem.message);
        markInvalid(problem.field);
        return;
    }
    current.pending = true;
    setError(ALERT_ID, '');
    try {
        const res = await addCrossConnectUplink(current.name, bodyOf(values));
        if (session !== current) return;
        if (res.ok) {
            const data = await res.json();
            // An equipment Uplink stays open on its far-end view, where its config is; a server Uplink closes.
            if (data.uplink.kind === 'equipment') showFarEnd(data.name, data.uplink.snippets);
            else closeUplinkDialog();
            current.onDone(data.name, data.uplink);
            return;
        }
        const data = await res.json().catch(() => ({}));
        // A refusal the server words in `detail`; a value it cannot read (422) has none, so say to check them.
        setError(ALERT_ID, detailFromBody(data, 'Could not add the Uplink. Check the values and try again.'));
        // The refusal is the dialog's news, so focus moves to it, and a screen reader reads it from there.
        document.getElementById(ALERT_ID).focus();
    } catch (_) {
        if (session === current) setError(ALERT_ID, 'Could not add the Uplink. Try again.');
    } finally {
        if (session === current) current.pending = false;
    }
}

// Mark the field at fault: aria-invalid, and the alert region added to what describes it,
// so its message is read with the field. The field keeps its hint beside that.
function markInvalid(id) {
    clearInvalid();
    const field = document.getElementById(id);
    field.setAttribute('aria-invalid', 'true');
    const described = (field.getAttribute('aria-describedby') || '').split(' ').filter(Boolean);
    field.setAttribute('aria-describedby', [...described, ALERT_ID].join(' '));
    field.focus();
}

function clearInvalid() {
    for (const field of document.querySelectorAll('#uplink-form [aria-invalid]')) {
        field.removeAttribute('aria-invalid');
        const kept = (field.getAttribute('aria-describedby') || '').split(' ')
            .filter(token => token && token !== ALERT_ID);
        if (kept.length) field.setAttribute('aria-describedby', kept.join(' '));
        else field.removeAttribute('aria-describedby');
    }
}

// This server's Uplink address, read-only at the top of the dialog. It is text, not a field.
function renderServerAddress(uplinkAddress) {
    document.getElementById('uplink-server-address').textContent = uplinkAddress
        || 'Not set. Set it in Server settings, on the Network tab.';
}

// A definition list's term and detail pairs, as the nodes a <dl> holds.
function definitionRows(rows) {
    return rows.flatMap(([term, detail]) => {
        const dt = document.createElement('dt');
        dt.textContent = term;
        const dd = document.createElement('dd');
        dd.textContent = detail;
        return [dt, dd];
    });
}

// The VNI, port and MTU the far end must match.
function renderValues() {
    const values = readValues();
    let mtu;
    if (values.mtu) mtu = values.mtu;
    else if (!values.farEnd) mtu = '1450 for IPv4, 1430 for IPv6';
    else mtu = `${defaultMtu(values.farEnd)} by default for this far end`;
    document.getElementById('uplink-values').replaceChildren(...definitionRows([
        ['VNI', values.vni || 'Not yet entered'],
        ['UDP port', values.port || 'Not yet entered'],
        ['MTU on every member', mtu],
    ]));
}

// The far-end view of a server Uplink: the values the far server needs, read-only. There is no
// config to paste, and no session to submit, so the dialog holds none.
function showServerFarEnd(name, uplink, uplinkAddress) {
    session = null;
    document.getElementById('uplink-modal-title').textContent = `Far end of ${name}`;
    document.getElementById('uplink-form').hidden = true;
    document.getElementById('uplink-server-values').replaceChildren(...definitionRows([
        ["This server's Uplink address", uplinkAddress || 'Not set. Set it in Server settings, on the Network tab.'],
        ['VNI', String(uplink.vni)],
        ['UDP port', String(uplink.port)],
        ['MTU on every member', String(uplink.mtu)],
    ]));
    document.getElementById('uplink-server-view').hidden = false;
    document.getElementById('uplink-server-done').focus();
}

// The far-end view: the device's config for the Uplink, each device's snippet from the
// server, the first (Linux) chosen. Focus goes to the device picker, the view's first control.
function showFarEnd(name, snippets) {
    session = { name, snippets, onDone: null, pending: false };
    document.getElementById('uplink-modal-title').textContent = `Configure the far end of ${name}`;
    document.getElementById('uplink-form').hidden = true;
    document.getElementById('uplink-configure').hidden = false;
    document.getElementById('uplink-copy-status').textContent = '';
    document.getElementById('uplink-device').replaceChildren(
        ...snippets.map(snippet => new Option(snippet.label, snippet.device)),
    );
    renderSnippet();
    document.getElementById('uplink-device').focus();
}

// Show the snippet of the device picked, in the read-only block the copy takes from.
function renderSnippet() {
    if (!session) return;
    const picked = document.getElementById('uplink-device').value;
    const snippet = session.snippets.find(item => item.device === picked) || session.snippets[0];
    document.getElementById('uplink-snippet-text').textContent = snippet.text;
    document.getElementById('uplink-copy-status').textContent = '';
}

// Copy the snippet on screen. A refused clipboard is said so, and the text is selected for a manual copy.
async function copySnippet() {
    if (!session) return;
    const status = document.getElementById('uplink-copy-status');
    status.textContent = '';
    try {
        await navigator.clipboard.writeText(document.getElementById('uplink-snippet-text').textContent);
        status.textContent = 'Copied';
    } catch (_) {
        selectSnippet();
        status.textContent = 'The clipboard refused the copy. The text is selected: press Ctrl+C or Command+C to copy it.';
    }
}

function selectSnippet() {
    document.getElementById('uplink-snippet').focus();
    const range = document.createRange();
    range.selectNodeContents(document.getElementById('uplink-snippet-text'));
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
}
