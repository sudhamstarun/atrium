// Zero-dependency XSS-safe Markdown renderer built strictly with DOM nodes.
// Raw HTML is never parsed; only text nodes and safe structural elements are emitted.

import { el } from "/static/api.js";

const INLINE_PATTERN =
  /(`[^`\n]+`|\*\*[^*\n]+\*\*|__[^_\n]+__|~~[^~\n]+~~|\*[^*\n]+\*|_[^_\n]+_)/g;

function appendInline(parent, text) {
  if (!text) return;
  let lastIndex = 0;
  INLINE_PATTERN.lastIndex = 0;
  let match;
  while ((match = INLINE_PATTERN.exec(text)) !== null) {
    if (match.index > lastIndex) {
      parent.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
    }
    const token = match[0];
    if (token.startsWith("`") && token.endsWith("`")) {
      parent.appendChild(el("code", { className: "md-inline-code", text: token.slice(1, -1) }));
    } else if (
      (token.startsWith("**") && token.endsWith("**")) ||
      (token.startsWith("__") && token.endsWith("__"))
    ) {
      parent.appendChild(el("strong", null, token.slice(2, -2)));
    } else if (token.startsWith("~~") && token.endsWith("~~")) {
      parent.appendChild(el("del", null, token.slice(2, -2)));
    } else if (
      (token.startsWith("*") && token.endsWith("*")) ||
      (token.startsWith("_") && token.endsWith("_"))
    ) {
      parent.appendChild(el("em", null, token.slice(1, -1)));
    } else {
      parent.appendChild(document.createTextNode(token));
    }
    lastIndex = INLINE_PATTERN.lastIndex;
  }
  if (lastIndex < text.length) {
    parent.appendChild(document.createTextNode(text.slice(lastIndex)));
  }
}

export function renderMarkdown(source) {
  const frag = document.createDocumentFragment();
  const lines = String(source || "").replace(/\r\n/g, "\n").split("\n");

  let i = 0;
  let paragraphLines = [];

  const flushParagraph = () => {
    if (!paragraphLines.length) return;
    const p = el("p", { className: "md-p" });
    paragraphLines.forEach((line, idx) => {
      if (idx > 0) p.appendChild(el("br"));
      appendInline(p, line);
    });
    frag.appendChild(p);
    paragraphLines = [];
  };

  while (i < lines.length) {
    const line = lines[i];

    // Fenced code block
    const fence = line.match(/^```([A-Za-z0-9_+-]*)\s*$/);
    if (fence) {
      flushParagraph();
      const lang = fence[1] || "";
      const codeLines = [];
      i += 1;
      while (i < lines.length && !lines[i].match(/^```\s*$/)) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1; // skip closing fence
      const pre = el("pre", { className: "md-pre" });
      if (lang) {
        pre.appendChild(el("div", { className: "md-code-lang", text: lang }));
      }
      pre.appendChild(el("code", { text: codeLines.join("\n") }));
      frag.appendChild(pre);
      continue;
    }

    // Blank line
    if (!line.trim()) {
      flushParagraph();
      i += 1;
      continue;
    }

    // Heading
    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      flushParagraph();
      const level = Math.min(4, heading[1].length);
      const h = el(`h${level}`, { className: `md-h md-h${level}` });
      appendInline(h, heading[2]);
      frag.appendChild(h);
      i += 1;
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      flushParagraph();
      frag.appendChild(el("hr", { className: "md-hr" }));
      i += 1;
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(line)) {
      flushParagraph();
      const quoteLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        quoteLines.push(lines[i].replace(/^>\s?/, ""));
        i += 1;
      }
      const bq = el("blockquote", { className: "md-blockquote" });
      quoteLines.forEach((ql, idx) => {
        if (idx > 0) bq.appendChild(el("br"));
        appendInline(bq, ql);
      });
      frag.appendChild(bq);
      continue;
    }

    // Unordered list
    if (/^\s*[-*]\s+/.test(line)) {
      flushParagraph();
      const ul = el("ul", { className: "md-list" });
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        const li = el("li");
        appendInline(li, lines[i].replace(/^\s*[-*]\s+/, ""));
        ul.appendChild(li);
        i += 1;
      }
      frag.appendChild(ul);
      continue;
    }

    // Ordered list
    if (/^\s*\d+[.)]\s+/.test(line)) {
      flushParagraph();
      const ol = el("ol", { className: "md-list" });
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        const li = el("li");
        appendInline(li, lines[i].replace(/^\s*\d+[.)]\s+/, ""));
        ol.appendChild(li);
        i += 1;
      }
      frag.appendChild(ol);
      continue;
    }

    paragraphLines.push(line);
    i += 1;
  }

  flushParagraph();
  return frag;
}
