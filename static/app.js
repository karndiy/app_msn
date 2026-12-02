/* Speak dashboard: sidebar, toasts, playback queue, live polling, composer. */
const Speak = (() => {
  const $ = (s, el = document) => el.querySelector(s);
  const app = $('#app');
  const POLL_MS = Math.max(1, +app.dataset.poll || 2) * 1000;
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch {} },
  };
  const ICONS = {
    play: '<svg class="i" viewBox="0 0 24 24"><path d="M8 5.5v13a1 1 0 0 0 1.5.9l10.4-6.5a1 1 0 0 0 0-1.8L9.5 4.6A1 1 0 0 0 8 5.5z"/></svg>',
    pause: '<svg class="i" viewBox="0 0 24 24"><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>',
    download: '<svg class="i" viewBox="0 0 24 24"><path d="M12 4v11M7 10l5 5 5-5M5 20h14"/></svg>',
    replay: '<svg class="i" viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="m10 9 5 3-5 3z"/></svg>',
    trash: '<svg class="i" viewBox="0 0 24 24"><path d="M4 7h16M9 7V4.5h6V7M6.5 7l1 13h9l1-13"/></svg>',
  };
  // Interface text: window.I18N (from the server) maps English -> current language; {name} placeholders.
  const t = (text, vars = {}) => (window.I18N?.[text] ?? text).replace(/\{(\w+)\}/g, (m, k) => (k in vars ? vars[k] : m));
  const esc = (s) => { const d = document.createElement('div'); d.textContent = s; return d.innerHTML; };

  // ---------- Sidebar ----------
  const mobile = () => matchMedia('(max-width: 760px)').matches;
  if (store.get('sidebar') === 'collapsed') app.classList.add('collapsed');
  $('#sidebarBtn').addEventListener('click', () => {
    if (mobile()) { app.classList.toggle('open'); return; }
    app.classList.toggle('collapsed');
    store.set('sidebar', app.classList.contains('collapsed') ? 'collapsed' : 'open');
  });
  $('#scrim').addEventListener('click', () => app.classList.remove('open'));
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') app.classList.remove('open'); });

  // ---------- Toasts ----------
  function dismiss(t) { t.classList.add('hide'); setTimeout(() => t.remove(), 300); }
  function toast(msg, cat = 'info', ms = 4000) {
    const t = document.createElement('div');
    t.className = `toast ${cat}`;
    t.innerHTML = `<span class="ic"></span><div>${esc(msg)}</div>`;
    t.addEventListener('click', () => dismiss(t));
    $('#toasts').append(t);
    setTimeout(() => dismiss(t), ms);
  }
  document.querySelectorAll('.toast[data-auto]').forEach((t) => {
    t.addEventListener('click', () => dismiss(t));
    setTimeout(() => dismiss(t), 4000);
  });

  // ---------- Confirm dialogs ----------
  document.addEventListener('submit', (e) => {
    const msg = e.target.dataset?.confirm;
    if (msg && !confirm(msg)) e.preventDefault();
  });

  // ---------- Auto-play toggle (per browser) ----------
  // Default off when the server speaker plays, so a browser on the Pi doesn't double the sound.
  const autoBtn = $('#autoBtn');
  let auto = store.get('autoplay') === null ? app.dataset.serverPlay !== '1' : store.get('autoplay') === '1';
  function renderAuto() {
    autoBtn.classList.toggle('on', auto);
    $('.ic-on', autoBtn).hidden = !auto;
    $('.ic-off', autoBtn).hidden = auto;
    autoBtn.title = auto ? t('Auto-play is on in this browser') : t('Auto-play is off in this browser');
  }
  autoBtn.addEventListener('click', () => {
    auto = !auto;
    store.set('autoplay', auto ? '1' : '0');
    if (auto) { player.play().catch(() => {}); toast(t('Auto-play on: new messages will play here.'), 'success'); }
    else { queue.length = 0; }
    renderAuto();
  });
  renderAuto();

  // ---------- Playback: one shared player + queue ----------
  const player = new Audio();
  const queue = [];
  let current = null;

  function setRowState(row, playing) {
    if (!row) return;
    row.classList.toggle('playing', playing);
    const btn = $('.play', row);
    if (btn) { btn.innerHTML = playing ? ICONS.pause : ICONS.play; btn.title = playing ? t('Pause') : t('Play'); }
    if (!playing) { const bar = $('.progress i', row); if (bar) bar.style.width = '0'; }
  }
  function stop() { player.pause(); setRowState(current, false); current = null; }
  function playRow(row) {
    stop();
    current = row;
    player.src = row.dataset.audio;
    setRowState(row, true);
    player.play().catch(() => {
      toast(t('The browser blocked sound. Click Auto-play in the toolbar once to allow it.'), 'error', 6000);
      stop();
      queue.length = 0;
    });
  }
  function playNext() {
    if (!current && queue.length) playRow(queue.shift());
  }
  player.addEventListener('timeupdate', () => {
    const bar = current && $('.progress i', current);
    if (bar && player.duration) bar.style.width = `${(player.currentTime / player.duration) * 100}%`;
  });
  player.addEventListener('ended', () => { stop(); playNext(); });
  player.addEventListener('error', () => { if (current) { stop(); playNext(); } });

  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.play');
    if (!btn) return;
    const row = btn.closest('.row-item');
    if (row.dataset.kind === 'video') { window.open(row.dataset.audio, '_blank', 'noopener'); return; }
    if (row === current) { stop(); return; }
    queue.length = 0;
    playRow(row);
  });

  // ---------- Live updates ----------
  let lastId = +app.dataset.lastId || 0;
  let polling = false;

  function makeRow(s) {
    const li = document.createElement('li');
    li.className = `row-item new${s.category === 'noti' ? ` alert-${s.level}` : ''}`;
    li.dataset.id = s.id;
    li.dataset.audio = s.audio_url;
    li.dataset.kind = s.kind || 'tts';
    const SRC = { api: 'API', mqtt: 'MQTT', schedule: 'Schedule', phrase: 'Phrase' };
    const LEVELS = { info: 'Info', warning: 'Warning', critical: 'Critical' };
    const link = s.local === false;   // played from a web link, no copy on the Pi
    li.innerHTML = `
      <button class="play" type="button" title="${esc(t('Play'))}" aria-label="${esc(t('Play'))}">${ICONS.play}</button>
      <div class="row-body">
        <p class="row-text">${esc(s.text)}</p>
        <div class="row-meta">
          <span class="tag ${SRC[s.source] ? s.source : 'web'}">${esc(t(SRC[s.source] || 'Web'))}</span>
          ${s.category === 'noti' ? `<span class="tag noti lvl-${esc(s.level)}">${esc(t('Alert'))} · ${esc(t(LEVELS[s.level] || s.level))}</span>` : ''}
          ${s.category === 'sms' ? `<span class="tag sms">SMS${s.sender ? ` · ${esc(s.sender)}` : ''}</span>` : ''}
          <span>${esc(s.lang_name)}${s.slow ? ` · ${esc(t('slow'))}` : ''}</span>
          <span>${esc(s.created_at.replace('T', ' '))}</span>
        </div>
        <div class="progress"><i></i></div>
      </div>
      <div class="row-actions">
        <button class="btn ghost icon sm" type="button" data-replay="${esc(s.replay_url)}" title="${esc(t('Play again on the server speaker'))}">${ICONS.replay}</button>
        <a class="btn ghost icon sm" href="${esc(s.download_url)}" title="${esc(link ? t('Open link') : t('Download MP3'))}"${link ? ' target="_blank" rel="noopener"' : ''}>${ICONS.download}</a>
        ${app.dataset.admin === '1' ? `<form method="post" action="${s.delete_url}" data-confirm="${esc(t('Delete this message?'))}">
          <input type="hidden" name="next" value="${esc(location.pathname + location.search)}">
          <button class="btn ghost icon sm danger" type="submit" title="${esc(t('Delete'))}">${ICONS.trash}</button>
        </form>` : ''}
      </div>`;
    return li;
  }
  function bump(id, by = 1) { const el = document.getElementById(id); if (el) el.textContent = +el.textContent + by; }

  function addSpeeches(items, { fromSelf = false } = {}) {
    const feed = $('#feed');
    for (const s of items) {
      if (s.id <= lastId) continue;
      lastId = s.id;
      bump('statTotal'); bump('statToday');
      if (s.source === 'api') bump('statApi');
      const isVideo = s.kind === 'video';

      let row = null;
      if (feed) {
        row = makeRow(s);
        feed.prepend(row);
        const limit = +feed.dataset.limit || 0;
        while (limit && feed.children.length > limit) feed.lastElementChild.remove();
        const empty = $('#empty'); if (empty) empty.hidden = true;
      } else if (!fromSelf && s.category !== 'noti') {
        toast(t('New message: {text}', { text: s.text.slice(0, 80) }), 'info');
      }
      if (s.category === 'noti' && !fromSelf) {   // alerts pop up on every open page
        toast(t('Alert: {text}', { text: s.text.slice(0, 120) }), s.level === 'info' ? 'info' : 'error',
              s.level === 'critical' ? 15000 : 8000);
      }
      if (auto && !isVideo) {  // videos play on the server screen; click the row to watch here
        if (!row) { row = document.createElement('li'); row.dataset.audio = s.audio_url; }
        queue.push(row);
      }
    }
    playNext();
  }

  async function poll() {
    if (polling) return;
    polling = true;
    try {
      const r = await fetch(`${app.dataset.speechesUrl}?after_id=${lastId}`);
      if (r.status === 401) { location.reload(); return; }   // logged out: go to the login page
      if (r.ok) addSpeeches(await r.json());
    } catch { /* server briefly unavailable; retry next tick */ }
    finally { polling = false; }
  }
  setInterval(poll, POLL_MS);

  // ---------- Composer ----------
  const form = $('#speakForm');
  if (form) {
    const text = $('#text'), count = $('#count');
    text.addEventListener('input', () => { count.textContent = text.value.length; });
    text.addEventListener('keydown', (e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) form.requestSubmit(); });
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = $('button[type=submit]', form);
      const label = btn.innerHTML;
      btn.disabled = true; btn.textContent = t('Generating…');
      try {
        const r = await fetch(form.action, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: text.value, lang: $('#lang').value, slow: $('#slow').checked,
                                 voice: $('#voice').value, repeat: $('#repeat').value }),
        });
        const data = await r.json();
        if (!r.ok) { toast(data.error || t('Failed'), 'error'); return; }
        text.value = ''; count.textContent = '0';
        addSpeeches([data], { fromSelf: true });
      } catch {
        toast(t('Could not reach the server.'), 'error');
      } finally {
        btn.disabled = false; btn.innerHTML = label;
      }
    });
  }

  // ---------- Play from link ----------
  const linkForm = $('#linkForm');
  if (linkForm) {
    linkForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = $('button[type=submit]', linkForm);
      btn.disabled = true;
      try {
        const r = await fetch(linkForm.action, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: $('#linkUrl').value, title: $('#linkTitle').value,
                                 repeat: $('#linkRepeat').value }),
        });
        const data = await r.json();
        if (!r.ok) { toast(data.error || t('Failed'), 'error'); return; }
        $('#linkUrl').value = ''; $('#linkTitle').value = '';
        addSpeeches([data], { fromSelf: true });
        toast(data.message, data.played_on_server ? 'success' : 'info');
      } catch {
        toast(t('Could not reach the server.'), 'error');
      } finally {
        btn.disabled = false;
        refreshPlayer();
      }
    });
  }

  // ---------- Buttons that POST and report: phrases, run-now, replay, stop ----------
  async function post(url) {
    const r = await fetch(url, { method: 'POST' });
    let data = {};
    try { data = await r.json(); } catch {}
    return { ok: r.ok, data };
  }
  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-phrase], [data-replay], #stopBtn');
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    try {
      if (btn.dataset.phrase) {
        const { ok, data } = await post(btn.dataset.phrase);
        if (!ok) { toast(data.error || t('Failed'), 'error'); return; }
        addSpeeches([data], { fromSelf: true });
        toast(t('Speaking: {text}', { text: data.text.slice(0, 60) }), 'success');
      } else {
        const { ok, data } = await post(btn.dataset.replay || btn.dataset.url);
        toast(data.message || data.error || (ok ? t('Done') : t('Failed')), ok ? 'success' : 'error');
        if (!btn.dataset.replay) { queue.length = 0; stop(); }
      }
    } catch {
      toast(t('Could not reach the server.'), 'error');
    } finally {
      btn.disabled = false;
      refreshPlayer();
    }
  });

  // ---------- Server player state (sidebar) ----------
  const playerState = $('#playerState');
  async function refreshPlayer() {
    if (!playerState) return;
    try {
      const p = await (await fetch(playerState.dataset.url)).json();
      playerState.textContent = p.playing ? `· ${t('playing')}${p.queued ? ` (+${p.queued})` : ''}` : '';
    } catch {}
  }
  refreshPlayer();
  setInterval(refreshPlayer, Math.max(POLL_MS, 3000));

  return { toast, t, isAuto: () => auto };
})();
