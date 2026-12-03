const attachmentInput = $('attachment-input');
const uploadStatus = $('attachment-upload');
const uploadProgress = $('attachment-progress');
const previews = new Map();
const maxAttachmentBytes = 8 * 1024 * 1024;
let activeUpload;

function attachmentUrl(message) {
  const params = new URLSearchParams({id: message.id, room: message.room});
  if (message.room === 'dm') params.set('peer', message.sender === state.name ? message.target : message.sender);
  return '/api/attachment?' + params;
}

async function fetchAttachment(message, signal) {
  const response = await fetch(attachmentUrl(message), {headers: {'X-Session': state.token}, signal});
  if (!response.ok) throw Error('附件下载失败或当前账号无权查看');
  return response.blob();
}

function forgetAttachmentPreview(id) {
  const preview = previews.get(id);
  if (!preview) return;
  preview.controller.abort();
  if (preview.url) URL.revokeObjectURL(preview.url);
  previews.delete(id);
}

function resetAttachments() {
  activeUpload?.abort();
  activeUpload = null;
  attachmentInput.value = '';
  $('attach-file').disabled = false;
  uploadStatus.hidden = true;
  previewObserver.disconnect();
  for (const id of previews.keys()) forgetAttachmentPreview(id);
}

const previewMessages = new WeakMap();
const previewObserver = new IntersectionObserver(entries => {
  for (const entry of entries) {
    const slot = entry.target;
    if (!entry.isIntersecting) continue;
    previewObserver.unobserve(slot);
    const message = previewMessages.get(slot);
    const image = slot.firstElementChild;
    if (!message || !image?.isConnected) continue;
    let preview = previews.get(message.id);
    if (!preview) {
      const controller = new AbortController();
      preview = {controller, url: null};
      previews.set(message.id, preview);
      preview.ready = fetchAttachment(message, controller.signal).then(blob => {
        if (previews.get(message.id) !== preview) return null;
        preview.url = URL.createObjectURL(blob);
        return preview.url;
      }).catch(() => null);
    }
    preview.ready.then(url => {
      if (url && image.isConnected && previews.get(message.id) === preview) {
        image.src = url;
        image.hidden = false;
      }
    });
  }
}, {root: $('messages'), rootMargin: '150px'});

function watchAttachmentPreviews(host) {
  previewObserver.disconnect();
  for (const slot of host.querySelectorAll('.attachment-preview')) {
    if (!slot.firstElementChild.src) previewObserver.observe(slot);
  }
}

function attachmentSize(size) {
  if (size >= 1024 * 1024) return (size / (1024 * 1024)).toFixed(1) + ' MB';
  return size >= 1024 ? (size / 1024).toFixed(1) + ' KB' : size + ' B';
}

async function downloadAttachment(message, attachment, button) {
  const token = state.token;
  button.disabled = true;
  try {
    const cached = previews.get(message.id)?.url;
    const blob = cached ? null : await fetchAttachment(message);
    if (!state.active || state.token !== token) return;
    const url = cached || URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = attachment.name;
    document.body.append(link);
    link.click();
    link.remove();
    if (!cached) setTimeout(() => URL.revokeObjectURL(url), 30000);
  } catch (error) {
    if (state.active && state.token === token) toast(error.message);
  } finally {
    button.disabled = false;
  }
}

function renderAttachment(target, message) {
  const attachment = JSON.parse(message.attachment);
  target.classList.add('attachment-card');
  const previewable = ['image/png', 'image/jpeg', 'image/gif', 'image/webp'].includes(attachment.content_type);
  if (previewable) {
    const preview = document.createElement('div');
    preview.className = 'attachment-preview';
    const image = document.createElement('img');
    image.alt = attachment.name;
    const cachedUrl = previews.get(message.id)?.url;
    if (cachedUrl) image.src = cachedUrl;
    else image.hidden = true;
    image.addEventListener('error', () => { image.hidden = true; });
    previewMessages.set(preview, message);
    preview.append(image);
    target.append(preview);
  }
  const row = document.createElement('div');
  row.className = 'attachment-file';
  const label = document.createElement('div');
  const name = document.createElement('strong');
  name.textContent = attachment.name;
  const size = document.createElement('span');
  size.textContent = attachmentSize(attachment.size);
  label.append(name, size);
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'chat-action';
  button.textContent = '下载';
  button.setAttribute('aria-label', '下载 ' + attachment.name);
  button.onclick = () => downloadAttachment(message, attachment, button);
  row.append(label, button);
  target.append(row);
}

function uploadAttachment(file) {
  if (!state.active || activeUpload) return;
  if (!file.size || file.size > maxAttachmentBytes) {
    toast('请选择一个不超过 8 MB 的非空文件');
    return;
  }

  const {token, room, peer} = state;
  const request = new XMLHttpRequest();
  request.open('POST', '/api/attachment');
  request.responseType = 'json';
  request.setRequestHeader('X-Session', token);
  request.setRequestHeader('X-File-Name', encodeURIComponent(file.name));
  request.setRequestHeader('X-Room', room);
  if (peer) request.setRequestHeader('X-Peer', peer);
  request.setRequestHeader('Content-Type', 'application/octet-stream');

  function finished(error) {
    if (activeUpload !== request) return;
    activeUpload = null;
    uploadStatus.hidden = true;
    $('attach-file').disabled = false;
    if (error && state.active && state.token === token) toast(error);
  }

  request.upload.onprogress = event => {
    if (!event.lengthComputable) return;
    uploadProgress.value = Math.round(event.loaded / event.total * 100);
    $('attachment-progress-label').textContent = uploadProgress.value === 100 ?
      '正在等待服务端确认…' : '上传中 ' + uploadProgress.value + '%';
  };
  request.onload = () => finished(
    request.status === 200 ? null : request.response?.error || '附件上传失败'
  );
  request.onerror = () => finished('连接中断，附件上传失败');
  request.onabort = () => finished(null);
  activeUpload = request;
  uploadStatus.hidden = false;
  $('attach-file').disabled = true;
  uploadProgress.value = 0;
  $('attachment-progress-label').textContent = '正在上传 ' + file.name;
  request.send(file);
}

$('attach-file').onclick = () => attachmentInput.click();
attachmentInput.onchange = () => {
  const file = attachmentInput.files[0];
  attachmentInput.value = '';
  if (file) uploadAttachment(file);
};
