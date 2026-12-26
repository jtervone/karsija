// Keyboard layer shared by the review views (grid, loupe, compare): which key does what, and the help overlay.
import { html, useEffect, useRef } from './ui.js';

/** The shortcuts as the help overlay lists them. */
export const SHORTCUTS = [
  ['← →', 'edellinen / seuraava kuva (pidä painettuna selataksesi); vertailussa ryhmän sisällä'],
  ['↑ ↓', 'edellinen / seuraava ryhmä; vertailussa edellinen / seuraava ryhmä, jossa on vertailtavaa'],
  ['P', 'pidä; kun "P/X: seuraavaan" on valittu, siirtyy myös seuraavaan kuvaan (vertailussa ryhmän sisällä)'],
  ['X', 'hylkää; siirtyy seuraavaan kuten P'],
  ['1–5, 0', 'tähdet; 1–5 pitää myös kuvan (hylätynkin), 0 poistaa tähdet'],
  ['U', 'takaisin ehdotukseen (poistaa oman päätöksen ja tähdet)'],
  ['Välilyönti', 'hyväksy ehdotus ryhmän kuville, joilla ei vielä ole päätöstä (myös suodattimen piilottamille), '
    + 'ja siirry seuraavaan ryhmään (vertailussa seuraavaan vertailtavaan ryhmään)'],
  ['Enter', 'avaa kuva (vertailussa valitun)'],
  ['C', 'vertaile ryhmän kuvia'],
  ['Z', 'suurenna hiiren kohdalta (100 %, HiDPI-näytöllä 200 %) / sovita (kuvanäkymässä; vertailussa kaikki '
    + 'kuvat samasta kohdasta); myös klikkaus'],
  ['Esc', 'takaisin ruudukkoon; ruudukossa sulkee ilmoituksen, sitten Asetukset'],
  ['Ctrl+Z', 'kumoa viimeisin tallennettu päätös (myös toisessa tapahtumassa tai aiemmin tehty)'],
  ['?', 'näytä tai piilota pikanäppäimet'],
];

const KEYS = {
  ArrowLeft: { type: 'move', by: -1 },
  ArrowRight: { type: 'move', by: 1 },
  ArrowUp: { type: 'group', by: -1 },
  ArrowDown: { type: 'group', by: 1 },
  p: { type: 'keep' },
  x: { type: 'reject' },
  u: { type: 'reset' },
  z: { type: 'zoom' },
  c: { type: 'compare' },
  ' ': { type: 'accept' },
  Enter: { type: 'open' },
  Escape: { type: 'back' },
  '?': { type: 'help' },
};

/**
 * Action of a `keydown` event, or null when the key means nothing here. `{ type }` is one of move and group (with
 * `by` ±1), keep, reject, rate (with `stars` 0–5), reset, zoom, compare, accept, open, back, undo, help.
 * Only moving repeats while a key is held: holding P or Space must not decide shot after shot.
 */
export function keyAction(e) {
  if (e.altKey || e.isComposing) return null;
  if (e.ctrlKey || e.metaKey) {
    return !e.shiftKey && !e.repeat && e.key.toLowerCase() === 'z' ? { type: 'undo' } : null;
  }
  let action = KEYS[e.key] ?? KEYS[e.key.toLowerCase()] ?? null;
  if (!action && /^[0-5]$/.test(e.key)) action = { type: 'rate', stars: Number(e.key) };
  if (action && e.repeat && action.type !== 'move' && action.type !== 'group') return null;
  return action;
}

/** Elements whose own keys come first: text fields, Space on a checkbox, and Enter on a link or button. */
function ownKey(e) {
  const el = e.target;
  if (!(el instanceof Element)) return false;
  if (el.closest('textarea, select, [contenteditable=""], [contenteditable="true"]')) return true;
  if (el.matches('input') && !['checkbox', 'radio', 'button'].includes(el.type)) return true;
  if (e.key === ' ' && el.matches('input[type=checkbox], input[type=radio]')) return true;
  return e.key === 'Enter' && !!el.closest('a, button');
}

/**
 * Calls `onAction(action)` for every shortcut pressed on the page. The key's default (scrolling by arrows or
 * Space) is prevented unless `onAction` returns false.
 */
export function useKeys(onAction) {
  const handler = useRef(onAction);
  handler.current = onAction;
  useEffect(() => {
    const onKey = (e) => {
      if (e.defaultPrevented || ownKey(e)) return;
      const action = keyAction(e);
      if (action && handler.current(action) !== false) e.preventDefault();
    };
    addEventListener('keydown', onKey);
    return () => removeEventListener('keydown', onKey);
  }, []);
}

export function ShortcutHelp({ onClose }) {
  const close = useRef(null);
  useEffect(() => { close.current?.focus(); }, []);
  return html`<div class="overlay" onClick=${onClose}>
    <section class="help" role="dialog" aria-modal="true" aria-label="Pikanäppäimet"
        onClick=${(e) => e.stopPropagation()}>
      <h2>Pikanäppäimet</h2>
      <dl>${SHORTCUTS.map(([keys, text]) => html`<dt><kbd>${keys}</kbd></dt><dd>${text}</dd>`)}</dl>
      <p class="muted">Kortin väri on automaattinen arvio, merkki kortin kulmassa oma päätöksesi. Klikkaus valitsee
        kuvan, kaksoisklikkaus avaa sen. Ruudukon <b>Hyväksy loput</b> hyväksyy kerralla ehdotuksen kaikille
        tapahtuman kuville, joilla ei vielä ole päätöstä (myös suodattimen piilottamille), yhteenvedon jälkeen;
        Ctrl+Z kumoaa sen kerralla.</p>
      <button ref=${close} onClick=${onClose}>Sulje</button>
    </section>
  </div>`;
}
