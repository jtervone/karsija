// Decisions of one event, shared by the review views: the shots as the server has them, decisions shown at once
// and sent in order in the background (dropped again if the server refuses them), undo, and moving through shots.
import { api } from './api.js';
import { useCallback, useEffect, useMemo, useReducer, useRef } from './ui.js';

/** Decision suggested by each automatic verdict, the same as the server's group accept. */
export const SUGGESTION = { best: 'keep', keep: 'keep', similar: 'reject', blurry: 'reject' };
/** Automatic verdicts of the cull candidates. */
export const CANDIDATE = new Set(['similar', 'blurry']);

/**
 * Fields a press of 0–5 sets. 1–5 stars also keep the shot (a reject too), as the server does, so Space cannot
 * reject it and Toteuta writes the stars; 0 only takes the stars off and leaves the decision as it is.
 */
export function rateFields(stars) {
  return stars > 0 ? { user_verdict: 'keep', rating: stars } : { rating: stars };
}

/**
 * The groups of the event in order: `{ key, groupId, ids }`. Shots in no group (those that could not be analysed)
 * are each a group of their own, with `groupId` null.
 */
export function eventGroups(data) {
  const out = [];
  for (const g of data.groups) {
    if (g.group_id == null) for (const s of g.shots) out.push({ key: `s${s.id}`, groupId: null, ids: [s.id] });
    else out.push({ key: `g${g.group_id}`, groupId: g.group_id, ids: g.shots.map((s) => s.id) });
  }
  return out;
}

/**
 * The filters by key: `label` as shown, `title` the tooltip, `test(shot)` whether a shot passes (`groups` filters
 * whole groups instead), `excludes` the filters it cannot be combined with: a shot is rejected, kept or not reviewed,
 * never two of these, so those filters together would show nothing.
 */
export const FILTERS = {
  candidates: { label: 'Vain ehdokkaat', title: 'automaattisesti samankaltaisiksi tai epäteräviksi arvioidut',
                test: (s) => CANDIDATE.has(s.auto_verdict) },
  groups: { label: 'Vain ryhmät', title: 'ryhmät, joissa on useampi kuva' },
  unreviewed: { label: 'Vain tarkastamattomat', title: 'kuvat ilman omaa päätöstä',
                test: (s) => s.user_verdict == null, excludes: ['rejected', 'kept'] },
  rejected: { label: 'Vain hylätyt', title: 'kuvat, jotka olet hylännyt', test: (s) => s.user_verdict === 'reject',
              excludes: ['unreviewed', 'kept'] },
  kept: { label: 'Vain pidetyt', title: 'kuvat, jotka olet päättänyt pitää (myös tähdillä)',
          test: (s) => s.user_verdict === 'keep', excludes: ['unreviewed', 'rejected'] },
};

/** No filter on. */
export const NO_FILTERS = Object.fromEntries(Object.keys(FILTERS).map((key) => [key, false]));

/**
 * Filter `key` switched: `{ filters, cleared }`. Switching one on switches off those it excludes (see `FILTERS`);
 * `cleared` lists the keys it switched off, so the view can say so.
 */
export function toggleFilter(filters, key) {
  const on = !filters[key];
  const cleared = on ? (FILTERS[key].excludes ?? []).filter((other) => filters[other]) : [];
  const next = { ...filters, [key]: on };
  for (const other of cleared) next[other] = false;
  return { filters: next, cleared };
}

/**
 * The groups as shown: `ids` only the shots that pass the filters (`{ key: on }`, see `FILTERS`), `members` every
 * shot of the group. A group with no shot left is dropped. `groups` keeps only groups of more than one shot.
 */
export function filterGroups(groups, shots, filters) {
  const tests = Object.entries(FILTERS).filter(([key, f]) => filters[key] && f.test).map(([, f]) => f.test);
  const out = [];
  for (const g of groups) {
    if (filters.groups && g.ids.length < 2) continue;
    const ids = g.ids.filter((id) => {
      const s = shots.get(id);
      return tests.every((t) => t(s));
    });
    if (ids.length > 0) out.push({ ...g, members: g.ids, ids });
  }
  return out;
}

