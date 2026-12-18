// Small helpers the Cross-connects page and its dialogs share: the wording of counts, an
// External Interface's key, a refusal's words and an alert region's message.

/** A count with its word, in the plural when it is not one. */
export const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;

/** One External Interface's identity: its Lab's key, its Node and its interface name. */
export const memberKey = (key, node, iface) => `${key}|${node}|${iface}`;

/** The `detail` a refused response's parsed body carries, or `fallback` when it has none. */
export const detailFromBody = (data, fallback) => (typeof data.detail === 'string' ? data.detail : fallback);

/** The `detail` of a refused response, or `fallback` when its body has none. */
export async function detailFromResponse(res, fallback) {
    return detailFromBody(await res.json().catch(() => ({})), fallback);
}

/**
 * Put `message` in the alert region `id`, and show the region only while there is a message:
 * `.error-message` is hidden otherwise.
 */
export function setError(id, message) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = message;
    el.classList.toggle('show', !!message);
}

/** A new `tag` element with optional `text` and `className`. */
export function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
}

/** A button of the page's actions; `run` gets the button. */
export function actionButton(label, className, run) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = className;
    button.textContent = label;
    button.addEventListener('click', () => run(button));
    return button;
}

/** Rebuild `container` with `nodes`, keeping keyboard focus on the element that had it, by its data-focus-key. */
export function rebuild(container, nodes) {
    const focused = container.contains(document.activeElement) ? document.activeElement.dataset.focusKey : undefined;
    container.replaceChildren(...nodes);
    if (focused) {
        container.querySelector(`[data-focus-key="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
    }
}
