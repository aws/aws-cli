// Moves focus to the search results once Sphinx finishes rendering them.
// Without this, focus stays at the top of the page after a search, so
// keyboard and screen reader users aren't taken to the new content.
//
// Sphinx's searchtools.js has no "search finished" event. Its
// _finishSearch() calls Search.stopPulse() and then sets the results
// title, so we wrap stopPulse() and focus the title afterwards.
(function () {
  if (typeof Search === "undefined" || !Search.stopPulse) {
    return;
  }
  const originalStopPulse = Search.stopPulse;
  Search.stopPulse = function () {
    originalStopPulse.apply(this, arguments);
    window.setTimeout(function () {
      if (Search.title && document.activeElement === document.body) {
        Search.title.setAttribute("tabindex", "-1");
        Search.title.focus();
      }
    }, 0);
  };
})();
