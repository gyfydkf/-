const mentionToken = /(?<![A-Za-z0-9_.%+@-])@([A-Za-z0-9_]{3,24})(?![A-Za-z0-9_])/g;
let mentionNotice = null;
let dismissedMentionId = 0;
let pendingMentionJump = null;

function ownMentions(message) {
  if (message.room !== 'lobby' || message.is_agent || message.sender === 'Agent' || message.attachment ||
      message.sender === state.name || !state.name || state.name.toLowerCase() === 'agent') return [];
  return Array.from(message.text.matchAll(mentionToken)).filter(match => match[1] === state.name);
}

function renderMentionText(target, message) {
  let offset = 0;
  for (const match of ownMentions(message)) {
    const mark = document.createElement('mark');
    mark.className = 'message-mention';
    mark.textContent = match[0];
    target.append(message.text.slice(offset, match.index), mark);
    offset = match.index + match[0].length;
  }
  target.append(message.text.slice(offset));
}

function showMentionNotice(message) {
  if (message.id <= Math.max(dismissedMentionId, mentionNotice?.id || 0) || !ownMentions(message).length) return;
  mentionNotice = message;
  const button = $('mention-notice');
  $('mention-notice-text').textContent = message.sender + ' 在大厅 @ 了你';
  button.hidden = false;
}

function clearMentionNotice(through = Infinity) {
  if (mentionNotice && mentionNotice.id <= through) {
    mentionNotice = null;
    $('mention-notice').hidden = true;
  }
  if (pendingMentionJump && pendingMentionJump <= through) pendingMentionJump = null;
}

function resetMentionNotice() {
  clearMentionNotice();
  dismissedMentionId = 0;
}

function jumpPendingMention() {
  if (!pendingMentionJump || state.room !== 'lobby' || !state.view?.ready) return;
  const id = pendingMentionJump;
  pendingMentionJump = null;
  showSource(id);
}

$('mention-notice').onclick = () => {
  if (!mentionNotice) return;
  const id = mentionNotice.id;
  dismissedMentionId = Math.max(dismissedMentionId, id);
  clearMentionNotice(id);
  pendingMentionJump = id;
  if (state.room !== 'lobby') selectRoom('lobby');
  else jumpPendingMention();
};

const mentionMenu = $('mention-menu');
let mentionChoices = [];
let activeMentionIndex = 0;
let composing = false;

function currentMention() {
  const {value, selectionStart: caret, selectionEnd} = messageInput;
  if (caret !== selectionEnd) return null;
  const match = /(?:^|[^\w.%+@＠-])[@＠](\w*)$/.exec(value.slice(0, caret));
  if (!match) return null;

  const suffix = /^\w*/.exec(value.slice(caret))[0];
  return {
    start: caret - match[1].length - 1,
    end: caret + suffix.length,
    query: (match[1] + suffix).toLowerCase(),
  };
}

function setMentionOpen(open) {
  mentionMenu.hidden = !open;
  messageInput.setAttribute('aria-expanded', String(open));
  if (!open) messageInput.removeAttribute('aria-activedescendant');
}

function setActiveMention(index, scroll = false) {
  activeMentionIndex = (index + mentionChoices.length) % mentionChoices.length;
  for (const [i, option] of Array.from(mentionMenu.children).entries()) {
    option.setAttribute('aria-selected', String(i === activeMentionIndex));
  }
  const option = mentionMenu.children[activeMentionIndex];
  messageInput.setAttribute('aria-activedescendant', option.id);
  if (scroll) option.scrollIntoView({block: 'nearest'});
}

function mentionReplacement(name, end) {
  return '@' + name + (/\s/.test(messageInput.value.charAt(end)) ? '' : ' ');
}

function refreshMention() {
  const match = currentMention();
  if (composing || document.activeElement !== messageInput || !match) {
    setMentionOpen(false);
    return;
  }
  const names = state.room === 'lobby' ? ['Agent', ...state.mentionNames] : ['Agent'];
  const lastActive = mentionMenu.hidden ? undefined : mentionChoices[activeMentionIndex];
  mentionChoices = names.filter(name =>
    name.toLowerCase().startsWith(match.query) &&
    messageInput.value.length - (match.end - match.start) +
      mentionReplacement(name, match.end).length <= messageInput.maxLength
  ).slice(0, 8);
  if (!mentionChoices.length) {
    setMentionOpen(false);
    return;
  }

  mentionMenu.replaceChildren(...mentionChoices.map(name => {
    const option = document.createElement('div');
    option.id = name === 'Agent' ? 'mention-agent' : 'mention-user-' + name;
    option.className = 'mention-option';
    option.setAttribute('role', 'option');
    const icon = document.createElement('span');
    icon.className = 'mention-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = name === 'Agent' ? '✦' : name[0].toUpperCase();
    const label = document.createElement('span');
    label.textContent = '@' + name;
    option.append(icon, label);
    if (name !== 'Agent') {
      const status = document.createElement('small');
      status.className = 'mention-status';
      status.textContent = state.online.includes(name) ? '在线' : '离线';
      option.append(status);
    }
    option.addEventListener('pointerdown', event => event.preventDefault());
    option.addEventListener('click', () => selectMention(name));
    return option;
  }));
  setMentionOpen(true);
  setActiveMention(Math.max(0, mentionChoices.indexOf(lastActive)));
}

function selectMention(name) {
  const match = currentMention();
  setMentionOpen(false);
  if (!match || !name) return;
  const {start, end} = match;
  messageInput.setRangeText(mentionReplacement(name, end), start, end);
  const caret = start + name.length + 2;
  messageInput.focus();
  messageInput.setSelectionRange(caret, caret);
}

messageInput.addEventListener('input', refreshMention);
messageInput.addEventListener('click', refreshMention);
messageInput.addEventListener('keyup', event => {
  if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) refreshMention();
});
messageInput.addEventListener('blur', () => setMentionOpen(false));
messageInput.addEventListener('compositionstart', () => {
  composing = true;
  setMentionOpen(false);
});
messageInput.addEventListener('compositionend', () => {
  composing = false;
  refreshMention();
});
messageInput.addEventListener('keydown', event => {
  if (composing || event.isComposing || mentionMenu.hidden) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    setMentionOpen(false);
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    setActiveMention(activeMentionIndex + (event.key === 'ArrowDown' ? 1 : -1), true);
  } else if (event.key === 'Enter' || (event.key === 'Tab' && !event.shiftKey)) {
    event.preventDefault();
    selectMention(mentionChoices[activeMentionIndex]);
  }
});
