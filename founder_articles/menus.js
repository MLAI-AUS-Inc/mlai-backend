/* A menu that stays at the top of the screen often has no background until somebody scrolls: then the website's own script gives it one.
   Nothing of that runs here, so its letters would lie over the words. Such a menu scrolls away with the page instead. One that has a
   background stays, as it does on the website. For the page of an article (page.js) and for a page that was built (built.js). */
(() => {
  "use strict";
  let width = 0, body = null, back = []; // For how wide a screen and for which page we looked, and what takes it back.

  /* All that is of the website, also what it keeps inside an element of its own. The bar for editing isn't. */
  const everything = (root) => [...root.querySelectorAll("*:not([data-mlai-bar])")].flatMap((each) => [each, ...(each.shadowRoot ? everything(each.shadowRoot) : [])]);
  const around = (each) => each.assignedSlot || each.parentElement || each.getRootNode().host;

  /* Whether letters on it can be read, whatever is behind it. */
  function filled(style) {
    const [, share, percent] = /(?:\/|^rgba\(.*,)\s*([\d.]+)(%?)\)$/.exec(style.backgroundColor) || [];
    return (share === undefined ? 1 : Number(share) / (percent ? 100 : 1)) >= 0.5 || style.backgroundImage !== "none"
      || style.mixBlendMode !== "normal" || /blur\([1-9]/.test(style.backdropFilter || style.webkitBackdropFilter);
  }

  /* Whether it shows letters or a picture with nothing behind them. */
  function seeThrough(menu) {
    const box = menu.getBoundingClientRect(), covers = (wide, high) => wide > box.width * 0.6 && high > box.height * 0.6;
    let letters = false;
    for (const each of [menu, ...everything(menu), ...(menu.shadowRoot ? everything(menu.shadowRoot) : [])]) {
      const own = each.getBoundingClientRect(), wide = Math.min(own.right, box.right) - Math.max(own.left, box.left);
      const high = Math.min(own.bottom, box.bottom) - Math.max(own.top, box.top), styles = []; // From it up to the menu.
      if (wide < 4 || high < 4) continue;
      for (let at = each; at; at = at === menu ? null : around(at)) styles.push(getComputedStyle(at));
      if (styles[0].visibility === "hidden" || styles.some(({ opacity }) => Number(opacity) < 0.05)) continue;
      const drawn = ["::before", "::after"].map((name) => getComputedStyle(each, name))
        .filter((extra) => !/^(none|normal)$/.test(extra.content) && covers(parseFloat(extra.width), parseFloat(extra.height)));
      if (covers(wide, high) && [styles[0], ...drawn].some(filled)) return false;
      letters ||= (each.matches("img,svg") || [...each.childNodes].some((node) => node.nodeType === 3 && node.data.trim())) && !styles.some(filled);
    }
    return letters;
  }

  function acrossTheTop(each) {
    const box = each.getBoundingClientRect();
    return box.width >= innerWidth * 0.6 && box.height <= innerHeight * 0.4 && box.top <= innerHeight * 0.3 && box.bottom > 0;
  }

  function goesWithThePage(each, { position, marginTop, marginLeft }) {
    const was = each.getBoundingClientRect(), kept = each.getAttribute("style"), set = (name, value) => each.style.setProperty(name, value, "important");
    back.push(() => { if (kept === null) each.removeAttribute("style"); else each.setAttribute("style", kept); });
    if (position !== "fixed") { set("position", "relative"); for (const side of ["top", "right", "bottom", "left"]) set(side, "auto"); return; }
    set("position", "absolute");
    let now = each.getBoundingClientRect();
    if (Math.abs(now.top - was.top) < 1) return back.pop()(); // What is around it moves it along already.
    if (Math.abs(now.width - was.width) > 1) { set("box-sizing", "border-box"); set("width", `${was.width}px`); now = each.getBoundingClientRect(); }
    const down = was.top - now.top - scrollY, right = was.left - now.left; // It belongs where it stood before anybody scrolled.
    if (Math.abs(down) > 1) set("margin-top", `${parseFloat(marginTop) + down}px`);
    if (Math.abs(right) > 1) set("margin-left", `${parseFloat(marginLeft) + right}px`);
  }

  function look() {
    if (width === innerWidth && body === document.body) return;
    if (body === document.body) for (const undo of back) undo();
    [width, body, back] = [0, document.body, []];
    if (scrollY < 2) return; // As long as nobody scrolls, everything is in its place.
    width = innerWidth;
    for (const each of everything(document)) {
      const style = getComputedStyle(each);
      if (/fixed|sticky/.test(style.position) && !each.closest("[data-part][data-kind]") && acrossTheTop(each) && seeThrough(each)) goesWithThePage(each, style);
    }
  }
  addEventListener("scroll", look, { passive: true });
  addEventListener("resize", look);
})();