/**
 * What Hyväksy loput would do to the shots of an event (`shots`: Map id -> shot): `keep` and `reject`, the ids of
 * the shots without a decision whose suggestion it accepts; `decided`, shots with a decision, left as they are;
 * `unanalysed`, shots without a decision or a suggestion (no automatic verdict: not analysed, or analysis failed),
 * left undecided; `hidden`, how many of `keep` and `reject` are not among `shown` (a Set of the ids the filters show;
 * null: all are shown).
 */
export function acceptSummary(shots, shown = null) {
  const out = { keep: [], reject: [], decided: 0, unanalysed: 0, hidden: 0 };
  for (const [id, s] of shots) {
    if (s.user_verdict != null) out.decided += 1;
    else if (!SUGGESTION[s.auto_verdict]) out.unanalysed += 1;
    else {
      out[SUGGESTION[s.auto_verdict]].push(id);
      if (shown && !shown.has(id)) out.hidden += 1;
    }
  }
  return out;
}

/** Positions of the shown shots, for moving with the arrow keys. */
export class Order {
  constructor(groups) {
    this.groups = groups;
    this.ids = groups.flatMap((g) => g.ids);
    this.index = new Map(this.ids.map((id, i) => [id, i]));
    this.groupIndex = new Map();
    groups.forEach((g, i) => g.ids.forEach((id) => this.groupIndex.set(id, i)));
  }

  group(id) {
    return this.groups[this.groupIndex.get(id)] ?? null;
  }

  /** The shot `by` places from `id`, stopping at either end. */
  step(id, by) {
    if (this.ids.length === 0) return null;
    const i = this.index.get(id) ?? (by > 0 ? -1 : this.ids.length);
    return this.ids[Math.min(Math.max(i + by, 0), this.ids.length - 1)];
  }

  /** The first shot of the group `by` groups from that of `id`, stopping at either end. */
  stepGroup(id, by) {
    if (this.groups.length === 0) return null;
    const i = this.groupIndex.get(id) ?? (by > 0 ? -1 : this.groups.length);
    return this.groups[Math.min(Math.max(i + by, 0), this.groups.length - 1)].ids[0];
  }

  /** `id` if it is shown, else the first shown shot after it in `all` (every shot in order), else the last one. */
  nearest(id, all) {
    if (this.index.has(id)) return id;
    const from = all.indexOf(id);
    if (from >= 0) for (const other of all.slice(from + 1)) if (this.index.has(other)) return other;
    return this.ids.at(-1) ?? null;
  }
}

/** Key of the auto-advance setting in the browser's `localStorage`: "1" when P and X move on to the next shot. */
export const AUTO_ADVANCE_KEY = 'karsija.autoAdvance';

/** The browser's `localStorage`, or null where there is none or it may not be used (a privacy setting). */
export function browserStorage() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

/** Whether the setting `key` is on in `storage`; off when it was never set or cannot be read. */
export function readFlag(storage, key) {
  try {
    return storage?.getItem(key) === '1';
  } catch {
    return false;
  }
}

/** Store the setting `key`; a storage that refuses (full, private mode) only forgets it after this page. */
export function writeFlag(storage, key, on) {
  try {
    if (on) storage?.setItem(key, '1');
    else storage?.removeItem(key);
  } catch {
    // the setting still holds until the page is left
  }
}

/**
 * The shot to go to after P or X with auto-advance on: the next shown shot, or with `within` (the compare view's
 * shots) the next one of them, so the compare view stays in its group. At the last shot the cursor stays.
 */
export function advance(order, current, within = null) {
  if (!within) return order.step(current, 1) ?? current;
  const i = within.indexOf(current);
  return i < 0 ? current : within[Math.min(i + 1, within.length - 1)];
}

/** The shots with the decisions not yet stored laid over them. Shots no pending write touches keep their object. */
function overlay(shots, pending) {
  if (pending.length === 0) return shots;
  const out = new Map(shots);
  for (const op of pending) {
    for (const [id, fields] of op.changes) {
      const s = out.get(id);
      if (s) out.set(id, { ...s, ...fields });
    }
  }
  return out;
}

