// The Cross-connects page's model: what the page shows, worked out from the Cross-connect
// listing and nothing else. It has no DOM, so the page's views and a browser test can import it
// alone: the model's build, and each Uplink's tone and its wording.

import { memberKey, plural } from './cross-connects-common.js';

// An equipment Uplink quiet this long is named in its detail, and is never called down.
export const QUIET_EQUIPMENT_S = 120;
// The check's limit, said wherever an Uplink is: a duplicate beyond the Uplink is never seen.
export const UPLINK_DUPLICATE_NOTE = 'Labs beyond an Uplink are not checked for duplicates';
// The reason a server gives for Disabling an Uplink when its ring probe came back.
export const RING_FOUND = 'ring found';
// The word of a spare, an enabled server Uplink RSTP is blocking.
export const SPARE_WORD = 'SPARE · blocked by RSTP';

// The focus key of the drawing's Cross-connect.
export const crossConnectKey = name => `xc:${name}`;

// The Groups on a Cross-connect, each once, in order.
export const groupsOf = cc => [...new Set(cc.members.map(member => member.group))];

// Words in a list: "a", "a and b", "a, b and c".
export const joinWords = words => (words.length < 2
    ? words.join('')
    : `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`);

// A name cut with an ellipsis past `max` characters.
export const shorten = (text, max) => (text.length > max ? `${text.slice(0, max - 1)}…` : text);

/**
 * What the page shows, from the Cross-connect listing: only a running Lab with an External
 * Interface can be connected.
 *
 * @param {object} data - The Cross-connect listing.
 * @param {Object<string, string>} [exampleNames] - Lab Example id -> its catalogue name.
 * @returns {object} The model: its Cross-connects, External Interfaces and `label(id)`, a Lab
 *     Example's catalogue name, or its id until the catalogue has been read.
 */
export function buildModel(data, exampleNames = {}) {
    const groups = data.groups || [];
    const connectable = groups.filter(g => g.status === 'running' && g.external_interfaces.length > 0);
    const hidden = groups.filter(g => !connectable.includes(g));
    // Each member's carrier and far end, as the listing's Cross-connects give them, by Lab, Node and Interface.
    const rows = new Map();
    for (const cc of data.cross_connects || []) {
        for (const row of cc.members || []) rows.set(memberKey(row.key, row.node, row.interface), row);
    }
    const interfaces = [];
    for (const group of connectable) {
        for (const entry of group.external_interfaces) {
            const row = rows.get(memberKey(group.key, entry.node, entry.interface));
            interfaces.push({
                key: group.key,
                group: group.group,
                example: group.example,
                node: entry.node,
                interface: entry.interface,
                addresses: entry.addresses || [],
                on: entry.cross_connect,
                disabled: !!row?.disabled,
            });
        }
    }
    const crossConnects = (data.cross_connects || []).map(cc => {
        const members = interfaces.filter(i => i.on === cc.name)
            .sort((a, b) => a.group.localeCompare(b.group));
        // The duplicates are the listing's alone: the server applies one rule to the members, and to what a far end was seen using.
        const duplicates = cc.duplicates || [];
        return {
            name: cc.name,
            uplinks: cc.uplinks || [],
            memberMtu: cc.member_mtu ?? null,
            rstp: !!cc.rstp,
            hub: !!cc.hub,
            rstpRole: cc.rstp_role ?? null,
            members,
            duplicates: duplicates.filter(duplicate => duplicate.source === 'groups'),
            farEnd: duplicates.filter(duplicate => duplicate.source === 'far_end'),
        };
    }).sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
    return {
        connectable,
        hidden,
        interfaces,
        crossConnects,
        free: interfaces.filter(i => !i.on),
        label: id => exampleNames[id] || id,
    };
}

// ------------------------------------------------------------------ detail text

// Whether a Cross-connect has a DUPLICATE: between two of its Labs, or a far end seen using one of its addresses.
export const hasDuplicate = cc => cc.duplicates.length > 0 || cc.farEnd.length > 0;

