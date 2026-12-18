// The Cross-connects page's context menu: the connection actions for one Cross-connect
// node or one member line, opened by right-click, the Menu key or Shift+F10. It follows
// the WAI-ARIA menu pattern: role="menu" with menuitems, arrow keys move between
// them, Enter or Space chooses one, and Escape or Tab closes it and returns focus
// to the item it opened from. An item the selection does not fit stays in the
// list with aria-disabled, and says why.

import { rovingTarget } from '../ui/roving-focus.js';

let menu = null;
let returnTo = null;

// The menu is placed where it opened, so a resize leaves it in the wrong place: it closes instead.
const onResize = () => closeActionMenu(false);

function ensureMenu() {
    if (menu) return menu;
    menu = document.createElement('div');
    menu.className = 'cross-connects-menu';
    menu.setAttribute('role', 'menu');
    menu.hidden = true;
    menu.addEventListener('keydown', onKeydown);
    document.body.append(menu);
    // A press outside the menu closes it and leaves focus where the press put it.
    document.addEventListener('pointerdown', event => {
        if (!menu.hidden && !menu.contains(event.target)) closeActionMenu(false);
    });
    return menu;
}

function items() {
    return [...menu.querySelectorAll('[role="menuitem"], [role="menuitemcheckbox"]')];
}

// Show the menu at `at` ({x, y}, in the viewport) with `list`, each entry
// {label, enabled, reason, checked, danger, title, run}. An entry with `checked` is a menuitemcheckbox
// whose state it shows; one with `danger` is drawn as a destructive action; `title` is its hover text. `detail`, when
// given, is the menu's first line: plain text that repeats what the item's tooltip says. Choosing an enabled entry closes the menu,
// returns focus to the item it opened from, and then runs it, so a dialog the
// entry opens returns focus there too. `returnFocusTo` gives that item, read
// when the menu closes, since a refresh may have redrawn it.
export function openActionMenu({ label, detail, list, at, returnFocusTo }) {
    const el = ensureMenu();
    el.setAttribute('aria-label', label);
    const lines = [];
    el.removeAttribute('aria-describedby');
    if (detail) {
        const line = document.createElement('div');
        line.className = 'cross-connects-menu-detail';
        line.id = 'cross-connects-menu-detail';
        line.textContent = detail;
        el.setAttribute('aria-describedby', line.id);
        lines.push(line);
    }
    el.replaceChildren(...lines, ...list.map(entry => menuItem(entry)));
    returnTo = returnFocusTo;
    el.hidden = false;
    place(el, at);
    window.addEventListener('resize', onResize);
    items()[0]?.focus({ preventScroll: true });
}

function isActionMenuOpen() {
    return !!menu && !menu.hidden;
}

// Close the menu. With `focus`, focus goes back to the item it opened from.
function closeActionMenu(focus = false) {
    if (!isActionMenuOpen()) return;
    menu.hidden = true;
    window.removeEventListener('resize', onResize);
    const target = returnTo ? returnTo() : null;
    returnTo = null;
    if (focus && target) target.focus({ preventScroll: true });
}

function menuItem({ label, enabled, reason, checked, danger, title, run }) {
    const button = document.createElement('button');
    button.type = 'button';
    if (title) button.title = title;
    if (checked === undefined) {
        button.setAttribute('role', 'menuitem');
    } else {
        button.setAttribute('role', 'menuitemcheckbox');
        button.setAttribute('aria-checked', String(checked));
    }
    button.tabIndex = -1;
    if (danger) button.classList.add('cross-connects-menu-danger');
    button.setAttribute('aria-disabled', String(!enabled));
    button.append(label);
    if (!enabled) {
        const hint = document.createElement('span');
        hint.className = 'cross-connects-menu-hint';
        hint.textContent = reason;
        button.append(hint);
    }
    button.addEventListener('click', () => {
        if (!enabled) return;
        closeActionMenu(true);
        run();
    });
    return button;
}

// Keep the menu inside the window: at the point it opened from, pulled back in
// from any edge it would overflow.
function place(el, at) {
    const edge = 8;
    const left = Math.min(at.x, window.innerWidth - el.offsetWidth - edge);
    const top = Math.min(at.y, window.innerHeight - el.offsetHeight - edge);
    el.style.left = `${Math.max(edge, left)}px`;
    el.style.top = `${Math.max(edge, top)}px`;
}

function onKeydown(event) {
    const list = items();
    const to = rovingTarget(event.key, list.indexOf(document.activeElement), list.length, { wrap: true, axes: 'vertical' });
    if (to !== null) {
        event.preventDefault();
        list[to].focus();
        return;
    }
    switch (event.key) {
        case 'Escape':
            // Handled here, so the key does not reach a dialog's trap beneath.
            event.preventDefault();
            event.stopPropagation();
            closeActionMenu(true);
            break;
        case 'Tab':
            event.preventDefault();
            closeActionMenu(true);
            break;
        default:
            break;
    }
}
