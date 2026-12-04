let accountProfile = null;
let accountRequest = 0;
let pendingAccountRequest;
let accountTimer;

function accountPageOpen() {
  return state.active && location.pathname === '/settings';
}

function withAccountRequest(type, fields = {}) {
  const id = 'account-' + ++accountRequest;
  pendingAccountRequest = id;
  $('account-notice').textContent = '';
  updateAccountControls();
  clearTimeout(accountTimer);
  accountTimer = setTimeout(() => accountError(id, '请求超时，请重试。'), 7000);
  api('send', {type, ...fields, request_id: id}).catch(error => accountError(id, error.message));
}

function accountError(id, message) {
  if (!accountPageOpen() || !pendingAccountRequest || id !== pendingAccountRequest) return false;
  clearTimeout(accountTimer);
  pendingAccountRequest = undefined;
  $('account-notice').textContent = message;
  updateAccountControls();
  return true;
}

function renderAccountSettings(event) {
  if (!accountPageOpen() || event.request_id !== pendingAccountRequest) return;
  clearTimeout(accountTimer);
  pendingAccountRequest = undefined;
  accountProfile = event;
  $('account-email').value = event.email;
  if (!event.verification_pending) $('account-code').value = '';
  $('account-notice').textContent = event.notice || '';
  $('account-email-state').textContent = !event.smtp_configured ? '邮件服务尚未配置' :
    event.email_verified ? '邮箱已验证' :
    event.email ? '邮箱待验证' : '保存邮箱后即可发送验证码。';
  updateAccountControls();
}

function updateAccountControls() {
  const busy = Boolean(pendingAccountRequest) || !accountProfile;
  const email = $('account-email');
  const sameAddress = email.value.trim() === accountProfile?.email;
  const canVerify = !busy && sameAddress && accountProfile.smtp_configured;
  email.disabled = busy;
  $('save-account-email').disabled = busy;
  $('account-verify-controls').hidden = !accountProfile?.email || accountProfile.email_verified;
  $('send-account-code').disabled = !canVerify;
  $('account-code').disabled = !canVerify || !accountProfile.verification_pending;
  $('verify-account-email').disabled = $('account-code').disabled;
  const alerts = $('mention-alerts');
  alerts.checked = Boolean(accountProfile?.mention_alerts);
  alerts.disabled = !canVerify || !accountProfile.email_verified;
}

function resetAccountSettings() {
  clearTimeout(accountTimer);
  pendingAccountRequest = undefined;
  accountProfile = null;
  $('account-email').value = '';
  $('account-code').value = '';
  $('account-notice').textContent = '';
  $('account-email-state').textContent = '';
  $('account-name').textContent = '';
  updateAccountControls();
}

function showAppPage() {
  const inSettings = accountPageOpen();
  const chat = $('chat-view');
  const returning = !inSettings && chat.classList.contains('hidden');
  chat.classList.toggle('hidden', inSettings);
  $('account-view').classList.toggle('hidden', !inSettings);
  $('robot').classList.toggle('hidden', inSettings);
  if (inSettings) {
    document.title = '账号设置 · LinkRoom';
    $('agent-panel').classList.add('hidden');
    $('robot').setAttribute('aria-expanded', 'false');
    resetAccountSettings();
    $('account-name').textContent = state.name;
    withAccountRequest('account_settings');
  } else {
    document.title = 'LinkRoom · 智能聊天室';
    if (returning) {
      resetAccountSettings();
      startResume();
    }
  }
}

function goToAppPage(pathname) {
  if (location.pathname === pathname) return;
  history.pushState(null, '', pathname);
  showAppPage();
}

$('open-settings').onclick = () => goToAppPage('/settings');
$('back-to-chat').onclick = () => goToAppPage('/');
window.addEventListener('popstate', () => { if (state.active) showAppPage(); });
$('account-email').addEventListener('input', updateAccountControls);
$('account-email-form').onsubmit = event => {
  event.preventDefault();
  withAccountRequest('set_account_email', {email: $('account-email').value.trim()});
};
$('send-account-code').onclick = () => withAccountRequest('request_email_code');
$('account-verify-form').onsubmit = event => {
  event.preventDefault();
  withAccountRequest('verify_email', {code: $('account-code').value.trim()});
};
$('mention-alerts').onchange = event => withAccountRequest('set_mention_alerts', {enabled: event.target.checked});
