// Hyväksy loput: accept the suggestion for every shot of an event still without a decision, after a summary.
import { acceptSummary } from './review.js';
import { fmt, html, useEffect, useRef, useState } from './ui.js';

/** `1 kuva`, `3 kuvaa`. */
const count = (n, one, many) => `${fmt(n)} ${n === 1 ? one : many}`;

/**
 * The confirmation's lines for `summary` (see `acceptSummary`); `filtered`: a filter is on. `{ text, notes, empty }`:
 * `text` what is stored (`Pidetään 12 kuvaa, hylätään 30 kuvaa.`), `notes` what is left alone and whether shots
 * hidden by the filters are included, `empty` when there is nothing to accept.
 */
export function acceptText(summary, filtered) {
  const { keep, reject, decided, unanalysed, hidden } = summary;
  const empty = keep.length + reject.length === 0;
  const notes = [];
  if (decided > 0) {
    notes.push(`${count(decided, 'kuvalla', 'kuvalla')} on jo päätös; ${decided === 1 ? 'se pysyy' : 'ne pysyvät'} `
      + 'ennallaan.');
  }
  if (unanalysed > 0) {
    notes.push(`${count(unanalysed, 'kuva', 'kuvaa')}, ${unanalysed === 1 ? 'jolla' : 'joilla'} ei ole arviota, `
      + `${unanalysed === 1 ? 'jää' : 'jäävät'} ilman päätöstä.`);
  }
  if (filtered && !empty) {
    notes.push(hidden > 0
      ? `Mukana on myös ${count(hidden, 'kuva', 'kuvaa')}, ${hidden === 1 ? 'jonka' : 'jotka'} suodattimet piilottavat.`
      : 'Suodattimet eivät piilota yhtään näistä kuvista.');
  }
  const text = empty
    ? 'Ei hyväksyttävää: jokaisella kuvalla on jo päätös tai ei ehdotusta.'
    : `Pidetään ${count(keep.length, 'kuva', 'kuvaa')}, hylätään ${count(reject.length, 'kuva', 'kuvaa')}.`;
  return { text, notes, empty };
}

/**
 * The confirmation of Hyväksy loput. It waits for the decisions still being stored (`settled`), then counts from
 * `shots` (Map id -> shot, as shown); `shown`: the ids the filters show, `filtered`: a filter is on.
 * `onConfirm(summary)` stores the summary's keeps and rejects; nothing is stored before it.
 */
export function AcceptDialog({ ev, shots, shown, filtered, settled, onConfirm, onClose }) {
  const [ready, setReady] = useState(false);
  const cancel = useRef(null);
  useEffect(() => {
    let current = true;
    settled().then(() => current && setReady(true));
    return () => { current = false; };
  }, [settled]);
  useEffect(() => { cancel.current?.focus(); }, []);

  const summary = ready ? acceptSummary(shots, shown) : null;
  const lines = summary && acceptText(summary, filtered);
  return html`<div class="overlay" onClick=${onClose}>
    <section class="help apply" role="dialog" aria-modal="true" aria-label="Hyväksy loput"
        onClick=${(e) => e.stopPropagation()}>
      <h2>Hyväksy loput: ${ev.name}</h2>
      ${!lines && html`<p class="muted">Lasketaan…</p>`}
      ${lines && html`<p class="plan-summary">${lines.text}</p>
        ${lines.notes.map((n) => html`<p class="muted">${n}</p>`)}
        ${!lines.empty && html`<p class="muted">Ehdotus hyväksytään kuville, joilla ei vielä ole omaa päätöstä.
          Kirjaston tiedostoihin ei kosketa: päätökset toteutetaan vasta Toteuta-painikkeella. Ctrl+Z kumoaa koko
          hyväksynnän kerralla.</p>`}`}
      <div class="buttons">
        ${lines && !lines.empty && html`<button class="primary" onClick=${() => onConfirm(summary)}>
          Hyväksy</button>`}
        <button ref=${cancel} onClick=${onClose}>${lines?.empty ? 'Sulje' : 'Peruuta'}</button>
      </div>
    </section>
  </div>`;
}
