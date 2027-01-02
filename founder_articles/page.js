/* The editor inside the page. It runs alone in a sealed frame: it cannot reach the network, so every save goes
 * through the app around it as a message, and comes back as the changed parts drawn by the server. */
(() => {
  "use strict";
  const start = JSON.parse(document.getElementById("mlai-start").textContent);
  const RICH = new Set(["text", "heading", "list", "quote", "question", "table"]);
  const BECOMES = [["text", "Text", {}], ["heading", "Heading", { level: 2 }], ["heading", "Small heading", { level: 3 }],
    ["list", "List", {}], ["list", "Numbered list", { ordered: true }], ["quote", "Quote", {}]];
  const ADDS = [["text", "Text"], ["heading", "Heading"], ["list", "List"], ["quote", "Quote"], ["question", "Question and answer"]];
  const AROUND = ["title", "description", "main-picture", "author"];
  const HINTS = { title: "Title", description: "A sentence that says what this article is about", text: "Write here", question: "Question",
    name: "Name of the author", role: "Role", bio: "A few words about the author" };
  const MAC = /Mac|iP/.test(navigator.platform); // There Ctrl moves the caret, and Cmd is the key for this.
  const ANDROID = /Android/.test(navigator.userAgent);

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
    else if (data.type === "save") save({ at_once: true });
    else if (data.type === "show") reveal(data.part);
    else if (data.type === "check") check();
    else if (data.type === "look") {
      bar.host.dataset.appearance = data.appearance || "";
      leavesPlain = data.notice === true;
      if (renewing) follow();
    }
  });

  /* ---------------------------------------------------------------- the article on the page */
  let number = start.number;
  let details = start.details;
  let notes = start.notes;
  let about = { version: start.version, notReady: start.notReady }; // What publishing asks for.
  let around = start.around; // What stands around the body, as the page shows it.
  let working = start.working || {};
  let look = start.look; // Which design of their website this page has on. The plain page has none.
  let notice; // Why it is the plain page, for the app to say above it. Only known when that may have changed.
  let leavesPlain = false; // The app takes that back when this page puts on the design of their website.
  let other = false; // Their website has another one by now.
  let renewing = Boolean(start.renewing); // Whether it has is being found out.
  const fresh = new Set(); // Parts on the page that hold no words yet, so nothing is saved for them.
  let typed = 0; // When something was typed last. Whoever types is not taken to another place of the page.
  const dirty = new Set(); // Parts with words that are not saved yet.
  const shapes = new Map(); // Which heading or list a new part is. On some websites its own element doesn't tell.
  const all = (selector, root = document) => [...root.querySelectorAll(selector)];
  const quoted = (id) => `[data-part="${CSS.escape(id)}"]`;
  const outer = (id) => all(quoted(id));
  const piecesIn = (elements) => elements.flatMap((element) => [...(element.dataset.at ? [element] : []), ...all("[data-at]", element)]);
  const pieces = (id) => piecesIn(outer(id));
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
    if (root === document) { [...fresh].forEach(dropEmpty); leaveRoom(); }
    const found = [...(root.nodeType === 1 && root.dataset.at ? [root] : []), ...all("[data-at]", root)];
    for (const piece of found) {
      piece.setAttribute("contenteditable", "true");
      if (kindOf(idOf(piece)) === "code") piece.setAttribute("contenteditable", "plaintext-only");
      piece.setAttribute("spellcheck", "true");
      piece.setAttribute("translate", "no"); // A browser that translates pages would change the words that are saved.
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
    if (group.length) outline();
  }

  /* A new part that nobody wrote in goes when they are somewhere else. The last one stays: it is the only place to write. */
  function dropEmpty(id) {
    if (!fresh.has(id) || !isEmpty(id) || order().length < 2 || outer(id).some((element) => element.contains(document.activeElement)) || bar.host.matches(":focus")) return;
    fresh.delete(id);
    takeAway(id);
  }
  function leaveRoom() { if (!order().length && marksOf("body").length) putAfter([], make("text")); }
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
  function marksOf(name) {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_COMMENT), marks = [];
    while (walker.nextNode()) if (walker.currentNode.data === `mlai:${name}`) marks.push(walker.currentNode);
    return marks;
  }
  /* Draw again what stands between two marks, wherever the website has such a place. */
  function drawBetween(name, htmls) {
    marksOf(name).slice(0, htmls.length).forEach((mark, index) => {
      while (mark.nextSibling && mark.nextSibling.data !== `mlai:${name}-end`) mark.nextSibling.remove();
      mark.after(fragment(htmls[index]));
    });
  }
  /* The body in units that are drawn on their own: a part, or the list that its sources stand in. */
  function unitsOf(nodes) {
    const units = [];
    for (const element of nodes) {
      if (element.nodeType !== 1) continue;
      const own = element.dataset.part, last = units[units.length - 1];
      if (own && last && last.own === own) last.elements.push(element);
      else units.push({ id: own || element.querySelector("[data-part]")?.dataset.part || "", own, elements: [element] });
    }
    return units;
  }
  function unitsHere() {
    const nodes = [];
    for (let node = marksOf("body")[0]?.nextSibling; node && node.data !== "mlai:body-end"; node = node.nextSibling) nodes.push(node);
    return unitsOf(nodes);
  }
  /* Their HTML, without what this page adds to it. */
  const OURS = / (?:contenteditable|spellcheck|translate|draggable|data-(?:hint|was|note|working|new|chosen))="[^"]*"/g;
  const drawnAs = (elements) => elements.map((element) => element.outerHTML.replace(/<[a-z](?:"[^"]*"|[^">])*>/gi, (tag) => tag.replace(OURS, ""))).join("");
  const rowOf = (units) => units.map(({ id, elements }) => ({ id, html: drawnAs(elements) }));
  /* The same to a reader: browsers write bold and spaces their own way while someone types. */
  const read = (html) => html.replace(/&nbsp;/g, " ").replace(/<(\/?)b>/g, "<$1strong>").replace(/<(\/?)i>/g, "<$1em>").replace(/\s*(<[^>]*>)\s*/g, " $1 ").replace(/\s+/g, " ");
  const looks = (elements, html) => { const now = drawnAs(elements); return now === html || read(now) === read(html); };
  /* Make the body show these units. Only what differs is drawn, in its place, so that the page stays where it is and no picture
   * loads again. Units that `stay` are left as they are, and so are `new_ones` the row doesn't know. Returns the parts that were drawn. */
  function drawRow(row, stay, new_ones) {
    const mark = marksOf("body")[0], wanted = new Set(row.map((unit) => unit.id)), there = new Map(), others = [], drawn = [];
    if (!mark) return drawn;
    for (const unit of unitsHere()) {
      if (wanted.has(unit.id)) there.set(unit.id, unit);
      else if (new_ones(unit.id)) others.push(unit);
      else unit.elements.forEach((element) => element.remove());
    }
    let last = mark;
    for (const { id, html } of row) {
      let elements = there.get(id)?.elements;
      fresh.delete(id);
      if (!elements || (!stay(elements) && !looks(elements, html))) {
        const made = [...fragment(html).children];
        drawn.push(id);
        if (!elements || !rewritten(elements, made)) {
          if (elements) { elements[0].before(...made); elements.forEach((element) => element.remove()); }
          elements = made;
        }
      }
      for (let other; (other = others.find((unit) => unit.elements[0] === last.nextElementSibling)); ) last = other.elements[other.elements.length - 1];
      if (last.nextElementSibling !== elements[0]) last.after(...elements);
      last = elements[elements.length - 1];
    }
    return drawn;
  }
  /* The place someone is in gets its new words without leaving the page: a phone would put its keyboard away. */
  function rewritten(old, made) {
    if (!old.some((element) => element.contains(document.activeElement)) || old.length !== made.length) return false;
    const from = piecesIn(made), to = piecesIn(old);
    if (from.length !== to.length || to.some((piece, index) => piece.tagName !== from[index].tagName || piece.dataset.at !== from[index].dataset.at)) return false;
    to.forEach((piece, index) => { if (piece.innerHTML !== from[index].innerHTML) piece.innerHTML = from[index].innerHTML; });
    old.forEach((element, index) => { for (const { name, value } of made[index].attributes) element.setAttribute(name, value); });
    return looks(old, drawnAs(made));
  }
  const inLine = () => [...onTheWay, ...queue];
  const aboutPart = (command) => command.part?.id || command.part;
  const unsaved = (id) => dirty.has(id) || inLine().some((command) => aboutPart(command) === id);
  const isNew = (id) => fresh.has(id) || inLine().some((command) => command.do === "add" && command.part.id === id);
  const partsIn = (elements) => elements.flatMap((element) => [element, ...all("[data-part]", element)]).map((element) => element.dataset.part).filter(Boolean);
  function drawBody(html) {
    const held = hold();
    drawRow(rowOf(unitsOf(fragment(html).childNodes)), (elements) => partsIn(elements).some(unsaved), isNew);
    ready();
    held();
  }
  /* Remember where the founder is typing, for when that place is drawn again. */
  function hold() {
    const piece = pieceOf(document.activeElement);
    if (!piece || !piece.isContentEditable) return () => {};
    const id = idOf(piece), at = piece.dataset.at, html = piece.innerHTML, caret = caretAt(piece);
    return () => {
      const again = piece.isConnected ? piece : pieces(id).find((other) => other.dataset.at === at) || pieces(id).pop();
      if (!again || (again === document.activeElement && again.innerHTML === html)) return;
      again.focus({ preventScroll: true });
      if (!dirty.has(id)) again.dataset.was = again.innerHTML;
      putCaret(again, caret);
    };
  }
  function drawPart(id, html) {
    const old = outer(id);
    if (html === null) {
      if (old.length && !fresh.has(id)) takeAway(id);
      return;
    }
    if (dirty.has(id) || old.some((element) => element.contains(document.activeElement))) { stale.add(id); return; }
    if (!old.length || unsaved(id)) return;
    const made = fragment(html);
    if (other) { behind ||= said(old) !== said([...made.children]); return; }
    old[0].before(made);
    old.forEach((element) => element.remove());
    outer(id).forEach((element) => ready(element));
  }
  /* What a reader gets from it in any design. */
  const said = (elements) => elements.map((element) => wordsOf(element) + [element, ...all("img", element)].map((each) => each.getAttribute("src") || "")).join();
  const stale = new Set(); // Parts the server drew again while they were being typed in.
  function takeAway(id) {
    for (const element of outer(id)) {
      const parent = element.parentElement;
      element.remove();
      if (/^(UL|OL)$/.test(parent.tagName) && !parent.children.length && !parent.dataset.part) parent.remove();
    }
  }
  /* Returns what was drawn. With `all` also the words someone is in, unless they typed since. */
  function drawAround(values, all = false) {
    const drawn = new Set();
    for (const [name, value] of Object.entries(values || {})) {
      const [id, at = "text"] = name.split(".");
      if (id === "main-picture") {
        if (around[name] !== value) drawn.add(id);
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
        if (piece.dataset.at !== at || piece.textContent === value || (all ? dirty.has(id) : unsaved(id) || piece === document.activeElement)) continue;
        piece.textContent = value;
        drawn.add(id);
      }
    }
    around = { ...around, ...values };
    return [...drawn];
  }
  // Reassign only attributes, including on focused and unchanged neighbours. Never replace a
  // contenteditable root just because an answer was removed, moved, or restored by Undo.
  let painting = 0, answersSheet;
  // A captured table can scroll inside its handle. A figure and its editable caption
  // share one handle. Preserve both editing roots and check the actual reading tags.
  function readingTarget(node) {
    const roots = outer(node.id);
    const target = roots[node.occurrence ?? 0];
    if (node.tag === "table" && roots.length === 1 && target?.tagName === "DIV") {
      return target.children.length === 1 && target.querySelector(":scope > table");
    }
    if (node.tag === "figcaption" && roots.length === 1 && roots[0].tagName === "FIGURE") {
      const captions = all(':scope > figcaption[data-at="caption"]', roots[0]);
      return captions.length === 1 && captions[0];
    }
    return target;
  }
  const componentMarks = "[data-part][data-mlai-qa], [data-part] [data-mlai-qa]";
  const childSelectors = { th: " > thead > tr > th", td: " > tbody > tr > td", li: " > li",
    strong: " strong", em: " em", p: " p", a: " a", code: " code", img: " img" };
  function present(body) {
    if (!body.layout) return;
    const current = ++painting;
    about.layout = body.layout;
    const nodes = body.treatment || [];
    if (!answersSheet?.isConnected) {
      answersSheet = document.createElement("style");
      document.head.append(answersSheet);
    }
    for (const el of all(componentMarks)) {
      delete el.dataset.mlaiOwner;
      delete el.dataset.mlaiQa;
      delete el.dataset.mlaiVariant;
      delete el.dataset.mlaiOccurrence;
    }
    const styles = [];
    const rules = (css) => css.split(";").map(rule => rule + "!important").join(";");
    for (const node of nodes) {
      const occurrence = node.occurrence ?? 0;
      const element = readingTarget(node);
      if (!element) continue;
      element.dataset.mlaiOwner = node.id;
      element.dataset.mlaiQa = node.role;
      element.dataset.mlaiVariant = body.variant;
      element.dataset.mlaiOccurrence = String(occurrence);
      // Saved website selectors can outrank the editor's stylesheet. Match the inline declarations
      // on the built page without modifying the inline styles that the website template owns.
      const selector = `[data-mlai-owner="${CSS.escape(node.id)}"][data-mlai-qa][data-mlai-occurrence="${occurrence}"]`;
      styles.push(`${selector}{${rules(node.style)}}`);
      for (const [tag, css] of Object.entries(node.children || {})) {
        if (Object.hasOwn(childSelectors, tag)) styles.push(`${selector}${childSelectors[tag]}{${rules(css)}}`);
      }
    }
    answersSheet.textContent = styles.join("\n");
    if (!body.review || body.look !== look) {
      notice = "Your website design has changed. You can still edit and copy this article. Reopen it to check the layout before publishing.";
      return;
    }
    // Only acknowledge a completed redraw. An older frame can never approve a newer edit.
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (current !== painting || other || behind || about.version !== body.version) return;
      const shown = all(componentMarks);
      const probe = document.createElement("i");
      const matches = (el, style) => {
        probe.style.cssText = style;
        const computed = getComputedStyle(el);
        return computed.visibility === "visible" && el.getClientRects().length && [...probe.style].every(name =>
          computed.getPropertyValue(name) === probe.style.getPropertyValue(name));
      };
      const childrenMatch = (el, children) => Object.entries(children || {}).every(([tag, css]) => {
        if (!Object.hasOwn(childSelectors, tag)) return false;
        const cells = all(":scope" + childSelectors[tag], el);
        // A table may contain just its heading row.
        if (!cells.length) return !["li", "th", "td", "img"].includes(tag) ||
          (tag === "td" && !el.querySelector('td, [data-at^="rows."]'));
        return cells.length === all(tag, el).length && cells.every(child => matches(child, css));
      });
      if (shown.length !== nodes.length || nodes.some((item, i) => {
        const el = shown[i];
        return el !== readingTarget(item) || idOf(el) !== item.id || el.dataset.mlaiQa !== item.role || el.dataset.mlaiVariant !== body.variant ||
          !matches(el, item.style) || !childrenMatch(el, item.children) ||
          el.tagName !== (item.tag?.toUpperCase() ?? ({heading:"H2",question:"H3",answer:"P"})[item.role]) ||
          el.dataset.mlaiOccurrence !== String(item.occurrence ?? 0);
      })) return;
      about.review = body.review;
      tell();
    }));
  }
  /* What the server says goes on the page. `mine` is the answer to what this page sent, and `now` shows it although more is in line. */
  function takeIn(body, { flash = false, go = true, mine = false, now = false, all = false } = {}) {
    if (typeof body.number !== "number") return;
    const rows = body.number - number, whole = typeof body.body === "string", plain = !look;
    if (rows < 0) { // A newer answer was faster.
      working = { ...working, ...body.working };
      if (mine) { behind = true; forget(); }
      ready();
      return;
    }
    const ahead = !now && queue.some(isStep); // The page shows what is in line already, and this answer doesn't know of it.
    if (body.page) dress(body);
    const stay = mine || body.page || (flash && go) ? () => {} : stayPut();
    other = changes() && Boolean(body.look) && body.look !== look;
    renewing = body.renewing ?? renewing;
    if (!other) notice = body.notice ?? notice;
    number = body.number;
    details = body.details || details;
    notes = body.notes || notes;
    about = { version: body.version, notReady: body.notReady };
    working = body.working || {};
    if (ahead || (whole && (other || (!now && queue.length))) || (mine && rows > 1 && !whole)) behind = true;
    if (whole && !other && (now || !queue.length)) { drawBody(body.body); behind = false; }
    else if (!whole && !ahead) for (const [id, html] of Object.entries(body.parts || {})) drawPart(id, html);
    if (body.contents && !other) drawBetween("contents", body.contents);
    if (!ahead) drawAround(body.around, all);
    for (const element of document.querySelectorAll("[data-working]")) if (!working[element.dataset.part]) delete element.dataset.working;
    ready();
    present(body);
    stay();
    learn(body, rows, mine);
    if (flash) show(body.changed || Object.keys(body.parts || {}), go);
    bar.draw();
    if (plain && look) bar.say("This is how your article looks on your website.");
    if (other || renewing) follow();
  }
  function show(ids, go = true) {
    const found = ids.flatMap(outer);
    found.forEach((element) => { element.dataset.new = ""; setTimeout(() => delete element.dataset.new, 1700); });
    if (found[0] && go) {
      const box = found[0].getBoundingClientRect(), tall = box.height > innerHeight - 120;
      if (tall ? box.top > innerHeight - 160 || box.bottom < 160 : box.top < 60 || box.bottom > innerHeight - 60) bring(found[0]);
    }
  }
  /* The page goes there by itself, so the bar looks for its place again once the page stands still. */
  let still = 0;
  function moving() { clearTimeout(still); still = setTimeout(() => { removeEventListener("scroll", moving); bar.settle(); }, 120); }
  function bring(element) {
    letGo();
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
  let onTheWay = []; // The changes that are being sent right now.
  let sending = null;
  let timer = 0;
  let trouble = "";
  let composing = false;
  let begun = 0; // When the first of the words that are not saved yet was typed.
  let carrying = 0; // Pictures of the founder's own on their way to the server.
  const wait = (time) => new Promise((resolve) => setTimeout(resolve, time));
  /* Worth another try: nothing came back, the server is busy, or a sign-in ran out and the app asks for a new one. */
  const passes = (status) => status === 0 || status === 401 || status === 408 || status === 429 || status >= 500;
  function tell() {
    const busy = Boolean(sending) || queue.length > 0 || dirty.size > 0 || carrying > 0;
    send({ type: "state", number, saved: !busy && !trouble, saving: busy, trouble, undo: here > oldest || dirty.size > 0, redo: here < latest && !dirty.size,
      title: wordsOf(pieces("title")[0] || document.createElement("i")), working: Object.keys(working), notes: notes.length, notice, ...about });
  }
  /* What is typed without a pause is one change, so that one Undo takes it back. */
  function touch(id) {
    if (!id) return;
    typed = Date.now();
    if (!dirty.size) begun = typed;
    dirty.add(id);
    clearTimeout(timer);
    timer = setTimeout(save, Math.max(0, Math.min(900, begun + 10000 - typed)));
    tell();
  }
  function shape(id, way) {
    document.execCommand(way);
    touch(id);
    bar.draw();
  }
  function values(id) {
    const kind = kindOf(id), own = pieces(id), found = { html: true };
    const items = own.filter((piece) => piece.dataset.at.startsWith("items."));
    if (kind === "text" || kind === "heading") found.text = own[0].innerHTML;
    if (kind === "heading") found.level = shapes.get(id)?.level || Number(outer(id)[0].tagName.slice(1)) || 2;
    if (kind === "list") found.ordered = shapes.get(id)?.ordered ?? outer(id)[0].tagName === "OL";
    if (kind === "question") found.question = wordsOf(own.find((piece) => piece.dataset.at === "question"));
    if (kind === "list" || kind === "quote" || kind === "question") found.items = items.map((piece) => piece.innerHTML);
    if (kind === "table") Object.assign(found, { head: own.filter((piece) => piece.dataset.at.startsWith("head.")).map((piece) => piece.innerHTML), rows: rowsOf(id) });
    return found;
  }
  function rowsOf(id) {
    const rows = [];
    for (const piece of pieces(id)) { const [name, row, column] = piece.dataset.at.split("."); if (name === "rows") (rows[row] ||= [])[column] = piece.innerHTML; }
    return rows;
  }
  function before(id) {
    const known = order(), index = known.indexOf(id);
    return (index < 0 ? known : known.slice(0, index)).filter((other) => !fresh.has(other)).pop() || "";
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
        shapes.delete(id);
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
  /* Some keyboards hold every word open until the next one begins, so words are only waited for while they are being typed. */
  async function save({ at_once = false } = {}) {
    clearTimeout(timer);
    if (composing && !at_once && Date.now() - typed < 2500) { timer = setTimeout(save, 500); return; }
    collect();
    mark();
    if (sending || !queue.length) { tell(); return sending; }
    while (queue.length) {
      sending = isStep(queue[0]) ? deliverStep() : deliver();
      tell();
      await sending;
    }
    sending = null;
    if (behind && !dirty.size) await renew();
    else tell();
  }
  /* Until every word typed so far is on the server. */
  async function allSaved() {
    await save();
    while (sending || queue.length) { await wait(100); await save(); }
  }
  /* When each change was put in line. What comes at one moment belongs together, such as all that was pasted. */
  const moments = new WeakMap();
  let moment = 0;
  const together = (one, other) => moments.get(one) === moments.get(other);
  let apart = 0; // So many of the next changes go to the server moment by moment, because one of them can't be kept.
  async function deliver() {
    let name = press(), pause = 1000, refused = 0;
    const step = queue.findIndex(isStep), later = apart ? queue.findIndex((command) => !together(command, queue[0])) : -1;
    onTheWay = queue.splice(0, Math.min(...[step, later, 200].filter((many) => many >= 0))); // As many as the server takes at once (MAX_COMMANDS).
    apart = Math.max(0, apart - onTheWay.length);
    if (!queue.length) open = false;
    else if (!isStep(queue[0])) forget(); // Too many for one change, so there will be more of them than this page thinks.
    for (;;) {
      const { status, body } = await ask("edits", { number, press: name, commands: onTheWay });
      if (status >= 200 && status < 300) { trouble = ""; onTheWay = []; takeIn(body, { mine: true }); return; }
      if (status === 409 && typeof body.number === "number") {
        // Somebody else changed the same words. Theirs are in the history; the ones being typed now are kept.
        forget();
        takeIn(body, { now: true });
        refused += 1;
        const wanted = onTheWay.length, gone = (command) => command.do !== "add" && !AROUND.includes(command.part) && !outer(command.part).length;
        onTheWay = refused > 2 && wanted === 1 ? [] : onTheWay.filter((command) => !gone(command));
        bar.say(onTheWay.length < wanted ? "Someone else took out what you were changing. You can bring it back with Undo."
          : "Someone else changed this just now. Your words were kept, and theirs are under Undo.");
        behind = true; // Whatever was moved or taken out here stands in its old place again until the last answer.
        if (!onTheWay.length) return;
        if (refused > 1) queue.unshift(...onTheWay.splice(1)); // One of them has no place any more. One by one, only that one is lost.
        for (const command of onTheWay) if (command.after && !outer(command.after).length) command.after = before(aboutPart(command));
        name = press();
        continue;
      }
      if (passes(status)) {
        trouble = "waiting";
        tell();
        await wait(pause);
        pause = Math.min(pause * 2, 15000);
        continue;
      }
      bar.say(body.detail || "That change could not be kept.");
      forget();
      if (onTheWay.some((command) => !together(command, onTheWay[0]))) { // What was typed before or after it isn't lost with it.
        apart = onTheWay.length;
        queue.unshift(...onTheWay.splice(0));
        return;
      }
      onTheWay = [];
      const latest = await ask("latest", {});
      if (latest.status === 200) takeIn(latest.body, { all: true });
      trouble = "";
      return;
    }
  }

  /* ---------------------------------------------------------------- undo and redo */
  const isStep = (command) => command.do === "undo" || command.do === "redo";
  /* The article as this page showed it, by its place in the history: an undo goes one back, a redo one on. So both show at once. */
  const states = new Map();
  let here = 0, oldest = start.undo ? -Infinity : 0, latest = start.redo ? Infinity : 0;
  let open = false; // The newest change in line isn't on its way yet, so that what comes next is still part of it.
  let marked = null; // The newest command that has its place in the history.
  let behind = false; // The page has to be drawn once more when nothing is in line.
  function stateNow() {
    const known = new Map((states.get(here) || states.get(here - 1))?.row.map((unit) => [unit.id, unit])), values = { ...around };
    const row = rowOf(unitsHere().filter(({ id }) => !fresh.has(id))).map((unit) => (known.get(unit.id)?.html === unit.html ? known.get(unit.id) : unit));
    for (const name of Object.keys(values)) {
      const [id, at = "text"] = name.split("."), piece = id !== "main-picture" && pieces(id).find((other) => other.dataset.at === at);
      if (piece) values[name] = wordsOf(piece);
    }
    return { row, around: values };
  }
  function forget() { states.clear(); oldest = -Infinity; latest = here; }
  /* A new change stands after what is shown now, and what was undone can't be redone after it. */
  function next() {
    here += 1;
    latest = here;
    for (const place of states.keys()) if (place >= here || place < here - 200) states.delete(place);
  }
  function mark() {
    moment += 1;
    for (const command of queue) if (!moments.has(command)) moments.set(command, moment);
    const newest = queue[queue.length - 1];
    if (!newest || isStep(newest) || newest === marked) return;
    if (!open) next();
    open = true;
    marked = newest;
    states.set(here, stateNow());
  }
  const quiet = () => !onTheWay.length && !queue.length && !dirty.size;
  /* What an answer tells about the history: how many changes there are now, and whether something can be undone or redone. */
  function learn(body, rows, mine) {
    if (!mine && rows === 1 && quiet()) next();
    else if (rows > 1 || (rows && !mine)) forget();
    else if (mine && !rows && quiet()) { states.delete(here); here -= 1; } // It changed nothing.
    else if (mine && !rows) forget();
    if (!quiet()) return;
    if (!body.undo) oldest = here; else if (oldest >= here) oldest = -Infinity;
    if (!body.redo) latest = here; else if (latest <= here) latest = Infinity;
    states.set(here, stateNow());
  }
  function step(verb) {
    const by = verb === "undo" ? -1 : 1;
    collect();
    mark();
    if (by < 0 ? here <= oldest : here >= latest) { save(); return; }
    here += by;
    const state = states.get(here), command = { do: verb, shown: Boolean(state) };
    if (state) {
      const held = hold(), typing = (elements) => partsIn(elements).some((id) => dirty.has(id));
      const drawn = [...drawRow(state.row, typing, (id) => fresh.has(id)), ...drawAround(state.around, true)];
      ready();
      held();
      bar.draw();
      show(drawn);
      command.shown = drawn.length > 0;
    } else bar.say(by < 0 ? "Undoing\u2026" : "Redoing\u2026");
    queue.push(command);
    open = false;
    save();
  }
  async function deliverStep() {
    onTheWay = queue.splice(0, 1);
    const [{ do: verb, shown }] = onTheWay, name = press();
    for (let pause = 1000; ; pause = Math.min(pause * 2, 15000)) {
      const { status, body } = await ask(verb, { press: name });
      if (passes(status)) { trouble = "waiting"; tell(); await wait(pause); continue; }
      trouble = "";
      onTheWay = [];
      if (!shown) bar.hush();
      if (status >= 200 && status < 300) { takeIn(body, { mine: true, all: true, flash: !shown }); return; }
      forget();
      takeIn(typeof body?.number === "number" ? body : (await ask("latest", {})).body || {}, { all: true });
      bar.say(body?.detail || "That did not work. Please try again.");
      return;
    }
  }
  /* The whole article once more, when more happened than the last answer told. */
  async function renew() {
    const body = await newest({});
    if (body) takeIn(body);
    tell();
  }
  const calm = () => !sending && quiet();
  /* The article as the server has it, or nothing while someone types: then their words are newer. At a quiet moment it comes
   * in the newest design of their website. */
  async function newest(about) {
    if (!calm()) return null;
    const last = typed, was = number, { status, body } = await ask("latest", changes() ? { ...about, look, dress: mayDress() } : about);
    await fetched(body);
    if (status !== 200 || !calm() || typed !== last || number !== was) return null;
    if (!body.page || mayDress()) return body;
    other = true; // Someone has just begun with something else.
    follow();
    return null;
  }
  /* New pictures are fetched before they go on the page. Then it changes in one go, and the words below them stay where they are. */
  function fetched({ body, parts, around } = {}) {
    const addresses = (root) => all("img", root).map((picture) => picture.getAttribute("src")), known = new Set(addresses());
    const coming = [...addresses(fragment([body, ...Object.values(parts || {})].join(""))), around?.["main-picture.url"]];
    const fetch = (address) => address && !known.has(address) && loaded(new Image(), (picture) => { picture.src = address; });
    return Promise.race([wait(8000), Promise.allSettled(coming.map(fetch))]);
  }
  /* A change someone asked for is made elsewhere and takes a while. */
  let looking = false;
  async function lookAgain() {
    if (looking) return;
    looking = true;
    for (let pause = 2500; Object.keys(working).length; pause = Math.min(pause + 500, 8000)) {
      await wait(pause);
      const body = await newest({ number });
      if (!body) continue;
      const hoped = Object.keys(working);
      takeIn(body, { flash: true, go: Date.now() - typed > 8000 });
      hoped.forEach((id) => { if (body.failed && body.failed[id]) bar.say(body.failed[id]); });
      tell();
    }
    looking = false;
  }

  /* ---------------------------------------------------------------- a founder's own picture */
  const SIZES = [[1600, 0.86], [1300, 0.8], [1000, 0.7]]; // Width and quality. Each new try sends less, for a slow connection.
  const NO_PICTURE = "That file can't be used as a picture. Try a JPG or a PNG.";
  /* An iPhone takes its photos as HEIC, and of all browsers only Safari opens those. */
  const noPicture = ({ type, name }) => (!/^image\/hei[cf]|\.hei[cf]$/i.test(`${type} ${name}`) ? NO_PICTURE
    : `This browser can't open HEIC photos. ${MAC ? "Right-click the file, choose Quick Actions, then Convert Image." : "Save it as a JPG first."}`);
  const picturesIn = (data) => [...(data?.files || [])].filter((file) => file.type.startsWith("image/"));
  const loaded = (target, begin) => new Promise((resolve, reject) => { target.onload = () => resolve(target); target.onerror = reject; begin(target); });
  async function readPicture(file) {
    const { result } = await loaded(new FileReader(), (reader) => reader.readAsDataURL(file));
    const shown = (address) => loaded(new Image(), (picture) => { picture.src = address; }), picture = await shown(result);
    if (picture.naturalWidth || file.type !== "image/svg+xml") return picture;
    // A drawing that names no size has none at all in Firefox. The frame it is drawn in tells its shape.
    const drawing = new DOMParser().parseFromString(await file.text(), file.type).documentElement, frame = drawing.viewBox?.baseVal;
    drawing.setAttribute("width", frame?.width || 300);
    drawing.setAttribute("height", frame?.height || 150);
    return shown(`data:${file.type},${encodeURIComponent(new XMLSerializer().serializeToString(drawing))}`);
  }
  /* The picture as this browser shows it: upright, small enough to send, and without the place where it was taken. */
  function drawn(picture, type, [most, quality]) {
    const { naturalWidth: width, naturalHeight: height } = picture;
    if (!width) return "";
    const largest = type === "image/svg+xml" ? Infinity : 1, by = Math.min(largest, most / width, (3 * most) / height);
    const canvas = document.createElement("canvas"), pen = canvas.getContext("2d");
    canvas.width = Math.max(1, Math.round(width * by));
    canvas.height = Math.max(1, Math.round(height * by));
    pen.drawImage(picture, 0, 0, canvas.width, canvas.height);
    if (type !== "image/jpeg") {
      const { data } = pen.getImageData(0, 0, canvas.width, canvas.height);
      let clear = false;
      for (let at = 3; at < data.length && !clear; at += 4) clear = data[at] < 255;
      const exact = canvas.toDataURL("image/png");
      if (clear || exact.length < 2e6) return exact; // See-through, or a drawing or a screenshot that stays sharp.
    }
    return canvas.toDataURL("image/jpeg", quality);
  }
  /* Shows it in place of the picture in a part, or after that part. Returns the part it is in now, or nothing. */
  async function bringOwn(file, id, add) {
    carrying += 1;
    tell();
    try { return await carry(await readPicture(file).catch(() => null), file, id, add, Date.now()); } finally { carrying -= 1; tell(); }
  }
  async function carry(picture, file, id, add, since) {
    const name = press(), draw = (size) => { try { return drawn(picture, file.type, size); } catch { return ""; } };
    await allSaved();
    for (let turn = 0; ; turn += 1) {
      let data = draw(SIZES[turn]);
      while (data.length > 7e6 && SIZES[turn + 1]) data = draw(SIZES[++turn]);
      if (!data) { bar.say(picture ? NO_PICTURE : noPicture(file)); return ""; }
      const { status, body } = await ask("picture", { press: name, number, part: id, words: "", add, own: { name: file.name, data } });
      if ((passes(status) || status === 413) && SIZES[turn + 1]) { await wait(1000 * (turn + 1)); continue; }
      if (status >= 200 && status < 300) return bringIn(body, id, add, since);
      takeIn(body || {});
      bar.say(body?.detail || "Your picture could not be added. Check your connection and try again.");
      return "";
    }
  }
  /* Only the picture is drawn, so that someone who is typing by now is not disturbed. */
  async function bringIn(body, id, add, since) {
    const there = add ? Object.keys(body.parts || {})[0] : id;
    await fetched(body);
    if (body.number < number) { // Words that were typed meanwhile were saved after it.
      const latest = await ask("latest", { parts: [there] });
      body = { ...body, number, ...latest.body };
    }
    const stay = stayPut();
    takeIn(body);
    if (add && body.parts?.[there] && !outer(there).length) {
      putAfter(id ? [id] : [], { id: there, elements: [...fragment(body.parts[there]).children] });
      if (quiet()) states.set(here, stateNow());
      bar.draw();
    }
    stay();
    show([there], typed < since);
    return there;
  }
  /* The part after which something new goes. An empty new paragraph isn't known to the server. */
  const placeOf = (id) => (fresh.has(id) && isEmpty(id) ? before(id) : id);
  /* Pasted or dropped: in the place of a picture, else after the words it was put on. */
  async function putDown(files, id) {
    if (id === "author") { bar.say("Put it on the words it belongs to."); return; }
    const inPlace = kindOf(id) === "picture", to = inPlace ? id : inBody(id) ? placeOf(id) : "main-picture";
    if (inPlace) document.activeElement?.blur?.(); // Out of its caption, so that it can be drawn again.
    bar.close();
    bar.say(files.length > 1 ? "One picture at a time. The first one is being added." : "Your picture is being added.");
    if (await bringOwn(files[0], to, !inPlace && inBody(id))) bar.say("Your picture is in the article. Choose it and press Describe to say what it shows.");
  }

  /* Someone who comes back here sees what was changed on another device meanwhile. */
  let seen = Date.now();
  async function catchUp() {
    if (!calm() || Date.now() - seen < 20000) return;
    seen = Date.now();
    const body = await newest({ number });
    if (!body) return;
    takeIn(body);
    tell();
  }

  /* ---------------------------------------------------------------- another design of their website */
  /* A founder may change their website while an article is open here, or it only just gets ready. Then the page puts the new
   * design on without being opened again: every word stays, and so do the caret and what is on the screen. It waits until nobody
   * is in the middle of something. */
  const changes = () => Boolean(look) || leavesPlain;
  let lively = 0; // When someone did something here last.
  for (const name of ["pointerdown", "pointerup", "keydown", "input", "scroll"]) addEventListener(name, () => { lively = Date.now(); }, { capture: true, passive: true });
  const resting = () => !carrying && !bar.isOpen() && Date.now() - lively > (pieceOf(document.activeElement) ? 20000 : 2000);
  const mayDress = () => calm() && !composing && (behind || resting());
  let following = false;
  async function follow() {
    if (following || !changes()) return;
    following = true;
    for (let turn = 0; other || (renewing && turn < (look ? 40 : 200)); turn += 1) { // Getting a website ready can take half an hour.
      await wait(other && turn < 10 ? 1000 : turn < 40 ? 8000 : 20000);
      const body = (!other || mayDress()) && (await newest({ number }));
      if (body) { takeIn(body); tell(); }
    }
    following = false;
  }
  function dress({ page, look: next, fresh: empty }) {
    const made = new DOMParser().parseFromString(page, "text/html"), root = document.documentElement;
    const piece = pieceOf(document.activeElement), place = piece && selected(), stay = stayPut();
    openInsides(made);
    made.body.append(document.getElementById("mlai-style"));
    for (const { name } of [...root.attributes]) root.removeAttribute(name);
    for (const each of made.documentElement.attributes) root.setAttributeNode(each.cloneNode());
    document.head.replaceWith(made.head);
    document.body.replaceWith(made.body);
    look = next;
    start.fresh = empty;
    fresh.clear();
    stale.clear();
    behind = false;
    forget();
    writeDays();
    ready();
    if (!place || !backTo(place)) outline();
    stay();
  }
  /* What a website keeps inside an element of its own. Only a browser that opens a page puts it there by itself. */
  function openInsides(root) {
    for (const template of all("template[shadowrootmode]", root)) {
      const inside = template.parentElement.attachShadow({ mode: "open" });
      inside.append(template.content);
      template.remove();
      openInsides(inside);
    }
  }
  /* Remember which words are where on the screen. They stay there, also while the pictures and fonts of a new design come in.
   * Safari does nothing of that kind by itself. */
  let letGo = () => {};
  for (const name of ["wheel", "touchstart", "pointerdown", "keydown", "input"]) addEventListener(name, () => letGo(), { capture: true, passive: true });
  function stayPut() {
    const piece = pieceOf(document.activeElement);
    const box = (element) => element.getBoundingClientRect(), begins = (element) => box(element).top >= 0 && box(element).top < innerHeight;
    const near = piece && begins(piece) ? piece : scrollY > 0 && (all("[data-at]").find(begins) || all("[data-part]").find((element) => box(element).bottom > 0));
    if (!near) return () => {};
    const id = idOf(near), { at } = near.dataset, was = box(near).top;
    const keep = () => {
      const now = at ? pieces(id).find((other) => other.dataset.at === at) : outer(id)[0];
      if (now) scrollBy({ top: box(now).top - was, behavior: "instant" });
    };
    return () => {
      letGo();
      keep();
      const watch = new ResizeObserver(keep), enough = setTimeout(() => letGo(), 4000);
      watch.observe(document.body);
      letGo = () => { watch.disconnect(); clearTimeout(enough); };
    };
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
  function backTo({ id, at, from, to }) {
    const piece = pieces(id).find((other) => other.dataset.at === at);
    if (!piece) return null;
    piece.focus({ preventScroll: true });
    putCaret(piece, from, to);
    return piece;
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
  function make(kind, { level = 2, ordered = false } = {}) {
    const id = newId(), holder = document.createElement("div"), name = ordered ? "numbered" : level > 2 ? `heading-${Math.min(level, 4)}` : kind;
    holder.append(fragment((start.fresh[name] || start.fresh[kind]).replaceAll("p-new", id)));
    fresh.add(id);
    shapes.set(id, { level, ordered });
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
  /* After the first of these parts that is still there, or before all others. */
  function putAfter(parts, made) {
    const there = parts.find((id) => outer(id).length), first = order()[0];
    if (there || first) { place(there || first, made, Boolean(there)); return; }
    drawBetween("body", [made.elements.map((element) => element.outerHTML).join("")]);
    outer(made.id).forEach((element) => ready(element));
  }
  function restAfterCaret(piece) {
    const range = getSelection().getRangeAt(0);
    range.deleteContents();
    range.setEndAfter(piece.lastChild || piece);
    if (!piece.lastChild) return document.createDocumentFragment();
    const rest = range.extractContents();
    for (const side of [piece, rest]) all("a,strong,b,em,i,code", side).forEach((element) => { if (!element.textContent) element.remove(); });
    return rest;
  }
  function renumber(id) {
    pieces(id).filter((piece) => piece.dataset.at.startsWith("items.")).forEach((piece, index) => { piece.dataset.at = `items.${index}`; });
  }
  /* The whole line that holds the words of a piece. In the lists of some websites there is more in it, such as a tick. */
  function lineOf(piece) {
    const own = partOf(piece), list = piece.closest("ul,ol");
    let line = piece;
    if (kindOf(idOf(piece)) === "question") line = own;
    else if (own.contains(list)) while (line.parentElement !== list) line = line.parentElement;
    return line;
  }
  /* One more line after this one, still without words. */
  function another(piece) {
    const line = lineOf(piece), copy = line.cloneNode(true), next = copy.dataset.at ? copy : copy.querySelector("[data-at]");
    copy.removeAttribute("id");
    next.textContent = "";
    line.after(copy);
    return next;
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
      if (items.length > 1) { lineOf(piece).remove(); touch(id); } else if (kind !== "question") takeAway(id);
      return go(next);
    }
    const rest = restAfterCaret(piece), next = another(piece);
    next.append(rest);
    if (!wordsOf(next)) next.textContent = "";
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
      const place = previous.textContent.length, line = lineOf(piece);
      previous.append(...piece.childNodes);
      line.remove();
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
  function remove(...ids) {
    const saved = ids.filter((id) => !fresh.has(id));
    for (const id of ids) {
      dirty.delete(id);
      fresh.delete(id);
      if (id === "main-picture") { outer(id).forEach((element) => { element.hidden = true; }); around = { ...around, "main-picture.url": "" }; } else takeAway(id);
    }
    leaveRoom();
    queue.push(...saved.map((part) => ({ do: "remove", part })));
    if (saved.length) save();
  }
  function become(id, kind, more) {
    const piece = pieces(id)[0], place = piece ? caretAt(piece) : 0;
    if (fresh.has(id)) {
      const next = place_new(id, kind, more);
      go(next);
      return;
    }
    collect();
    queue.push({ do: "become", part: id, kind, ...more });
    document.activeElement?.blur?.();
    allSaved().then(() => ask("latest", {})).then(({ status, body }) => {
      if (status === 200) takeIn(body);
      go(pieces(id)[0], place);
    });
  }
  function place_new(id, kind, more) {
    const next = place(id, make(kind, more));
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
    } else allSaved().then(() => ask("latest", {})).then(({ status, body }) => { if (status === 200) takeIn(body); });
    own[0].scrollIntoView({ block: "nearest" });
    bar.draw();
  }

  /* ---------------------------------------------------------------- pasting */
  function insert(node) {
    const range = getSelection().getRangeAt(0);
    range.deleteContents();
    const last = node.nodeType === 11 ? node.lastChild : node;
    range.insertNode(node);
    if (last) { range.setStartAfter(last); range.collapse(true); }
    getSelection().removeAllRanges();
    getSelection().addRange(range);
  }
  /* Behind the last word of a link, or of bold words, the caret is still in them. What is pasted there isn't part of them. */
  function stepOut(piece) {
    const range = getSelection().getRangeAt(0);
    for (let holder = range.startContainer; range.collapsed && holder !== piece && piece.contains(holder); holder = holder.parentNode) {
      if (holder.nodeType !== 1) continue;
      const before = document.createRange(), behind = document.createRange();
      before.selectNodeContents(holder); before.setEnd(range.startContainer, range.startOffset);
      behind.selectNodeContents(holder); behind.setStart(range.startContainer, range.startOffset);
      if (!behind.toString()) range.setStartAfter(holder); else if (!before.toString()) range.setStartBefore(holder); else break;
      range.collapse(true);
    }
    getSelection().removeAllRanges();
    getSelection().addRange(range);
  }
  /* The words alone, for a place that holds no formatting. */
  const plainly = (nodes) => nodes.map((node) => { all("br", node).forEach((element) => element.replaceWith(" ")); return node.textContent; }).join(" ");
  /* A new table has two rows and two columns. Its cells and rows are taken as often as they are needed. */
  function fillTable(elements, rows) {
    const at = (place) => piecesIn(elements).find((piece) => piece.dataset.at === place);
    const apart = (one, other) => { while (!one.parentElement.contains(other)) one = one.parentElement; return one; };
    const head = apart(at("head.0"), at("head.1")), cell = apart(at("rows.0.0"), at("rows.0.1")), row = apart(at("rows.0.0"), at("rows.1.0")), line = cell.parentElement;
    const filled = (sample, words, place) => {
      const copy = sample.cloneNode(true), piece = copy.dataset.at ? copy : copy.querySelector("[data-at]");
      piece.dataset.at = place;
      piece.replaceChildren(words);
      return copy;
    };
    head.parentElement.replaceChildren(...rows[0].map((words, column) => filled(head, words, `head.${column}`)));
    row.parentElement.replaceChildren(...rows.slice(1).map((cells, index) => {
      line.replaceChildren(...cells.map((words, column) => filled(cell, words, `rows.${index}.${column}`)));
      return row.cloneNode(true);
    }));
  }
  /* A new part with what was pasted. Returns the piece that it ends with. */
  function put({ kind, level, ordered, nodes, rows }, id, after) {
    const made = make(kind, { level, ordered });
    if (rows) fillTable(made.elements, rows);
    let piece = place(id, made, after);
    if (rows) piece = pieces(made.id).pop();
    else nodes.forEach((node, index) => { if (index) piece = another(piece); piece.append(kind === "heading" ? plainly([node]) : node); });
    renumber(made.id);
    outer(made.id).forEach((element) => ready(element));
    touch(made.id);
    return piece;
  }
  /* The first words go on where the caret is, the others become parts of their own, and the words behind the caret follow the last ones.
   * With the caret in front of a paragraph that paragraph stays as it is. */
  function putParts(parts, piece) {
    const id = idOf(piece), kind = kindOf(id), range = getSelection().getRangeAt(0);
    if (!range.collapsed) touch(id);
    range.deleteContents();
    getSelection().collapse(range.startContainer, range.startOffset);
    const before = Boolean(wordsOf(piece)) && atEdge(piece, false), rest = before ? document.createDocumentFragment() : restAfterCaret(piece);
    let last = piece, caret = Infinity;
    if (wordsOf(rest)) touch(id);
    if (!wordsOf(piece)) piece.textContent = "";
    if (!before && (parts[0].kind === "text" || (parts[0].kind === kind && !wordsOf(piece)))) {
      const { nodes } = parts.shift();
      piece.append(kind === "heading" ? plainly(nodes) : nodes[0]);
      touch(id);
    }
    for (const part of parts) last = put(part, before ? id : idOf(last), !before);
    if (wordsOf(rest)) {
      const next = kindOf(idOf(last)) === "text" ? last : place(idOf(last), make("text"));
      if (next === last) caret = last.textContent.length;
      next.append(rest);
      touch(idOf(next));
    }
    if (last !== piece && !wordsOf(piece)) remove(id); // It was empty, or everything in it was selected.
    go(last, caret);
  }
  /* A whole article that is pasted into the title: only its first line goes there, the others come before what stands below. */
  function putBelow([{ nodes }, ...parts], piece) {
    const [first] = order();
    insert(document.createTextNode(plainly(nodes)));
    touch(idOf(piece));
    go(parts.map((part) => put(part, first, false)).pop(), Infinity);
  }
  /* Words copied from Word or Excel come with a picture of themselves, and a copied file comes with its name. */
  function pastedPictures(data, id) {
    const pictures = picturesIn(data), lines = (data?.getData("text/plain") || "").split(/[\r\n]+/).map((line) => line.trim()).filter(Boolean);
    const found = pictures.length > 0 && lines.every((line) => pictures.some((file) => line.endsWith(file.name)));
    if (found) putDown(pictures, id);
    return found;
  }
  /* The keyboard of an Android phone has a clipboard of its own. What it holds comes as if somebody typed it, all lines at once. Elsewhere lines come
   * like that from somebody who speaks. Those stay as the browser puts them in: an iPhone corrects its words only where it finds them again. */
  const asPasted = (words) => ({ getData: (type) => (type === "text/plain" ? words : "") });
  function paste(event, piece, data = event.clipboardData) {
    event.preventDefault();
    const text = (data?.getData("text/plain") || "").replace(/\r\n?/g, "\n"), id = idOf(piece), kind = kindOf(id), { at } = piece.dataset;
    if (pastedPictures(data, id)) return;
    if (kind === "code") { document.execCommand("insertText", false, text); return; }
    const address = text.trim(), plain = plainOnly(piece);
    if (!plain && !getSelection().isCollapsed && /^https?:\/\/\S+$/.test(address)) { document.execCommand("createLink", false, withoutThisPage(address)); touch(id); return; }
    const html = data?.getData("text/html") || "", parts = pasted(html, text), lines = parts.flatMap(({ nodes }) => nodes), single = lines.length === 1;
    if (picturesAmong(html)) bar.say(lines.length ? "The pictures stayed behind. Choose Add, then Picture, to put in your own."
      : "That picture can't be pasted from there. Save it as a file first, then choose Add and Picture.");
    if (!lines.length) return;
    if (/^(?:title|description)$/.test(id) && parts.length > 1 && /^(?:heading|text)$/.test(parts[0].kind) && order().length) { putBelow(parts, piece); return; }
    if (plain || (kind === "heading" && single) || (kind === "table" && !single)) insert(document.createTextNode(plainly(lines)));
    else if (at === "text" && !(single && (parts[0].kind === "text" || wordsOf(piece)))) { putParts(parts, piece); return; }
    else lines.forEach((words, index) => { // In a list, a quote or an answer every line is one of its lines.
      if (index) { enter(piece); piece = pieceOf(document.activeElement); }
      stepOut(piece);
      insert(words);
    });
    touch(id);
  }

  /* ---------------------------------------------------------------- the bar with the tools */
  let chosen = "";
  let group = []; // Several parts that were chosen together, in the order of the page. `chosen` is the one where that began.
  const chosenOnes = () => (group.length ? group : [chosen]).flatMap(outer);
  function outline() { if (group.length || (chosen && !pieceOf(document.activeElement))) chosenOnes().forEach((element) => { element.dataset.chosen = ""; }); }
  function choose(id, parts = []) {
    all("[data-chosen]").forEach((element) => delete element.dataset.chosen);
    chosen = id;
    group = parts;
    outline();
    bar.close();
    bar.draw();
  }

  /* ---------------------------------------------------------------- several parts at once */
  /* A browser selects words within one place only, and every paragraph is a place of its own. Whoever draws the mouse on into another
   * part, or presses Shift there, chooses whole parts instead: to delete, replace, copy or move them together. */
  const worded = (id) => !fresh.has(id) || !isEmpty(id); // An empty new part goes by itself.
  function chooseTo(from, to) {
    const known = order(), [start, end] = [known.indexOf(from), known.indexOf(to)], [first, last] = start < end ? [start, end] : [end, start];
    const parts = first < 0 ? [] : known.slice(first, last + 1).filter(worded);
    if (group.length && group.join() === parts.join()) return;
    choose((start < end ? parts[0] : parts[parts.length - 1]) || "", parts.length > 1 ? parts : []);
  }
  /* They look selected like words do, and a browser copies nothing when nothing is selected. */
  function select() {
    const elements = group.flatMap(outer), range = document.createRange();
    pieceOf(document.activeElement)?.blur();
    getSelection().removeAllRanges();
    if (!elements.length) return;
    range.setStartBefore(elements[0]);
    range.setEndAfter(elements[elements.length - 1]);
    getSelection().addRange(range);
  }
  /* They go, and what is written next stands in their place, in a new part. Without words that one goes by itself. */
  function takeOut() {
    const parts = group, known = order(), above = known.slice(0, known.indexOf(parts[0])).reverse(), made = make("text");
    choose("");
    putAfter(above, made);
    remove(...parts);
    const [piece] = pieces(made.id);
    go(piece);
    return piece;
  }
  /* The part beside them goes to their other side. */
  function moveAll(by) {
    collect();
    const known = order().filter((id) => !fresh.has(id)), first = known.indexOf(group[0]), other = known[by < 0 ? first - 1 : first + group.length];
    if (!other) return;
    move(other, -by * group.length);
    select();
    outer(group[0])[0].scrollIntoView({ block: "nearest" });
  }
  let mouse = null; // While it is held down: the part it was pressed in, and how far down the page it is.
  let passOver = false; // The click that comes when it is let go.
  const inOrder = () => all("[data-part][data-kind]");
  /* The part that the mouse has reached. The room between two parts belongs to neither, and so does the edge of the next one: whoever selects
   * the end of a paragraph often goes a little too far. */
  function reached({ from, y }) {
    const elements = inOrder(), own = elements.filter((element) => element.dataset.part === from), box = (element) => element.getBoundingClientRect();
    const below = elements.slice(elements.indexOf(own[own.length - 1]) + 1).filter((element) => box(element).top + 10 <= y).pop();
    const above = elements.slice(0, Math.max(0, elements.indexOf(own[0]))).find((element) => box(element).bottom - 10 >= y);
    return (below || above)?.dataset.part || from;
  }
  /* The browser goes on selecting words in the part where it began, so nothing has to be brought back when the mouse returns there. */
  function drawOn() {
    const to = reached(mouse), piece = pieceOf(document.activeElement);
    if (to !== mouse.from) chooseTo(mouse.from, to);
    else if (group.length) {
      if (piece && idOf(piece) !== to) piece.blur();
      choose(to);
    }
  }
  function letGoOfMouse() {
    const several = mouse && group.length > 0;
    mouse = null;
    if (!several) return;
    passOver = true;
    select();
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
      button[aria-pressed=true],button[aria-expanded=true]{background:#f5f0e6;color:#1a1a1a}button:disabled{cursor:default}button:disabled:not([data-busy]){opacity:.35}
      i{width:1px;height:22px;background:#55554f;flex:none;margin:0 3px}b{padding:0 9px;white-space:nowrap}.b{font-weight:800}.it{font-style:italic;font-family:Georgia,serif}.rest{display:none}
      .panel{position:absolute;background:#1a1a1a;color:#f5f0e6;padding:8px;border-radius:9px;box-shadow:0 6px 22px rgba(0,0,0,.28);display:flex;flex-direction:column;gap:6px;width:min(340px,calc(100vw - 16px))}
      .panel.menu{width:auto;min-width:180px;gap:0;padding:4px}.panel.menu button{justify-content:flex-start;height:38px}
      label{display:flex;flex-direction:column;gap:5px;font-weight:600}small{font-weight:400;font-size:13px;line-height:1.4;color:#cfc9bd}
      input,textarea{font-weight:400;font-size:16px;line-height:1.4;width:100%;background:#f5f0e6;color:#1a1a1a;border:0;border-radius:5px;padding:8px 9px}
      [data-busy]::before{content:"";width:14px;height:14px;border:2px solid;border-right-color:transparent;border-radius:50%;animation:turn .8s linear infinite}@keyframes turn{to{transform:rotate(1turn)}}
      @media (prefers-reduced-motion:reduce){[data-busy]::before{animation:none}}
      textarea{min-height:76px;resize:vertical}.row{display:flex;flex-wrap:wrap;gap:6px;justify-content:flex-end}.main{background:#f5f0e6;color:#1a1a1a}.main:hover{background:#fff}
      .say{position:fixed;left:50%;transform:translateX(-50%);bottom:18px;background:#1a1a1a;color:#f5f0e6;padding:10px 14px;border-radius:9px;max-width:min(520px,calc(100vw - 24px));font-weight:500;line-height:1.4;box-shadow:0 6px 22px rgba(0,0,0,.28)}
      :host([data-appearance=kindness]) .bar,:host([data-appearance=kindness]) .panel,:host([data-appearance=kindness]) .say,:host([data-appearance=kindness]) button,:host([data-appearance=kindness]) input,:host([data-appearance=kindness]) textarea{border-radius:0}
      @media (max-width:699px){.bar{position:fixed;left:0;right:0;max-width:none;border-radius:0;overflow-x:auto;padding:6px max(6px,env(safe-area-inset-left)) calc(6px + env(safe-area-inset-bottom));scrollbar-width:none}
        .bar::after{content:"";flex:none;width:54px}.bar[data-more] .rest{display:inline-flex;position:sticky;right:-6px;width:54px;margin-left:-56px;justify-content:flex-end;padding-right:12px;font-size:20px;border-radius:0}.bar .rest,.bar .rest:hover{background:linear-gradient(90deg,transparent,#1a1a1a 60%)}
        button{min-width:44px;height:44px}.panel{position:fixed;left:8px;right:8px;width:auto}}`;
    const strip = document.createElement("div"), panel = document.createElement("div"), note = document.createElement("div");
    strip.className = "bar"; strip.setAttribute("role", "toolbar");
    // On a phone not every tool fits. An arrow leads to the rest. The last one is Delete, so it stops short of where the arrow was.
    const rest = document.createElement("button");
    rest.type = "button"; rest.className = "rest"; rest.textContent = "\u203a"; rest.tabIndex = -1; rest.setAttribute("aria-hidden", "true");
    for (const name of ["pointerdown", "mousedown"]) rest.addEventListener(name, (event) => event.preventDefault());
    rest.addEventListener("click", () => strip.scrollBy({ left: strip.clientWidth, behavior: matchMedia("(prefers-reduced-motion:reduce)").matches ? "instant" : "smooth" }));
    const more = () => strip.toggleAttribute("data-more", rest.previousSibling?.getBoundingClientRect().right > strip.getBoundingClientRect().right);
    strip.addEventListener("scroll", more, { passive: true });
    panel.className = "panel"; note.className = "say"; note.setAttribute("role", "status");
    const picker = document.createElement("input");
    picker.type = "file"; picker.accept = "image/*";
    strip.hidden = panel.hidden = note.hidden = picker.hidden = true;
    root.append(style, strip, panel, note, picker);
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
    const back = () => kept && backTo(kept);
    const linkHere = () => (getSelection().anchorNode?.nodeType === 1 ? getSelection().anchorNode : getSelection().anchorNode?.parentElement)?.closest("[data-at] a");
    const row = (...buttons) => { const holder = document.createElement("div"); holder.className = "row"; holder.append(...buttons); return holder; };

    /* The panel stays until the picture is in its place, and then asks what it shows. */
    const ownPicture = (id, add = false) => {
      const own = button("Use your own", () => {
        picker.value = "";
        picker.onchange = async () => {
          if (!picker.files.length) return;
          const usable = [...own.parentElement.children].filter((each) => !each.disabled);
          const busy = (yes) => {
            usable.forEach((each) => { each.disabled = yes; });
            own.toggleAttribute("data-busy", yes);
            own.textContent = yes ? "Adding it\u2026" : "Use your own";
            own.setAttribute("aria-label", yes ? "Adding your picture" : own.title);
          };
          busy(true);
          const there = await bringOwn(picker.files[0], id, add);
          if (!own.isConnected || panel.hidden) return;
          if (there && !outer(there).length) { close(); say("Your picture is kept, but your website doesn't show it on this page."); return; }
          if (there) { choose(there); describePanel(there); return; }
          busy(false);
        };
        picker.click();
      }, { title: "Use your own picture", disabled: !add && Boolean(working[id]) });
      own.dataset.own = "";
      return own;
    };
    const isPicture = (id) => id === "main-picture" || kindOf(id) === "picture";
    const missing = (id) => (details.pictures || {})[id]?.made === false;
    function notePanel(note) {
      const words = document.createElement("small");
      words.textContent = note.text;
      close();
      const right = () => { close(); queue.push({ do: "settle", part: note.part, words: note.words }); save(); };
      open("note", [words, isPicture(note.part) && missing(note.part)
        ? row(button("Leave it out", () => { remove(note.part); choose(""); }), ownPicture(note.part), button("Make the picture", () => askFor(note.part, "", { picture: true }), { cls: "main", disabled: Boolean(working[note.part]) }))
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
        if (/^[^\s@/:?#]+@[^\s@/:]+\.[^\s@/:]+$/.test(address)) address = `mailto:${address}`;
        else if (address && !/^([a-z][a-z0-9+.-]*:|\/|#)/i.test(address)) address = `https://${address}`;
        address = withoutThisPage(address);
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
      await allSaved();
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
      open("ask", [holder, row(...(picture ? [ownPicture(id, add)] : []), button(picture ? "Make the picture" : "Change it", go_on, { cls: "main" }))]);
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
      const current = Number((pieceOf(document.activeElement)?.dataset.at.match(/^rows\.(\d+)/) || [])[1] ?? -1);
      const put = (next) => { collect(); queue.push({ do: "set", part: id, values: { html: true, rows: next } }); document.activeElement?.blur?.(); save(); };
      return [button("Add row", () => { const next = rowsOf(id); next.splice(current < 0 ? next.length : current + 1, 0, Array(width).fill("")); put(next); }),
        button("Delete row", () => { const next = rowsOf(id); next.splice(current, 1); put(next); }, { disabled: current < 0 })];
    }
    function draw() {
      // While a panel is open the words it is about still count as the ones being edited.
      const id = chosen, kind = kindOf(id), piece = document.activeElement === host ? kept && pieces(kept.id).find((other) => other.dataset.at === kept.at) : pieceOf(document.activeElement);
      const marked = notes.find((note) => note.part === id), whole = inBody(id) || id === "main-picture";
      const head = id === "title" || id === "description", bare = head && !(details.pictures || {})["main-picture"];
      const known = order(), index = known.indexOf(id), busy = Boolean(working[id]);
      if (group.length) { drawSeveral(known.filter(worded)); return; }
      if (!id || !outer(id).length || !(whole || marked || head)) { strip.hidden = true; close(); return; }
      const rich = piece && !plainOnly(piece);
      const has = (name) => { try { return document.queryCommandState(name); } catch { return false; } };
      // What helps most comes first: a phone shows only the first few tools without scrolling.
      const parts = [];
      if (marked) parts.push(button("Check this", () => (opened === "note" ? close() : notePanel(marked))));
      if ((head || RICH.has(kind)) && !fresh.has(id)) parts.push(button("Ask for a change", () => askPanel(id), { disabled: busy }));
      if (parts.length && (whole || bare)) parts.push(line());
      if (bare) parts.push(button("Add a main picture", () => askPanel("main-picture"), { disabled: Boolean(working["main-picture"]) }));
      if (rich && kind !== "heading") parts.push(button("B", () => shape(id, "bold"), { title: "Bold", cls: "b", pressed: has("bold") }),
        button("I", () => shape(id, "italic"), { title: "Italic", cls: "it", pressed: has("italic") }));
      if (rich || id in (details.links || {})) parts.push(button("Link", () => linkPanel(id)));
      if (["text", "heading", "list", "quote"].includes(kind)) parts.push(button("Style", () => menuOf("style", BECOMES.map(([to, label, more]) => [label, () => become(id, to, more)]))));
      if (kind === "table") parts.push(...rowTools(id));
      if (isPicture(id)) parts.push(button("New picture", () => askPanel(id), { disabled: busy }), ...(missing(id) ? [] : [button("Describe", () => describePanel(id))]));
      if (inBody(id)) parts.push(button("Add", () => menuOf("add", [...ADDS.map(([what, label]) => [label, () => go(place(id, make(what)))]),
        ...(placeOf(id) && !working[placeOf(id)] ? [["Picture", () => askPanel(placeOf(id), { add: true })]] : [])])), line(),
        button("\u2191", () => move(id, -1), { title: "Move up", disabled: index <= 0 || fresh.has(id) }),
        button("\u2193", () => move(id, 1), { title: "Move down", disabled: index < 0 || index >= known.length - 1 || fresh.has(id) }), line());
      if (whole) parts.push(button("Delete", () => { const next = beside(pieces(id).pop() || document.body, 1); remove(id); choose(""); if (next && piece) go(next); }));
      lay(parts);
    }
    function drawSeveral(known) {
      const first = known.indexOf(group[0]), last = known.indexOf(group[group.length - 1]);
      if (last - first !== group.length - 1) { choose(""); return; } // An undo or someone else took them apart.
      if (mouse) { strip.hidden = true; return; } // Not under the mouse while it still chooses.
      aside(false);
      const count = document.createElement("b");
      count.textContent = `${group.length} parts`;
      lay([count, line(), button("\u2191", () => moveAll(-1), { title: "Move up", disabled: first === 0 }),
        button("\u2193", () => moveAll(1), { title: "Move down", disabled: last === known.length - 1 }), line(), button("Delete", takeOut)]);
    }
    function lay(parts) {
      const held = strip.contains(root.activeElement) ? root.activeElement.title : "";
      strip.replaceChildren(...parts, rest);
      strip.setAttribute("aria-label", group.length ? "Change these parts" : "Change this part");
      strip.hidden = false;
      if (held) parts.find((tool) => tool.title === held)?.focus();
      settle();
    }
    /* Beside the part on a wide screen, above the keyboard on a phone. */
    function settle() { putTools(); putNote(); }
    /* How much of the bottom the keyboard covers. */
    const covered = () => { const view = window.visualViewport; return view ? Math.max(0, innerHeight - view.height - view.offsetTop) : 0; };
    function putTools() {
      if (strip.hidden) return;
      if (innerWidth < 700) {
        const low = covered();
        more();
        strip.style.cssText = `top:auto;bottom:${low}px`;
        panel.style.cssText = `top:auto;bottom:${low + strip.offsetHeight + 8}px`;
        return;
      }
      const boxes = chosenOnes().map((element) => element.getBoundingClientRect());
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
    /* What is said in passing stands at the bottom, or above the tools that are there: the founder may want the same button again. */
    function putNote() {
      if (note.hidden) return;
      note.style.bottom = "";
      const { left, right, bottom, height } = note.getBoundingClientRect();
      const tools = [strip, panel].filter((each) => !each.hidden).map((each) => each.getBoundingClientRect()).filter((box) => box.left < right && box.right > left);
      let low = bottom - covered();
      for (const box of tools.sort((one, other) => other.top - one.top)) if (box.top < low && box.bottom > low - height) low = Math.max(box.top - 8, height + 6);
      note.style.bottom = `${innerHeight - low}px`;
    }
    /* Everything above this line can be seen on a phone. */
    const floor = () => (strip.hidden ? innerHeight - covered() : strip.getBoundingClientRect().top);
    /* While someone types, the tools don't cover the line above. They come back when the pointer moves or words are selected. */
    function aside(yes) { strip.toggleAttribute("data-aside", yes && !opened && innerWidth >= 700); }
    const tools = () => [...strip.querySelectorAll("button:not(:disabled):not(.rest)")];
    function focus() { aside(false); kept = selected(); tools()[0]?.focus(); }
    function hush() { note.hidden = true; }
    function say(text) { note.textContent = text; note.hidden = false; putNote(); clearTimeout(quiet); quiet = setTimeout(hush, 7000); }
    root.addEventListener("keydown", (event) => {
      const at = tools().indexOf(root.activeElement), next = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (event.key === "Escape" && (opened || at >= 0)) { event.stopPropagation(); close(); back(); }
      else if (at >= 0 && next) { event.preventDefault(); tools().at((at + next) % tools().length).focus(); }
    });
    const asksForPicture = () => opened === "ask" && Boolean(panel.querySelector("[data-own]"));
    return { host, draw, settle, floor, aside, focus, say, hush, close, isOpen: () => Boolean(opened), linkPanel, asksForPicture, note: notePanel, holds: (event) => event.composedPath().includes(host) };
  })();

  /* ---------------------------------------------------------------- what the founder does */
  const otherButton = (event) => event.button > 0 || (MAC && event.ctrlKey); // It opens the browser's menu.
  document.addEventListener("pointerdown", (event) => {
    mouse = null;
    passOver = false;
    if (event.pointerType !== "mouse" || otherButton(event) || event.shiftKey || bar.holds(event) || event.clientX >= document.documentElement.clientWidth) return;
    if (group.length) { getSelection().removeAllRanges(); choose(""); } // Selected words would be taken along by the browser.
    // Whoever begins beside the words, in the margin, means the part at that height.
    const from = idOf(event.target) || idOf(inOrder().find((element) => event.target.contains(element) && element.getBoundingClientRect().bottom >= event.clientY));
    if (inBody(from)) mouse = { from };
  }, true);
  document.addEventListener("pointermove", (event) => {
    if (!mouse) return;
    if (!(event.buttons & 1)) { letGoOfMouse(); return; } // That happened outside the window.
    mouse.y = event.clientY;
    drawOn();
  });
  for (const name of ["pointerup", "pointercancel"]) document.addEventListener(name, letGoOfMouse, true);
  addEventListener("scroll", () => { if (mouse?.y) drawOn(); }, { passive: true });
  document.addEventListener("mousedown", (event) => {
    const id = idOf(event.target);
    if (otherButton(event)) { if (group.includes(id)) event.preventDefault(); return; } // They stay chosen while the browser's menu is open.
    if (!event.shiftKey || bar.holds(event) || !inBody(chosen) || !inBody(id) || (id === chosen && !group.length)) return;
    event.preventDefault();
    passOver = true;
    chooseTo(chosen, id);
    select();
  }, true);
  /* On a phone the tools come up at the lower edge, right under a finger that pressed there. A browser then says that both were pressed, by
   * naming what holds them. The same goes for words that are selected with a mouse that is let go beside them. The part where it began is meant. */
  let began = null;
  document.addEventListener("mousedown", (event) => { began = partOf(event.target); }, true);
  document.addEventListener("click", (event) => {
    if (bar.holds(event)) return;
    if (event.target.closest?.("a,button,summary,label,input,select,form")) event.preventDefault();
    if (passOver) { passOver = false; return; }
    const here = partOf(event.target), part = here || began;
    began = null;
    if (!part) { choose(""); return; }
    if (here && !pieceOf(event.target)) document.activeElement?.blur?.();
    choose(part.dataset.part);
  }, true);
  document.addEventListener("submit", (event) => event.preventDefault(), true);
  document.addEventListener("dragstart", (event) => event.preventDefault());
  document.addEventListener("dragover", (event) => { if (event.dataTransfer?.types.includes("Files")) event.preventDefault(); });
  document.addEventListener("drop", (event) => {
    event.preventDefault();
    if (!event.dataTransfer?.files.length) return;
    const pictures = picturesIn(event.dataTransfer), above = (id) => outer(id)[0].getBoundingClientRect().top < event.clientY;
    if (pictures.length) putDown(pictures, bar.holds(event) ? chosen : idOf(event.target) || order().filter(above).pop() || "");
    else bar.say(noPicture(event.dataTransfer.files[0]));
  });
  document.addEventListener("focusin", (event) => {
    const piece = pieceOf(event.target);
    if (!piece) return;
    if (!dirty.has(idOf(piece))) piece.dataset.was = piece.innerHTML;
    if (mouse && group.length) return; // Pressed beside the words, Chrome takes the focus along with the mouse.
    if (chosen !== idOf(piece) || group.length) choose(idOf(piece));
  });
  document.addEventListener("focusout", (event) => {
    const piece = pieceOf(event.target);
    if (!piece) return;
    const id = idOf(piece);
    let sent = null;
    // At once, before anything is typed or pasted elsewhere. So each place goes by itself, and nothing is lost with what can't be kept.
    queueMicrotask(() => { if (dirty.has(id) && pieceOf(document.activeElement) !== piece) sent = save(); });
    setTimeout(async () => {
      if (pieceOf(document.activeElement) === piece) return;
      if (id === "title" && !wordsOf(piece)) { bar.say("An article needs a title."); piece.textContent = document.title || "Untitled"; dirty.add(id); }
      await (dirty.has(id) ? save() : sent || sending); // What is typed in another place by now waits for its own pause.
      dropEmpty(id);
      if (stale.has(id) && !dirty.has(id)) {
        stale.delete(id);
        const { status, body } = await ask("latest", { parts: [id] });
        if (status !== 200 || !body.parts) { stale.add(id); return; }
        if (quiet() && body.number === number) { drawPart(id, body.parts[id] ?? null); states.set(here, stateNow()); }
        else { behind = true; if (calm()) await renew(); } // An undo, for example, was faster. This answer would bring back what it took out.
      }
    }, 0);
  });
  /* Safari puts in several lines of somebody who speaks one by one, and asks for a new paragraph between them. That is no press on Enter. */
  let several = false;
  document.addEventListener("textInput", ({ data }) => {
    several = data?.length > 1 && data.includes("\n");
    if (several) setTimeout(() => { several = false; }, 0);
  });
  document.addEventListener("beforeinput", (event) => {
    const piece = pieceOf(event.target);
    if (!piece || event.isComposing) return;
    const kind = kindOf(idOf(piece)), type = event.inputType;
    if (type === "insertParagraph" && several) return;
    if (type === "insertParagraph" && kind !== "code") { event.preventDefault(); enter(piece); save(); }
    else if (type === "insertLineBreak" && kind !== "code") { if (plainOnly(piece) || kind === "heading" || kind === "table") { event.preventDefault(); enter(piece); save(); } }
    else if (type === "insertText" && ANDROID && kind !== "code" && event.data?.trim().includes("\n")) paste(event, piece, asPasted(event.data));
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
  for (const name of ["beforecopy", "beforecut"]) document.addEventListener(name, (event) => { if (group.length) event.preventDefault(); }); // Then Safari's menu offers it.
  for (const name of ["copy", "cut"]) document.addEventListener(name, (event) => {
    if (!group.length) return;
    event.preventDefault();
    event.clipboardData.setData("text/html", group.map((id) => drawnAs(outer(id))).join("\n"));
    const lines = (piece) => { const copy = piece.cloneNode(true); all("br", copy).forEach((element) => element.replaceWith("\n")); return wordsOf(copy); };
    event.clipboardData.setData("text/plain", group.map((id) => pieces(id).map(lines).filter(Boolean).join("\n")).filter(Boolean).join("\n\n"));
    if (name === "cut") takeOut();
  });
  document.addEventListener("paste", (event) => {
    const piece = pieceOf(event.target);
    if (piece) paste(event, piece);
    else if (group.length && event.clipboardData?.getData("text/plain").trim()) paste(event, takeOut());
    else if (chosen && (!bar.holds(event) || bar.asksForPicture())) pastedPictures(event.clipboardData, chosen);
  });
  document.addEventListener("keydown", (event) => {
    if (dirty.size && (event.key === "Meta" || event.key === "Control")) save(); // Cmd+Q may be next, and nothing waits for us then.
    if (bar.holds(event)) return;
    const piece = pieceOf(event.target), command = MAC ? event.metaKey : event.ctrlKey;
    if (command && !event.altKey && event.key.toLowerCase() === "z") { event.preventDefault(); step(event.shiftKey ? "redo" : "undo"); return; }
    if (command && event.key.toLowerCase() === "y") { event.preventDefault(); step("redo"); return; }
    if (command && event.key.toLowerCase() === "s") { event.preventDefault(); save(); return; }
    if (event.altKey && event.key === "F10") { event.preventDefault(); bar.focus(); return; }
    if (command && event.key.toLowerCase() === "k" && piece && !plainOnly(piece)) { event.preventDefault(); bar.linkPanel(idOf(piece)); return; }
    if (severalKeys(event, piece, command)) { event.preventDefault(); return; }
    if (group.length) return;
    const way = { b: "bold", i: "italic" }[event.key.toLowerCase()];
    if (command && way && piece) { // Firefox would open its bookmarks.
      event.preventDefault();
      if (!plainOnly(piece) && kindOf(idOf(piece)) !== "heading") shape(idOf(piece), way);
      return;
    }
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
  /* What the keys do with several parts, and how they choose them. Returns whether this one did something. */
  function severalKeys({ key, shiftKey, altKey, ctrlKey, metaKey }, piece, command) {
    const known = order(), by = { ArrowUp: -1, ArrowDown: 1 }[key];
    if (altKey) return false;
    if (command && !shiftKey && key.toLowerCase() === "a" && inBody(chosen) && known.filter(worded).length > 1) {
      const { from, to } = (piece && selected()) || { from: 0, to: 0 }; // The first press selects the words of this place, the next one the whole body.
      if (piece && (piece.textContent.slice(0, from) + piece.textContent.slice(to)).trim()) return false;
      chooseTo(known[0], known[known.length - 1]);
      select();
      return true;
    }
    if (shiftKey && by && !command && inBody(chosen)) {
      const own = pieces(chosen), selection = getSelection(), end = group.length && chosen === group[0] ? group[group.length - 1] : group[0] || chosen;
      const next = known[known.indexOf(end) + by];
      if (piece && (piece !== own[by < 0 ? 0 : own.length - 1] || wordsLeft(piece, selection, by))) return false;
      if (next) { chooseTo(chosen, next); select(); }
      return true;
    }
    if (!group.length) return false;
    if (key === "Backspace" || key === "Delete") takeOut();
    else if (key === "Escape") leave("");
    else if (key === "ArrowUp" || key === "ArrowLeft") leave(group[0]);
    else if (key === "ArrowDown" || key === "ArrowRight" || key === "Enter") leave(group[group.length - 1], true);
    else if (command && key.toLowerCase() === "x") { if (document.execCommand("copy")) takeOut(); }
    else if (key.length === 1 && key !== " " && !ctrlKey && !metaKey) { takeOut(); document.execCommand("insertText", false, key); }
    else return false;
    return true;
  }
  /* From several parts to one of them, with the caret at the beginning or the end of its words. */
  function leave(id, end = false) {
    const own = pieces(id);
    getSelection().removeAllRanges();
    choose(own.length ? "" : id);
    if (end) go(own.pop(), Infinity); else go(own[0]);
  }
  /* Whether there is something to select in this place yet, on the way up or down. */
  function wordsLeft(piece, { focusNode, focusOffset }, by) {
    const place = piece.contains(focusNode) ? lengthTo(piece, focusNode, focusOffset) : 0;
    return Boolean((by < 0 ? piece.textContent.slice(0, place) : piece.textContent.slice(place)).trim());
  }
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
    drawing = requestAnimationFrame(() => { drawing = 0; bar.draw(); keepInSight(); if (!getSelection().isCollapsed) bar.aside(false); });
  });
  /* On a phone the tools and the keyboard lie over the end of the page. The line that somebody writes on stays above them. */
  function keepInSight() {
    const piece = pieceOf(document.activeElement);
    if (!piece || innerWidth >= 700 || !getSelection().isCollapsed) return;
    const box = caretBox(piece), under = Math.min(box.bottom + 8 - bar.floor(), box.top - 8);
    if (under > 0) scrollBy({ top: under, behavior: "instant" });
  }
  let smaller = 0;
  function resized() { bar.settle(); clearTimeout(smaller); smaller = setTimeout(keepInSight, 100); }
  addEventListener("scroll", () => { if (innerWidth < 700) bar.settle(); }, { passive: true });
  addEventListener("resize", resized);
  window.visualViewport?.addEventListener("resize", resized);
  window.visualViewport?.addEventListener("scroll", bar.settle);
  document.addEventListener("visibilitychange", () => { if (document.hidden) save({ at_once: true }); else catchUp(); });
  addEventListener("focus", catchUp); // They were in another window, and this one stayed in sight.
  addEventListener("pagehide", () => save({ at_once: true }));

  /* A date on the page is the day the article went live with, or today, written the way the website writes it. */
  const day = start.day ? new Date(`${start.day}T12:00`) : new Date();
  function dayPiece(locale, padded, [kind, size, sample]) {
    const count = { year: day.getFullYear(), month: day.getMonth() + 1, day: day.getDate() }[kind];
    let text = size ? new Intl.DateTimeFormat(locale, { weekday: size, day: "numeric", month: size, year: "numeric" }).formatToParts(day).find((piece) => piece.type === kind).value.replace(/\.$/, "")
      : String(count).padStart(padded || sample[0] === "0" ? 2 : 1, "0");
    if (!size && /\D/.test(sample)) text += { one: "st", two: "nd", few: "rd" }[new Intl.PluralRules("en", { type: "ordinal" }).select(count)] || "th";
    return sample === sample.toLowerCase() ? text.toLowerCase() : sample === sample.toUpperCase() ? text.toUpperCase() : text;
  }
  function writeDays() {
    for (const element of all("[data-mlai-date]")) {
      try {
        const { locale, padded, pieces: written } = JSON.parse(element.dataset.mlaiDate);
        element.textContent = written.map((piece) => (typeof piece === "string" ? piece : dayPiece(locale, padded, piece))).join("");
      } catch { /* The day of the sample stays. */ }
    }
  }

  try { document.execCommand("styleWithCSS", false, "false"); } catch { /* Not in this browser. */ }
  writeDays();
  ready();
  states.set(here, stateNow());
  present(start);
  if (start.layout) {
    const refresh = () => { if (calm() && !document.hidden) renew(); };
    setInterval(refresh, 600000);
    document.addEventListener("visibilitychange", refresh);
  }
  const hello = () => { send({ type: "ready", number }); tell(); };
  hello();
  addEventListener("flutterInAppWebViewPlatformReady", hello);
  if (Object.keys(working).length) lookAgain();
  if (renewing) follow();
  const [why] = Object.values(start.failed || {}); // Something that was asked for could not be made while the founder was away.
  if (why) bar.say(why);
  else if (!number) { // Nobody has changed anything yet.
    bar.say(`${matchMedia("(pointer: coarse)").matches ? "Tap" : "Click"} any words to change them.`);
    document.addEventListener("focusin", bar.hush, { once: true });
  }
})();
