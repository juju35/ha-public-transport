// ── public-transport-mobility-card ────────────────────────────────────────────
// Bike-share stations and park-and-rides on their own, without the departures (issue #51): the banner (the network's
// bike station and P+R car park under the skyline, as many bikes and cars as there are left), then one row per
// station, bike stations first, each with its gauge — bikes and free docks, or free spaces with those of each type.
// It reads the sensors of the stations, followed with a stop or on their own (integration options).
import { TRANSPORT_ACCENT } from "./header-icon.js";
import { TRANSPORT_DEFAULTS, transportEsc, transportFill, transportIcon } from "./i18n-helpers.js";
import { transportIsNight } from "./banner-s-illustration.js";
import { TransportCard } from "./public-transport-card-2.js";

// Options of this card: the departures' ones (max_departures, time_format, alerts, nearby) do not apply.
export var TRANSPORT_MOBILITY_DEFAULTS = {
  show_title: TRANSPORT_DEFAULTS.show_title,
  show_scene: TRANSPORT_DEFAULTS.show_scene,
  animations: TRANSPORT_DEFAULTS.animations,
  show_refresh: TRANSPORT_DEFAULTS.show_refresh,
  illustration_theme: TRANSPORT_DEFAULTS.illustration_theme,
};

// The translation keys of the integration's station sensors, by kind.
export var TRANSPORT_MOBILITY_KEYS = { bike_station: 'bike', park_ride: 'park' };

// Its own styles, after the departures' card's ones.
var TRANSPORT_MOBILITY_STYLES = `
  /* ── Bikes and P+R: the banner's picture, then a row per station. ── */
  .scene .dock { fill: #5f6b7a; }
  .scene .bk { fill: none; stroke: #e53935; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }
  .scene .bsign { fill: #e53935; } .scene .bsign-i { fill: #fff; }
  .scene .psign { fill: #1565c0; } .scene .ptext { font: 700 7.6px Roboto, sans-serif; fill: #fff; }
  .scene .cwin { fill: var(--bwin); }
  .mlist { display: flex; flex-direction: column; gap: 4px; padding: 6px 16px 10px; }
  .msec .section-title { margin: 6px 0 2px; }
  .mrow { display: grid; grid-template-columns: 32px minmax(0, 1fr) auto; align-items: center; column-gap: 12px; padding: 9px 0; cursor: pointer;
          border-bottom: 1px solid var(--divider-color, rgba(127,127,127,.15)); }
  .msec .mrow:last-child { border-bottom: none; }
  .mic { width: 32px; height: 32px; border-radius: 50%; display: grid; place-items: center; color: var(--c); background: color-mix(in srgb, var(--c) 16%, transparent); }
  .mic .icon { width: 18px; height: 18px; }
  .mwhat { display: flex; flex-direction: column; gap: 5px; min-width: 0; }
  .mname { font-size: 14px; font-weight: 500; color: var(--primary-text-color); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .mtags { font-size: 12px; color: var(--secondary-text-color); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .mrow .nseg { display: flex; gap: 3px; }
  .mrow .nseg i { flex: 1; height: 5px; border-radius: 2px; background: color-mix(in srgb, var(--secondary-text-color) 22%, transparent); }
  .mrow .nseg i.bk, .mrow .nseg i.pk { background: var(--c); }
  /* A car park with room: blue, as on the departures' card. */
  .mrow.park.ok { --c: var(--tp-active); }
  .mcount { display: flex; flex-direction: column; align-items: flex-end; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .mcount b { font-size: 16px; font-weight: 600; color: var(--primary-text-color); }
  .mrow.crit .mcount b { color: var(--ink); }
  .mcount span { font-size: 12px; color: var(--secondary-text-color); }
  .mrow:focus-visible { outline: 2px solid var(--tp-accent, ${TRANSPORT_ACCENT}); outline-offset: 2px; border-radius: 6px; }
`;

// Segments of a gauge.
var TRANSPORT_MOBILITY_CELLS = 6;

