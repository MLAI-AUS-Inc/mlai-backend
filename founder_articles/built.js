/* The one script in a page of a founder's website as it was built. The page runs nothing of its own.
   A link to another page that we have leads there: the app shows it, so that its own buttons stay right. A link to a place
   on this page goes there. Any other link opens outside, where the founder's website and the rest of the web are. */
(() => {
  "use strict";
  const { home, places } = JSON.parse(document.getElementById("mlai-start").textContent);

  function send(message) {
    const out = { source: "mlai-built", v: 1, ...message };
    const phone = window.flutter_inappwebview;
    if (phone && phone.callHandler) phone.callHandler("mlaiBuilt", out);
    else if (window.parent !== window) window.parent.postMessage(out, "*");
  }

  // A browser fires iframe load even for an expired grant. Confirm that our
  // private viewer was actually delivered before enabling review.
  if (window.parent !== window || window.flutter_inappwebview?.callHandler) send({ ready: true });
  else window.addEventListener("flutterInAppWebViewPlatformReady", () => send({ ready: true }), { once: true });

  /* As the worker names a page: without a slash or an ending. A query belongs to it where the website has pages by number. */
  function named(path) {
    const [before, query] = path.split("#")[0].split("?");
    let place = before;
    try { place = decodeURIComponent(before); } catch { /* It is not written like an address. */ }
    place = place.replace(/\/index\.html$|\.html$/, "").replace(/\/+$/, "") || "/";
    return [query ? `${place}?${query}` : place, place].find((each) => places.includes(each));
  }

  function lead(to) {
    if (to.startsWith("#")) {
      let name = to.slice(1);
      try { name = decodeURIComponent(name); } catch { /* It is a name as it stands. */ }
      const there = document.getElementById(name) || document.getElementsByName(name)[0];
      if (there) there.scrollIntoView({ block: "start" });
      else if (!name || name === "top") window.scrollTo(0, 0);
      return;
    }
    const inside = to.startsWith("/") && !to.startsWith("//"), place = inside && named(to);
    if (place) send({ show: place });
    else if (inside ? home : /^https?:\/\//i.test(to)) send({ open: inside ? home + to : to });
  }

  window.addEventListener("click", (event) => {
    const link = event.composedPath().find((each) => each.matches && each.matches("a[href],area[href]"));
    if (!link) return;
    event.preventDefault();
    lead(link.getAttribute("href"));
  }, true);
  window.addEventListener("submit", (event) => event.preventDefault(), true);
})();
