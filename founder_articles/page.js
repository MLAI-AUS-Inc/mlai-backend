/* The editor inside the page. It runs alone in a sealed frame: it cannot reach the network, so every save goes
 * through the app around it as a message, and comes back as the changed parts drawn by the server. */
(() => {
  "use strict";
  const start = JSON.parse(document.getElementById("mlai-start").textContent);
  const RICH = new Set(["text", "heading", "list", "quote", "question", "table"]);
  const BECOMES = [["text", "Text", {}], ["heading", "Heading", { level: 2 }], ["heading", "Small heading", { level: 3 }],
    ["list", "List", {}], ["list", "Numbered list", { ordered: true }], ["quote", "Quote", {}]];
  const ADDS = [["text", "Text"], ["heading", "Heading"], ["list", "List"], ["quote", "Quote"], ["question", "Question and answer"]];
  const HINTS = { title: "Title", description: "A sentence that says what this article is about", text: "Write here", question: "Question",
    name: "Name of the author", role: "Role", bio: "A few words about the author" };

  /* ---------------------------------------------------------------- talking to the app */
  const waiting = new Map();
  let asked = 0;
  function send(message) {
    const out = { source: "mlai-article", v: 1, key: start.key, ...message };
    const phone = window.flutter_inappwebview;
    if (phone && phone.callHandler) phone.callHandler("mlaiArticle", out);
    else if (window.parent !== window) window.parent.postMessage(out, "*");
  }
  function ask(verb, body) {
    return new Promise((resolve) => {
      const id = ++asked;
      const timer = setTimeout(() => { waiting.delete(id); resolve({ status: 0 }); }, 60000);
      waiting.set(id, (answer) => { clearTimeout(timer); waiting.delete(id); resolve(answer); });
      send({ type: "ask", id, verb, body });
    });
  }
  window.addEventListener("message", (event) => {
    const data = event.data;
    if ((event.source !== window.parent && event.source !== window) || !data || data.source !== "mlai-app" || data.key !== start.key) return;
    if (data.type === "answer" && waiting.has(data.id)) waiting.get(data.id)({ status: data.status || 0, body: data.body || {} });
    else if (data.type === "undo" || data.type === "redo") step(data.type);
    else if (data.type === "save") save();
    else if (data.type === "show") reveal(data.part);
    else if (data.type === "check") check();
    else if (data.type === "look") bar.host.dataset.appearance = data.appearance || "";
  });

  /* ---------------------------------------------------------------- the article on the page */
  let number = start.number;
  let details = start.details;
  let notes = start.notes;
  let about = { version: start.version, notReady: start.notReady }; // What publishing asks for.
  let can = { undo: start.undo, redo: start.redo };
  let working = start.working || {};
  const fresh = new Set(); // Parts on the page that hold no words yet, so nothing is saved for them.
  const dirty = new Set(); // Parts with words that are not saved yet.
  const all = (selector, root = document) => [...root.querySelectorAll(selector)];
  const quoted = (id) => `[data-part="${CSS.escape(id)}"]`;
  const outer = (id) => all(quoted(id));
  const pieces = (id) => outer(id).flatMap((element) => [...(element.dataset.at ? [element] : []), ...all("[data-at]", element)]);
  const partOf = (node) => (node && (node.nodeType === 1 ? node : node.parentElement)?.closest("[data-part]")) || null;
  const pieceOf = (node) => (node && (node.nodeType === 1 ? node : node.parentElement)?.closest("[data-at]")) || null;
  const idOf = (node) => partOf(node)?.dataset.part || "";
  const kindOf = (id) => outer(id)[0]?.dataset.kind || "";
  const wordsOf = (element) => element.textContent.replace(/[\u200b\ufeff]/g, "").replace(/\u00a0/g, " ").trim();
  const isEmpty = (id) => pieces(id).every((piece) => !wordsOf(piece));
  const inBody = (id) => Boolean(kindOf(id));
  const newId = () => `p${[...crypto.getRandomValues(new Uint8Array(6))].map((byte) => byte.toString(16).padStart(2, "0")).join("")}`;
  const press = () => [...crypto.getRandomValues(new Uint8Array(16))].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  const order = () => [...new Set(all("[data-part][data-kind]").map((element) => element.dataset.part))];

  function plainOnly(piece) {
    const at = piece.dataset.at;
    return !RICH.has(kindOf(idOf(piece))) || at === "question";
  }
  function ready(root = document) {
    const found = [...(root.nodeType === 1 && root.dataset.at ? [root] : []), ...all("[data-at]", root)];
    for (const piece of found) {
      piece.setAttribute("contenteditable", "true");
      if (kindOf(idOf(piece)) === "code") piece.setAttribute("contenteditable", "plaintext-only");
      piece.setAttribute("spellcheck", "true");
      piece.dataset.hint = HINTS[idOf(piece)] || HINTS[piece.dataset.at] || HINTS.text;
      if (piece.dataset.at.startsWith("items") && kindOf(idOf(piece)) === "question") piece.dataset.hint = "Answer";
    }
    for (const link of all("a[href]", root)) link.setAttribute("draggable", "false");
    all("[data-mlai-coming]").forEach((element) => element.remove());
    for (const [id, kind] of Object.entries(working)) {
      const spare = id === "main-picture" && document.querySelector('template[data-mlai-spare="main-picture"]'), last = outer(id).pop();
      if (kind !== "add" && !spare) outer(id).forEach((element) => { element.dataset.working = kind; });
      else (spare || last)?.after(coming());
    }
    const noted = new Set(notes.map((note) => note.part));
    for (const element of all("[data-part]")) element.toggleAttribute("data-note", noted.has(element.dataset.part));
  }

  function coming() {
    const box = document.createElement("div");
    box.dataset.mlaiComing = "";
    box.setAttribute("role", "status");
    box.textContent = "Your new picture is being made. You can keep editing.";
    return box;
  }
  function fragment(html) {
    const holder = document.createElement("template");
    holder.innerHTML = html;
    return holder.content;
  }
  /* Draw again what stands between two marks, wherever the website has such a place. */
  function drawBetween(name, htmls) {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_COMMENT), marks = [];
    while (walker.nextNode()) if (walker.currentNode.data === `mlai:${name}`) marks.push(walker.currentNode);
    marks.slice(0, htmls.length).forEach((mark, index) => {
      while (mark.nextSibling && mark.nextSibling.data !== `mlai:${name}-end`) mark.nextSibling.remove();
      mark.after(fragment(htmls[index]));
    });
  }
  function drawBody(html) {
    const held = hold();
    drawBetween("body", [html]);
    fresh.clear();
    ready();
    held();
  }
  /* Remember where the founder is typing and what they typed, across a redraw. */
  function hold() {
    const piece = pieceOf(document.activeElement);
    if (!piece || !piece.isContentEditable) return () => {};
    const id = idOf(piece), at = piece.dataset.at, html = piece.innerHTML, unsaved = dirty.has(id), place = caretAt(piece);
    return () => {
      const again = pieces(id).find((other) => other.dataset.at === at);
      if (!again) return;
      if (unsaved) again.innerHTML = html;
      again.focus({ preventScroll: true });
      putCaret(again, place);
    };
  }
  function drawPart(id, html) {
    const old = outer(id);
    if (html === null) {
      if (old.length && !fresh.has(id)) takeAway(id);
      return;
    }
    if (dirty.has(id) || old.some((element) => element.contains(document.activeElement))) { stale.add(id); return; }
    if (!old.length) return;
    const made = fragment(html);
    old[0].before(made);
    old.forEach((element) => element.remove());
    outer(id).forEach((element) => ready(element));
  }
  const stale = new Set(); // Parts the server drew again while they were being typed in.
  function takeAway(id) {
    for (const element of outer(id)) {
      const parent = element.parentElement;
      element.remove();
      if (/^(UL|OL)$/.test(parent.tagName) && !parent.children.length && !parent.dataset.part) parent.remove();
    }
  }
  function drawAround(around) {
    for (const [name, value] of Object.entries(around || {})) {
      const [id, at = "text"] = name.split(".");
      if (id === "main-picture") {
        const spare = at === "url" && value && document.querySelector('template[data-mlai-spare="main-picture"]');
        if (spare) spare.replaceWith(spare.content);
        const painted = outer(id).find((element) => "mlaiPainted" in element.dataset); // The website shows it behind its words.
        if (painted && at === "url") painted.style.backgroundImage = value ? `url("${value.replace(/["\\]/g, encodeURIComponent)}")` : "none";
        if (painted) continue;
        const picture = outer(id).map((element) => (element.tagName === "IMG" ? element : element.querySelector("img"))).find(Boolean);
        if (picture && at === "url" && value && picture.getAttribute("src") !== value) { picture.removeAttribute("srcset"); picture.src = value; }
        if (picture && at === "url") outer(id).forEach((element) => { element.hidden = !value; });
        if (picture && at === "alt") picture.alt = value;
        continue;
      }
      for (const piece of pieces(id)) {
        if (piece.dataset.at === at && piece !== document.activeElement && !dirty.has(id) && piece.textContent !== value) piece.textContent = value;
      }
    }
  }
  function takeIn(body, { flash = false } = {}) {
    if (typeof body.number !== "number") return;
    number = body.number;
    can = { undo: body.undo, redo: body.redo };
    details = body.details || details;
    notes = body.notes || notes;
    about = { version: body.version, notReady: body.notReady };
    working = body.working || {};
    if (typeof body.body === "string") drawBody(body.body);
    if (body.contents) drawBetween("contents", body.contents);
    for (const [id, html] of Object.entries(body.parts || {})) if (typeof body.body !== "string") drawPart(id, html);
    drawAround(body.around);
    all("[data-working]").forEach((element) => { if (!working[element.dataset.part]) delete element.dataset.working; });
    ready();
    if (flash) show(body.changed || Object.keys(body.parts || {}));
    bar.draw();
  }
  function show(ids) {
    const found = ids.flatMap(outer);
    found.forEach((element) => { element.dataset.new = ""; setTimeout(() => delete element.dataset.new, 1700); });
    if (found[0]) {
      const box = found[0].getBoundingClientRect();
      if (box.top < 60 || box.bottom > innerHeight - 60) bring(found[0]);
    }
  }
  /* The page goes there by itself, so the bar looks for its place again once the page stands still. */
  let still = 0;
  function moving() { clearTimeout(still); still = setTimeout(() => { removeEventListener("scroll", moving); bar.settle(); }, 120); }
  function bring(element) {
    addEventListener("scroll", moving, { passive: true });
    moving();
    element.scrollIntoView({ block: "center", behavior: "smooth" });
  }
  function reveal(id) { choose(id); show([id]); }
  /* Go to the next place the writer marked, from the top of the page down. */
  let checked = "";
  async function check() {
    await save();
    const key = (note) => `${note.part} ${note.words}`;
    const top = (note) => outer(note.part)[0]?.getBoundingClientRect().top ?? Infinity;
    const places = [...notes].sort((one, other) => top(one) - top(other));
    if (!places.length) return;
    const note = places[(places.findIndex((other) => key(other) === checked) + 1) % places.length];
    checked = key(note);
    if (outer(note.part).length) reveal(note.part);
    else choose("");
    bar.note(note);
  }

  /* ---------------------------------------------------------------- saving */
  let queue = [];
  let sending = null;
  let timer = 0;
  let trouble = "";
  let composing = false;
  const wait = (time) => new Promise((resolve) => setTimeout(resolve, time));
  function tell() {
    const busy = Boolean(sending) || queue.length > 0 || dirty.size > 0;
    send({ type: "state", number, saved: !busy && !trouble, saving: busy, trouble, undo: can.undo || busy, redo: can.redo && !busy,
      title: wordsOf(pieces("title")[0] || document.createElement("i")), working: Object.keys(working), notes: notes.length, ...about });
  }
  function touch(id) {
    if (!id) return;
    dirty.add(id);
    clearTimeout(timer);
    timer = setTimeout(save, 900);
    tell();
  }
  function values(id) {
    const kind = kindOf(id), own = pieces(id), found = { html: true };
    const items = own.filter((piece) => piece.dataset.at.startsWith("items."));
    if (kind === "text" || kind === "heading") found.text = own[0].innerHTML;
    if (kind === "heading") found.level = Number(outer(id)[0].tagName.slice(1)) || 2;
    if (kind === "list") found.ordered = outer(id)[0].tagName === "OL";
    if (kind === "question") found.question = wordsOf(own.find((piece) => piece.dataset.at === "question"));
    if (kind === "list" || kind === "quote" || kind === "question") found.items = items.map((piece) => piece.innerHTML);
    return found;
  }
  function before(id) {
    const known = order();
    return known.slice(0, known.indexOf(id)).filter((other) => !fresh.has(other)).pop() || "";
  }
  function collect() {
    for (const id of [...dirty]) {
      dirty.delete(id);
      const kind = kindOf(id);
      if (!outer(id).length) continue;
      if (fresh.has(id)) {
        if (isEmpty(id)) continue;
        fresh.delete(id);
        queue.push({ do: "add", after: before(id), part: { id, kind, ...values(id) } });
      } else if (inBody(id) && RICH.has(kind) && kind !== "table" && isEmpty(id)) {
        fresh.add(id);
        queue.push({ do: "remove", part: id });
      } else if (kind === "list" || kind === "quote" || kind === "question") {
        const { html, items, question } = values(id);
        if (question) queue.push({ do: "words", part: id, at: "question", html: escaped(question) });
        queue.push({ do: "set", part: id, values: { html, items } });
      } else {
        const seen = new Set();
        for (const piece of pieces(id)) {
          if (seen.has(piece.dataset.at) || (id === "title" && !wordsOf(piece))) continue;
          if (piece.dataset.was === piece.innerHTML) continue;
          piece.dataset.was = piece.innerHTML;
          seen.add(piece.dataset.at);
          queue.push({ do: "words", part: id, at: piece.dataset.at, html: piece.innerHTML });
        }
      }
    }
  }
  const escaped = (text) => { const holder = document.createElement("i"); holder.textContent = text; return holder.innerHTML; };
  async function save() {
    clearTimeout(timer);
    if (composing) { timer = setTimeout(save, 500); return; }
    collect();
    if (sending || !queue.length) { tell(); return sending; }
    sending = deliver();
    tell();
    await sending;
    sending = null;
    if (queue.length || dirty.size) await save();
    else tell();
  }
  async function deliver() {
    let commands = queue.splice(0, 50), name = press(), pause = 1000;
    for (;;) {
      const { status, body } = await ask("edits", { number, press: name, commands });
      if (status >= 200 && status < 300) { trouble = ""; takeIn(body); return; }
      if (status === 409 && typeof body.number === "number") {
        // Somebody else changed the same words. Theirs are in the history; the ones being typed now are kept.
        takeIn(body);
        commands = commands.filter((command) => command.do === "add" || !inBody(command.part) || outer(command.part).length);
        if (!commands.length) return;
        name = press();
        bar.say("Someone else changed this just now. Your words were kept, and theirs are under Undo.");
        continue;
      }
      if (status === 0 || status === 401 || status === 408 || status === 429 || status >= 500) {
        trouble = "waiting"; // Also after a sign-in ran out: the app asks for a new one.
        tell();
        await wait(pause);
        pause = Math.min(pause * 2, 15000);
        continue;
      }
      bar.say(body.detail || "That change could not be kept.");
      const latest = await ask("latest", {});
      if (latest.status === 200) takeIn(latest.body);
      trouble = "";
      return;
    }
  }
  async function step(verb) {
    await save();
    if (sending) await sending;
    const { status, body } = await ask(verb, { press: press() });
    if (status >= 200 && status < 300) takeIn(body, { flash: true });
    else bar.say(body?.detail || "That did not work. Check your connection and try again.");
    tell();
  }
  /* A change someone asked for is made elsewhere and takes a while. */
  let looking = false;
  async function lookAgain() {
    if (looking) return;
    looking = true;
    for (let pause = 2500; Object.keys(working).length; pause = Math.min(pause + 500, 8000)) {
      await wait(pause);
      if (dirty.size || sending) continue;
      const { status, body } = await ask("latest", { number });
      if (status !== 200) continue;
      const hoped = Object.keys(working);
      takeIn(body, { flash: true });
      hoped.forEach((id) => { if (body.failed && body.failed[id]) bar.say(body.failed[id]); });
      tell();
    }
    looking = false;
  }

  /* Someone who comes back here sees what was changed on another device meanwhile. */
  let seen = Date.now();
  async function catchUp() {
    const calm = () => !sending && !dirty.size && !queue.length;
    if (!calm() || Date.now() - seen < 20000) return;
    seen = Date.now();
    const { status, body } = await ask("latest", { number });
    if (status !== 200 || body.number === number || !calm()) return;
    takeIn(body);
    tell();
  }

  /* ---------------------------------------------------------------- the caret */
  function lengthTo(piece, node, offset) {
    const range = document.createRange();
    range.selectNodeContents(piece);
    range.setEnd(node, offset);
    return range.toString().length;
  }
  function caretAt(piece) {
    const selection = getSelection();
    return selection.rangeCount && piece.contains(selection.anchorNode) ? lengthTo(piece, selection.anchorNode, selection.anchorOffset) : Infinity;
  }
  function spotAt(piece, place) {
    const walker = document.createTreeWalker(piece, NodeFilter.SHOW_TEXT);
    let left = place;
    while (walker.nextNode()) {
      if (left <= walker.currentNode.length) return [walker.currentNode, left];
      left -= walker.currentNode.length;
    }
    return [piece, piece.childNodes.length];
  }
  function putCaret(piece, from, to = from) { getSelection().setBaseAndExtent(...spotAt(piece, from), ...spotAt(piece, to)); }
  /* The selected words as a place in the article, because the page may be drawn again before they are used. */
  function selected() {
    const selection = getSelection(), range = selection.rangeCount ? selection.getRangeAt(0) : null, piece = pieceOf(range?.startContainer);
    if (!piece || !piece.contains(range.endContainer)) return null;
    return { id: idOf(piece), at: piece.dataset.at, from: lengthTo(piece, range.startContainer, range.startOffset), to: lengthTo(piece, range.endContainer, range.endOffset) };
  }
  function go(piece, place = 0) {
    if (!piece) return;
    piece.focus({ preventScroll: true });
    putCaret(piece, place);
    piece.scrollIntoView({ block: "nearest" });
  }
  const editable = () => all("[data-at]").filter((piece) => piece.isContentEditable && piece.offsetParent !== null);
  const beside = (piece, step) => { const list = editable(); return list[list.indexOf(piece) + step]; };
  function atEdge(piece, end) {
    const selection = getSelection();
    if (!selection.isCollapsed) return false;
    const length = piece.textContent.length, place = caretAt(piece);
    return end ? place >= length : place === 0;
  }

  /* ---------------------------------------------------------------- writing */
  function make(kind) {
    const id = newId();
    const holder = document.createElement("div");
    holder.append(fragment(start.fresh[kind].replaceAll("p-new", id)));
    fresh.add(id);
    return { id, elements: [...holder.children] };
  }
  function place(id, made, after = true) {
    const list = outer(id);
    let mark = after ? list[list.length - 1] : list[0];
    // A source stands inside a list that is not a part, and new words go beside that list.
    while (mark.parentElement && /^(UL|OL)$/.test(mark.parentElement.tagName) && !mark.parentElement.dataset.part) mark = mark.parentElement;
    if (after) mark.after(...made.elements); else mark.before(...made.elements);
    made.elements.forEach((element) => { element.removeAttribute("id"); ready(element); });
    return pieces(made.id)[0];
  }
  function restAfterCaret(piece) {
    const range = getSelection().getRangeAt(0);
    range.deleteContents();
    range.setEndAfter(piece.lastChild || piece);
    if (!piece.lastChild) return document.createDocumentFragment();
    const rest = range.extractContents();
    all("a,strong,b,em,i,code", piece).forEach((element) => { if (!element.textContent) element.remove(); });
    return rest;
  }
  function renumber(id) {
    pieces(id).filter((piece) => piece.dataset.at.startsWith("items.")).forEach((piece, index) => { piece.dataset.at = `items.${index}`; });
  }
  function enter(piece) {
    const id = idOf(piece), kind = kindOf(id), at = piece.dataset.at;
    if (!inBody(id) || kind === "picture" || kind === "button" || kind === "source" || kind === "file") return go(beside(piece, 1));
    if (kind === "table") {
      const [name, row, column] = at.split(".");
      const below = name === "head" ? `rows.0.${row}` : `rows.${Number(row) + 1}.${column}`;
      return go(pieces(id).find((other) => other.dataset.at === below) || beside(piece, 1));
    }
    if (at === "question") return go(beside(piece, 1));
    if (at === "text") {
      if (wordsOf(piece) && atEdge(piece, false)) { place(id, make("text"), false); return; }
      const rest = restAfterCaret(piece);
      const next = place(id, make("text"));
      next.append(rest);
      if (wordsOf(next)) touch(idOf(next)); else next.textContent = "";
      touch(id);
      return go(next);
    }
    const items = pieces(id).filter((other) => other.dataset.at.startsWith("items."));
    if (!wordsOf(piece) && piece === items[items.length - 1]) {
      const next = place(id, make("text"));
      if (items.length > 1) { piece.remove(); touch(id); } else if (kind !== "question") takeAway(id);
      return go(next);
    }
    const rest = restAfterCaret(piece);
    const next = piece.cloneNode(false);
    next.removeAttribute("id");
    next.append(rest);
    if (!wordsOf(next)) next.textContent = "";
    piece.after(next);
    renumber(id);
    ready(next);
    touch(id);
    go(next);
  }
  function backspace(piece) {
    const id = idOf(piece), kind = kindOf(id), at = piece.dataset.at;
    if (!inBody(id)) return false;
    const previous = beside(piece, -1), empty = !wordsOf(piece);
    if (kind === "heading" && !empty) { become(id, "text", {}); return true; }
    if (at.startsWith("items.") && at !== "items.0" && previous && idOf(previous) === id) {
      const place = previous.textContent.length;
      previous.append(...piece.childNodes);
      piece.remove();
      renumber(id);
      touch(id);
      go(previous, place);
      return true;
    }
    if ((kind === "text" || kind === "heading" || (kind === "list" && isEmpty(id)) || (kind === "quote" && isEmpty(id))) && previous) {
      const joins = ["text", "list", "quote"].includes(kindOf(idOf(previous)));
      if (!empty && !joins) return true;
      const place = previous.textContent.length;
      if (!empty) { previous.append(...piece.childNodes); touch(idOf(previous)); }
      remove(id);
      go(previous, place);
    }
    return true;
  }
  function remove(id) {
    dirty.delete(id);
    const saved = !fresh.has(id);
    fresh.delete(id);
    if (id === "main-picture") outer(id).forEach((element) => { element.hidden = true; }); else takeAway(id);
    if (saved) { queue.push({ do: "remove", part: id }); save(); }
  }
  function become(id, kind, more) {
    const piece = pieces(id)[0], place = piece ? caretAt(piece) : 0;
    if (fresh.has(id)) {
      const next = place_new(id, kind);
      go(next);
      return;
    }
    collect();
    queue.push({ do: "become", part: id, kind, ...more });
    document.activeElement?.blur?.();
    save().then(() => ask("latest", {})).then(({ status, body }) => {
      if (status === 200) takeIn(body);
      go(pieces(id)[0], place);
    });
  }
  function place_new(id, kind) {
    const next = place(id, make(kind));
    fresh.delete(id);
    dirty.delete(id);
    takeAway(id);
    return next;
  }
  function move(id, by) {
    const known = order().filter((other) => !fresh.has(other)), index = known.indexOf(id), target = index + by;
    if (index < 0 || target < 0 || target >= known.length) return;
    collect();
    queue.push({ do: "move", part: id, after: by < 0 ? known[target - 1] || "" : known[target] });
    const own = outer(id), others = outer(known[target]);
    if (own[0].parentElement === others[0].parentElement) {
      if (by < 0) others[0].before(...own); else others[others.length - 1].after(...own);
      save();
    } else save().then(() => ask("latest", {})).then(({ status, body }) => { if (status === 200) takeIn(body); });
    own[0].scrollIntoView({ block: "nearest" });
    bar.draw();
  }

  /* ---------------------------------------------------------------- pasting */
  const KEEP = { STRONG: "strong", B: "strong", EM: "em", I: "em", CODE: "code", A: "a" };
  function kept(node) {
    if (node.nodeType === 3) return document.createTextNode(node.data.replace(/\s+/g, " "));
    const result = document.createDocumentFragment();
    if (node.nodeType !== 1 && node.nodeType !== 11) return result;
    if (node.nodeType === 1 && /^(SCRIPT|STYLE|TEMPLATE|SVG|HEAD|TITLE)$/i.test(node.tagName)) return result;
    let holder = result;
    if (KEEP[node.tagName]) {
      holder = document.createElement(KEEP[node.tagName]);
      if (node.tagName === "A" && /^(https?:|mailto:|tel:|\/)/i.test(node.getAttribute("href") || "")) holder.setAttribute("href", node.getAttribute("href"));
      result.append(holder);
    }
    node.childNodes.forEach((child) => holder.append(kept(child)));
    return result;
  }
  function insert(node) {
    const range = getSelection().getRangeAt(0);
    range.deleteContents();
    const last = node.nodeType === 11 ? node.lastChild : node;
    range.insertNode(node);
    if (last) { range.setStartAfter(last); range.collapse(true); }
    getSelection().removeAllRanges();
    getSelection().addRange(range);
  }
  function paste(event, piece) {
    event.preventDefault();
    const data = event.clipboardData, text = (data?.getData("text/plain") || "").replace(/\r\n?/g, "\n"), id = idOf(piece), kind = kindOf(id);
    if (kind === "code") { document.execCommand("insertText", false, text); return; }
    const address = text.trim();
    if (!plainOnly(piece) && !getSelection().isCollapsed && /^https?:\/\/\S+$/.test(address)) { document.execCommand("createLink", false, address); touch(id); return; }
    const lines = text.split(/\n+/).map((line) => line.trim()).filter(Boolean);
    if (plainOnly(piece) || kind === "table" || kind === "heading") { insert(document.createTextNode(lines.join(" "))); touch(id); return; }
    const html = data?.getData("text/html") || "";
    if (lines.length < 2) {
      const source = html ? new DOMParser().parseFromString(html, "text/html").body : document.createTextNode(text);
      insert(html ? kept(source) : source);
      touch(id);
      return;
    }
    let current = piece;
    lines.forEach((line, index) => {
      if (index) { enter(current); current = pieceOf(document.activeElement); }
      insert(document.createTextNode(line.replace(/^([-*\u2022]|\d+[.)])\s+/, "")));
      touch(idOf(current));
    });
  }

  /* ---------------------------------------------------------------- the bar with the tools */
  let chosen = "";
  function choose(id) {
    all("[data-chosen]").forEach((element) => delete element.dataset.chosen);
    chosen = id;
    if (id && !pieceOf(document.activeElement)) outer(id).forEach((element) => { element.dataset.chosen = ""; });
    bar.close();
    bar.draw();
  }
  const bar = (() => {
    const host = document.createElement("div");
    host.setAttribute("data-mlai-bar", "");
    host.style.cssText = "all:initial;position:absolute;left:0;top:0;width:0;height:0;z-index:2147483647";
    const root = host.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent = `
      *{box-sizing:border-box;font:600 14px/1.2 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
      .bar{position:absolute;display:flex;align-items:center;gap:2px;background:#1a1a1a;color:#f5f0e6;padding:4px;border-radius:9px;box-shadow:0 6px 22px rgba(0,0,0,.28);max-width:calc(100vw - 16px)}
      .bar[hidden],.panel[hidden],.say[hidden]{display:none}.bar[data-aside]{visibility:hidden}
      button{appearance:none;border:0;background:transparent;color:inherit;min-width:36px;height:36px;padding:0 9px;border-radius:6px;cursor:pointer;white-space:nowrap;display:inline-flex;align-items:center;justify-content:center;gap:5px;flex:none}
      button:hover{background:#3a3a38}button:focus-visible,input:focus-visible,textarea:focus-visible{outline:2px solid #fefc22;outline-offset:1px}
      button[aria-pressed=true],button[aria-expanded=true]{background:#f5f0e6;color:#1a1a1a}button:disabled{opacity:.35;cursor:default}
      i{width:1px;height:22px;background:#55554f;flex:none;margin:0 3px}.b{font-weight:800}.it{font-style:italic;font-family:Georgia,serif}
      .panel{position:absolute;background:#1a1a1a;color:#f5f0e6;padding:8px;border-radius:9px;box-shadow:0 6px 22px rgba(0,0,0,.28);display:flex;flex-direction:column;gap:6px;width:min(340px,calc(100vw - 16px))}
      .panel.menu{width:auto;min-width:180px;gap:0;padding:4px}.panel.menu button{justify-content:flex-start;height:38px}
      label{display:flex;flex-direction:column;gap:5px;font-weight:600}small{font-weight:400;font-size:13px;line-height:1.4;color:#cfc9bd}
      input,textarea{font-weight:400;font-size:16px;line-height:1.4;width:100%;background:#f5f0e6;color:#1a1a1a;border:0;border-radius:5px;padding:8px 9px}
      textarea{min-height:76px;resize:vertical}.row{display:flex;gap:6px;justify-content:flex-end}.main{background:#f5f0e6;color:#1a1a1a}.main:hover{background:#fff}
      .say{position:fixed;left:50%;transform:translateX(-50%);bottom:18px;background:#1a1a1a;color:#f5f0e6;padding:10px 14px;border-radius:9px;max-width:min(520px,calc(100vw - 24px));font-weight:500;line-height:1.4;box-shadow:0 6px 22px rgba(0,0,0,.28)}
      :host([data-appearance=kindness]) .bar,:host([data-appearance=kindness]) .panel,:host([data-appearance=kindness]) .say,:host([data-appearance=kindness]) button,:host([data-appearance=kindness]) input,:host([data-appearance=kindness]) textarea{border-radius:0}
      @media (max-width:699px){.bar{position:fixed;left:0;right:0;max-width:none;border-radius:0;overflow-x:auto;padding:6px max(6px,env(safe-area-inset-left)) calc(6px + env(safe-area-inset-bottom));scrollbar-width:none}
        button{min-width:44px;height:44px}.panel{position:fixed;left:8px;right:8px;width:auto}.say{bottom:84px}}`;
    const strip = document.createElement("div"), panel = document.createElement("div"), note = document.createElement("div");
    strip.className = "bar"; strip.setAttribute("role", "toolbar"); strip.setAttribute("aria-label", "Change this part");
    panel.className = "panel"; note.className = "say"; note.setAttribute("role", "status");
    strip.hidden = panel.hidden = note.hidden = true;
    root.append(style, strip, panel, note);
    document.documentElement.append(host);
    let kept = null, quiet = 0, opened = "";

    const button = (label, action, { title = label, cls = "", pressed, disabled } = {}) => {
      const made = document.createElement("button");
      made.type = "button"; made.textContent = label; made.title = title; made.setAttribute("aria-label", title);
      if (cls) made.className = cls;
      if (pressed !== undefined) made.setAttribute("aria-pressed", String(Boolean(pressed)));
      made.disabled = Boolean(disabled);
      // Keep the words selected while a tool is pressed.
      for (const name of ["pointerdown", "mousedown"]) made.addEventListener(name, (event) => event.preventDefault());
      made.addEventListener("click", () => { if (root.activeElement === made && strip.contains(made)) back(); action(); });
      return made;
    };
    const line = () => document.createElement("i");
    const field = (label, value, { long = false, hint = "", help = "" } = {}) => {
      const holder = document.createElement("label"), input = document.createElement(long ? "textarea" : "input");
      holder.append(label, input);
      input.value = value; input.placeholder = hint;
      if (help) { const small = document.createElement("small"); small.textContent = help; holder.append(small); }
      return { holder, input };
    };
    function open(name, contents, menu = false) {
      if (opened === name) return close();
      hush();  // A passing message can lie where the panel goes.
      kept = selected();
      panel.replaceChildren(...contents);
      panel.classList.toggle("menu", menu);
      panel.hidden = false;
      opened = name;
      settle();
      if (document.hasFocus()) (panel.querySelector("input,textarea") || panel.querySelector(".main") || panel.querySelector("button"))?.focus({ preventScroll: true });
    }
    function close() { panel.hidden = true; opened = ""; }
    function back() {
      const piece = kept && pieces(kept.id).find((other) => other.dataset.at === kept.at);
      if (!piece) return null;
      piece.focus({ preventScroll: true });
      putCaret(piece, kept.from, kept.to);
      return piece;
    }
    const linkHere = () => (getSelection().anchorNode?.nodeType === 1 ? getSelection().anchorNode : getSelection().anchorNode?.parentElement)?.closest("[data-at] a");
    const row = (...buttons) => { const holder = document.createElement("div"); holder.className = "row"; holder.append(...buttons); return holder; };

    const isPicture = (id) => id === "main-picture" || kindOf(id) === "picture";
    const missing = (id) => (details.pictures || {})[id]?.made === false;
    function notePanel(note) {
      const words = document.createElement("small");
      words.textContent = note.text;
      close();
      const right = () => { close(); queue.push({ do: "settle", part: note.part, words: note.words }); save(); };
      open("note", [words, isPicture(note.part) && missing(note.part)
        ? row(button("Leave it out", () => { remove(note.part); choose(""); }), button("Make the picture", () => askFor(note.part, "", { picture: true }), { cls: "main", disabled: Boolean(working[note.part]) }))
        : row(button("This is right", right, { cls: "main" }))]);
      // A website that does not show this part, such as the author, still lets its note be read.
      if (strip.hidden) panel.style.cssText = "position:fixed;left:50%;right:auto;top:auto;bottom:18px;transform:translateX(-50%)";
    }
    function menuOf(name, choices) { open(name, choices.map(([label, action]) => button(label, () => { close(); action(); })), true); }
    function linkPanel(id) {
      const single = id in (details.links || {}), linked = single ? null : linkHere();
      const { holder, input } = field("Link", single ? details.links[id] : linked?.getAttribute("href") || "", { hint: "https://" });
      input.type = "url"; input.inputMode = "url";
      const apply = () => {
        let address = input.value.trim();
        if (address && !/^([a-z][a-z0-9+.-]*:|\/|#)/i.test(address)) address = `https://${address}`;
        close();
        if (single) { if (address) { queue.push({ do: "set", part: id, values: { link: address } }); save(); } return; }
        const piece = back(), anchor = linked && linkHere();
        if (!piece) return;
        if (anchor && !address) { const inside = [...anchor.childNodes]; anchor.replaceWith(...inside); }
        else if (anchor) anchor.setAttribute("href", address);
        else if (address && getSelection().isCollapsed) insert(Object.assign(document.createElement("a"), { href: address, textContent: address }));
        else if (address) document.execCommand("createLink", false, address);
        touch(idOf(piece));
      };
      input.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); apply(); } });
      open("link", [holder, row(...(linked ? [button("Remove link", () => { input.value = ""; apply(); })] : []), button("Save", apply, { cls: "main" }))]);
    }
    async function askFor(id, words, { picture = false, add = false } = {}) {
      close();
      await save();
      const { status, body } = await ask(picture ? "picture" : "change", { press: press(), number, part: id, words, ...(add ? { add } : {}) });
      if (status >= 200 && status < 300) { takeIn(body); lookAgain(); } else say(body?.detail || "That did not work. Please try again.");
      tell();
    }
    function askPanel(id, { add = false } = {}) {
      const picture = add || isPicture(id), first = add || !(details.pictures || {})[id];
      const { holder, input } = field(picture ? "What should the new picture show?" : "What should change here?", "", { long: true,
        hint: !picture ? "For example: shorter, and mention that we are in Melbourne" : first ? "For example: a gardener planting a young tree" : "Leave empty to try the same idea again",
        help: picture && (add || !missing(id)) ? start.picture_price || "" : "" });
      const go_on = () => {
        const words = input.value.trim();
        if ((!picture || add) && !words) input.focus();
        else askFor(id, words, { picture, add });
      };
      input.addEventListener("keydown", (event) => { if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) go_on(); });
      open("ask", [holder, row(button(picture ? "Make the picture" : "Change it", go_on, { cls: "main" }))]);
    }
    function describePanel(id) {
      const about = (details.pictures || {})[id] || { alt: "", caption: "" };
      const alt = field("What the picture shows", about.alt, { long: true, help: "Read aloud to people who can't see it, and used by search engines." });
      const caption = field("Caption under the picture", about.caption);
      const keep = () => {
        close();
        const changes = { alt: alt.input.value.trim(), ...(id === "main-picture" ? {} : { caption: caption.input.value.trim() }) };
        for (const [at, text] of Object.entries(changes)) if (text !== about[at]) queue.push({ do: "words", part: id, at, html: escaped(text) });
        save();
      };
      open("describe", [alt.holder, ...(id === "main-picture" ? [] : [caption.holder]), row(button("Save", keep, { cls: "main" }))]);
    }
    function rowTools(id) {
      const width = pieces(id).filter((piece) => piece.dataset.at.startsWith("head.")).length;
      const rows = () => { const found = []; pieces(id).forEach((piece) => { const [name, r, c] = piece.dataset.at.split("."); if (name === "rows") (found[r] ||= [])[c] = piece.innerHTML; }); return found; };
      const current = Number((pieceOf(document.activeElement)?.dataset.at.match(/^rows\.(\d+)/) || [])[1] ?? -1);
      const put = (next) => { collect(); queue.push({ do: "set", part: id, values: { html: true, rows: next } }); document.activeElement?.blur?.(); save(); };
      return [button("Add row", () => { const next = rows(); next.splice(current < 0 ? next.length : current + 1, 0, Array(width).fill("")); put(next); }),
        button("Delete row", () => { const next = rows(); next.splice(current, 1); put(next); }, { disabled: current < 0 })];
    }
    function draw() {
      // While a panel is open the words it is about still count as the ones being edited.
      const id = chosen, kind = kindOf(id), piece = document.activeElement === host ? kept && pieces(kept.id).find((other) => other.dataset.at === kept.at) : pieceOf(document.activeElement);
      const marked = notes.find((note) => note.part === id), whole = inBody(id) || id === "main-picture";
      const head = id === "title" || id === "description", bare = head && !(details.pictures || {})["main-picture"];
      if (!id || !outer(id).length || !(whole || marked || head)) { strip.hidden = true; close(); return; }
      const known = order(), index = known.indexOf(id), busy = Boolean(working[id]);
      const rich = piece && !plainOnly(piece);
      const has = (name) => { try { return document.queryCommandState(name); } catch { return false; } };
      // What helps most comes first: a phone shows only the first few tools without scrolling.
      const parts = [];
      if (marked) parts.push(button("Check this", () => (opened === "note" ? close() : notePanel(marked))));
      if ((head || ["text", "heading", "list", "quote", "question"].includes(kind)) && !fresh.has(id)) parts.push(button("Ask for a change", () => askPanel(id), { disabled: busy }));
      if (parts.length && (whole || bare)) parts.push(line());
      if (bare) parts.push(button("Add a main picture", () => askPanel("main-picture"), { disabled: Boolean(working["main-picture"]) }));
      if (rich && kind !== "heading") parts.push(button("B", () => { document.execCommand("bold"); touch(id); draw(); }, { title: "Bold", cls: "b", pressed: has("bold") }),
        button("I", () => { document.execCommand("italic"); touch(id); draw(); }, { title: "Italic", cls: "it", pressed: has("italic") }));
      if (rich || id in (details.links || {})) parts.push(button("Link", () => linkPanel(id)));
      if (["text", "heading", "list", "quote"].includes(kind)) parts.push(button("Style", () => menuOf("style", BECOMES.map(([to, label, more]) => [label, () => become(id, to, more)]))));
      if (kind === "table") parts.push(...rowTools(id));
      if (isPicture(id)) parts.push(button("New picture", () => askPanel(id), { disabled: busy }), ...(missing(id) ? [] : [button("Describe", () => describePanel(id))]));
      if (inBody(id)) parts.push(button("Add", () => menuOf("add", [...ADDS.map(([what, label]) => [label, () => go(place(id, make(what)))]),
        ...(busy || fresh.has(id) ? [] : [["Picture", () => askPanel(id, { add: true })]])])), line(),
        button("\u2191", () => move(id, -1), { title: "Move up", disabled: index <= 0 || fresh.has(id) }),
        button("\u2193", () => move(id, 1), { title: "Move down", disabled: index < 0 || index >= known.length - 1 || fresh.has(id) }), line());
      if (whole) parts.push(button("Delete", () => { const next = beside(pieces(id).pop() || document.body, 1); remove(id); choose(""); if (next && piece) go(next); }));
      const held = strip.contains(root.activeElement) ? root.activeElement.title : "";
      strip.replaceChildren(...parts);
      strip.hidden = false;
      if (held) parts.find((tool) => tool.title === held)?.focus();
      settle();
    }
    /* Beside the part on a wide screen, above the keyboard on a phone. */
    function settle() {
      if (strip.hidden) return;
      const view = window.visualViewport;
      if (innerWidth < 700) {
        const low = view ? Math.max(0, innerHeight - view.height - view.offsetTop) : 0;
        strip.style.cssText = `top:auto;bottom:${low}px`;
        panel.style.cssText = `top:auto;bottom:${low + strip.offsetHeight + 8}px`;
        return;
      }
      const boxes = outer(chosen).map((element) => element.getBoundingClientRect());
      if (!boxes.length) return;
      const top = Math.min(...boxes.map((box) => box.top)), bottom = Math.max(...boxes.map((box) => box.bottom)), left = Math.min(...boxes.map((box) => box.left));
      const tall = strip.offsetHeight, room = 10;
      let y = top - tall - room;
      if (y < 6) y = bottom + room + tall < innerHeight ? bottom + room : Math.max(6, Math.min(innerHeight - tall - 6, 6));
      const x = Math.max(8, Math.min(left, innerWidth - strip.offsetWidth - 8));
      strip.style.cssText = `left:${x + scrollX}px;top:${y + scrollY}px`;
      // The panel never covers the words it is about.
      const over = Math.min(y, top - room) - panel.offsetHeight - 6, under = Math.max(y + tall, bottom + room) + 6;
      const at = over >= 6 ? over : Math.min(under, innerHeight - panel.offsetHeight - 6);
      panel.style.cssText = `left:${x + scrollX}px;top:${at + scrollY}px`;
    }
    /* While someone types, the tools don't cover the line above. They come back when the pointer moves or words are selected. */
    function aside(yes) { strip.toggleAttribute("data-aside", yes && !opened && innerWidth >= 700); }
    const tools = () => [...strip.querySelectorAll("button:not(:disabled)")];
    function focus() { aside(false); kept = selected(); tools()[0]?.focus(); }
    function hush() { note.hidden = true; }
    function say(text) { note.textContent = text; note.hidden = false; clearTimeout(quiet); quiet = setTimeout(hush, 7000); }
    root.addEventListener("keydown", (event) => {
      const at = tools().indexOf(root.activeElement), next = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (event.key === "Escape" && (opened || at >= 0)) { event.stopPropagation(); close(); back(); }
      else if (at >= 0 && next) { event.preventDefault(); tools().at((at + next) % tools().length).focus(); }
    });
    return { host, draw, settle, aside, focus, say, hush, close, linkPanel, note: notePanel, holds: (event) => event.composedPath().includes(host) };
  })();

  /* ---------------------------------------------------------------- what the founder does */
  document.addEventListener("click", (event) => {
    if (bar.holds(event)) return;
    if (event.target.closest?.("a,button,summary,label,input,select,form")) event.preventDefault();
    const part = partOf(event.target);
    if (!part) { choose(""); return; }
    if (!pieceOf(event.target)) document.activeElement?.blur?.();
    choose(part.dataset.part);
  }, true);
  document.addEventListener("submit", (event) => event.preventDefault(), true);
  document.addEventListener("dragstart", (event) => event.preventDefault());
  document.addEventListener("drop", (event) => event.preventDefault());
  document.addEventListener("focusin", (event) => {
    const piece = pieceOf(event.target);
    if (!piece) return;
    piece.dataset.was = piece.innerHTML;
    if (chosen !== idOf(piece)) choose(idOf(piece));
  });
  document.addEventListener("focusout", (event) => {
    const piece = pieceOf(event.target);
    if (!piece) return;
    const id = idOf(piece);
    setTimeout(async () => {
      if (pieceOf(document.activeElement) === piece) return;
      if (id === "title" && !wordsOf(piece)) { bar.say("An article needs a title."); piece.textContent = document.title || "Untitled"; dirty.add(id); }
      await save();
      if (fresh.has(id) && isEmpty(id) && !outer(id).some((element) => element.contains(document.activeElement)) && !bar.host.matches(":focus")) { fresh.delete(id); takeAway(id); }
      if (stale.has(id) && !dirty.has(id)) {
        stale.delete(id);
        const { status, body } = await ask("latest", { parts: [id] });
        if (status === 200 && body.parts) drawPart(id, body.parts[id] ?? null);
      }
    }, 0);
  });
  document.addEventListener("beforeinput", (event) => {
    const piece = pieceOf(event.target);
    if (!piece || event.isComposing) return;
    const kind = kindOf(idOf(piece)), type = event.inputType;
    if (type === "insertParagraph" && kind !== "code") { event.preventDefault(); enter(piece); }
    else if (type === "insertLineBreak" && kind !== "code") { if (plainOnly(piece) || kind === "heading" || kind === "table") { event.preventDefault(); enter(piece); } }
    else if (type === "deleteContentBackward" && atEdge(piece, false)) { if (backspace(piece)) event.preventDefault(); }
    else if (type === "historyUndo" || type === "historyRedo") { event.preventDefault(); step(type === "historyUndo" ? "undo" : "redo"); }
    else if (type.startsWith("format") || type === "insertOrderedList" || type === "insertUnorderedList" || type === "insertHorizontalRule") {
      if (!(type === "formatBold" || type === "formatItalic") || plainOnly(piece) || kind === "heading") event.preventDefault();
    } else if (type === "insertFromDrop") event.preventDefault();
  });
  document.addEventListener("input", (event) => {
    const piece = pieceOf(event.target);
    if (!piece) return;
    if (!wordsOf(piece) && !piece.querySelector("br + br")) piece.textContent = "";
    touch(idOf(piece));
    bar.settle();
    bar.aside(true);
  });
  document.addEventListener("pointermove", () => bar.aside(false), { passive: true });
  document.addEventListener("pointerdown", () => bar.aside(false), { passive: true });
  document.addEventListener("compositionstart", () => { composing = true; });
  document.addEventListener("compositionend", () => { composing = false; });
  document.addEventListener("paste", (event) => { const piece = pieceOf(event.target); if (piece) paste(event, piece); });
  document.addEventListener("keydown", (event) => {
    if (bar.holds(event)) return;
    const piece = pieceOf(event.target), command = event.metaKey || event.ctrlKey;
    if (command && !event.altKey && event.key.toLowerCase() === "z") { event.preventDefault(); step(event.shiftKey ? "redo" : "undo"); return; }
    if (command && event.key.toLowerCase() === "y") { event.preventDefault(); step("redo"); return; }
    if (command && event.key.toLowerCase() === "s") { event.preventDefault(); save(); return; }
    if (event.altKey && event.key === "F10") { event.preventDefault(); bar.focus(); return; }
    if (command && event.key.toLowerCase() === "k" && piece && !plainOnly(piece)) { event.preventDefault(); bar.linkPanel(idOf(piece)); return; }
    if (!piece) {
      if (chosen && (event.key === "Backspace" || event.key === "Delete")) { event.preventDefault(); remove(chosen); choose(""); }
      if (event.key === "Escape") choose("");
      return;
    }
    if (event.key === "Escape") { piece.blur(); choose(""); return; }
    if (event.shiftKey || event.altKey || command || event.isComposing) return;
    // Safari sends no "beforeinput" when there is nothing left to delete in this piece.
    if (event.key === "Backspace" && atEdge(piece, false) && backspace(piece)) { event.preventDefault(); return; }
    const down = event.key === "ArrowDown", up = event.key === "ArrowUp";
    if ((event.key === "ArrowRight" && atEdge(piece, true)) || (event.key === "ArrowLeft" && atEdge(piece, false))) {
      const next = beside(piece, event.key === "ArrowRight" ? 1 : -1);
      if (next) { event.preventDefault(); go(next, event.key === "ArrowRight" ? 0 : Infinity); }
    } else if (down || up) {
      const box = piece.getBoundingClientRect(), caret = caretBox(piece), high = parseFloat(getComputedStyle(piece).lineHeight) || 24;
      if (down ? box.bottom - caret.bottom > high * 0.7 : caret.top - box.top > high * 0.7) return;
      const next = beside(piece, down ? 1 : -1);
      if (next) { event.preventDefault(); goNear(next, caret.left, down); }
    }
  });
  function caretBox(piece) {
    const selection = getSelection();
    const box = selection.rangeCount ? selection.getRangeAt(0).getClientRects()[0] : null;
    return box && box.height ? box : piece.getBoundingClientRect();
  }
  function goNear(piece, x, top) {
    piece.focus({ preventScroll: true });
    piece.scrollIntoView({ block: "nearest" });
    const box = piece.getBoundingClientRect(), y = top ? box.top + 6 : box.bottom - 6;
    const spot = document.caretPositionFromPoint ? document.caretPositionFromPoint(x, y) : null;
    const range = spot ? null : document.caretRangeFromPoint?.(x, y);
    const node = spot ? spot.offsetNode : range?.startContainer, offset = spot ? spot.offset : range?.startOffset;
    if (node && piece.contains(node)) getSelection().collapse(node, offset); else putCaret(piece, top ? 0 : Infinity);
  }
  let drawing = 0;
  document.addEventListener("selectionchange", () => {
    if (!pieceOf(document.activeElement) || drawing) return;
    drawing = requestAnimationFrame(() => { drawing = 0; bar.draw(); if (!getSelection().isCollapsed) bar.aside(false); });
  });
  addEventListener("scroll", () => { if (innerWidth < 700) bar.settle(); }, { passive: true });
  addEventListener("resize", bar.settle);
  window.visualViewport?.addEventListener("resize", bar.settle);
  window.visualViewport?.addEventListener("scroll", bar.settle);
  document.addEventListener("visibilitychange", () => { if (document.hidden) save(); else catchUp(); });
  addEventListener("pagehide", () => save());

  /* A date on the page is the day of reading, written the way the website writes it. */
  function dayPiece(locale, padded, [kind, size, sample]) {
    const now = new Date(), count = { year: now.getFullYear(), month: now.getMonth() + 1, day: now.getDate() }[kind];
    let text = size ? new Intl.DateTimeFormat(locale, { weekday: size, day: "numeric", month: size, year: "numeric" }).formatToParts(now).find((piece) => piece.type === kind).value.replace(/\.$/, "")
      : String(count).padStart(padded || sample[0] === "0" ? 2 : 1, "0");
    if (!size && /\D/.test(sample)) text += { one: "st", two: "nd", few: "rd" }[new Intl.PluralRules("en", { type: "ordinal" }).select(count)] || "th";
    return sample === sample.toLowerCase() ? text.toLowerCase() : sample === sample.toUpperCase() ? text.toUpperCase() : text;
  }
  for (const element of all("[data-mlai-date]")) {
    try {
      const { locale, padded, pieces: written } = JSON.parse(element.dataset.mlaiDate);
      element.textContent = written.map((piece) => (typeof piece === "string" ? piece : dayPiece(locale, padded, piece))).join("");
    } catch { /* The day of the sample stays. */ }
  }

  try { document.execCommand("styleWithCSS", false, "false"); } catch { /* Not in this browser. */ }
  ready();
  const hello = () => { send({ type: "ready", number }); tell(); };
  hello();
  addEventListener("flutterInAppWebViewPlatformReady", hello);
  if (Object.keys(working).length) lookAgain();
  if (!number) { // Nobody has changed anything yet.
    bar.say(`${matchMedia("(pointer: coarse)").matches ? "Tap" : "Click"} any words to change them.`);
    document.addEventListener("focusin", bar.hush, { once: true });
  }
})();