export function transportNum(v) {
  return v == null || v === '' || !Number.isFinite(Number(v)) ? null : Number(v);
}

// A station from its sensor: its kind and figures (attributes), its count (state); `usable` once the sensor reads.
export function transportStation(id, st, hass) {
  var a = st?.attributes || {};
  var key = hass?.entities?.[id]?.translation_key;
  var kind = a.kind === 'park' || a.kind === 'bike' ? a.kind : TRANSPORT_MOBILITY_KEYS[key] || 'bike';
  var n = transportNum(st?.state);
  return {
    id: id,
    kind: kind,
    name: a.name || a.friendly_name || id,
    available: n,
    capacity: transportNum(a.capacity),
    docks: transportNum(a.docks),
    open: a.open !== false,
    stale: a.stale === true,
    spaces: a.spaces || {},
    st: st,
    logo: a.logo || '',
    network: a.network || '',
    usable: !!st && n != null,
  };
}

// ok, warn (running low: under 3 bikes, under 10 % of the spaces), crit (no bike, full), idle (closed, no reading).
export function transportStationLevel(m) {
  if (!m.usable || !m.open) return 'idle';
  if (m.available === 0) return 'crit';
  if (m.kind === 'bike') return m.available < 3 ? 'warn' : 'ok';
  return m.capacity && m.available / m.capacity < 0.1 ? 'warn' : 'ok';
}

