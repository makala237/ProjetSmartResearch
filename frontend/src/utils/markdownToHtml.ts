/**
 * Deterministic Markdown -> HTML converter & residual-Markdown HTML sanitizer
 * used by RichTextEditor (TipTap) and Module2Editor preview so raw `###`, `**`,
 * `*`, or `- ` Markdown tokens never appear unparsed in the UI or saved HTML.
 */

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function formatInlineMarkdown(text: string): string {
  // Bold + italic ***text***
  let out = text.replace(/\*\*\*(.+?)\*\*\*/g, "<strong><em>$1</em></strong>");
  // Bold **text**
  out = out.replace(/\*\*([^*]+?)\*\*/g, "<strong>$1</strong>");
  // Italic *text* (avoid matching standalone asterisks with spaces)
  out = out.replace(/(^|[^\w*])\*([^*\n]+?)\*(?=[^\w*]|$)/g, "$1<em>$2</em>");
  // Inline code `text`
  out = out.replace(/`([^`\n]+?)`/g, "<code>$1</code>");
  return out;
}

export function markdownToRichHtml(markdown: string): string {
  const raw = (markdown || "").replace(/\r\n/g, "\n").trim();
  if (!raw) return "<p></p>";

  const lines = raw.split("\n");
  const blocks: string[] = [];
  let inUl = false;
  let inOl = false;
  let paraBuf: string[] = [];

  const flushPara = () => {
    if (!paraBuf.length) return;
    const joined = paraBuf.join("<br/>");
    paraBuf = [];
    blocks.push(`<p>${joined}</p>`);
  };
  const closeLists = () => {
    if (inUl) {
      blocks.push("</ul>");
      inUl = false;
    }
    if (inOl) {
      blocks.push("</ol>");
      inOl = false;
    }
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) {
      flushPara();
      closeLists();
      continue;
    }

    // Headings: #, ##, ###, ####
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      flushPara();
      closeLists();
      const level = Math.min(4, Math.max(2, hMatch[1].length));
      blocks.push(`<h${level}>${formatInlineMarkdown(escapeHtml(hMatch[2].trim()))}</h${level}>`);
      continue;
    }

    // Unordered list item: - , * , • 
    const ulMatch = trimmed.match(/^(?:[-*•])\s+(.+)$/);
    if (ulMatch) {
      flushPara();
      if (inOl) {
        blocks.push("</ol>");
        inOl = false;
      }
      if (!inUl) {
        blocks.push("<ul>");
        inUl = true;
      }
      blocks.push(`<li>${formatInlineMarkdown(escapeHtml(ulMatch[1].trim()))}</li>`);
      continue;
    }

    // Ordered list item: 1. 
    const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
    if (olMatch) {
      flushPara();
      if (inUl) {
        blocks.push("</ul>");
        inUl = false;
      }
      if (!inOl) {
        blocks.push("<ol>");
        inOl = true;
      }
      blocks.push(`<li>${formatInlineMarkdown(escapeHtml(olMatch[1].trim()))}</li>`);
      continue;
    }

    // Normal text line
    closeLists();
    paraBuf.push(formatInlineMarkdown(escapeHtml(trimmed)));
  }

  flushPara();
  closeLists();

  return blocks.length ? blocks.join("") : "<p></p>";
}

/**
 * Repairs saved TipTap HTML that accidentally contains raw Markdown inside `<p>` tags
 * (e.g. `<p>### II.1.1. ...</p>` or `<p>- **Cataracte** : ...</p>`).
 */
export function repairResidualMarkdownInHtml(html: string): string {
  if (!html || !html.trim()) return html;

  // Quick check: only touch if residual Markdown markers are actually present
  const hasResidualMd =
    /\*\*[^*]+?\*\*/.test(html) ||
    /(?:^|>|<br\s*\/?>)\s*#{1,4}\s+/i.test(html) ||
    /<p[^>]*>\s*[-*•]\s+/i.test(html);
  if (!hasResidualMd) return html;

  let out = html;

  // 1. Split `<p>...<br/>...</p>` when any line inside starts with `### ` or `- `
  out = out.replace(/<p([^>]*)>([\s\S]*?)<\/p>/gi, (_m, attrs, inner) => {
    const parts = inner.split(/<br\s*\/?>/i);
    if (parts.length > 1 && parts.some((pt: string) => /^\s*(?:#{1,4}\s+|[-*•]\s+)/.test(pt.trim()))) {
      return parts
        .map((pt: string) => pt.trim())
        .filter(Boolean)
        .map((pt: string) => `<p${attrs}>${pt}</p>`)
        .join("");
    }
    return `<p${attrs}>${inner}</p>`;
  });

  // 2. Convert `<p>### Heading</p>` into `<h3>Heading</h3>` (level 2..4)
  out = out.replace(/<p[^>]*>\s*(#{1,4})\s+([\s\S]*?)<\/p>/gi, (_m, hashes, content) => {
    const level = Math.min(4, Math.max(2, hashes.length));
    return `<h${level}>${content.trim()}</h${level}>`;
  });

  // 3. Convert consecutive `<p>- item</p>` into `<ul><li>item</li></ul>`
  out = out.replace(
    /(?:<p[^>]*>\s*[-*•]\s+[\s\S]*?<\/p>\s*)+/gi,
    (group) => {
      const items = group.replace(
        /<p[^>]*>\s*[-*•]\s+([\s\S]*?)<\/p>/gi,
        (_m, content) => `<li>${content.trim()}</li>`
      );
      return `<ul>${items}</ul>`;
    }
  );

  // 4. Parse inline **bold** and *italic* only in text segments outside HTML tags
  out = out.replace(/(>|^)([^<]+)(?=<|$)/g, (_m, prefix, textSeg) => {
    return prefix + formatInlineMarkdown(textSeg);
  });

  return out;
}
