/* What a founder copied somewhere else, as the parts that it becomes in an article. For the page of an article (page.js).
 *
 * `pasted` gets the two forms that a clipboard has, and gives [{ kind, level, ordered, nodes, rows }]. `nodes` are the words of each
 * paragraph, or of each line of a list, a quote or a table, with nothing but bold, italic, code, links and line breaks. A table has them
 * once more in `rows`, cell by cell. */
const pasted = (() => {
  "use strict";
  const NO_WORDS = /^(?:HEAD|IFRAME|MATH|NOSCRIPT|OBJECT|SCRIPT|SELECT|STYLE|SVG|TEMPLATE|TEXTAREA|TITLE)$/i;
  const ALONE = /^(?:ADDRESS|ARTICLE|ASIDE|BLOCKQUOTE|CENTER|DD|DIV|DL|DT|FIGCAPTION|FIGURE|FOOTER|FORM|H[1-6]|HEADER|HR|LI|MAIN|NAV|OL|P|PRE|SECTION|TABLE|TD|TH|TR|UL)$/;
  const nothing = () => document.createDocumentFragment();
  const made = (tag, ...inside) => { const element = document.createElement(tag); element.append(...inside); return element; };
  const link = (address, ...inside) => { const element = made("a", ...inside); element.setAttribute("href", address); return element; };
  const says = (node) => /[^\s\u200b\ufeff]/.test(node.textContent);

  /* ---------------------------------------------------------------- what a website, Google Docs or Word gives */
  const from = (style, name, values) => new RegExp(`(?:^|;)\\s*${name}\\s*:\\s*(${values})`, "i").exec(style)?.[1].toLowerCase();
  /* Whether words stand out. A style says more than a tag: Google Docs puts everything into a <b> that isn't bold. But a browser writes
   * the whole look of a heading onto a few words copied from it. So what only a style says (1) counts less than what a tag says (2),
   * unless a style around it said that the words are plain otherwise. When no word is without it, only the tags count. */
  const standsOut = (now, said, strong, tagged, alone) => (!said ? (tagged ? { ...now, on: 2 } : now)
    : !strong ? { on: 0, plain: true } : { ...now, on: alone ? 0 : tagged || now.plain ? 2 : 1 });
  const START = { is: { kind: "text" }, whole: false, pre: false, code: false, link: "", bold: { on: 0 }, italic: { on: 0 } };

  function copied(root, start = START) {
    const lines = [], every = { bold: true, italic: true }, styled = { bold: [], italic: [] }; // Whether every word stands out, and those of which only a style says it.
    let line = null, gap = "", breaks = 0, over = false;
    const end = () => { if (line && says(line.node)) { line.node.normalize(); lines.push(line); } line = null; gap = ""; breaks = 0; };
    function say(words, now) {
      const text = words.trim();
      if (/^\s/.test(words)) gap = " ";
      if (!text) return;
      if (breaks > 1 && !now.whole) end();
      if (!line) line = { ...now.is, node: nothing() };
      else if (breaks) { line.node.append(made("br")); line.marks = gap = ""; }
      breaks = 0;
      const marks = ["", now.link, now.bold.on, now.italic.on, now.code].join(" ");
      if (marks === line.marks) line.last.append(gap + text);
      else {
        let piece = document.createTextNode(text);
        line.last = null;
        for (const [on, tag] of [[now.code, "code"], [now.italic.on, "em"], [now.bold.on, "strong"], [now.link, "a"]]) {
          if (!on) continue;
          piece = tag === "a" ? link(on, piece) : made(tag, piece);
          if (on === 1) styled[tag === "em" ? "italic" : "bold"].push(piece);
          line.last ||= piece;
        }
        line.node.append(gap, piece);
        line.last ||= line.node;
        line.marks = marks;
      }
      gap = /\s$/.test(words) ? " " : "";
      for (const name of ["bold", "italic"]) every[name] &&= now[name].on > 0;
    }
    function walk(node, now) {
      if (over) return;
      if (node.nodeType === 8 && node.data.startsWith("StartFragment")) { end(); lines.length = 0; } // What stands around the two isn't part of it.
      if (node.nodeType === 8 && node.data.startsWith("EndFragment")) over = true;
      if (node.nodeType === 3) (now.pre ? node.data.split("\n") : [node.data]).forEach((row, index) => { if (index) breaks += 1; say(row.replace(/\s+/g, " "), now); });
      if (node.nodeType !== 1 || NO_WORDS.test(node.tagName)) return;
      const tag = node.tagName, style = node.getAttribute("style") || "", alone = ALONE.test(tag);
      if (tag === "BR") { breaks += 1; return; }
      if (from(style, "display", "none") || from(style, "mso-list", "ignore")) return;
      const weight = from(style, "font-weight", "bold|normal|lighter|\\d+"), slant = from(style, "font-style", "italic|oblique|normal");
      const space = from(style, "white-space(?:-collapse)?", "pre|break-spaces|normal|nowrap|collapse");
      const next = { ...now, code: now.code || /^(?:CODE|KBD|SAMP|TT)$/.test(tag), link: (tag === "A" && addressOf(node)) || now.link,
        pre: tag === "PRE" || (space ? /pre|break/.test(space) : now.pre), bold: standsOut(now.bold, weight, weight === "bold" || Number(weight) >= 600, tag === "B" || tag === "STRONG", alone),
        italic: standsOut(now.italic, slant, slant !== "normal", tag === "I" || tag === "EM", alone) };
      /* Within a heading or a line of a list, another paragraph is only a new line. */
      const edge = () => { if (alone && (!now.whole || /^(?:LI|OL|TABLE|UL)$/.test(tag))) end(); else if (alone && line) breaks ||= 1; };
      edge();
      if (tag === "TABLE" && isTable(node)) { lines.push(...table([...node.rows], next)); return; }
      if (tag === "LI") Object.assign(next, { whole: true, is: lineOfList(node) });
      else if (!now.whole) {
        const level = /^H[1-6]$/.test(tag) ? Number(tag[1]) : node.getAttribute("role") === "heading" ? Number(node.getAttribute("aria-level")) || 2 : 0;
        if (level) Object.assign(next, { whole: true, is: { kind: "heading", level } });
        else if (tag === "BLOCKQUOTE") next.is = { kind: "quote" };
        else if (tag === "PRE") next.whole = true;
        else if (/mso-list:\s*l\d/i.test(style)) Object.assign(next, { whole: true, is: lineOfWord(node) });
      }
      node.childNodes.forEach((child) => walk(child, next));
      if (!over) edge();
    }
    root.childNodes.forEach((child) => walk(child, start));
    if (line) line.node.append(gap); // Half a sentence keeps the space at its end.
    end();
    for (const name of ["bold", "italic"]) if (every[name]) styled[name].forEach((element) => element.replaceWith(...element.childNodes)); // That is how words look there.
    return lines;
  }
  function addressOf(element) {
    const address = (element.getAttribute("href") || "").trim(), own = withoutThisPage(address);
    return own !== address || /^(?:https?:|mailto:|tel:|\/)/i.test(address) ? own : "";
  }
  function lineOfList(item) {
    const list = item.parentElement, number = (each, name) => Number(each.getAttribute(name)) || 0;
    if (list?.tagName !== "OL") return { kind: "list", ordered: false };
    return { kind: "list", ordered: true, number: number(item, "value") || (number(list, "start") || 1) + [...list.children].filter((each) => each.tagName === "LI").indexOf(item) };
  }
  /* Word makes its lists out of paragraphs, with the dot or the number in front of the words. */
  function lineOfWord(paragraph) {
    const sign = [...paragraph.querySelectorAll("[style]")].find((each) => from(each.getAttribute("style"), "mso-list", "ignore"))?.textContent.trim() || "";
    return { kind: "list", ordered: /^\(?\w{1,4}[.)]/.test(sign), number: parseInt(sign, 10) || 0 };
  }
  /* A letter can be laid out with tables. Only what has columns, and nothing but words in them, is meant as a table. */
  const isTable = (element) => !element.querySelector("h1,h2,h3,h4,table") && [...element.rows].some((row) => row.cells.length > 1);
  function table(rows, now) {
    const grid = rows.map(() => []); // Every place of it, because one cell can reach over several.
    rows.forEach((row, y) => {
      for (const cell of row.cells) {
        let x = 0;
        while (grid[y][x]) x += 1;
        for (let down = 0; down < Math.max(cell.rowSpan, 1) && grid[y + down]; down += 1) {
          for (let on = 0; on < Math.min(cell.colSpan, 20); on += 1) grid[y + down][x + on] = down || on ? nothing() : inOneLine(copied(cell, now).map(({ node }) => node));
        }
      }
    });
    return tableOf(grid);
  }
  /* A table of an article has at most 12 columns and 200 rows. Of a larger one every row becomes a paragraph. */
  function tableOf(grid) {
    const width = Math.max(...grid.map((row) => row.length)), rows = grid.map((row) => Array.from({ length: width }, (_, x) => row[x] || nothing()));
    const lines = rows.map((row) => inOneLine(row.map((cell) => cell.cloneNode(true)))).filter(says);
    return rows.length > 1 && rows.length <= 200 && width <= 12 ? [{ kind: "table", nodes: lines, rows }] : lines.map((node) => ({ kind: "text", node }));
  }
  /* A list that somebody made with signs, in something that is formatted otherwise. */
  function withLists(lines) {
    for (const line of lines) {
      const first = line.kind === "text" && line.node.firstChild, found = first?.nodeType === 3 && /^\s*((?:[-\u2022\u2023\u25aa\u25cf\u25e6\u00b7]|(\d{1,3})[.)])\s+)/.exec(first.data);
      if (!found || line.node.textContent.trim().length <= found[1].trim().length) continue;
      first.data = first.data.slice(found[0].length);
      Object.assign(line, { kind: "list", ordered: Boolean(found[2]), number: Number(found[2]) || 0, sign: found[1] });
    }
    return lines;
  }
  function inOneLine(nodes) {
    const line = nothing();
    nodes.filter(says).forEach((node, index) => line.append(index ? " " : "", node));
    line.querySelectorAll("br").forEach((element) => element.replaceWith(" "));
    return line;
  }

  /* ---------------------------------------------------------------- plain words that have their formatting written with signs (Markdown) */
  const SIGNS = new RegExp([/\\([!-/:-@[-`{-~])/, /<br\s*\/?>/, /(`+)(.+?)\2(?!`)/,
    /!?\[((?:[^[\]\\]|\\.)*)\]\(\s*<?((?:https?:|mailto:|tel:|\/)(?:[^\s<>()]|\([^\s<>()]*\))*)>?(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)/,
    /<?(https?:\/\/[^\s<>]+)>?/, /(\*{1,3}|_{1,3})(?![\s*_])(.*?[^\s*_])\7(?![\w*_])/].map((each) => each.source).join("|"), "gi");
  function signed(text) {
    const result = nothing(), signs = new RegExp(SIGNS);
    let done = 0;
    for (let found; text.length < 20000 && (found = signs.exec(text)); ) {
      const [all, char, , code, words, address, bare, sign, inside] = found;
      if (sign && /[\w*_]/.test(text[found.index - 1] || "")) { signs.lastIndex = found.index + sign.length; continue; } // As in snake_case and 2*3*4.
      result.append(text.slice(done, found.index), char || bare || (code ? made("code", code.trim()) : address ? link(address, signed(words)) : !sign ? made("br")
        : sign.length === 1 ? made("em", signed(inside)) : made("strong", sign.length === 2 ? signed(inside) : made("em", signed(inside)))));
      done = found.index + all.length;
    }
    result.append(text.slice(done));
    return result;
  }
  /* A PDF gives every line as it stands on its page. Which ones go on with what the line before began? There that one is as long as usual
   * and has no end, and most of the lines after such a one begin with a small letter. Then one with a large letter goes on too, if its
   * first word had no room any more. Where no sentence ends at all, somebody only leaves the signs out. */
  function goesOn(rows) {
    const lines = rows.map((row) => row.trim()), open = lines.map((line) => line.length > 20 && !/[.!?:;]["'\u201d\u2019)]*$/.test(line));
    const words = lines.map((line) => !/^\(?(?:\p{L}|\d+|[ivx]+)[.)](?:\s|$)|^o\s|^\d+$/u.test(line)); // Not "a)", "2." or the number of a page.
    const small = lines.map((line, index) => open[index - 1] && words[index] && /^\p{Ll}(?!\p{Lu})/u.test(line));
    const long = lines.map(({ length }) => length).filter((_, index) => small[index + 1]).sort((one, other) => one - other), usual = long[long.length >> 1];
    const after = lines.map((line, index) => Boolean(line) && open[index - 1] && lines[index - 1].length > usual * 0.7), most = after.filter(Boolean).length / 2;
    if (!usual || after.filter((is, index) => is && small[index]).length < most || !lines.some((line) => /[.!?](?:\s|$)/.test(line))) return [];
    const full = (line, before) => /^["'(\u201c\u2018]?[\p{L}\p{N}]/u.test(line) && before.length + 1 + line.split(" ")[0].length > usual * 0.9;
    return lines.map((line, index) => after[index] && (small[index] || (words[index] && full(line, lines[index - 1]))));
  }
  const between = (before) => (/\p{L}[-\u2010]$/u.test(before.trim()) ? "" : " ");
  /* On a Mac every line of a PDF comes as a paragraph, in the formatted form too. */
  function linesOfPages(body) {
    const rows = [...body.querySelectorAll("p:not([class*=Mso])")], on = goesOn(rows.map((row) => row.textContent));
    rows.forEach((row, index) => {
      const before = rows[index - 1];
      if (!on[index] || row.previousElementSibling !== before) return;
      row.prepend(...before.childNodes, between(before.textContent));
      before.remove();
    });
  }
  function written(text) {
    const rows = text.split("\n"), on = goesOn(rows), lines = [];
    const add = (kind, words, more) => { if (words) lines.push({ kind, ...more, node: signed(words) }); };
    const cells = (row) => row.trim().replace(/^\||\|$/g, "").replace(/\\\|/g, "\0").split("|").map((cell) => inOneLine([signed(cell.replace(/\0/g, "|").trim())]));
    let code = null;
    const close = () => { if (code?.childNodes.length) lines.push({ kind: "text", node: code }); code = null; };
    for (let index = 0; index < rows.length; index += 1) {
      const row = rows[index], line = row.trim(), last = lines[lines.length - 1];
      let found;
      if (/^(?:```|~~~)/.test(line)) { if (code) close(); else code = nothing(); }
      else if (code) { if (line) code.append(code.childNodes.length ? made("br") : "", made("code", line)); }
      else if (/^([-*_=])(?:\s*\1){2,}$/.test(line)) continue; // A line across the page.
      else if (/^\|.*\|$/.test(line) && /^\|(?:\s*:?-+:?\s*\|)+$/.test((rows[index + 1] || "").trim())) {
        const grid = [cells(row)];
        for (index += 1; /^\s*\|.*\|\s*$/.test(rows[index + 1] || ""); index += 1) grid.push(cells(rows[index + 1]));
        lines.push(...tableOf(grid));
      } else if ((found = /^(#{1,6})\s+(.*?)(?:\s+#+)?$/.exec(line)) && !(found[1] === "#" && (rows.length < 2 || /^[a-z]/.test(found[2])))) add("heading", found[2], { level: found[1].length });
      else if ((found = /^([-*+\u2022\u2023\u25aa\u25cf\u25e6\u00b7]\s+)(?:\[[ x]\]\s+)?(.+)$/i.exec(line))) add("list", found[2], { ordered: false, sign: found[1] });
      else if ((found = /^((\d{1,3})[.)]\s+)(.+)$/.exec(line))) add("list", found[3], { ordered: true, sign: found[1], number: Number(found[2]) });
      else if ((found = /^>[>\s]*(.*)$/.exec(line))) add("quote", found[1]);
      else if (on[index] && /^(?:list|quote|text)$/.test(last?.kind)) last.node.append(between(rows[index - 1]), signed(line));
      else if (line && /^(?: {2}|\t)/.test(row) && last?.kind === "list") last.node.append(made("br"), signed(line));
      else if (line) add("text", row.replace(/\s+/g, " ")); // With the space at its ends: it can go on in a sentence.
    }
    close();
    return lines;
  }

  /* ---------------------------------------------------------------- the parts */
  /* Lines of a list or of a quote are one part together, up to the 200 that a part can have. Every numbered list of an article begins
   * with 1 and counts on, so where other paragraphs stand between the numbers, they are words. So is a sign that only one line begins
   * with. */
  function grouped(lines) {
    const parts = [], times = {}, sort = ({ sign, ordered }) => (ordered ? "1" : /^[-*+]/.test(sign) ? sign[0] : "\u2022");
    const words = (node, sign) => { node.prepend(sign); return { kind: "text", nodes: [node] }; };
    for (const line of lines) if (line.sign) times[sort(line)] = (times[sort(line)] || 0) + 1;
    for (const line of lines) {
      const { kind, level, ordered, node, nodes = [node], rows, sign } = line, last = parts[parts.length - 1];
      if (sign && times[sort(line)] < 2) { parts.push(words(node, sign)); continue; }
      const alike = last?.kind === kind && last.nodes.length < 200 && (kind === "quote" || (kind === "list" && last.ordered === ordered)), before = alike ? last.numbers[last.numbers.length - 1] : 0;
      const number = line.number || before + 1;
      if (alike && !(line.number === 1 && before > 1)) { last.nodes.push(node); last.numbers.push(number); last.signs.push(sign); }
      else parts.push({ kind, level, ordered, nodes, rows, numbers: [number], signs: [sign] });
    }
    const numbered = parts.filter((part) => part.ordered);
    const counts = ({ numbers }, next) => numbers.every((number, index) => number === index + 1 || (number === 1 && numbers[1] === 1)) && !(next?.numbers[0] > 1);
    return parts.flatMap((part) => (!part.ordered || counts(part, numbered[numbered.indexOf(part) + 1]) ? [part]
      : part.nodes.map((node, index) => words(node, part.signs[index] || `${part.numbers[index]}. `))));
  }
  const formatted = (lines) => lines.some(({ kind, node }) => kind !== "text" || node.querySelector(":not(br)"));
  /* An editor for programmers gives its colours along with the signs, so what it gives looks formatted and isn't. */
  const hasSigns = (lines) => lines.some(({ node }) => node && /^\s*#{1,6} \S|\*\*\S.*\S\*\*|\]\((?:https?:|\/)/.test(node.textContent));

  /* Some PDFs have "fi" as one sign, and one that nobody sees where a word goes on in the next line. */
  const plain = (words) => words.replace(/\u00ad(?: *\n|<\/p>\s*<p\b[^>]*>)?/g, "").replace(/[\ufb00-\ufb06]/g, (sign) => sign.normalize("NFKC"));

  return (html, text) => {
    const { body } = new DOMParser().parseFromString(plain(html), "text/html");
    linesOfPages(body);
    const lines = copied(body), bare = !formatted(lines), words = plain(text), read = bare || hasSigns(lines) ? written(words) : [];
    const wrapped = bare && goesOn(words.split("\n")).includes(true); // Its line breaks come from the width of a page, as in a plain e-mail.
    return grouped(formatted(read) || wrapped || !lines.length ? read : withLists(lines));
  };
})();

/* Whether there are pictures among copied words. They stay behind, because only the program they come from can show them. Many don't say how
 * large they are, and small ones are signs, such as an emoji. */
function picturesAmong(html) {
  const size = (picture, name) => parseFloat(picture.getAttribute(name) || picture.style[name]) || Infinity;
  return [...new DOMParser().parseFromString(html, "text/html").images].some((picture) => Math.min(size(picture, "width"), size(picture, "height")) > 47);
}

/* Where a link goes. One within the founder's website has the address of this page in front when it is copied here. */
function withoutThisPage(address) {
  const page = location.href.split("#")[0];
  return address.startsWith(`${page}#`) ? address.slice(page.length) : address.startsWith(`${location.origin}/`) ? address.slice(location.origin.length) : address;
}
