// Prose echo screening shared by the cache gate, the page painter and the retry paths: a block is
// checkable when its source has at least 80 ASCII letters outside code, math and seam markers, and
// it counts as echoed when its target is less than 30% Han script.

const hasText = (value) => typeof value === 'string' && value.trim() !== '';

// Mask source offsets supplied by the caller before applying the lexical filter.
function maskOpaqueRanges(text, ranges) {
  if (!Array.isArray(ranges) || !ranges.length) return text;
  const spans = ranges.filter((range) => Number.isSafeInteger(range?.start) && Number.isSafeInteger(range?.end) &&
    range.start >= 0 && range.end > range.start && range.end <= text.length).sort((a, b) => a.start - b.start);
  let end = 0;
  let visible = '';
  for (const span of spans) {
    if (span.start >= end) visible += text.slice(end, span.start) + ' ';
    end = Math.max(end, span.end);
  }
  return visible + text.slice(end);
}

// Recognize opaque spans for the echo heuristic, not for Markdown or TeX rendering.
function prose(text, ranges) {
  if (typeof text !== 'string') return '';
  return maskOpaqueRanges(text, ranges)
    .replace(/^[ \t]*@@(?:[A-Z_-]+|\d+)[ \t]*$/gm, '')
    .replace(/\[\[(?:PAGE|FIG|TAB|EQ)-CONT\]\]/g, ' ')
    .replace(/```[\s\S]*?```|~~~[\s\S]*?~~~|^(?: {4}|\t)[^\n]*|`[^`\n]*`|\\begin\{((?:equation|align(?:at)?|aligned(?:at)?|gather(?:ed)?|multline|displaymath|flalign|split|eqnarray)\*?)\}[\s\S]*?\\end\{\1\}|\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]/gm, ' ')
    .replace(/(?<![\\$])\$\$[\s\S]*?(?<!\\)\$\$(?!\$)|(?<![\\$])\$(?![\d$\s])[^$\r\n]*?(?<![\\\s])\$(?![\d$])/g, ' ')
    .replace(/^[ \t]*[|#].*$/gm, '')
    .replace(/\\[a-zA-Z]+/g, ' ');
}

export function checkableProse(srcText, zhText, { opaqueRanges } = {}) {
  const source = prose(srcText, Array.isArray(opaqueRanges) ? opaqueRanges : opaqueRanges?.source);
  const asciiLetters = (source.match(/[A-Za-z]/g) ?? []).length;
  const checkable = asciiLetters >= 80;
  if (!checkable || !hasText(zhText)) return { checkable, echoed: false, asciiLetters };
  const target = prose(zhText, opaqueRanges?.target);
  const han = (target.match(/\p{Script=Han}/gu) ?? []).length;
  const ascii = (target.match(/[A-Za-z]/g) ?? []).length;
  const echoed = han + ascii === 0 || han / (han + ascii) < 0.3;
  return { checkable, echoed, asciiLetters };
}

export function checkBlocksProse(pairs) {
  const blocks = pairs.map(({ srcText, zhText, opaqueRanges }) => checkableProse(srcText, zhText, { opaqueRanges }));
  return { checkable: blocks.some(({ checkable }) => checkable), echoed: blocks.some(({ echoed }) => echoed), blocks };
}