// The picture: the skyline of the departures' banner, a bike station (up to three bikes at their docks, by the share
// of bikes left) and a P+R car park (its sign, up to three cars, its barrier), drawn when the card shows that kind.
export function transportMobilitySceneSvg(bikes, parks) {
  var windows = Array.from({ length: 26 }, (_, i) => `<rect x="${83 + (i * 17) % 116}" y="${22 + (i * 11) % 46}" width="2" height="2"/>`).join('');
  var both = bikes != null && parks != null;
  var bike = (x) => `<g class="bk" transform="translate(${x} 74) scale(.8)"><circle cx="0" cy="-4" r="4"/><circle cx="13" cy="-4" r="4"/>` +
    '<path d="M0 -4 L5 -11 L11 -11 L13 -4 M5 -11 L7.5 -4 L11 -11 M3.5 -13 h3 M11 -11 l-.6 -2.6 h2.4"/></g>';
  var dock = (x) => `<rect class="dock" x="${x - 1}" y="-9" width="2" height="9" rx="1"/>`;
  var station = '';
  // With both kinds: the bike station at the left (its sign, then its docks), the car park at the right.
  if (bikes != null) {
    var sx = both ? 84 : 120;
    var docks = [0, 1, 2].map((i) => dock(sx + 11 + i * 16)).join('');
    var shown = [0, 1, 2].filter((i) => i < bikes).map((i) => bike(sx + 6 + i * 16)).join('');
    station = `<g class="bstation"><g transform="translate(0 74)">${docks}</g>${shown}` +
      `<g transform="translate(${sx} 74)"><rect class="pole" x="-1" y="-30" width="2" height="30"/><rect class="bsign" x="-7" y="-36" width="14" height="12" rx="2"/>` +
      `<path class="bsign-i" transform="translate(-4.5 -34.5) scale(.38)" d="${'M5,20.5A3.5,3.5 0 0,1 1.5,17A3.5,3.5 0 0,1 5,13.5A3.5,3.5 0 0,1 8.5,17A3.5,3.5 0 0,1 5,20.5M5,12A5,5 0 0,0 0,17A5,5 0 0,0 5,22A5,5 0 0,0 10,17A5,5 0 0,0 5,12M14.8,10H19V8.2H15.8L13.86,4.93C13.57,4.43 13,4.1 12.4,4.1C11.93,4.1 11.5,4.29 11.2,4.6L7.5,8.29C7.19,8.6 7,9 7,9.5C7,10.13 7.33,10.66 7.85,10.97L11.2,13V18H13V11.5L10.75,9.85L13.07,7.5M19,20.5A3.5,3.5 0 0,1 15.5,17A3.5,3.5 0 0,1 19,13.5A3.5,3.5 0 0,1 22.5,17A3.5,3.5 0 0,1 19,20.5M19,12A5,5 0 0,0 14,17A5,5 0 0,0 19,22A5,5 0 0,0 24,17A5,5 0 0,0 19,12M16,4.8C17,4.8 17.8,4 17.8,3C17.8,2 17,1.2 16,1.2C15,1.2 14.2,2 14.2,3C14.2,4 15,4.8 16,4.8Z'}"/></g></g>`;
  }
  var park = '';
  if (parks != null) {
    var px = both ? 146 : 120;
    var car = (x, c) => `<g class="car" transform="translate(${x} 74)"><path d="M1 -5 L4 -10 H14 L18 -5 H20 V-1 H0 V-5Z" fill="${c}"/>` +
      '<rect class="cwin" x="5.5" y="-9" width="3.5" height="3"/><rect class="cwin" x="10" y="-9" width="3.5" height="3"/>' +
      '<g class="wheel"><circle cx="5" cy="-1" r="2.2"/><circle cx="15.5" cy="-1" r="2.2"/></g></g>';
    var colors = ['#e0e4e8', '#78909c', '#ffb300'];
    // Two cars at most beside the bike station, three on their own.
    var cars = [0, 1, 2].filter((i) => i < Math.min(parks, both ? 2 : 3)).map((i) => car(px + 6 + i * 23, colors[i])).join('');
    park = `<g class="park"><g transform="translate(${px} 74)"><rect class="pole" x="-1" y="-30" width="2" height="30"/>` +
      '<rect class="psign" x="-11" y="-44" width="22" height="15" rx="2.5"/><text class="ptext" x="0" y="-33.2" text-anchor="middle">P+R</text></g>' +
      `${cars}</g>`;
  }
  return '<svg class="scene" viewBox="0 0 200 80" preserveAspectRatio="xMaxYMax meet" aria-hidden="true" focusable="false">' +
    '<g transform="translate(200 80) scale(1.3) translate(-200 -80)">' +
    '<g class="stars"><circle cx="110" cy="8" r=".6"/><circle cx="150" cy="5" r=".6"/><circle class="tw" cx="186" cy="10" r=".6"/></g>' +
    '<g class="far"><rect x="80" y="28" width="16" height="44"/><rect x="98" y="16" width="14" height="56"/><rect x="114" y="34" width="20" height="38"/>' +
    '<rect x="136" y="22" width="14" height="50"/><rect x="152" y="30" width="18" height="42"/><rect x="172" y="18" width="14" height="54"/><rect x="188" y="34" width="14" height="38"/></g>' +
    `<g class="lit">${windows}</g><rect class="walk" x="76" y="74" width="124" height="6"/>${station}${park}</g></svg>`;
}

// The departures' card gives it its shell, its updates, its refresh button and the fitting of its status pill.
export class TransportMobilityCard extends TransportCard {
  static getConfigElement() {
    return document.createElement('public-transport-mobility-card-editor');
  }

  static getStubConfig(hass) {
    var found = TransportMobilityCard._findEntities(hass);
    return found.length ? { entities: found } : {};
  }

  // The integration's station sensors, from the entity registry (an unavailable one keeps its translation key); the
  // hidden ones are left out.
  static _findEntities(hass) {
    var entities = hass?.entities || {};
    return Object.keys(entities)
      .filter((id) => {
        var e = entities[id];
        return e.platform === 'public_transport' && TRANSPORT_MOBILITY_KEYS[e.translation_key] && !e.hidden && hass.states?.[id];
      })
      .sort();
  }

  static _styles() {
    return TransportCard._styles() + TRANSPORT_MOBILITY_STYLES;
  }

  setConfig(config) {
    super.setConfig(Object.assign({}, TRANSPORT_MOBILITY_DEFAULTS, config || {}));
  }

