const principleDialog = $('principle-dialog');
const principleStops = Array.from($('principle-flow').children);
const principleModes = Array.from(principleDialog.querySelectorAll('[data-principle-mode]'));
const principleViewers = Array.from(principleDialog.querySelectorAll('[data-principle-viewer]'));
const exampleMessage = '周五交网络报告';
const principleSteps = [
  {
    stop: 0, title: 'Alice 点下发送', caption: '聊天输入框',
    explain: () => '浏览器根据当前会话决定发送请求的类型。',
    payload: mode => [mode === 'dm' ? '发给 Bob：' + exampleMessage : '发到大厅：' + exampleMessage],
  },
  {
    stop: 1, title: '浏览器把消息交给 HTTP 桥接', caption: 'POST /api/send',
    explain: () => '桥接层根据当前登录会话找到 Alice 对应的 TCP 连接。',
    payload: mode => [JSON.stringify(exampleRequest(mode))],
  },
  {
    stop: 2, title: 'TCP 服务端按换行拼出一条消息', caption: '一次可能的 TCP 分段',
    explain: () => '两段按顺序到达。服务端读到换行符后，把它们当作一条完整的 JSON 消息处理。',
    payload: mode => {
      const frame = JSON.stringify(exampleRequest(mode));
      const cut = frame.indexOf(JSON.stringify(exampleMessage));
      return ['片段 1  ' + frame.slice(0, cut), '片段 2  ' + frame.slice(cut) + '\\n'];
    },
  },
  {
    stop: 2, title: '服务端存储消息，选出接收者', caption: 'SQLite · messages',
    explain: mode => mode === 'dm' ? '这是私聊，接收者只有 Alice 和 Bob。' : '这是大厅消息，服务端向所有在线成员广播。',
    payload: mode => ['示例消息 #42 已写入', mode === 'dm' ? '分发 → Alice、Bob' : '分发 → Alice、Bob、Carol'],
  },
  {
    stop: 3, title: '接收方的浏览器显示消息', caption: 'GET /api/events',
    explain: () => '浏览器轮询 HTTP 桥接，取回服务端放入各自会话队列的消息。',
    payload: mode => [mode === 'dm' ? 'Bob 已收到，Carol 无消息' : 'Bob 和 Carol 都已收到'],
  },
];

let principleMode = 'lobby';
let principleStep = 0;
let principleTimer;

function exampleRequest(mode) {
  return mode === 'dm' ? {type: 'dm', to: 'bob', text: exampleMessage} : {type: 'room', text: exampleMessage};
}

function renderPrincipleControls() {
  const atEnd = principleStep === principleSteps.length - 1;
  $('principle-prev').disabled = principleStep === 0;
  $('principle-next').disabled = atEnd;
  $('principle-play').textContent = principleTimer ? '暂停' : atEnd ? '重播' : '播放';
}

function renderPrinciple() {
  const step = principleSteps[principleStep];
  $('principle-progress').textContent = '第 ' + (principleStep + 1) + ' / ' + principleSteps.length + ' 步';
  $('principle-route').style.setProperty('--packet-stop', step.stop);
  for (const [index, stop] of principleStops.entries()) {
    if (index === step.stop) stop.setAttribute('aria-current', 'step');
    else stop.removeAttribute('aria-current');
  }
  for (const button of principleModes) {
    button.setAttribute('aria-pressed', String(button.dataset.principleMode === principleMode));
  }
  $('principle-step').textContent = step.title;
  $('principle-explain').textContent = step.explain(principleMode);
  $('principle-caption').textContent = step.caption;

  const payload = $('principle-payload');
  payload.classList.toggle('is-split', principleStep === 2);
  payload.replaceChildren(...step.payload(principleMode).map(text => {
    const code = document.createElement('code');
    code.textContent = text;
    return code;
  }));
  for (const viewer of principleViewers) {
    const excluded = principleMode === 'dm' && viewer.dataset.principleViewer === 'carol';
    const delivered = principleStep === principleSteps.length - 1 && !excluded;
    viewer.dataset.status = delivered ? 'delivered' : excluded ? 'excluded' : 'waiting';
    viewer.querySelector('p').textContent = delivered ? exampleMessage : excluded ? '无法查看这条私聊' : '等候消息';
  }
  renderPrincipleControls();
}

function stopPrinciple() {
  clearInterval(principleTimer);
  principleTimer = undefined;
}

function jumpPrinciple(delta) {
  stopPrinciple();
  principleStep += delta;
  renderPrinciple();
}

function playPrinciple() {
  if (principleStep === principleSteps.length - 1) principleStep = 0;
  principleTimer = setInterval(() => {
    principleStep++;
    if (principleStep === principleSteps.length - 1) stopPrinciple();
    renderPrinciple();
  }, 2850);
  renderPrinciple();
}

$('show-principle').onclick = () => {
  stopPrinciple();
  principleMode = state.room;
  principleStep = 0;
  principleDialog.showModal();
  playPrinciple();
};
for (const button of principleModes) {
  button.onclick = () => {
    if (principleMode === button.dataset.principleMode) return;
    stopPrinciple();
    principleMode = button.dataset.principleMode;
    principleStep = 0;
    renderPrinciple();
  };
}
$('principle-prev').onclick = () => jumpPrinciple(-1);
$('principle-next').onclick = () => jumpPrinciple(1);
$('principle-play').onclick = () => {
  if (principleTimer) {
    stopPrinciple();
    renderPrincipleControls();
  } else {
    playPrinciple();
  }
};
principleDialog.addEventListener('close', stopPrinciple);
