// Karsitut: the event's shots an apply moved into its reject folder, from which single shots are restored.
import { api, useApi } from './api.js';
import { fmt, html, useEffect, useState } from './ui.js';

/** The folder of a path: `/a/b/c.xmp` -> `/a/b`. */
const parent = (path) => path.slice(0, Math.max(path.lastIndexOf('/'), 0)) || '/';

/** A moved shot whose files are all found: only those can be restored (one missing file refuses the batch). */
export const restorable = (shot) => shot.missing.length === 0;

const UNITS = ['t', 'kt', 'Mt', 'Gt', 'Tt'];

/** Bytes for reading: `512 t`, `1,5 Mt`, `12 Gt` (one decimal below 10). */
export function fmtSize(bytes) {
  let n = bytes;
  let unit = 0;
  while (n >= 1000 && unit < UNITS.length - 1) {
    n /= 1000;
    unit += 1;
  }
  const rounded = unit === 0 || n >= 10 ? Math.round(n) : Math.round(n * 10) / 10;
  return `${fmt(rounded)} ${UNITS[unit]}`;
}

/** The heading's count: `3 kuvaa, 42 Mt`. */
export function movedSummary(data) {
  const n = data.shots.length;
  return `${fmt(n)} ${n === 1 ? 'kuva' : 'kuvaa'}, ${fmtSize(data.size)}`;
}

/**
 * The answer of a restore of single shots as a message: `{ text, dir, warn }`.
 * `Palautettu 2 kuvaa sivutiedostoineen. Kuvilla ei enää ole päätöstä, …`. `dir`: the folder the first sidecar
 * kept went to, null when none was kept.
 */
export function restoreShotsText(res) {
  const n = res.restored.length;
  const parts = [`Palautettu ${fmt(n)} ${n === 1 ? 'kuva' : 'kuvaa'} sivutiedostoineen.`,
    `${n === 1 ? 'Kuvalla' : 'Kuvilla'} ei enää ole päätöstä, joten seuraava toteutus ei siirrä ${n === 1 ? 'sitä'
      : 'niitä'}.`];
  if (res.changed.length) {
    parts.push(`${fmt(res.changed.length)} ${res.changed.length === 1 ? 'sivutiedosto oli muokattu'
      : 'sivutiedostoa oli muokattu'} toteutuksen jälkeen; muokattu versio kopioitiin talteen ennen palautusta.`);
  }
  if (res.created.length) {
    parts.push(`${fmt(res.created.length)} ${res.created.length === 1 ? 'toteutuksen luoma XMP siirrettiin'
      : 'toteutuksen luomaa XMP:tä siirrettiin'} talteen.`);
  }
  const kept = res.changed[0] ?? res.created[0];
  return { text: parts.join(' '), dir: kept ? parent(kept) : null, warn: false };
}

/**
 * The moved shots of the event, with previews and their size on disk; the selected ones can be restored on their
 * own, while the rest of their apply stays restorable from Toteutukset. Folded by default, so the previews load only
 * when it is opened.
 */
export function Karsitut({ eventId, version, onChanged }) {
  const { data, error } = useApi(`/events/${eventId}/moved`, version);
  const [selected, setSelected] = useState(() => new Set());
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);

  useEffect(() => { setSelected(new Set()); setConfirming(false); setMessage(null); }, [eventId]);
  // a shot restored (or moved back by its apply's restore), or one whose file has gone, cannot stay selected
  useEffect(() => {
    if (!data) return;
    const ids = new Set(data.shots.filter(restorable).map((s) => s.id));
    setSelected((sel) => new Set([...sel].filter((id) => ids.has(id))));
  }, [data]);

  const toggle = (id) => setSelected((sel) => {
    const next = new Set(sel);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });

  const restore = async () => {
    setBusy(true);
    setMessage(null);
    try {
      const res = await api(`/events/${eventId}/moved/restore`, { method: 'POST', body: { shot_ids: [...selected] } });
      setMessage(restoreShotsText(res));
      setSelected(new Set());
    } catch (e) {
      setMessage({ text: `Palautus epäonnistui: ${e.message}`, error: true });
    } finally {
      setBusy(false);
      setConfirming(false);
      onChanged();
    }
  };

  const shown = message && html`<p class=${`restore-message ${message.error ? 'error' : message.warn ? 'warn' : 'muted'}`}
    role="status">${message.text}${message.dir && html` Kansio: <code>${message.dir}</code>`}</p>`;
  if (error) return html`<p class="error">Karsittuja kuvia ei voi ladata: ${error}</p>`;
  if (!data || data.shots.length === 0) return shown;
  const choosable = data.shots.filter(restorable);
  const all = choosable.length > 0 && choosable.every((s) => selected.has(s.id));
  const n = selected.size;
  return html`<section class="karsitut">
    <details>
      <summary><h2>Karsitut</h2> <span class="muted">${movedSummary(data)}</span></summary>
      <p class="muted">Toteutuksen hylkäämät kuvat kansiossa <code>_karsitut</code>. Valitut kuvat palautetaan
        paikalleen RAW- ja JPEG-tiedostoineen ja XMP:t ennallaan; toteutuksen muut kuvat voi edelleen palauttaa
        Toteutukset-listasta. Mitään ei poisteta eikä korvata.</p>
      <div class="karsitut-bar">
        <label><input type="checkbox" checked=${all} disabled=${busy || choosable.length === 0}
          onChange=${() => setSelected(all ? new Set() : new Set(choosable.map((s) => s.id)))} /> Valitse kaikki</label>
        ${confirming
          ? html`<span class="confirm">Palautetaanko ${fmt(n)} ${n === 1 ? 'kuva' : 'kuvaa'} paikalleen?
              <button class="primary" disabled=${busy} onClick=${restore}>${busy ? 'Palautetaan…' : 'Palauta'}</button>
              <button disabled=${busy} onClick=${() => setConfirming(false)}>Peruuta</button></span>`
          : html`<button disabled=${n === 0} onClick=${() => { setConfirming(true); setMessage(null); }}>
              Palauta valitut${n ? ` (${fmt(n)})` : ''}</button>`}
      </div>
      ${shown}
      <ul class="moved">${data.shots.map((s) => html`<li key=${s.id} class=${selected.has(s.id) ? 'selected' : ''}>
        <label>
          <img src=${s.preview.grid} alt=${s.name} loading="lazy" decoding="async" />
          <span class="moved-name"><input type="checkbox" checked=${selected.has(s.id)} onChange=${() => toggle(s.id)}
            disabled=${busy || !restorable(s)} /> ${s.name}</span>
          <span class="muted">${fmtSize(s.size)}, ${fmt(s.moved_files.length)} ${s.moved_files.length === 1
            ? 'tiedosto' : 'tiedostoa'}</span>
          ${s.missing.length > 0 && html`<span class="warn">puuttuu: ${s.missing.join(', ')}; kuvaa ei voi palauttaa
            yksin, mutta Palauta karsitut palauttaa sen löytyvät tiedostot</span>`}
        </label>
      </li>`)}</ul>
    </details>
  </section>`;
}
