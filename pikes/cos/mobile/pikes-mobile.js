/* Pikes for COS Aurora Mobile.
   The phone talks to the Pikes node on your computer through its Phone Link
   (Pikes > Phone Link on the computer shows the address and pairing code).
   Load it after apps.js:  <script src="pikes-mobile.js"></script>  */
'use strict';
(function () {
const { el, esc } = NM;
NM.ICONS.pikes = '<path d="M3 5h18v12H9l-5 4v-4H3z"/><path d="M6 15l5-7 2.5 3 1.5-2 3 6"/>';
const tb = (label, fn, cls) => el('button', { class: 'tbtn' + (cls ? ' ' + cls : ''), onclick: fn }, label);
const COL = { online: '#2aa02a', away: '#e0a000', busy: '#d02020', offline: '#9aa4ae' };
const MARK = { sending: ' …', sent: ' ✓', delivered: ' ✓✓', mailed: ' ✉', pending: ' ⌛' };
const LABEL = { online: 'Online', away: 'Away', busy: 'Busy', invisible: 'Appear Offline' };

const P = {
  base() { let b = (NM.settings.pikesHost || '').trim(); if (!b) return ''; if (!/^https?:\/\//.test(b)) b = 'http://' + b; if (!/:\d+\/?$/.test(b.replace(/\/$/, ''))) b = b.replace(/\/$/, '') + ':14118'; return b.replace(/\/$/, '') + '/'; },
  async api(path, body) {
    const r = await fetch(P.base() + 'api/' + path, { method: body ? 'POST' : 'GET', headers: { 'X-Pikes-Code': NM.settings.pikesCode || '', 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    let j = {}; try { j = await r.json(); } catch (e) { }
    if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status)); return j;
  },
};

NM.register({ id: 'pikes', name: 'Pikes', icon: 'pikes', c1: '#4f86cf', c2: '#1f4d93', mount(win) {
  let state = null, cur = null, seq = 0, alive = true, view = 'list', unread = {};
  const listBox = el('div', { class: 'list client', style: { flex: 1 } });
  const msgs = el('div', { class: 'msgs' });
  const typing = el('div', { style: { fontSize: '12px', color: '#678', padding: '2px 10px', fontStyle: 'italic', minHeight: '16px' } });
  const ta = el('textarea', { class: 'field', placeholder: 'Type a message', enterkeyhint: 'send', rows: 1 });
  const chat = el('div', { class: 'chat hidden', style: { flex: 1, height: 'auto', minHeight: 0 } }, msgs, typing,
    el('div', { class: 'send' }, tb('!', () => nudge()), ta, tb('Send', () => send(), 'primary')));
  const statusBtn = tb('Online', () => pickStatus());
  win.client.style.display = 'flex'; win.client.style.flexDirection = 'column';
  win.client.append(el('div', { class: 'toolbar' }, statusBtn, tb('+ Buddy', () => addBuddy()), tb('⚙', () => setup())), listBox, chat);

  const setup = async () => {
    const h = await NM.prompt('Pikes Phone Link', 'Your computer\'s address (shown in Pikes > Phone Link), e.g. 192.168.1.20 or a tailnet IP', NM.settings.pikesHost || '');
    if (h === null || h === undefined) return; NM.set('pikesHost', h.trim());
    const c = await NM.prompt('Pikes Phone Link', 'Pairing code', NM.settings.pikesCode || '');
    if (c) NM.set('pikesCode', c.trim().toUpperCase());
    seq = 0; load();
  };
  const dot = s => `<span style="display:inline-block;width:11px;height:11px;border-radius:50%;background:${COL[s] || COL.offline};box-shadow:inset 0 0 0 1px rgba(0,0,0,.35)"></span>`;
  const drawList = () => {
    listBox.innerHTML = '';
    if (!state) return;
    statusBtn.textContent = '● ' + (LABEL[state.me.status] || 'Online');
    statusBtn.style.color = COL[state.me.status] || COL.offline;
    let g = null;
    for (const b of state.buddies) {
      if (b.group !== g) { g = b.group; listBox.append(el('div', { class: 'section' }, g.toUpperCase())); }
      const row = el('div', { class: 'row' });
      row.innerHTML = `<div class="ri">${dot(b.status)}</div><div class="rt">${esc(b.name)}<div style="font-size:12px;color:#789">${esc(b.msg || b.status)}</div></div>` +
        (unread[b.id] ? `<span style="background:#c0302a;color:#fff;border-radius:10px;padding:1px 7px;font-size:12px">${unread[b.id]}</span>` : '<span class="chev">›</span>');
      row.onclick = () => openChat(b.id, b.name);
      listBox.append(row);
    }
    if (!state.buddies.length) listBox.append(el('div', { class: 'empty' }, 'No buddies yet. Tap + Buddy and type their Pike ID.'));
    listBox.append(el('div', { class: 'empty', style: { fontSize: '12px' } }, 'You are ' + state.me.name + ' · ' + state.me.id));
  };
  const add = e => {
    const d = el('div', { class: 'msg' + (e.dir === 'out' ? ' me' : ''), id: 'pk' + e.mid });
    if (e.dir === 'sys') { d.className = 'empty'; d.style.padding = '4px'; d.textContent = e.text; msgs.append(d); return; }
    d.innerHTML = (e.from && e.dir === 'in' ? `<b>${esc(e.name || '')}</b> ` : '') + esc(e.text) + `<span class="when">${NM.fmtTime(new Date(e.ts * 1000))}<b class="st">${e.dir === 'out' ? (MARK[e.state] || '') : ''}</b></span>`;
    msgs.append(d);
  };
  const openChat = async (id, name) => {
    cur = id; unread[id] = 0; view = 'chat'; listBox.classList.add('hidden'); chat.classList.remove('hidden');
    win.setTitle(name || 'Pikes'); msgs.innerHTML = '';
    try { const j = await P.api('history?id=' + encodeURIComponent(id)); j.entries.forEach(add); win.setTitle(j.name); msgs.scrollTop = msgs.scrollHeight; }
    catch (e) { msgs.append(el('div', { class: 'empty' }, '⚠ ' + e.message)); }
  };
  const showList = () => { view = 'list'; cur = null; chat.classList.add('hidden'); listBox.classList.remove('hidden'); win.setTitle('Pikes'); drawList(); };
  const send = async () => {
    const t = ta.value.trim(); if (!t || !cur) return; ta.value = '';
    try { await P.api('send', { to: cur, text: t }); NM.buzz(10); } catch (e) { ta.value = t; NM.toast('Not sent: ' + e.message); }
  };
  const nudge = async () => { try { const j = await P.api('nudge', { to: cur }); if (!j.ok) NM.toast('They need to be online to get a nudge.'); } catch (e) { NM.toast(e.message); } };
  const addBuddy = async () => {
    const w = await NM.prompt('Add a Buddy', 'Their Pike ID, or the address of a computer running Pikes'); if (!w) return;
    try { await P.api('add', { who: w.trim(), alias: '' }); load(); } catch (e) { NM.toast(e.message); }
  };
  const pickStatus = async () => {
    const order = ['online', 'away', 'busy', 'invisible'];
    const next = order[(order.indexOf(state ? state.me.status : 'online') + 1) % order.length];
    try { await P.api('status', { status: next }); load(); } catch (e) { NM.toast(e.message); }
  };
  const load = async () => {
    if (!P.base()) { listBox.innerHTML = ''; listBox.append(el('div', { class: 'empty' }, 'Pikes runs on your computer. Open Pikes there, choose Phone Link, then tap ⚙ here and enter the address and pairing code.')); return false; }
    try { state = await P.api('state'); seq = Math.max(seq, state.seq); if (view === 'list') drawList(); return true; }
    catch (e) { listBox.innerHTML = ''; listBox.append(el('div', { class: 'empty' }, '⚠ Could not reach Pikes at ' + P.base() + ': ' + e.message + '. Tap ⚙ to fix it.')); return false; }
  };
  const loop = async () => {
    while (alive) {
      if (!state && !(await load())) { await new Promise(r => setTimeout(r, 4000)); continue; }
      try {
        const j = await P.api('events?since=' + seq + '&wait=20'); seq = j.seq; let reload = false;
        for (const e of j.events) {
          if (e.kind === 'msg') {
            if (e.id === cur && view === 'chat') { if (!document.getElementById('pk' + e.entry.mid)) { add(e.entry); msgs.scrollTop = msgs.scrollHeight; } typing.textContent = ''; }
            else if (e.entry.dir === 'in') { unread[e.id] = (unread[e.id] || 0) + 1; NM.notify('Pikes', e.entry.text.slice(0, 80)); }
          } else if (e.kind === 'msg-state') { const s = document.querySelector('#pk' + e.mid + ' .st'); if (s) s.textContent = MARK[e.state] || ''; }
          else if (e.kind === 'typing' && e.id === cur) { typing.textContent = 'typing a message...'; setTimeout(() => typing.textContent = '', 4000); }
          else if (e.kind === 'nudge') { NM.buzz([80, 40, 80, 40, 80]); NM.toast('Nudge!'); }
          else if (e.kind === 'call' && e.state === 'ringing') NM.notify('Pikes', 'Incoming call — answer it on your computer.');
          else reload = true;
        }
        if (reload || j.events.some(e => e.kind === 'msg')) await load();
      } catch (e) { state = null; await new Promise(r => setTimeout(r, 4000)); }
    }
  };
  ta.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });
  load(); loop();
  return { close() { alive = false; }, back() { if (view === 'chat') { showList(); return true; } return false; } };
} });
})();