  getCardSize() {
    return 2 + this._entityIds().length;
  }

  // No countdown here: redrawn on the sensors' updates only.
  _ticks() {
    return false;
  }

  _emptyText(t) {
    return t.mob_no_entity;
  }

  // Bike stations first, then the park-and-rides, each in the order given (found: by entity ID). Each keeps its
  // state object (`st`), so that the refresh button asks for the entries shown.
  _stops() {
    var all = this._entityIds().map((id) => transportStation(id, this._hass.states[id], this._hass));
    return all.filter((m) => m.kind === 'bike').concat(all.filter((m) => m.kind === 'park'));
  }

  _renderFull(stations, t) {
    return this._renderBanner(stations, t) + this._renderList(stations, t);
  }

  // The banner's state, as the departures' one: all is well (ontime), running low (late), empty / full (disrupted),
  // nothing to read (none); the pill says how many stations it concerns.
  _status(stations, t) {
    var levels = stations.map(transportStationLevel);
    var crit = levels.filter((l) => l === 'crit').length;
    var warn = levels.filter((l) => l === 'warn').length;
    if (!stations.some((m) => m.usable)) return { st: 'none', text: t.offline };
    // The network unreachable at the last update: the figures shown are those of the update before.
    if (stations.some((m) => m.stale)) return { st: 'disrupted', text: t.offline };
    if (crit) return { st: 'disrupted', text: transportFill(t.mob_out, { n: crit }) };
    if (warn) return { st: 'late', text: transportFill(t.mob_low, { n: warn }) };
    if (!levels.includes('ok')) return { st: 'none', text: t.nearby_closed };
    return { st: 'ontime', text: t.mob_ok };
  }

  // How many bikes (cars) the picture shows: 0 to 3 by what is left at the first usable station of that kind.
  static _shown(list) {
    if (!list.length) return null;
    var m = list.find((x) => x.usable && x.open);
    if (!m) return 0;
    if (!m.available) return 0;
    var cap = m.capacity || (m.kind === 'bike' && m.docks != null ? m.available + m.docks : null);
    return cap ? Math.max(1, Math.min(3, Math.round((m.available / cap) * 3))) : 3;
  }

  _renderBanner(stations, t) {
    var c = this._config;
    var bikes = stations.filter((m) => m.kind === 'bike');
    var parks = stations.filter((m) => m.kind === 'park');
    var status = this._status(stations, t);
    var illustrated = c.show_scene && c.illustration !== false;
    var scene = illustrated ? transportMobilitySceneSvg(TransportMobilityCard._shown(bikes), TransportMobilityCard._shown(parks)) : '';
    var logos = stations.map((m) => m.logo);
    var logo = logos.every((l) => l && l === logos[0]) ? logos[0] : '';
    var networks = stations.map((m) => m.network).filter(Boolean);
    var network = networks.length && networks.every((n) => n === networks[0]) ? networks[0] : '';
    var icon = `<div class="logo">${transportIcon(bikes.length ? 'bike' : 'parking')}${logo ? `<span class="net"><img src="${transportEsc(logo)}" alt=""></span>` : ''}</div>`;
    var title = c.title || (!parks.length ? t.mob_bikes_title : !bikes.length ? t.mob_parks_title : t.mob_title);
    var stats = [transportFill(t.mob_followed, { n: stations.length }), network].filter(Boolean).join(' · ');
    var pill = `<span class="hpill" title="${transportEsc(status.text)}"><span class="dot"></span><span class="t">${transportEsc(status.text)}</span></span>`;
    var tools = c.show_refresh
      ? `<button class="iconbtn refresh${this._refreshing ? ' spinning' : ''}" data-action="refresh" data-focus="refresh" title="${transportEsc(t.refresh)}" aria-label="${transportEsc(t.refresh)}">${transportIcon('refresh')}</button>`
      : '';
    var text = `<div class="trow"><div class="name">${transportEsc(title)}</div>${pill}</div><div class="stats">${transportEsc(stats)}</div>` +
      (this._refreshError ? `<div class="stats error">${transportEsc(this._refreshError)}</div>` : '');
    return `<div class="banner mob${transportIsNight(this._hass, c) ? ' night' : ''}${scene ? '' : ' plain'} st-${status.st}" style="--tw:${tools ? 37 : 9}px">` +
      `${scene ? '<div class="ground g-road"></div>' : ''}${scene}<div class="htext">${icon}<div class="titles">${text}</div></div>` +
      `${tools ? `<div class="tools">${tools}</div>` : ''}</div>`;
  }

