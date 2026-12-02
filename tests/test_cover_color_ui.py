"""Exercise the Cover Color browser against the Discover template and album targets."""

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
  attrs = {};
  hidden = true;
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attrs[name] = value; }
  addEventListener(event, handler) { this[event] = handler; }
}

const read = path => fs.readFileSync(path, 'utf8');
const html = read('app/templates/index.html');
const page = html.match(/<section id="coverColor"[\s\S]+?<\/section>/)[0];
const app = read('static/app.js');
const swatches = [...page.matchAll(/<button type="button" data-color="([0-9a-f]{6})" aria-pressed="false"><span[^>]*><\/span>([^<]+)<\/button>/g)]
  .map(([, color, name]) => Object.assign(new Element(), {dataset: {color}, textContent: name}));
const elements = Object.fromEntries([...page.matchAll(/id="([^"]+)"/g)].map(([, id]) => [id, new Element()]));
const results = elements.coverColorResults;
const status = elements.coverColorStatus;
const reload = elements.coverColorReload;
const requests = [];
let fetchColors;
elements.coverColorSwatches.querySelectorAll = () => swatches;
const context = vm.createContext({
  $: id => elements[id], URLSearchParams,
  document: {createElement: () => new Element()},
  setStatus: (el, text, kind) => Object.assign(el, {text, kind}),
  addTextElement(parent, tag, className, text) {
    const child = Object.assign(new Element(), {tag, className, text});
    parent.append(child);
    return child;
  },
  buildArtwork: url => Object.assign(new Element(), {url}),
  buildInlineLink: (text, target) => ({text, target}),
  albumReleaseGroupId: item => item.release_group_mbid || item.mbid || null,
  requestJSON(url) { requests.push(url); return fetchColors(); },
  pluralize: (count, singular, plural) => count + ' ' + (count === 1 ? singular : plural),
});
const block = (start, end) => app.slice(app.indexOf(start), app.indexOf(end));
vm.runInContext(block('function albumRouteKey', '// ---- Links from cards and rows') +
  block('const HASH_FIELDS', 'function focusRadioHeard') + read('static/cover-color.js'), context);

const base = {artist: 'The Artist', artist_key: 'artist', album: 'Remote Album',
  album_key: 'remote album', cover_url: 'https://coverartarchive.org/release/release-id/front-250',
  release_mbid: 'release-id', owned: false, album_id: null};
const link = card => card.children[1].children[0];
(async () => {
  assert.equal(requests.length, 0);
  assert.ok(swatches.length > 1);
  assert.equal(new Set(swatches.map(button => button.textContent)).size, swatches.length);
  assert.match(html, /class="nav-overflow" data-page="coverColor"/);
  assert.match(html, /href="#coverColor" data-lr-page="coverColor"/);
  assert.match(page, /id="coverColorStatus"[^>]*role="status"/);
  const red = swatches.find(button => button.textContent === 'Red');
  const blue = swatches.find(button => button.textContent === 'Blue');
  let resolveRed;
  fetchColors = () => new Promise(resolve => { resolveRed = resolve; });
  const oldRequest = red.click();
  assert.equal(status.kind, 'loading');
  assert.equal(red.attrs['aria-pressed'], 'true');
  fetchColors = async () => ({state: 'ready', items: [
    {...base, owned: true, album_id: 'local-id', album: 'Owned Album', album_key: 'owned album', cover_url: null},
    base,
    {...base, owned: null, cover_url: null, album: '<Unknown Album>'},
  ]});
  await blue.click();
  assert.equal(red.attrs['aria-pressed'], 'false');
  assert.equal(blue.attrs['aria-pressed'], 'true');
  assert.equal(reload.hidden, false);
  assert.equal(requests.at(-1), '/api/discovery/cover-color?color=3b82f6');
  resolveRed({state: 'empty', items: []});
  await oldRequest;
  assert.equal(status.text, '3 matching covers');
  const [owned, remote, unknown] = results.children;
  const ownedRoute = context.decodeLibraryHash(context.encodeLibraryHash(link(owned).target));
  const remoteRoute = context.decodeLibraryHash(context.encodeLibraryHash(link(remote).target));
  assert.equal(ownedRoute.key, 'artist/owned album');
  assert.equal(ownedRoute.id, 'local-id');
  assert.equal(owned.children[0].url, '/api/owned/artwork/local-id');
  assert.equal(remoteRoute.key, 'artist/remote album');
  assert.equal(remoteRoute.id, null);
  assert.equal(remoteRoute.name, 'Remote Album');
  assert.equal(remoteRoute.artist, 'The Artist');
  assert.equal(remoteRoute.mbid, null);
  assert.equal(remote.children[0].url, base.cover_url);
  assert.equal(link(unknown).text, '<Unknown Album>');
  assert.equal(unknown.children[0].children[0].textContent, 'Cover unavailable');
  assert.equal(unknown.children.length, 3);

  for (const [state, kind, message] of [
    ['empty', 'empty', /No covers/],
    ['unconfigured', 'empty', /ListenBrainz username and token/],
    ['unavailable', 'error', /retry/],
  ]) {
    fetchColors = async () => ({state, items: []});
    await reload.click();
    assert.equal(requests.at(-1), '/api/discovery/cover-color?color=3b82f6');
    assert.equal(status.kind, kind);
    assert.match(status.text, message);
    assert.equal(results.children.length, 0);
  }
  fetchColors = async () => { throw new Error('offline'); };
  await reload.click();
  assert.equal(status.kind, 'error');
  fetchColors = async () => ({state: 'ready', items: [base]});
  await reload.click();
  assert.equal(results.children.length, 1);
  assert.equal(status.kind, 'success');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed for Cover Color UI verification")
def test_cover_color_swatches_results_and_album_routes():
    result = subprocess.run(
        ["node", "-e", RUNNER], cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
