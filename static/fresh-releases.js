(() => {
  const view = $('newReleasesView');
  const type = $('freshReleasesType');
  const musicBrainz = $('musicBrainzReleases');
  const panel = $('freshReleases');
  const status = $('freshReleasesStatus');
  const results = $('freshReleasesResults');
  let requestId = 0;

  function buildReleaseRow(item) {
    const owned = item.owned === true;
    const date = releaseDateParts(item.release_date);
    const target = albumTarget({
      owned, id: item.album_id, key: foldKey(item.artist) + '/' + foldKey(item.album),
      artist: item.artist, name: item.album, year: date?.year,
      release_group_mbid: item.release_group_mbid,
    });
    target.browseOnly = (item.upcoming || item.acquisition_available !== true) ? true : undefined;

    const row = document.createElement('article');
    row.className = 'ranked-row is-dated';
    const releaseDate = document.createElement('time');
    releaseDate.className = 'row-date';
    releaseDate.dateTime = item.release_date;
    if (date?.day) addTextElement(releaseDate, 'span', 'row-date-day', date.day);
    if (date) addTextElement(releaseDate, 'span', 'row-date-year', date.year);
    row.append(releaseDate);
    attachArtwork(row, item.artist, item.album, target.artworkUrl, target.mbid);

    const main = addTextElement(row, 'div', 'row-main', '');
    const heading = addTextElement(main, 'h3', '', '');
    heading.append(buildInlineLink(item.album, target));
    addTextElement(main, 'p', 'row-artist', item.artist);
    const meta = addTextElement(row, 'div', 'row-meta', '');
    addTextElement(meta, 'p', 'row-meta-line', item.primary_type + ' · ' + item.label);
    if (owned && item.upcoming) addTextElement(meta, 'p', 'row-meta-line', 'Upcoming');
    return row;
  }

  async function load() {
    const id = ++requestId;
    const showMusicBrainz = view.value === 'musicbrainz';
    musicBrainz.hidden = !showMusicBrainz;
    panel.hidden = showMusicBrainz;
    if (showMusicBrainz) return;

    results.replaceChildren();
    setStatus(status, 'Loading releases…', 'loading');
    const query = new URLSearchParams({view: view.value, count: '150'});
    if (type.value) query.set('release_type', type.value);
    try {
      const data = await requestJSON('/api/discovery/fresh-releases?' + query);
      if (id !== requestId) return;
      if (data.state === 'unconfigured') {
        setStatus(status, 'Connect ListenBrainz in Settings or choose the MusicBrainz feed.', 'empty');
      } else if (data.state === 'unavailable') {
        setStatus(status, 'ListenBrainz releases are unavailable. Reload or choose the MusicBrainz feed.', 'error');
      } else if (!data.items.length) {
        setStatus(status, view.value === 'upcoming' ? 'No upcoming releases found.' : 'No personal releases found.', 'empty');
      } else {
        results.replaceChildren(...data.items.map(buildReleaseRow));
        const count = data.items.length;
        setStatus(status, count < data.total_count ? `Showing ${count} of ${data.total_count} releases`
          : pluralize(count, 'release', 'releases'), 'success');
      }
    } catch {
      if (id !== requestId) return;
      setStatus(status, 'Releases could not be loaded. Reload or choose the MusicBrainz feed.', 'error');
    }
  }

  view.addEventListener('change', load);
  type.addEventListener('change', load);
  $('freshReleasesReload').addEventListener('click', load);
})();
