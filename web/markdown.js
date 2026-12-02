const citationPattern = /(?<![\w#])(?:[（(\[]\s*)?(?:\\?#|＃)([1-9]\d*)(?!\w)(?:\s*[）)\]])?/g;

function appendTextWithReferences(target, text, references) {
  let offset = 0;
  if (references) {
    for (const match of text.matchAll(citationPattern)) {
      const id = Number(match[1]);
      if (!references.ids.has(id)) continue;
      target.append(text.slice(offset, match.index), references.link(id));
      offset = match.index + match[0].length;
    }
  }
  target.append(text.slice(offset));
}

function isReferenceLine(text, references) {
  if (!references || text.replace(citationPattern, '').replace(/[\s,、，;；]/g, '')) return false;
  const matches = Array.from(text.matchAll(citationPattern));
  return matches.length > 0 && matches.every(match => references.ids.has(Number(match[1])));
}

function appendMarkdownInline(target, text, references) {
  const marks = /\*\*(.+?)\*\*|\*([^*]+)\*|\x60([^\x60]+)\x60/g;
  let offset = 0;
  for (const match of text.matchAll(marks)) {
    appendTextWithReferences(target, text.slice(offset, match.index), references);
    if (match[3]) {
      appendTextWithReferences(target, match[3], references);
    } else {
      const inline = document.createElement(match[1] ? 'strong' : 'em');
      appendTextWithReferences(inline, match[1] || match[2], references);
      target.append(inline);
    }
    offset = match.index + match[0].length;
  }
  appendTextWithReferences(target, text.slice(offset), references);
}

function renderAgentMarkdown(target, source, references) {
  target.classList.add('agent-markdown');
  let list = null;
  let paragraph = null;
  let fence = null;
  let previousTextBlock = null;
  const clean = String(source ?? '')
    .replace(/<(script|style|pre|code)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, '')
    .replace(/<\/?[a-z][^>\n]*>/gi, '');
  for (const rawLine of clean.split(/\r?\n/)) {
    const marker = /^\s*(\x60{3,}|~{3,})(.*)$/.exec(rawLine);
    if (marker) {
      const [, delimiter, trailer] = marker;
      if (!fence) {
        fence = delimiter;
      } else if (delimiter[0] === fence[0] && delimiter.length >= fence.length && !trailer.trim()) {
        fence = null;
      }
      list = paragraph = previousTextBlock = null;
      continue;
    }
    if (fence) continue;

    const line = rawLine.trim();
    if (!line || /^(?: {4}|\t)/.test(rawLine) && !/^\s*(?:[-*+]|\d+[.)])\s/.test(rawLine)) {
      list = paragraph = null;
      continue;
    }
    const heading = /^(#{1,6})\s+(.+)$/.exec(line);
    const item = /^([-*+]|\d+[.)])\s+(.+)$/.exec(line);
    const body = item ? item[2] : line;
    if (previousTextBlock && isReferenceLine(body, references)) {
      appendTextWithReferences(previousTextBlock, ' ' + body, references);
      continue;
    }
    if (heading) {
      const title = document.createElement('h' + Math.min(6, heading[1].length + 2));
      appendMarkdownInline(title, heading[2], references);
      target.append(title);
      previousTextBlock = null;
    } else if (item) {
      const tag = /^\d/.test(item[1]) ? 'OL' : 'UL';
      if (list?.tagName !== tag) {
        list = document.createElement(tag);
        if (tag === 'OL') list.start = parseInt(item[1], 10);
        target.append(list);
      }
      const entry = document.createElement('li');
      appendMarkdownInline(entry, body, references);
      list.append(entry);
      previousTextBlock = entry;
      paragraph = null;
      continue;
    } else {
      if (!paragraph) {
        paragraph = document.createElement('p');
        target.append(paragraph);
      } else {
        paragraph.append(' ');
      }
      appendMarkdownInline(paragraph, line, references);
      previousTextBlock = paragraph;
      list = null;
      continue;
    }
    list = paragraph = null;
  }
  if (!target.hasChildNodes()) target.textContent = 'Agent 暂无文字回复。';
}
