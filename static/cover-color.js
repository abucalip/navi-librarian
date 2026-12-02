(() => {
  const swatches = [...$('coverColorSwatches').querySelectorAll('button')];
  const results = $('coverColorResults');
  const status = $('coverColorStatus');
  const reload = $('coverColorReload');
  let selected;
  let requestId = 0;

  function buildCard(item) {
    const target = albumTarget({
      owned: item.owned === true, id: item.album_id,
      key: item.artist_key + '/' + item.album_key, artist: item.artist, name: item.album,
      artwork_url: item.owned === true ? null : item.cover_url,
    });
    target.returnPage = 'coverColor';
    const card = document.createElement('li');
    const artwork = buildArtwork(item.cover_url || target.artworkUrl, 'owned-album-art');
    const placeholder = document.createElement('span');
    placeholder.setAttribute('aria-hidden', 'true');
    placeholder.textContent = 'Cover unavailable';
    artwork.prepend(placeholder);
    card.append(artwork);
    addTextElement(card, 'h3', '', '').append(buildInlineLink(item.album, target));
    addTextElement(card, 'p', 'muted', item.artist);
    if (item.owned === true) addTextElement(card, 'p', 'owned-album-year', 'In your library');
    if (item.owned === false) addTextElement(card, 'p', 'owned-album-year', 'Outside your library');
    return card;
  }

  async function load() {
    const id = ++requestId;
    results.replaceChildren();
    setStatus(status, `Finding ${selected.textContent.toLowerCase()} covers…`, 'loading');
    try {
      const data = await requestJSON('/api/discovery/cover-color?' + new URLSearchParams({color: selected.dataset.color}));
      if (id !== requestId) return;
      if (data.state === 'unconfigured') {
        setStatus(status, 'Add your ListenBrainz username and token in Settings, then reload results.', 'empty');
      } else if (data.state === 'unavailable') {
        setStatus(status, 'ListenBrainz cover search is unavailable. Reload results to retry.', 'error');
      } else if (!data.items.length) {
        setStatus(status, 'No covers matched this color.', 'empty');
      } else {
        results.replaceChildren(...data.items.map(buildCard));
        setStatus(status, pluralize(data.items.length, 'matching cover', 'matching covers'), 'success');
      }
    } catch {
      if (id === requestId) setStatus(status, 'Covers could not be loaded. Reload results to retry.', 'error');
    }
  }

  for (const button of swatches) {
    button.addEventListener('click', () => {
      selected?.setAttribute('aria-pressed', 'false');
      selected = button;
      selected.setAttribute('aria-pressed', 'true');
      reload.hidden = false;
      return load();
    });
  }
  reload.addEventListener('click', load);
})();
