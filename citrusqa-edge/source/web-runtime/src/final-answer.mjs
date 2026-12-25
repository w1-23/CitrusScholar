const CORRECTION = /(?:更正|纠正|自我修正|修正一下|应该是|准确地说|Correction|I mean)\s*[:：]/giu;
const FORMAL_ERRATUM = /^(?:(?:论文|期刊|作者|出版社|官方|原文|文献)\s*)?(?:勘误(?:说明|声明|公告|原文)?|更正(?:说明|声明|公告|原文)|Erratum|Corrigendum)(?:\s*[:：]|\s*$)/iu;
const SELF_CORRECTION = /(?:[?？…]|\.{3}|[；;]|(?:不对|等一下|说错了|写错了|我记错了|我需要|我先|actually|wait|let me)\s*[,，]?|[—–]{1,2})\s*$/iu;
const PROTECTED_INLINE = /(`+)[^\n]*?\1|「[^」]*」|『[^』]*』|“[^”]*”|"[^"\n]*"|\[[^\]\n]*\](?:\([^\n]*?\)|\[[^\]\n]*\])?|<[^>\n]*>|https?:\/\/[^\s)]+/giu;
const MAX_CANDIDATES = 8;
const MAX_CANDIDATE_LINE = 1_200;

function maskInline(line) {
  return line.replace(PROTECTED_INLINE, value => " ".repeat(value.length));
}

function scanAnswer(text) {
  const candidates = [];
  let fence;
  let erratumHeading;
  let offset = 0;
  for (const line of text.split("\n")) {
    const lineOffset = offset;
    offset += line.length + 1;
    const delimiter = /^\s*(?:>\s*|(?:[-+*]|\d+[.)])\s+)?(`{3,}|~{3,})/.exec(line)?.[1];
    if (fence) {
      if (delimiter?.[0] === fence[0] && delimiter.length >= fence.length) fence = undefined;
      continue;
    }
    if (delimiter) {
      fence = delimiter;
      continue;
    }
    if (/^\s*>|^(?: {4}|\t)(?!\s*(?:[-+*]|\d+[.)])\s+)/.test(line)) continue;
    const heading = /^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/.exec(line);
    if (heading) {
      if (erratumHeading !== undefined && heading[1].length <= erratumHeading) erratumHeading = undefined;
      if (FORMAL_ERRATUM.test(heading[2])) erratumHeading = heading[1].length;
      continue;
    }
    const prefix = /^\s*(?:(?:[-+*]|\d+[.)])\s+)?/.exec(line)[0].length;
    const prose = line.slice(prefix);
    if (erratumHeading !== undefined || FORMAL_ERRATUM.test(prose)) continue;
    const masked = maskInline(prose);
    for (const match of masked.matchAll(CORRECTION)) {
      const before = masked.slice(0, match.index);
      if (!SELF_CORRECTION.test(before)) continue;
      const boundary = Math.max(before.lastIndexOf("。"), before.lastIndexOf("！"), before.lastIndexOf("!"));
      const start = prefix + boundary + 1 + /^\s*/.exec(prose.slice(boundary + 1))[0].length;
      const end = prefix + match.index + match[0].length;
      const removal = line.slice(start, end);
      const unsafe = line.length > MAX_CANDIDATE_LINE || removal.length > 160 ||
        !removal || maskInline(removal) !== removal || /[|*_~\\<>]/.test(removal) || !line.slice(end).trim();
      candidates.push({ id: candidates.length + 1, line, start: lineOffset + start, end: lineOffset + end, removal, unsafe });
      if (candidates.length > MAX_CANDIDATES) return candidates;
    }
  }
  return candidates;
}

export async function finalizeAnswer(text, edit) {
  const candidates = scanAnswer(text);
  if (!candidates.length) return { text, status: "passed", count: 0 };
  const rejected = { status: "rejected", count: candidates.length };
  if (candidates.length > MAX_CANDIDATES || candidates.some(candidate => candidate.unsafe)) return rejected;

  let result;
  try {
    result = await edit(candidates.map(({ id, line, removal }) => ({ id, line, removal })));
  } catch {
    return rejected;
  }
  if (!Array.isArray(result) || result.length !== candidates.length) return rejected;
  const confirmed = new Map(result.map(item => [item?.id, item?.remove]));
  if (candidates.some(candidate => confirmed.get(candidate.id) !== candidate.removal)) return rejected;

  let revised = text;
  let nextStart = text.length;
  for (const candidate of candidates.toReversed()) {
    if (candidate.end > nextStart) return rejected;
    const suffix = revised.slice(candidate.end).replace(/^[ \t]+/, "");
    revised = revised.slice(0, candidate.start) + suffix;
    nextStart = candidate.start;
  }
  if (!revised.trim() || scanAnswer(revised).length) return rejected;
  return { text: revised, status: "revised", count: candidates.length };
}
