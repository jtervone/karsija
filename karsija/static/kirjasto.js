// Kirjasto: the years and event folders of the library, their counts and analysis.
import { useApi } from './api.js';
import { fmt, fmtTime, html, useState } from './ui.js';

/** Progress of a queued or running job: a bar and its label. */
export function JobProgress({ job }) {
  // the server counts the shots to analyse first; until then (and when every shot comes from the cache) total is 0
  let label;
  if (job.status === 'queued') label = 'Jonossa';
  else if (!job.total) label = 'Analysoidaan…';
  else if (job.done >= job.total) label = 'Ryhmitellään…';
  else label = `Analysoidaan ${fmt(job.done)} / ${fmt(job.total)}`;
  // no value while the number of shots is not known yet: an indeterminate bar
  const value = job.status === 'running' && job.total ? job.done : undefined;
  return html`<div class="progress">
    <progress max=${job.total || 1} value=${value} aria-label=${label}></progress>
    <span>${label}</span>
  </div>`;
}

/**
 * What has changed in an analysed event's folder since its analysis (`/api/library/changes`), e.g.
 * "12 uutta kuvaa, 1 kuva puuttuu"; null when nothing has.
 */
export function changesText(c) {
  if (!c) return null;
  const parts = [];
  if (c.new) parts.push(c.new === 1 ? '1 uusi kuva' : `${fmt(c.new)} uutta kuvaa`);
  if (c.changed) parts.push(c.changed === 1 ? '1 muuttunut kuva' : `${fmt(c.changed)} muuttunutta kuvaa`);
  if (c.missing) parts.push(c.missing === 1 ? '1 kuva puuttuu' : `${fmt(c.missing)} kuvaa puuttuu`);
  return parts.length ? parts.join(', ') : null;
}

/**
 * The Tarkastamatta cell of an analysed event: *valmis* only when every shot is reviewed and the folder is known to
 * have no new, changed or missing shots (`changes` undefined while that is still being checked).
 */
export function unreviewedText(ev, changes) {
  if (ev.shots === 0) return '–';
  if (ev.unreviewed > 0) return fmt(ev.unreviewed);
  return changes !== undefined && !changesText(changes) ? 'valmis' : '0';
}

/** When the event was analysed; 0 is an analysis of an older version whose time is not known. */
function analysedText(at) {
  return at ? `analysoitu ${fmtTime(at)}` : 'analysoitu';
}

function Counts({ ev, changes }) {
  if (ev.analysed_at == null) {
    return html`<td colspan="4" class="muted unanalysed-cell">
      <span class="badge unanalysed">Ei analysoitu</span>
      ${ev.shots > 0 && html` (${fmt(ev.shots)} kuvaa tallessa aiemmasta analyysistä)`}
    </td>`;
  }
  const empty = ev.shots === 0;
  const num = (label, content) => html`<td class="num" data-label=${label}>${content}</td>`;
  return html`
    ${num('Kuvia', fmt(ev.shots))}
    ${num('Karsittavia', empty ? '–'
      : ev.candidates > 0 ? html`<span class="candidates">${fmt(ev.candidates)}</span>` : '0')}
    ${num('Tarkastettu', empty ? '–' : fmt(ev.reviewed))}
    ${num('Tarkastamatta', unreviewedText(ev, changes) === 'valmis'
      ? html`<span class="reviewed">valmis</span>` : unreviewedText(ev, changes))}`;
}

const CHANGED_TITLE = 'Kansio on muuttunut analyysin jälkeen, ja luvut ovat analyysin ajalta. '
  + 'Analysoi tapahtuma uudelleen.';