// One line per Duplicate pair: the Groups that share, and every address and AS they share, or for one Lab
// with an address on two of its own External Interfaces, that Lab alone. Then one line per Group a far end
// is seen using an address of: the far end is named, never a Group on its side.
export function duplicateLines(cc) {
    const pairs = new Map();
    for (const duplicate of cc.duplicates) {
        const key = duplicate.members.join(' and ');
        if (!pairs.has(key)) pairs.set(key, { groups: duplicate.members, shared: [] });
        pairs.get(key).shared.push(duplicate.kind === 'asn' ? `AS ${duplicate.value}` : duplicate.value);
    }
    const lines = [...pairs.values()].map(pair => (pair.groups.length < 2
        ? `${pair.groups[0]} has ${joinWords(pair.shared)} on two External Interfaces`
        : `${joinWords(pair.groups)} share ${joinWords(pair.shared)}`));
    // One line per Uplink and Group, so a Cross-connect with several Uplinks says which far end it is.
    const farEnd = new Map();
    for (const duplicate of cc.farEnd) {
        const group = duplicate.members[0];
        const key = `${duplicate.vni}\n${group}`;
        if (!farEnd.has(key)) farEnd.set(key, { duplicate, group, addresses: [] });
        farEnd.get(key).addresses.push(duplicate.value);
    }
    for (const { duplicate, group, addresses } of farEnd.values()) {
        lines.push(`the far end of Uplink VNI ${duplicate.vni} (${duplicate.far_end}) uses ${joinWords(addresses)}, `
            + `which ${group} also has`);
    }
    return lines;
}

// Whether an Uplink is a spare: enabled, and its port blocked by RSTP.
export const isSpare = uplink => !uplink.disabled && !!uplink.rstp_blocked;

// An Uplink's state in words: its far end, disabled, or DOWN with what it is still waiting for.
// A spare says so first and keeps its far end's state.
export function uplinkState(uplink) {
    if (isSpare(uplink)) return `${SPARE_WORD}, ${farEndState(uplink)}`;
    return farEndState(uplink);
}

// An Uplink's far end state, or disabled, in words.
function farEndState(uplink) {
    if (uplink.disabled) return uplink.disabled_reason ? `disabled, ${uplink.disabled_reason}` : 'disabled';
    if (uplink.kind === 'equipment') {
        if (uplink.far_end_state === 'no_frames_yet') return 'no frames yet';
        const quiet = quietText(uplink);
        return quiet ? `quiet, ${quiet}` : 'far end up';
    }
    if (uplink.far_end_state === 'up') return 'far end up';
    return uplink.last_heard_seconds === null
        ? `DOWN · nothing from ${uplink.far_end} yet`
        : `DOWN · no keepalive for ${uplink.far_end_window_seconds} s`;
}

// The word a Disabled Uplink's badge and list line carry: DISABLED, and the reason the server gave when it did it.
const disabledWord = uplink => (uplink.disabled_reason ? `DISABLED · ${uplink.disabled_reason}` : 'DISABLED');

/**
 * Each Uplink tone once: `word` is its state in a word, as the list and the badges say it; `stub`
 * the class its connector line takes ('' for the plain line); `badge` the badge variant it draws
 * above its pill, or null when it says its state below the pill instead. The tone's colours are
 * the `--xc-<tone>-*` custom properties in main.css, and its word's class `cross-connects-word-<tone>`.
 */
export const UPLINK_TONES = {
    up: { word: () => 'up', stub: '', badge: null },
    // Equipment that has sent nothing yet.
    'no-frames': { word: () => 'no frames yet', stub: '', badge: null },
    // Equipment heard before but silent for two minutes: amber, yet never DOWN.
    quiet: { word: uplink => `quiet ${Math.floor(uplink.last_heard_seconds / 60)} min`, stub: '', badge: null },
    down: { word: () => 'DOWN', stub: 'down', badge: 'down' },
    disabled: { word: disabledWord, stub: 'disabled', badge: 'disabled' },
    spare: { word: uplink => (uplink.far_end_state === 'up' ? 'SPARE' : 'SPARE · DOWN'), stub: 'spare', badge: null },
};

