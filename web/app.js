const $ = id => document.getElementById(id);
if (location.protocol === 'file:') {
  document.addEventListener('DOMContentLoaded', () => {
    $('auth-error').textContent = '请双击项目文件夹中的「启动网页版.bat」，再从浏览器打开 http://127.0.0.1:8766/';
    $('auth-form').querySelectorAll('button,input').forEach(el => el.disabled = true);
    $('register').closest('.auth-switch').classList.add('hidden');
  });
}
const state = {
  token: '', name: '', room: 'lobby', peer: null, active: false,
  history: new Map(), seen: new Set(), clearedThrough: new Map(), agentHistory: new Map(),
  conversations: new Map(), online: [], mentionNames: [], visit: 0, view: null, conversationTimer: undefined,
};
const agentNote = $('agent-messages').firstElementChild;

function conversationKey(room, peer) {
  return room === 'lobby' ? 'lobby' : 'dm:' + peer;
}

function key() {
  return conversationKey(state.room, state.peer);
}

function toast(message){ const el=$('toast'); el.textContent=message; el.style.display='block'; clearTimeout(toast.timer); toast.timer=setTimeout(()=>el.style.display='none',3200); }
async function api(path, data){ const res=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-Session':state.token},body:JSON.stringify(data)}); const body=await res.json(); if(!res.ok) throw Error(body.error||'请求失败'); return body; }

function applyHistoryCutoff(scope, cutoff) {
  if (cutoff <= (state.clearedThrough.get(scope) || 0)) return;
  state.clearedThrough.set(scope, cutoff);
  if (scope === 'lobby') clearMentionNotice(cutoff);
  const rows = state.history.get(scope) || [];
  state.history.set(scope, rows.filter(message => {
    if (message.id > cutoff) return true;
    state.seen.delete(message.id);
    if (message.attachment) forgetAttachmentPreview(message.id);
    return false;
  }));
}

function addMessage(message) {
  const peer = message.sender === state.name ? message.target : message.sender;
  const scope = conversationKey(message.room, peer);
  if (state.seen.has(message.id) || message.id <= (state.clearedThrough.get(scope) || 0)) return;
  state.seen.add(message.id);
  if (!state.history.has(scope)) state.history.set(scope, []);
  state.history.get(scope).push(message);
  return scope;
}

function renderMessages(position = 'auto') {
  const host = $('messages');
  const previousTop = host.scrollTop;
  const atEnd = nearChatEnd();
  const rows = state.history.get(key()) || [];
  if (!rows.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.innerHTML = '<b>✦</b>还没有消息，发一句话开始聊天吧';
    host.replaceChildren(empty);
    watchAttachmentPreviews(host);
    return;
  }
  const fragment = document.createDocumentFragment();
  rows.sort((a, b) => a.id - b.id);
  for (const message of rows) {
    if (message.id === state.view?.firstUnread) {
      const divider = document.createElement('div');
      divider.className = 'unread-divider';
      divider.textContent = '从这里开始未读';
      fragment.append(divider);
    }
    const isAgent = message.is_agent || (message.room === 'lobby' && message.sender === 'Agent');
    const author = isAgent ? 'Agent' : message.sender;
    const row = document.createElement('div');
    row.className = 'bubble-row' + (!isAgent && author === state.name ? ' mine' : '');
    row.dataset.messageId = message.id;
    row.classList.toggle('source-highlight', message.id === state.view?.highlightedId);
    const avatar = document.createElement('div');
    avatar.className = 'bubble-avatar';
    avatar.textContent = isAgent ? '✦' : author[0].toUpperCase();
    const content = document.createElement('div');
    const meta = document.createElement('div');
    meta.className = 'bubble-meta';
    const time = new Date(message.time).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit'});
    meta.textContent = (message.summary_sources ? 'Agent 定时总结' : author) + ' · ' + time;
    const bubble = document.createElement('div');
    bubble.className = 'bubble';
    const sources = message.summary_sources ? JSON.parse(message.summary_sources) : [];
    const linked = new Set();
    const references = sources.length ? {
      ids: new Set(sources),
      link: id => {
        linked.add(id);
        return sourceButton(id);
      },
    } : undefined;
    if (message.attachment) renderAttachment(bubble, message);
    else if (isAgent) renderAgentMarkdown(bubble, message.text, references);
    else renderMentionText(bubble, message);
    content.append(meta, bubble);
    const remaining = sources.filter(id => !linked.has(id));
    if (remaining.length) content.append(summaryReferences(remaining));
    row.append(avatar, content);
    fragment.append(row);
  }
  host.replaceChildren(fragment);
  watchAttachmentPreviews(host);
  if (position === 'unread') revealMessage(state.view.firstUnread);
  else if (position === 'end' || (position === 'auto' && atEnd)) host.scrollTop = host.scrollHeight;
  else host.scrollTop = previousTop;
}

function nearChatEnd() {
  const host = $('messages');
  return host.scrollHeight - host.clientHeight - host.scrollTop < 36;
}

function revealMessage(id, highlight = false) {
  const host = $('messages');
  const row = host.querySelector('[data-message-id="' + id + '"]');
  if (!row) return false;
  host.scrollTop += row.getBoundingClientRect().top - host.getBoundingClientRect().top - 24;

  if (highlight) {
    const view = state.view;
    clearTimeout(view.highlightTimer);
    host.querySelector('.source-highlight')?.classList.remove('source-highlight');
    view.highlightedId = id;
    row.classList.add('source-highlight');
    row.tabIndex = -1;
    row.focus({preventScroll: true});
    view.highlightTimer = setTimeout(() => {
      if (state.view !== view) return;
      view.highlightedId = null;
      host.querySelector('.source-highlight')?.classList.remove('source-highlight');
    }, 2400);
  }
  return true;
}

function showSource(id) {
  const view = state.view;
  view.sourceId = id;
  if (revealMessage(id, true)) return;
  api('send', {type: 'message_detail', room: state.room, peer: state.peer,
    message_id: id, request_id: 'source-' + view.id}).catch(error => toast(error.message));
}

function sourceButton(id, text = '查看消息') {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'source-link';
  button.textContent = text;
  button.title = '消息 #' + id;
  button.setAttribute('aria-label', '查看来源消息 ' + id);
  button.onclick = () => showSource(id);
  return button;
}

function summaryReferences(ids) {
  const links = document.createElement('div');
  links.className = 'summary-references';
  const label = document.createElement('span');
  label.textContent = '来源消息';
  links.append(label, ...ids.map(id => sourceButton(id, '#' + id)));
  return links;
}

function startResume() {
  const view = {id: ++state.visit, ready: false, loading: false, covered: 0,
    read: 0, ack: 0, firstUnread: null, sourceId: null};
  state.view = view;
  askResume(view);
}

function askResume(view, page = {}) {
  view.loading = true;
  api('send', {type: 'resume', room: state.room, peer: state.peer, request_id: 'resume-' + view.id, ...page})
    .catch(error => {
      view.loading = false;
      if (state.view === view) toast(error.message);
    });
}

function handleResume(obj) {
  const view = state.view;
  const scope = conversationKey(obj.room, obj.peer);
  if (!view || obj.request_id !== 'resume-' + view.id || scope !== key()) return;

  applyHistoryCutoff(scope, obj.cleared_through);
  view.read = Math.max(view.read, obj.read_through);
  for (const message of [...obj.context, ...obj.messages]) addMessage(message);
  if (obj.more) {
    askResume(view, {after_id: obj.next_id, snapshot: obj.snapshot});
    return;
  }

  const initial = !view.ready;
  if (initial) {
    for (const message of state.history.get(scope) || []) {
      if (message.id > view.read) showMentionNotice(message);
      if (message.id > view.read && (message.is_agent || message.sender !== state.name) &&
          (view.firstUnread === null || message.id < view.firstUnread)) {
        view.firstUnread = message.id;
      }
    }
  }
  view.covered = Math.max(view.covered, obj.snapshot);
  view.ready = true;
  view.loading = false;
  renderMessages(initial && view.firstUnread ? 'unread' : initial ? 'end' : 'auto');
  jumpPendingMention();
  acknowledgeViewed();
}

function acknowledgeViewed() {
  const view = state.view;
  if (!state.active || !view?.ready || view.loading || document.hidden ||
      location.pathname === '/settings' || !nearChatEnd()) return;
  const latest = (state.history.get(key()) || []).at(-1);
  if (!latest || latest.id <= Math.max(view.read, view.ack)) return;
  if (latest.id > view.covered) {
    askResume(view, {after_id: view.covered});
    return;
  }
  view.ack = latest.id;
  api('send', {type: 'mark_read', room: state.room, peer: state.peer, through_id: latest.id,
    request_id: 'read-' + view.id}).catch(() => { if (state.view === view) view.ack = view.read; });
}

function refreshConversations() {
  if (!state.active || state.conversationTimer) return;
  const token = state.token;
  state.conversationTimer = setTimeout(() => {
    state.conversationTimer = undefined;
    if (state.active && state.token === token) api('send', {type: 'conversations'}).catch(() => {});
  }, 80);
}

function selectRoom(room, peer = null) {
  if (location.pathname === '/settings') goToAppPage('/');
  setRoom(room, peer);
}

function setRoom(room, peer = null) {
  $('conversation-menu').open = false;
  state.room = room;
  state.peer = peer;
  $('room-title').textContent = room === 'lobby' ? '聊天大厅' : peer;
  $('room-subtitle').textContent = room === 'lobby' ? '所有在线成员都能看到这里的消息' : '与 ' + peer + ' 的私聊，仅你们两人可见';
  $('agent-scope').textContent = room === 'lobby' ? '当前：聊天大厅' : '当前：与 ' + peer + ' 的私聊';
  $('lobby-nav').classList.toggle('active', room === 'lobby');
  document.querySelectorAll('.user').forEach(el => el.classList.toggle('active', room === 'dm' && el.dataset.name === peer));
  messageInput.placeholder = room === 'lobby' ? '发送消息，或输入 @ 提及成员…' : '发送给 ' + peer + '，或输入 @ 提问…';
  $('compose-hint').textContent = room === 'lobby' ?
    'Enter 发送 · 输入 @ 选择成员或 Agent' : 'Enter 发送 · 输入 @ 选择 Agent';
  setMentionOpen(false);
  startResume();
  renderMessages('end');
  renderAgentEntries();
}

const inboxClock = new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'});
const inboxDate = new Intl.DateTimeFormat('zh-CN', {month: 'numeric', day: 'numeric'});

function updateInboxLine(preview, clock, conversation, fallback) {
  preview.textContent = conversation?.preview || fallback;
  preview.title = preview.textContent;
  const date = new Date(conversation?.preview_time);
  if (Number.isNaN(date.getTime())) {
    clock.textContent = '';
    clock.removeAttribute('datetime');
    return;
  }
  clock.dateTime = date.toISOString();
  const formatter = date.toDateString() === new Date().toDateString() ? inboxClock : inboxDate;
  clock.textContent = formatter.format(date);
}

function renderConversations() {
  const online = new Set(state.online);
  $('user-count').textContent = online.size + ' 在线';
  const lobby = state.conversations.get('lobby');
  updateInboxLine($('lobby-preview'), $('lobby-time'), lobby, '暂无消息');
  const lobbyCount = lobby?.unread || 0;
  const badge = $('lobby-unread');
  badge.textContent = lobbyCount > 99 ? '99+' : lobbyCount;
  badge.hidden = !lobbyCount;

  const host = $('users');
  const peers = new Set([...state.conversations.values()].filter(room => room.peer).map(room => room.peer));
  for (const name of online) peers.add(name);
  peers.delete(state.name);
  host.replaceChildren();
  for (const name of peers) {
    const conversation = state.conversations.get(conversationKey('dm', name));
    const unread = conversation?.unread || 0;
    const button = document.createElement('button');
    button.className = 'user' + (state.peer === name ? ' active' : '');
    button.dataset.name = name;
    button.setAttribute('aria-label', '与 ' + name + ' 私聊' + (unread ? '，' + unread + ' 条未读' : ''));
    button.title = name + (online.has(name) ? ' · 在线' : ' · 离线');
    const avatar = document.createElement('span');
    avatar.className = 'mini';
    avatar.textContent = name[0].toUpperCase();
    const label = document.createElement('span');
    label.className = 'name';
    label.textContent = name;
    const dot = document.createElement('span');
    dot.className = 'status' + (online.has(name) ? '' : ' offline');
    const copy = document.createElement('span');
    copy.className = 'inbox-copy';
    const snippet = document.createElement('span');
    snippet.className = 'inbox-snippet';
    const clock = document.createElement('time');
    clock.className = 'inbox-time';
    updateInboxLine(snippet, clock, conversation, '开始私聊');
    copy.append(label, snippet);
    button.append(avatar, copy, clock, dot);
    if (unread) {
      const count = document.createElement('span');
      count.className = 'unread-count';
      count.textContent = unread > 99 ? '99+' : unread;
      count.setAttribute('aria-hidden', 'true');
      button.append(count);
    }
    button.onclick = () => selectRoom('dm', name);
    host.append(button);
  }
}

function agentEntry(text, kind = 'answer', scope = key()) {
  const entry = document.createElement('div');
  entry.className = 'agent-entry ' + kind;
  if (kind === 'answer') renderAgentMarkdown(entry, text);
  else entry.textContent = text;
  if (!state.agentHistory.has(scope)) state.agentHistory.set(scope, []);
  state.agentHistory.get(scope).push(entry);
  if (scope === key()) {
    const host = $('agent-messages');
    host.append(entry);
    host.scrollTop = host.scrollHeight;
  }
}

function renderAgentEntries() {
  const host = $('agent-messages');
  host.replaceChildren(agentNote, ...(state.agentHistory.get(key()) || []));
  host.scrollTop = host.scrollHeight;
}

function authView() {
  const registration = location.pathname === '/register';
  $('auth-form').classList.toggle('hidden', registration);
  $('register-form').classList.toggle('hidden', !registration);
  document.title = registration ? '注册 · LinkRoom' : '登录 · LinkRoom';
  return $(registration ? 'register-error' : 'auth-error');
}

function showLogin(message) {
  state.active = false;
  state.token = '';
  state.name = '';
  state.history.clear();
  state.seen.clear();
  state.clearedThrough.clear();
  state.agentHistory.clear();
  state.conversations.clear();
  state.online = [];
  state.mentionNames = [];
  state.view = null;
  clearTimeout(state.conversationTimer);
  state.conversationTimer = undefined;
  closeSummaryDialog();
  resetAccountSettings();
  resetAttachments();
  resetMentionNotice();
  $('conversation-menu').open = false;
  sessionStorage.removeItem('linkroom-session');
  messageInput.value = '';
  $('agent-input').value = '';
  $('messages').replaceChildren();
  $('agent-messages').replaceChildren(agentNote);
  $('agent-panel').classList.add('hidden');
  $('robot').setAttribute('aria-expanded', 'false');
  $('users').replaceChildren();
  renderConversations();
  $('app').classList.add('hidden');
  $('login').classList.remove('hidden');
  authView().textContent = message;
}

function event(obj) {
  switch (obj.type) {
    case 'message': {
      const scope = addMessage(obj.message);
      if (scope) showMentionNotice(obj.message);
      if (scope === key() && state.view?.ready) {
        renderMessages();
        acknowledgeViewed();
      }
      if (obj.message.summary_sources) refreshSummaryDialog();
      refreshConversations();
      break;
    }
    case 'conversations':
      state.conversations = new Map(obj.conversations.map(room => [conversationKey(room.room, room.peer), room]));
      renderConversations();
      break;
    case 'resume':
      handleResume(obj);
      break;
    case 'read_marked':
      if (state.view && obj.request_id === 'read-' + state.view.id) {
        state.view.read = Math.max(state.view.read, obj.through_id);
      }
      refreshConversations();
      break;
    case 'message_detail':
      if (state.view && obj.request_id === 'source-' + state.view.id && obj.message.id === state.view.sourceId) {
        addMessage(obj.message);
        renderMessages('keep');
        revealMessage(obj.message.id, true);
      }
      break;
    case 'account_settings':
      renderAccountSettings(obj);
      break;
    case 'summary_plan':
      renderSummaryPlan(obj);
      break;
    case 'agent_reply': {
      const scope = conversationKey(obj.room, obj.peer);
      if ((obj.cleared_through || 0) >= (state.clearedThrough.get(scope) || 0)) {
        agentEntry(obj.text, 'answer', scope);
      }
      break;
    }
    case 'tool_call': {
      const peer = obj.actor === state.name ? obj.args.peer : obj.actor;
      const scope = conversationKey(obj.args.room, peer);
      if (obj.actor !== state.name || (obj.cleared_through || 0) >= (state.clearedThrough.get(scope) || 0)) {
        agentEntry('工具调用 #' + obj.id + ' · ' + obj.tool + '\n读取 ' + obj.result.count + ' 条消息', 'tool', scope);
      }
      break;
    }
    case 'users':
      state.online = obj.users;
      renderConversations();
      break;
    case 'presence':
      api('send', {type: 'list'}).catch(() => {});
      api('send', {type: 'mention_users'}).catch(() => {});
      break;
    case 'mention_users':
      state.mentionNames = obj.users;
      if (document.activeElement === messageInput) refreshMention();
      break;
    case 'history': {
      const scope = conversationKey(obj.room, obj.peer);
      applyHistoryCutoff(scope, obj.cleared_through || 0);
      for (const message of obj.messages) addMessage(message);
      if (scope === key()) renderMessages();
      break;
    }
    case 'history_cleared': {
      const scope = conversationKey(obj.room, obj.peer);
      applyHistoryCutoff(scope, obj.cleared_through);
      state.agentHistory.delete(scope);
      if (scope === key()) {
        state.view.firstUnread = null;
        renderMessages('end');
        renderAgentEntries();
      }
      refreshConversations();
      toast('该会话记录已清空');
      break;
    }
    case 'error':
      if (!summaryError(obj.request_id, obj.error) && !accountError(obj.request_id, obj.error)) toast(obj.error);
      break;
    case 'closed':
      showLogin('连接已关闭，请重新登录');
      break;
  }
}

async function poll(token) {
  let failures = 0;
  while (state.active && state.token === token) {
    try {
      const response = await fetch('/api/events', {headers: {'X-Session': token}});
      if (!state.active || state.token !== token) return;
      if (response.status === 401) {
        showLogin('会话已结束，请重新登录');
        return;
      }
      if (!response.ok) throw Error('暂时无法读取消息');
      const data = await response.json();
      if (!state.active || state.token !== token) return;
      if (failures) {
        startResume();
        refreshConversations();
        api('send', {type: 'mention_users'}).catch(() => {});
        if (accountPageOpen() && !pendingAccountRequest) withAccountRequest('account_settings');
      }
      failures = 0;
      $('connection').textContent = '● 已连接';
      for (const obj of data.events) {
        if (!state.active || state.token !== token) return;
        event(obj);
      }
    } catch (error) {
      if (!state.active || state.token !== token) return;
      failures++;
      if (state.view) state.view.ready = false;
      $('connection').textContent = '● 正在重连';
      if (failures === 1) toast('连接暂时中断，正在自动重试');
      await new Promise(resolve => setTimeout(resolve, Math.min(failures * 1000, 5000)));
    }
  }
}

function enter(name) {
  if (location.pathname !== '/' && location.pathname !== '/settings') history.replaceState(null, '', '/');
  state.name = name;
  state.active = true;
  $('my-name').textContent = name;
  $('avatar').textContent = name[0].toUpperCase();
  $('login').classList.add('hidden');
  $('app').classList.remove('hidden');
  setRoom('lobby');
  showAppPage();
  refreshConversations();
  api('send', {type: 'mention_users'}).catch(() => {});
  api('send', {type: 'list'}).catch(error => toast(error.message));
  poll(state.token);
}

async function auth(form) {
  const type = form.dataset.auth;
  const {username, password, confirmation} = form.elements;
  const notice = form.querySelector('.error');
  const submit = form.querySelector('button[type="submit"]');
  if (submit.disabled) return;
  notice.textContent = '';
  if (confirmation && confirmation.value !== password.value) {
    notice.textContent = '两次输入的密码不一致';
    confirmation.focus();
    return;
  }

  submit.disabled = true;
  try {
    const result = await api('auth', {type, name: username.value.trim(), password: password.value});
    state.token = result.token;
    sessionStorage.setItem('linkroom-session', JSON.stringify({token: result.token, name: result.name}));
    form.reset();
    enter(result.name);
  } catch (error) {
    notice.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
}

for (const form of document.querySelectorAll('.auth-form')) {
  form.addEventListener('submit', event => {
    event.preventDefault();
    auth(form);
  });
}
$('logout').onclick = async () => {
  state.active = false;
  try { await api('logout', {}); } catch {}
  showLogin('已退出登录');
};
$('lobby-nav').onclick = () => selectRoom('lobby');

const messageInput = $('message-input');
$('composer').onsubmit = async event => {
  event.preventDefault();
  const draft = messageInput.value;
  const text = draft.trim();
  if (composing || !text) return;
  try {
    await api('send', state.room === 'lobby' ? {type: 'room', text} : {type: 'dm', to: state.peer, text});
    if (messageInput.value === draft) {
      messageInput.value = '';
      setMentionOpen(false);
    }
  } catch (error) {
    toast(error.message);
  }
};
function toggleAgent(open) {
  $('agent-panel').classList.toggle('hidden', !open);
  $('robot').setAttribute('aria-expanded', String(open));
  (open ? $('agent-input') : $('robot')).focus({preventScroll: true});
}
$('robot').onclick = () => toggleAgent($('agent-panel').classList.contains('hidden'));
$('agent-close').onclick = () => toggleAgent(false);
$('agent-panel').addEventListener('keydown', event => {
  if (event.key === 'Escape' && !event.isComposing) toggleAgent(false);
});
$('agent-form').onsubmit = async event => {
  event.preventDefault();
  const input = $('agent-input');
  const draft = input.value;
  const text = draft.trim();
  if (!text) return;
  const {room, peer, token} = state;
  try {
    await api('send', {type: 'agent', room, peer, text});
    if (state.token !== token) return;
    agentEntry(text, 'mine', conversationKey(room, peer));
    if (input.value === draft) input.value = '';
  } catch (error) {
    toast(error.message);
  }
};

const clearDialog = $('clear-dialog');
$('clear-history').onclick = () => {
  $('conversation-menu').open = false;
  const title = state.room === 'lobby' ? '聊天大厅' : '与 ' + state.peer + ' 的私聊';
  $('clear-scope').textContent = '清空「' + title + '」的已有记录，仅影响当前账号。';
  clearDialog.showModal();
};
$('confirm-clear').onclick = () => {
  clearDialog.close();
  if (!state.active) return;
  api('send', {type: 'clear_history', room: state.room, peer: state.peer}).catch(error => toast(error.message));
};

const summaryDialog = $('summary-dialog');
let summaryRequest = 0;
let summaryRequestId;
let summarySaving = false;

function requestSummaryPlan(interval) {
  const updating = interval !== undefined;
  const request = 'summary-' + ++summaryRequest;
  summaryRequestId = request;
  if (updating) {
    summarySaving = true;
    $('summary-save').disabled = true;
  }
  api('send', {
    type: updating ? 'set_summary_plan' : 'summary_plan',
    room: state.room, peer: state.peer, interval_seconds: interval, request_id: request,
  }).catch(error => summaryError(request, error.message));
}

function summaryError(request, message) {
  if (!summaryDialog.open || request !== summaryRequestId) return false;
  summarySaving = false;
  $('summary-status').textContent = message;
  $('summary-save').disabled = $('summary-interval').disabled;
  return true;
}

function renderSummaryPlan(obj) {
  if (!summaryDialog.open || obj.request_id !== summaryRequestId || conversationKey(obj.room, obj.peer) !== key()) return;
  summarySaving = false;
  const plan = obj.plan;
  const editable = !plan || plan.owner === state.name;
  const field = $('summary-interval');
  const title = state.room === 'lobby' ? '聊天大厅' : '与 ' + state.peer + ' 的私聊';
  $('summary-status').textContent = plan ?
    title + ' · 由 ' + plan.owner + ' 设置 · 下次检查 ' +
      new Date(plan.next_at * 1000).toLocaleTimeString('zh-CN') : title + ' · 当前关闭';
  field.disabled = !editable;
  field.value = String(plan?.interval_seconds || 0);
  $('summary-save').disabled = !editable;
}

function refreshSummaryDialog() {
  if (summaryDialog.open && !summarySaving && !document.activeElement?.matches('#summary-form select')) {
    requestSummaryPlan();
  }
}

function closeSummaryDialog() {
  if (summaryDialog.open) summaryDialog.close();
}

$('show-summary').onclick = () => {
  $('conversation-menu').open = false;
  summarySaving = false;
  $('summary-status').textContent = '正在读取当前会话的计划…';
  $('summary-interval').disabled = true;
  $('summary-save').disabled = true;
  summaryDialog.showModal();
  requestSummaryPlan();
};
$('summary-form').onsubmit = event => {
  event.preventDefault();
  if (!$('summary-save').disabled) requestSummaryPlan(Number($('summary-interval').value));
};

async function restoreSession() {
  let saved;
  try {
    saved = JSON.parse(sessionStorage.getItem('linkroom-session') || 'null');
  } catch {
    sessionStorage.removeItem('linkroom-session');
  }
  if (!saved?.token || !saved?.name) return;
  state.token = saved.token;
  try {
    const response = await fetch('/api/events', {headers: {'X-Session': saved.token}});
    if (state.token !== saved.token) return;
    if (response.status === 401) {
      showLogin('会话已结束，请重新登录');
      return;
    }
    if (!response.ok) throw Error('暂时无法连接');
    const data = await response.json();
    if (state.token !== saved.token) return;
    enter(saved.name);
    for (const obj of data.events) {
      if (!state.active) return;
      event(obj);
    }
  } catch (error) {
    if (state.token === saved.token) {
      authView().textContent = '暂时无法连接服务，请确认启动窗口仍在运行';
    }
  }
}

const conversationMenu = $('conversation-menu');
document.addEventListener('click', event => {
  if (conversationMenu.open && !conversationMenu.contains(event.target)) conversationMenu.open = false;
});
conversationMenu.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || !conversationMenu.open) return;
  conversationMenu.open = false;
  conversationMenu.querySelector('summary').focus();
});

$('messages').addEventListener('scroll', acknowledgeViewed);
document.addEventListener('visibilitychange', acknowledgeViewed);

document.addEventListener('DOMContentLoaded', () => {
  authView();
  if (location.protocol !== 'file:') restoreSession();
});