function withShots(shots, list) {
  const out = new Map(shots);
  for (const s of list) if (out.has(s.id)) out.set(s.id, s);
  return out;
}

const EMPTY = { eventId: null, data: null, shots: new Map(), groups: [], pending: [], written: [], error: null,
                notice: null, failure: null };

/**
 * State of `useReview`. `notice`: a passing message (`{ text }`), `failure`: writes the server refused since the
 * user last dismissed them (`{ text, count }`), kept until dismissed. `written`: answers of the writes stored while
 * a load was under way, laid over that load's answer.
 */
export function reduce(state, action) {
  switch (action.type) {
    case 'load': {
      // writes stored after the request started may be missing from its answer: lay them over it again
      const written = state.written.filter((w) => w.seq > action.since);
      const byId = new Map(action.data.groups.flatMap((g) => g.shots).map((s) => [s.id, s]));
      const shots = written.reduce((m, w) => withShots(m, w.shots), byId);
      return { ...state, eventId: action.eventId, data: action.data, shots, groups: eventGroups(action.data),
               written, error: null };
    }
    case 'loadError':
      return { ...state, error: { eventId: action.eventId, message: action.message } };
    case 'pending':
      return { ...state, pending: [...state.pending, action.op] };
    case 'done':
      return { ...state, shots: withShots(state.shots, action.shots),
               pending: state.pending.filter((op) => op !== action.op),
               written: action.loading ? [...state.written, { seq: action.seq, shots: action.shots }] : [] };
    case 'failed':
      return { ...state, pending: state.pending.filter((op) => op !== action.op),
               failure: { text: action.message, count: (state.failure?.count ?? 0) + 1 } };
    case 'notice':
      return { ...state, notice: action.notice };
    case 'dismiss':
      return { ...state, failure: null };
    default:
      throw new Error(action.type);
  }
}

/**
 * Shots and decisions of event `eventId`, reloaded whenever `version` changes. A change of `epoch` (an apply or
 * restore) empties the page's undo stack.
 *
 * Returns `{ data, groups, shots, error, notice, failure, decide, accept, acceptAll, undo, notify, dismiss, settled }`:
 * `shots` maps a shot id to the shot with its decision as last made here; `data` is null while the event loads. Decisions are written one at
 * a time in the order they were made, so an undo always reaches the server after the decision it undoes.
 */