// The tone that picks an Uplink's badge, line and colour: a key of UPLINK_TONES.
export function uplinkTone(uplink) {
    if (uplink.disabled) return 'disabled';
    if (isSpare(uplink)) return 'spare';
    if (quietText(uplink)) return 'quiet';
    if (uplink.far_end_state === 'up') return 'up';
    return uplink.far_end_state === 'no_frames_yet' ? 'no-frames' : 'down';
}

// How long ago anything from an Uplink's far end was counted, in words; '' when nothing ever was.
function lastHeardText(uplink) {
    const s = uplink.last_heard_seconds;
    if (s === null || s === undefined) return '';
    return `, last heard ${s < 60 ? `${s} s` : `${Math.floor(s / 60)} min`} ago`;
}

// The detail of an equipment Uplink quiet for two minutes or more. It is never a DOWN.
function quietText(uplink) {
    const s = uplink.last_heard_seconds;
    if (uplink.kind !== 'equipment' || uplink.disabled || s === null || s < QUIET_EQUIPMENT_S) return '';
    return `no frames for ${Math.floor(s / 60)} min`;
}

// The two lines of an Uplink's pill: its far end, then its kind and VNI.
export function uplinkPill(uplink) {
    const kind = uplink.kind === 'server' ? 'server' : 'equipment';
    return [`→ ${uplink.far_end}`, `${kind} · VNI ${uplink.vni}`];
}

// An Uplink's state for its Details row: last heard only once it is DOWN, and what to do after a ring found.
export function uplinkStateDetail(uplink) {
    const down = uplinkTone(uplink) === 'down' ? lastHeardText(uplink) : '';
    return `${uplinkState(uplink)}${down}`
        + (uplink.disabled_reason === RING_FOUND ? '. Two paths join the same servers. Remove the extra Uplink, then enable this one.' : '');
}

// The drawn items' names: each is the item and its state, for its hover text, its accessible name and its menu's
// first line. Everything else about it is in Details.
export const uplinkName = uplink => `Uplink VNI ${uplink.vni} → ${uplink.far_end}: ${uplinkState(uplink)}`;

export const groupName = (group, m) => `${group.group}: ${m.label(group.example)}`;

export function crossConnectName(cc) {
    const uplinks = cc.uplinks.length ? `, ${plural(cc.uplinks.length, 'Uplink')}` : '';
    return `${cc.name}: ${plural(groupsOf(cc).length, 'Lab')}${uplinks}${hasDuplicate(cc) ? ', DUPLICATE' : ''}`;
}

export function memberLineDetail(cc, member) {
    return `${member.group}'s ${member.interface} on ${member.node}, connected to ${cc.name}`
        + (member.disabled ? ', disabled' : '');
}

// What RSTP made of the Cross-connect, and whether that is a warning: none with RSTP off or no server Uplink.
export function rstpLine(cc) {
    const role = cc.rstpRole;
    if (!role) return null;
    switch (role.role) {
        case 'hub': return { text: 'RSTP: hub', warn: false };
        case 'spoke': return {
            text: role.via === null ? 'RSTP: spoke' : `RSTP: spoke, reaches the hub through VNI ${role.via}`,
            warn: false,
        };
        case 'other_hub': return {
            text: 'Another server is acting as the hub. Set the hub on one server only.',
            warn: true,
        };
        default: return {
            text: 'No hub is set. On the server all the others connect to, turn on "This server is the hub".',
            warn: true,
        };
    }
}

// A Lab reads DISABLED only when every one of its member lines on the Cross-connect is cut.
export function labIsOff(cc, group) {
    return cc.members.filter(item => item.group === group).every(item => item.disabled);
}
