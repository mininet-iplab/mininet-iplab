// Arrow-key movement for a roving tab stop: a list, a menu, a drawing or a grid row has
// one item in the Tab order, and the arrow keys, Home and End move between its items.

const STEP = {
    vertical: { ArrowDown: 1, ArrowUp: -1 },
    horizontal: { ArrowRight: 1, ArrowLeft: -1 },
};

/**
 * The index an arrow, Home or End key moves to, or null when the key is not one of them.
 *
 * Nothing focused (`at` below 0) goes to the first item for a step forward and to the last for
 * a step back. At either end the move stops, or, with `wrap`, comes round to the other end.
 *
 * @param {string} key - The KeyboardEvent key.
 * @param {number} at - The index of the item that has focus, or -1.
 * @param {number} count - How many items there are.
 * @param {{wrap?: boolean, axes?: 'vertical'|'horizontal'|'both'}} [options] - Wrap at the ends;
 *     which arrows count (vertical is Up and Down, horizontal is Left and Right).
 * @returns {number|null} The target index.
 */
export function rovingTarget(key, at, count, { wrap = false, axes = 'both' } = {}) {
    if (!count) return null;
    if (key === 'Home') return 0;
    if (key === 'End') return count - 1;
    const steps = {
        ...(axes === 'horizontal' ? {} : STEP.vertical),
        ...(axes === 'vertical' ? {} : STEP.horizontal),
    };
    const step = steps[key];
    if (step === undefined) return null;
    if (at < 0) return step > 0 ? 0 : count - 1;
    const to = at + step;
    if (wrap) return (to + count) % count;
    return Math.min(count - 1, Math.max(0, to));
}

/**
 * Make `key` the one Tab stop among `entries`: tabindex 0 on its node, -1 on the others.
 *
 * @param {Iterable<[string, Element]>} entries - Each item's key and node.
 * @param {string|null} key - The item that takes the Tab stop.
 */
export function setRovingStop(entries, key) {
    for (const [itemKey, node] of entries) node.tabIndex = itemKey === key ? 0 : -1;
}
