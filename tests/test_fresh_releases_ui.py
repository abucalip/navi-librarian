"""Exercise the Fresh Releases view with a stub DOM and provider response."""

from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNNER = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class Element {
  children = [];
  value = '';
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(event, fn) { this[event] = fn; }
}
const html = fs.readFileSync('app/templates/index.html', 'utf8');
const app = fs.readFileSync('static/app.js', 'utf8');
const page = html.slice(html.indexOf('<section id="newReleases"'), html.indexOf('<section id="personalDiscoveries"'));
const elements = Object.fromEntries([...page.matchAll(/id="([^"]+)"/g)].map(([, id]) => [id, new Element()]));
const view = elements.newReleasesView;
const type = elements.freshReleasesType;
const panel = elements.freshReleases;
const musicBrainz = elements.musicBrainzReleases;
const status = elements.freshReleasesStatus;
const results = elements.freshReleasesResults;
const calls = [];
let fetchReleases;
const context = {
  $: id => elements[id], URLSearchParams,
  document: {createElement: () => new Element()},
  setStatus: (el, text, kind) => Object.assign(el, {text, kind}),
  addTextElement(parent, tag, className, text) {
    const child = Object.assign(new Element(), {tag, className, text});
    parent.append(child);
    return child;
  },
  attachArtwork: (row, _artist, _album, url) => row.append({url}),
  buildInlineLink: (text, target) => ({text, target}),
  albumReleaseGroupId: item => item.release_group_mbid,
  requestJSON(url) { calls.push(url); return fetchReleases(); },
  pluralize: (count, singular, plural) => count + ' ' + (count === 1 ? singular : plural),
};
const block = (start, end) => app.slice(app.indexOf(start), app.indexOf(end));
vm.createContext(context);
vm.runInContext(block('const monthAbbreviations', '// The leading column') +
  block('function albumRouteKey', 'function namedArtistTarget') +
  block('const HASH_FIELDS', 'function focusRadioHeard') +
  fs.readFileSync('static/fresh-releases.js', 'utf8'), context);

const base = {artist: 'Artist', album: '<Title>', release_group_mbid: 'rg1',
  release_date: '2027-03', primary_type: 'EP', upcoming: true, owned: false,
  label: 'Upcoming', acquisition_available: false};
const link = row => row.children[2].children[0].children[0];
(async () => {
  assert.match(page, /value="musicbrainz" selected/);
  assert.match(page, /id="freshReleases" hidden/);
  view.value = 'musicbrainz';
  await view.change();
  assert.equal(calls.length, 0);
  assert.equal(musicBrainz.hidden, false);
  view.value = 'personal';
  fetchReleases = async () => ({state: 'ready', total_count: 3, items: [
    {...base, label: 'Owned', owned: true, album_id: 'local-id'},
    base,
    {...base, label: 'Out now', upcoming: false, acquisition_available: true},
  ]});
  await view.change();
  assert.match(calls.at(-1), /\/fresh-releases\?view=personal&count=150$/);
  assert.equal(panel.hidden, false);
  assert.equal(musicBrainz.hidden, true);
  const [owned, upcoming, released] = results.children;
  assert.equal(link(owned).target.id, 'local-id');
  assert.equal(owned.children[1].url, '/api/owned/artwork/local-id');
  assert.equal(owned.children[3].children[0].text, 'EP · Owned');
  assert.equal(link(upcoming).text, '<Title>');
  assert.equal(link(upcoming).target.id, null);
  assert.equal(link(upcoming).target.mbid, 'rg1');
  assert.equal(upcoming.children[0].dateTime, '2027-03');
  assert.equal(upcoming.children[0].children[0].text, 'Mar');
  assert.equal(upcoming.children[3].children[0].text, 'EP · Upcoming');
  assert.equal(link(released).target.browseOnly, undefined);
  for (const row of [owned, upcoming]) {
    const restored = context.decodeLibraryHash(context.encodeLibraryHash(link(row).target));
    assert.equal(restored.browseOnly, true);
    assert.equal(restored.id, link(row).target.id);
  }

  view.value = 'upcoming';
  type.value = 'Single';
  let resolvePrevious;
  fetchReleases = () => new Promise(resolve => { resolvePrevious = resolve; });
  const previous = type.change();
  assert.match(calls.at(-1), /view=upcoming&count=150&release_type=Single$/);
  assert.equal(status.kind, 'loading');
  type.value = 'Album';
  fetchReleases = async () => ({state: 'empty', items: []});
  await type.change();
  resolvePrevious({state: 'ready', total_count: 1, items: [base]});
  await previous;
  assert.equal(results.children.length, 0);
  assert.match(status.text, /No upcoming releases/);

  for (const state of ['unconfigured', 'unavailable']) {
    fetchReleases = async () => ({state, items: []});
    await elements.freshReleasesReload.click();
    assert.match(status.text, /MusicBrainz/);
  }
  fetchReleases = async () => { throw new Error('offline'); };
  await elements.freshReleasesReload.click();
  assert.equal(status.kind, 'error');
  view.value = 'musicbrainz';
  await view.change();
  assert.equal(panel.hidden, true);
  assert.equal(musicBrainz.hidden, false);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed for Fresh Releases UI verification")
def test_fresh_release_views_and_album_routes():
    result = subprocess.run(
        ["node", "-e", RUNNER], cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