export function useReview(eventId, version, epoch = 0) {
  const [state, dispatch] = useReducer(reduce, EMPTY);
  const done = useRef(0);                  // writes stored so far
  const chain = useRef(Promise.resolve());
  const undoStack = useRef([]);            // decisions made on this page: { prev: Map shot id -> old decision }
  const loading = useRef(0);               // loads under way

  // a new event, or an apply or restore (`epoch`): the decisions before it can no longer be undone from here
  useEffect(() => { undoStack.current = []; }, [eventId, epoch]);
  useEffect(() => {
    let current = true;
    const since = done.current;
    loading.current += 1;
    api(`/events/${eventId}`).then(
      (data) => current && dispatch({ type: 'load', eventId, data, since }),
      (e) => current && dispatch({ type: 'loadError', eventId, message: e.message }),
    ).finally(() => { loading.current -= 1; });
    return () => { current = false; };
  }, [eventId, version]);

  const ours = state.eventId === eventId;
  const shots = useMemo(() => overlay(state.shots, state.pending), [state.shots, state.pending]);
  const latest = useRef(shots);
  latest.current = shots;

  /** Show `changes` (Map shot id -> fields) now and run `send` after the writes before it. */
  const write = useCallback((changes, send, { onDone, onFail, failText = 'Päätöstä ei tallennettu' } = {}) => {
    const op = { changes };
    dispatch({ type: 'pending', op });
    chain.current = chain.current.then(send).then(
      (res) => {
        done.current += 1;
        dispatch({ type: 'done', op, seq: done.current, shots: res.shots, loading: loading.current > 0 });
        onDone?.(res);
      },
      (e) => {
        dispatch({ type: 'failed', op, message: `${failText}: ${e.message}` });
        onFail?.();
      },
    );
  }, []);

  /** Put a write on the undo stack; it comes off again if the server stores nothing (refused, or no batch). */
  const remember = (prev) => {
    const entry = { prev };
    undoStack.current.push(entry);
    const drop = () => { undoStack.current = undoStack.current.filter((e) => e !== entry); };
    return { onDone: (res) => { if (res.batch == null) drop(); }, onFail: drop };
  };

  /** Set `user_verdict` and/or `rating` of a shot (null clears). Returns false when nothing changes. */
  const decide = useCallback((id, fields) => {
    const s = latest.current.get(id);
    if (!s || Object.entries(fields).every(([k, v]) => s[k] === v)) return false;
    const prev = new Map([[id, { user_verdict: s.user_verdict, rating: s.rating }]]);
    write(new Map([[id, fields]]), () => api(`/shots/${id}`, { method: 'PATCH', body: fields }), remember(prev));
    return true;
  }, [write]);

  /** Accept the suggestion for the shots of `group` that have no decision yet. Returns false when there are none. */
  const accept = useCallback((group) => {
    if (group.groupId == null) return false;
    const changes = new Map();
    const prev = new Map();
    for (const id of group.members ?? group.ids) {
      const s = latest.current.get(id);
      if (s && s.user_verdict == null && SUGGESTION[s.auto_verdict]) {
        changes.set(id, { user_verdict: SUGGESTION[s.auto_verdict] });
        prev.set(id, { user_verdict: s.user_verdict, rating: s.rating });
      }
    }
    if (changes.size === 0) return false;
    write(changes, () => api(`/groups/${eventId}/${group.groupId}/accept`, { method: 'POST', body: {} }),
      remember(prev));
    return true;
  }, [eventId, write]);

  /**
   * Accept the suggestion for the shots `ids` of the event that still have no decision (Hyväksy loput), as one
   * batch: one undo takes it all back. Returns false when none is left.
   */
  const acceptAll = useCallback((ids) => {
    const changes = new Map();
    const prev = new Map();
    for (const id of ids) {
      const s = latest.current.get(id);
      if (s && s.user_verdict == null && SUGGESTION[s.auto_verdict]) {
        changes.set(id, { user_verdict: SUGGESTION[s.auto_verdict] });
        prev.set(id, { user_verdict: s.user_verdict, rating: s.rating });
      }
    }
    if (changes.size === 0) return false;
    const body = { ids: [...changes.keys()] };
    write(changes, () => api(`/events/${eventId}/accept`, { method: 'POST', body }), remember(prev));
    return true;
  }, [eventId, write]);

  /**
   * Undo the last decision batch, on the server: it may be one made before this page was opened, or in another
   * event. Returns the ids of the shots it is known to restore (empty when only the server knows).
   */
  const undo = useCallback(() => {
    const entry = undoStack.current.pop();
    write(entry ? entry.prev : new Map(), () => api('/decisions/undo', { method: 'POST', body: {} }), {
      onDone: (res) => {
        let text = null;
        if (res.batch == null) text = 'Ei kumottavaa.';
        else if (!res.shots.some((s) => latest.current.has(s.id))) text = 'Kumottiin päätös toisesta tapahtumasta.';
        if (text) dispatch({ type: 'notice', notice: { text } });
      },
      onFail: () => { if (entry) undoStack.current.push(entry); },
      failText: 'Kumoaminen epäonnistui',
    });
    return entry ? [...entry.prev.keys()] : [];
  }, [write]);

  /** Show a passing message, or clear it with null. */
  const notify = useCallback((text) => dispatch({ type: 'notice', notice: text == null ? null : { text } }), []);
  const dismiss = useCallback(() => dispatch({ type: 'dismiss' }), []);
  /** Resolves once every decision made so far has been stored or refused. */
  const settled = useCallback(() => chain.current, []);

  return {
    data: ours ? state.data : null, groups: ours ? state.groups : [], shots,
    error: state.error?.eventId === eventId ? state.error.message : null,
    notice: state.notice, failure: state.failure, decide, accept, acceptAll, undo, notify, dismiss, settled,
  };
}