/** `changes`: the event's new, changed and missing shots, null if none, undefined while not known. */
function EventRow({ ev, changes, job, failed, allBusy, start }) {
  const changed = changesText(changes);
  let action;
  if (job) action = html`<${JobProgress} job=${job} />`;
  // a disabled button would not say why (and shows no tooltip in every browser)
  else if (allBusy) action = html`<span class="muted">mukana kirjaston analyysissä</span>`;
  else {
    action = html`<button class=${changed ? 'primary' : ''} onClick=${() => start(ev.id)}>
      ${ev.analysed_at == null ? 'Analysoi' : 'Analysoi uudelleen'}</button>`;
  }
  return html`<tr>
    <td class="name">
      <a href=${`#/event/${ev.id}`}>${ev.name}</a>
      ${ev.analysed_at != null && html`<div class="muted when">${analysedText(ev.analysed_at)}</div>`}
      ${changed && html`<div><span class="badge changes" title=${CHANGED_TITLE}>${changed}</span></div>`}
    </td>
    <${Counts} ev=${ev} changes=${changes} />
    <td class="action">
      ${action}
      ${failed && !job && !(ev.analysed_at > failed.finished)
        && html`<div class="error">Analyysi epäonnistui: ${failed.error}</div>`}
    </td>
  </tr>`;
}

export function Kirjasto({ jobs }) {
  const { data, error } = useApi('/library', jobs.version);
  // read from the folders separately, so the list does not wait for it; null for every event if it fails
  const changes = useApi('/library/changes', jobs.version);
  const changesOf = (ev) => {
    if (ev.analysed_at == null) return undefined;
    if (changes.data) return changes.data.events[String(ev.id)] ?? null;
    return changes.error ? null : undefined;
  };
  const [startError, setStartError] = useState(null);

  const start = (scope) => {
    setStartError(null);
    jobs.start(scope).catch((e) => setStartError(e.message));
  };
  const pending = Object.values(jobs.active);
  const allJob = pending.find((j) => j.scope === 'all');
  const byEvent = Object.fromEntries(pending.filter((j) => j.scope !== 'all').map((j) => [j.scope, j]));
  const allFailed = jobs.failed.all;

  const events = data ? data.years.flatMap((y) => y.events) : [];
  const analysed = events.filter((ev) => ev.analysed_at != null);
  const sum = (key) => analysed.reduce((n, ev) => n + ev[key], 0);
  const changedEvents = analysed.filter((ev) => changesText(changesOf(ev))).length;

  return html`<main class="page">
    <header class="top">
      <div>
        <h1>Kirjasto</h1>
        ${data && html`<div class="muted root">${data.root}</div>`}
      </div>
      <div class="actions">
        ${allJob ? html`<${JobProgress} job=${allJob} />`
          : events.length > 0 && html`<button class="primary" onClick=${() => start('all')}>Analysoi kaikki</button>`}
      </div>
    </header>
    ${startError && html`<p class="error">Analyysiä ei voi aloittaa: ${startError}</p>`}
    ${allFailed && !allJob && html`<p class="error">Kirjaston analyysi epäonnistui: ${allFailed.error}</p>`}
    ${error && html`<p class="error">Kirjastoa ei voi ladata: ${error}</p>`}
    ${!data && !error && html`<p class="muted">Ladataan…</p>`}
    ${data && events.length === 0 && html`<p class="muted">
      Kirjastossa ei ole tapahtumakansioita. Kuvien pitää olla kansioissa <code>VVVV/VVVV-KK-PP</code>, joiden
      nimen perään voi lisätä tapahtuman nimen (<code>2025/2025-06-14-juhannus</code>).</p>`}
    ${events.length > 0 && html`<p class="summary muted">
      ${fmt(events.length)} tapahtumaa, ${fmt(analysed.length)} analysoitu${analysed.length > 0 && html`.
      Analysoiduissa ${fmt(sum('shots'))} kuvaa · <span class="candidates">${fmt(sum('candidates'))} karsittavaa</span>
      · ${fmt(sum('unreviewed'))} tarkastamatta`}${changedEvents > 0 && html`.
      <span class="changes">${changedEvents === 1 ? '1 analysoitu tapahtuma'
        : `${fmt(changedEvents)} analysoitua tapahtumaa`}</span> on muuttunut analyysin jälkeen`}.</p>`}
    ${data && data.years.map((y) => html`<section class="year" key=${y.year}>
      <h2>${y.year}</h2>
      <table class="events">
        <thead><tr>
          <th>Tapahtuma</th><th class="num">Kuvia</th><th class="num">Karsittavia</th>
          <th class="num">Tarkastettu</th><th class="num">Tarkastamatta</th><th></th>
        </tr></thead>
        <tbody>
          ${y.events.map((ev) => html`<${EventRow} key=${ev.id} ev=${ev} changes=${changesOf(ev)}
            job=${byEvent[String(ev.id)]}
            failed=${jobs.failed[String(ev.id)]} allBusy=${!!allJob} start=${start} />`)}
        </tbody>
      </table>
    </section>`)}
  </main>`;
}