  _gauge(value, cap, cls) {
    var filled = value != null && cap ? Math.round((Math.min(value, cap) / cap) * TRANSPORT_MOBILITY_CELLS) : 0;
    return `<span class="nseg">${Array.from({ length: TRANSPORT_MOBILITY_CELLS }, (_, i) => `<i class="${i < filled ? cls : ''}"></i>`).join('')}</span>`;
  }

  // One row per station: its round icon in the colour of its level, its name and gauge, its count at the right.
  _row(m, t) {
    var level = transportStationLevel(m);
    var bike = m.kind === 'bike';
    var cap = m.capacity || (bike && m.available != null && m.docks != null ? m.available + m.docks : null);
    var count;
    var sub;
    if (!m.usable) {
      count = '—';
      sub = '';
    } else if (!m.open) {
      count = t.nearby_closed;
      sub = '';
    } else if (bike) {
      count = String(m.available);
      sub = m.docks != null ? transportFill(t.mob_docks, { n: m.docks }) : '';
    } else {
      count = m.available === 0 ? t.mob_full : String(m.available);
      sub = cap ? `/ ${cap}` : '';
    }
    var tags = bike ? '' : ['pmr', 'ev', 'carpool'].filter((k) => transportNum(m.spaces[k]) != null)
      .map((k) => `${t[`nearby_${k}`]} ${transportNum(m.spaces[k])}`).join(' · ');
    var name = bike ? m.name : `P+R ${m.name}`;
    var label = `${name}: ${count}${sub ? ` ${sub}` : ''}`;
    return `<div class="mrow ${m.kind} ${level}" role="button" tabindex="0" data-action="more" data-entity="${transportEsc(m.id)}" title="${transportEsc(label)}">` +
      `<span class="mic">${transportIcon(bike ? 'bike' : 'parking')}</span>` +
      `<span class="mwhat"><span class="mname">${transportEsc(name)}</span>${m.usable && m.open ? this._gauge(m.available, cap, bike ? 'bk' : 'pk') : ''}` +
      `${tags && m.usable && m.open ? `<span class="mtags">${transportEsc(tags)}</span>` : ''}</span>` +
      `<span class="mcount"><b>${transportEsc(count)}</b>${sub ? `<span>${transportEsc(sub)}</span>` : ''}</span></div>`;
  }

  _renderList(stations, t) {
    var bikes = stations.filter((m) => m.kind === 'bike');
    var parks = stations.filter((m) => m.kind === 'park');
    // A section title only when both kinds show: with one, the banner's title already says it.
    var titled = bikes.length && parks.length;
    var section = (list, title, icon) => (list.length
      ? `<div class="msec">${titled ? `<div class="section-title">${transportIcon(icon)}<span>${transportEsc(title)}</span></div>` : ''}${list.map((m) => this._row(m, t)).join('')}</div>`
      : '');
    return `<div class="mlist">${section(bikes, t.mob_bikes_title, 'bike')}${section(parks, t.mob_parks_title, 'parking')}</div>`;
  }

  _onClick(ev) {
    var el = ev.target.closest?.('[data-action]');
    if (el?.getAttribute('data-action') !== 'more') return super._onClick(ev);
    this.dispatchEvent(new CustomEvent('hass-more-info', { detail: { entityId: el.getAttribute('data-entity') }, bubbles: true, composed: true }));
  }
}
